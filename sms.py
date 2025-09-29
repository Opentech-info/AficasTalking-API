import os
from datetime import datetime
from typing import List, Optional, Dict, Any
from phonenumbers import parse, is_valid_number, format_number, PhoneNumberFormat
from pydantic import BaseModel, validator, ValidationError
from tenacity import retry, stop_after_attempt, wait_exponential
import africastalking
from dotenv import load_dotenv
from loguru import logger

# ============================================
# Load environment variables from .env file
# ============================================
load_dotenv()

# ============================================
# Configure loguru logging
# Logs are rotated daily and kept for 7 days
# ============================================
logger.add("sms_app.log", rotation="1 day", retention="7 days", level="INFO")


# ============================================
# Pydantic Models for Data Validation
# ============================================

class SMSRecipient(BaseModel):
    """Validate and format phone numbers"""
    phone_number: str
    country_code: str = "TZ"

    @validator('phone_number')
    def validate_phone_number(cls, v, values):
        try:
            phone_obj = parse(v, values.get('country_code', 'TZ'))
            if not is_valid_number(phone_obj):
                raise ValueError("Invalid phone number")
            # Return standardized international format without spaces or dashes
            formatted = format_number(phone_obj, PhoneNumberFormat.INTERNATIONAL)
            return formatted.replace(' ', '').replace('-', '')
        except Exception as e:
            raise ValueError(f"Invalid phone number: {e}")


class SMSMessage(BaseModel):
    """SMS message data"""
    recipients: List[SMSRecipient]
    message: str
    sender_id: Optional[str] = None
    schedule_time: Optional[datetime] = None

    @validator('message')
    def validate_message_length(cls, v):
        """Ensure message is within 1600 character limit"""
        if len(v) > 1600:
            raise ValueError("Message too long (max 1600 characters)")
        return v

    @validator('recipients')
    def validate_recipients_count(cls, v):
        """AfricasTalking allows max 100 recipients per request"""
        if len(v) > 100:
            raise ValueError("Too many recipients (max 100)")
        return v


class SMSResponse(BaseModel):
    """Structured response from sending SMS"""
    success: bool
    message_id: Optional[str] = None
    status: Optional[str] = None
    error_message: Optional[str] = None


# ============================================
# SMS Service Class
# ============================================

class SMS:
    """AfricasTalking SMS service with retry, bulk support, and error handling"""

    def __init__(self):
        """Initialize the SDK using environment variables"""
        self.username = os.getenv("AFRICASTALKING_USERNAME")
        self.api_key = os.getenv("AFRICASTALKING_API_KEY")

        if not self.username or not self.api_key:
            raise ValueError(
                "AFRICASTALKING_USERNAME and AFRICASTALKING_API_KEY must be set in environment variables"
            )

        africastalking.initialize(self.username, self.api_key)
        self.sms = africastalking.SMS

        logger.info("SMS service initialized successfully")

    # ============================================
    # Core SMS sending function with retry logic
    # ============================================
    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=10),
        retry_error_callback=lambda retry_state: logger.warning(
            f"Retry attempt {retry_state.attempt_number}"
        )
    )
    def send_sms(self, message_data: SMSMessage) -> SMSResponse:
        """
        Send SMS to single or multiple recipients
        Uses retry logic in case of transient network/API failures
        """
        try:
            logger.info(f"Sending SMS to {len(message_data.recipients)} recipients")

            # Format recipients for API call
            recipients = [r.phone_number for r in message_data.recipients]

            # Prepare parameters
            send_params = {
                'message': message_data.message,
                'recipients': recipients
            }

            # Schedule time is optional
            if message_data.schedule_time:
                send_params['scheduleTime'] = message_data.schedule_time.isoformat()

            # Send SMS via SDK
            response = self.sms.send(**send_params)

            logger.info(f"Raw response from AfricasTalking: {response}")

            # ===========================
            # Safe response parsing
            # ===========================
            sms_data = response.get('SMSMessageData', {})
            recipients_info = sms_data.get('Recipients', [])

            if recipients_info and isinstance(recipients_info, list):
                first_recipient = recipients_info[0]
                message_id = first_recipient.get('messageId')
                status = first_recipient.get('status')
            else:
                message_id = None
                status = None

            return SMSResponse(
                success=True,
                message_id=message_id,
                status=status
            )

        except Exception as e:
            error_msg = f"Failed to send SMS: {str(e)}"
            logger.error(error_msg)
            return SMSResponse(
                success=False,
                error_message=error_msg
            )

    # ============================================
    # Bulk SMS sending
    # ============================================
    def send_bulk_sms(self, recipients: List[str], message: str, sender_id: str = None) -> List[SMSResponse]:
        """
        Send SMS in chunks to support AfricansTalking limit (100 recipients per request)
        """
        responses = []
        chunk_size = 100

        for i in range(0, len(recipients), chunk_size):
            chunk = recipients[i:i + chunk_size]
            try:
                validated_recipients = []
                for phone in chunk:
                    try:
                        recipient = SMSRecipient(phone_number=phone)
                        validated_recipients.append(recipient)
                    except ValidationError as ve:
                        logger.warning(f"Skipping invalid phone number {phone}: {ve}")

                if validated_recipients:
                    message_data = SMSMessage(
                        recipients=validated_recipients,
                        message=message,
                        sender_id=sender_id
                    )
                    response = self.send_sms(message_data)
                    responses.append(response)
            except Exception as e:
                logger.error(f"Failed to send bulk SMS chunk: {str(e)}")
                responses.append(SMSResponse(success=False, error_message=str(e)))

        return responses

    # ============================================
    # Delivery status checker
    # ============================================
    def get_delivery_status(self, message_id: str) -> Dict[str, Any]:
        """
        Simulate retrieving delivery status for a message.
        Replace with actual API call if available.
        """
        try:
            logger.info(f"Checking delivery status for message ID: {message_id}")
            # Placeholder: Normally, you'd use AfricasTalking API to fetch status
            status_data = {
                'message_id': message_id,
                'status': 'delivered',
                'timestamp': datetime.now().isoformat()
            }
            logger.info(f"Delivery status: {status_data}")
            return status_data
        except Exception as e:
            logger.error(f"Failed to get delivery status: {str(e)}")
            return {'error': str(e)}


# ============================================
# Example usage
# ============================================

def main():
    try:
        sms_service = SMS()

        # Single SMS Example
        print("=== Sending Single SMS ===")
        recipients = [SMSRecipient(phone_number="+255759957800")]
        message_data = SMSMessage(
            recipients=recipients,
            message="Hello from AZsubay, testing again with safe sender Thanks. its my first successfully goal Not Bad,its insane broh! mtoto mgogo.",
            #sender_id="TAKAPAY"
        )
        response = sms_service.send_sms(message_data)
        print(f"Response: {response}")

        # Bulk SMS Example (Commented out - keeping only single SMS)
        # print("\n=== Sending Bulk SMS ===")
        # bulk_recipients = ["+255759957800", "+255777957800"]
        # bulk_responses = sms_service.send_bulk_sms(
        #     recipients=bulk_recipients,
        #     message="Bulk SMS test message!",
        #     sender_id="AFRICASTKNG"
        # )
        # for i, resp in enumerate(bulk_responses):
        #     print(f"Bulk SMS {i + 1}: {resp}")

        # Delivery status check
        if response.success and response.message_id:
            print("\n=== Checking Delivery Status ===")
            status = sms_service.get_delivery_status(response.message_id)
            print(f"Delivery status: {status}")

    except Exception as e:
        logger.error(f"Application error: {str(e)}")
        print(f"Error: {str(e)}")


if __name__ == "__main__":
    main()
