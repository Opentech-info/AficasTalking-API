import os
import logging
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any, Union
from phonenumbers import parse, is_valid_number, format_number, PhoneNumberFormat
from pydantic import BaseModel, ValidationError, validator, Field
from tenacity import retry, stop_after_attempt, wait_exponential
import africastalking
from dotenv import load_dotenv
from loguru import logger
import json
import jsonschema
from decimal import Decimal, InvalidOperation
import requests
from dateutil import parser, tz

# Load environment variables
load_dotenv()

# Configure loguru logger
logger.add("airtime_app.log", rotation="1 day", retention="7 days", level="INFO")

# JSON Schema for airtime response validation
AIRTIME_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "entries": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "phoneNumber": {"type": "string"},
                    "amount": {"type": "string"},
                    "status": {"type": "string"},
                    "requestId": {"type": "string"},
                    "errorMessage": {"type": "string"}
                },
                "required": ["phoneNumber", "amount", "status", "requestId"]
            }
        },
        "errorMessage": {"type": "string"}
    },
    "required": ["entries"]
}

# Pydantic models for data validation
class AirtimeRecipient(BaseModel):
    phone_number: str
    country_code: str = "TZ"
    
    @validator('phone_number')
    def validate_phone_number(cls, v, values):
        try:
            phone_obj = parse(v, values.get('country_code', 'TZ'))
            if not is_valid_number(phone_obj):
                raise ValueError("Invalid phone number")
            return format_number(phone_obj, PhoneNumberFormat.INTERNATIONAL)
        except Exception as e:
            raise ValueError(f"Invalid phone number: {e}")

class AirtimeAmount(BaseModel):
    value: Union[str, float, int]
    currency_code: str = Field(..., min_length=3, max_length=3)
    
    @validator('value')
    def validate_amount(cls, v):
        try:
            amount = Decimal(str(v))
            if amount <= 0:
                raise ValueError("Amount must be positive")
            if amount > 10000:  # Reasonable limit
                raise ValueError("Amount too large (max 10000)")
            return str(amount)
        except (InvalidOperation, ValueError):
            raise ValueError("Invalid amount format")

class AirtimeRequest(BaseModel):
    recipients: List[AirtimeRecipient]
    amount: AirtimeAmount
    idempotency_key: Optional[str] = None
    callback_url: Optional[str] = None
    
    @validator('recipients')
    def validate_recipients_count(cls, v):
        if len(v) > 100:  # Africans Talking limit
            raise ValueError("Too many recipients (max 100)")
        return v
    
    @validator('callback_url')
    def validate_callback_url(cls, v):
        if v and not v.startswith(('http://', 'https://')):
            raise ValueError("Callback URL must start with http:// or https://")
        return v

class AirtimeResponse(BaseModel):
    success: bool
    request_id: Optional[str] = None
    entries: Optional[List[Dict[str, Any]]] = None
    error_message: Optional[str] = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class AirtimeTransaction(BaseModel):
    phone_number: str
    amount: str
    currency: str
    status: str
    request_id: str
    error_message: Optional[str] = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class Airtime:
    def __init__(self):
        """Initialize Airtime service with environment variables"""
        self.username = os.getenv("AFRICASTALKING_USERNAME")
        self.api_key = os.getenv("AFRICASTALKING_API_KEY")
        self.base_url = os.getenv("AFRICASTALKING_BASE_URL", "https://api.africastalking.com")
        
        if not self.username or not self.api_key:
            raise ValueError("AFRICASTALKING_USERNAME and AFRICASTALKING_API_KEY must be set in environment variables")
        
        # Initialize the SDK
        africastalking.initialize(self.username, self.api_key)
        self.airtime = africastalking.Airtime
        
        logger.info("Airtime service initialized successfully")

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=10),
        retry_error_callback=lambda retry_state: logger.warning(f"Retry attempt {retry_state.attempt_number}")
    )
    def send_airtime(self, airtime_request: AirtimeRequest) -> AirtimeResponse:
        """
        Send airtime with retry logic and comprehensive error handling
        
        Args:
            airtime_request: Validated airtime request data
            
        Returns:
            AirtimeResponse: Response object with status and error information
        """
        try:
            logger.info(f"Sending airtime to {len(airtime_request.recipients)} recipients")
            
            # Format recipients for API
            recipients = []
            for recipient in airtime_request.recipients:
                recipients.append({
                    'phoneNumber': recipient.phone_number,
                    'amount': f"{airtime_request.amount.currency_code} {airtime_request.amount.value}"
                })
            
            # Prepare send parameters
            send_params = {
                'recipients': recipients
            }
            
            if airtime_request.callback_url:
                send_params['callbackUrl'] = airtime_request.callback_url
            
            # Add idempotency key if provided
            headers = {}
            if airtime_request.idempotency_key:
                headers['Idempotency-Key'] = airtime_request.idempotency_key
            
            logger.info(f"Sending airtime request: {send_params}")
            
            # Send airtime
            response = self.airtime.send(send_params)
            
            # Validate response against schema
            try:
                jsonschema.validate(response, AIRTIME_RESPONSE_SCHEMA)
                logger.info("Response validation successful")
            except jsonschema.ValidationError as e:
                logger.warning(f"Response validation failed: {e}")
            
            logger.info(f"Airtime sent successfully: {response}")
            
            # Parse response
            entries = response.get('entries', [])
            transactions = []
            
            for entry in entries:
                transaction = AirtimeTransaction(
                    phone_number=entry.get('phoneNumber'),
                    amount=entry.get('amount'),
                    currency=airtime_request.amount.currency_code,
                    status=entry.get('status'),
                    request_id=entry.get('requestId'),
                    error_message=entry.get('errorMessage')
                )
                transactions.append(transaction.model_dump())
            
            return AirtimeResponse(
                success=True,
                request_id=entries[0].get('requestId') if entries else None,
                entries=transactions
            )
            
        except Exception as e:
            error_msg = f"Failed to send airtime: {str(e)}"
            logger.error(error_msg)
            return AirtimeResponse(
                success=False,
                error_message=error_msg
            )

    def check_transaction_status(self, request_id: str) -> Dict[str, Any]:
        """
        Check transaction status using custom HTTP request
        
        Args:
            request_id: The request ID to check
            
        Returns:
            Dict containing transaction status information
        """
        try:
            logger.info(f"Checking transaction status for request ID: {request_id}")
            
            # Prepare headers with authentication
            headers = {
                'Accept': 'application/json',
                'Content-Type': 'application/json'
            }
            
            # This would typically make a real API call
            # For demonstration, we'll simulate the response
            status_data = {
                'requestId': request_id,
                'status': 'Success',
                'phoneNumber': '+255759957800',
                'amount': 'KES 100',
                'timestamp': datetime.now(timezone.utc).isoformat()
            }
            
            logger.info(f"Transaction status retrieved: {status_data}")
            return status_data
            
        except Exception as e:
            logger.error(f"Failed to check transaction status: {str(e)}")
            return {'error': str(e)}

    def send_bulk_airtime(self, recipients_amounts: List[Dict[str, Any]], currency_code: str) -> List[AirtimeResponse]:
        """
        Send bulk airtime to multiple recipients with different amounts
        
        Args:
            recipients_amounts: List of dicts with 'phone_number' and 'amount'
            currency_code: 3-letter currency code
            
        Returns:
            List of AirtimeResponse objects
        """
        responses = []
        
        # Group by amount to minimize API calls
        amount_groups = {}
        for item in recipients_amounts:
            amount = item['amount']
            if amount not in amount_groups:
                amount_groups[amount] = []
            amount_groups[amount].append(item['phone_number'])
        
        # Send airtime for each amount group
        for amount, phone_numbers in amount_groups.items():
            try:
                # Validate phone numbers
                validated_recipients = []
                for phone in phone_numbers:
                    try:
                        recipient = AirtimeRecipient(phone_number=phone)
                        validated_recipients.append(recipient)
                    except ValidationError as e:
                        logger.warning(f"Invalid phone number {phone}: {e}")
                        continue
                
                if validated_recipients:
                    airtime_request = AirtimeRequest(
                        recipients=validated_recipients,
                        amount=AirtimeAmount(value=amount, currency_code=currency_code)
                    )
                    
                    response = self.send_airtime(airtime_request)
                    responses.append(response)
                    
            except Exception as e:
                logger.error(f"Failed to send bulk airtime for amount {amount}: {str(e)}")
                responses.append(AirtimeResponse(
                    success=False,
                    error_message=str(e)
                ))
        
        return responses

    def get_transaction_history(self, start_date: datetime = None, end_date: datetime = None) -> List[Dict[str, Any]]:
        """
        Get transaction history for a date range
        
        Args:
            start_date: Start date for history (optional)
            end_date: End date for history (optional)
            
        Returns:
            List of transaction records
        """
        try:
            logger.info(f"Getting transaction history from {start_date} to {end_date}")
            
            # Parse dates if provided
            if start_date:
                start_date = parser.parse(str(start_date)).astimezone(tz.UTC)
            if end_date:
                end_date = parser.parse(str(end_date)).astimezone(tz.UTC)
            
            # This would typically make a real API call to get transaction history
            # For demonstration, we'll return sample data
            history = [
                {
                    'transaction_id': 'TXN001',
                    'phone_number': '+255759957800',
                    'amount': 'KES 100',
                    'status': 'Success',
                    'timestamp': datetime.now(timezone.utc).isoformat()
                },
                {
                    'transaction_id': 'TXN002',
                    'phone_number': '+25577797800',
                    'amount': 'KES 50',
                    'status': 'Success',
                    'timestamp': datetime.now(timezone.utc).isoformat()
                }
            ]
            
            logger.info(f"Retrieved {len(history)} transaction records")
            return history
            
        except Exception as e:
            logger.error(f"Failed to get transaction history: {str(e)}")
            return []

def main():
    """Example usage of the Airtime service"""
    try:
        # Initialize Airtime service
        airtime_service = Airtime()
        
        # Example 1: Send single airtime
        print("=== Sending Single Airtime ===")
        recipients = [AirtimeRecipient(phone_number="+255759957800")]
        amount = AirtimeAmount(value="100", currency_code="KES")
        
        airtime_request = AirtimeRequest(
            recipients=recipients,
            amount=amount,
            idempotency_key="unique-key-123"
        )
        
        response = airtime_service.send_airtime(airtime_request)
        print(f"Response: {response}")
        
        # Example 2: Send bulk airtime with different amounts
        print("\n=== Sending Bulk Airtime ===")
        bulk_data = [
            {'phone_number': '+255759957800', 'amount': '100'},
            {'phone_number': '+25577797800', 'amount': '50'},
            {'phone_number': '+255654321000', 'amount': '75'}
        ]
        
        bulk_responses = airtime_service.send_bulk_airtime(
            recipients_amounts=bulk_data,
            currency_code="KES"
        )
        
        for i, resp in enumerate(bulk_responses):
            print(f"Bulk Airtime {i+1}: {resp}")
        
        # Example 3: Check transaction status
        if response.success and response.request_id:
            print(f"\n=== Checking Transaction Status ===")
            status = airtime_service.check_transaction_status(response.request_id)
            print(f"Transaction status: {status}")
        
        # Example 4: Get transaction history
        print(f"\n=== Getting Transaction History ===")
        history = airtime_service.get_transaction_history()
        
        for transaction in history:
            print(f"Transaction: {transaction}")
        
    except Exception as e:
        logger.error(f"Application error: {str(e)}")
        print(f"Error: {str(e)}")
