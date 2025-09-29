import os
import logging
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Dict, Any, Union, Literal
from phonenumbers import parse, is_valid_number, format_number, PhoneNumberFormat
from pydantic import BaseModel, ValidationError, field_validator, Field
from tenacity import retry, stop_after_attempt, wait_exponential
import africastalking
from dotenv import load_dotenv
from loguru import logger
import json
import jsonschema
import requests
from dateutil import parser, tz
from pytz import timezone as pytz_timezone
import jwt
from pathlib import Path
import tempfile
import base64

# Load environment variables
load_dotenv()

# Configure loguru logger
logger.add("voice_app.log", rotation="1 day", retention="7 days", level="INFO")

# JSON Schema for voice response validation
VOICE_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "sessionId": {"type": "string"},
        "direction": {"type": "string"},
        "callerNumber": {"type": "string"},
        "destinationNumber": {"type": "string"},
        "durationInSeconds": {"type": "number"},
        "status": {"type": "string"},
        "startTime": {"type": "string"},
        "endTime": {"type": "string"},
        "recordingUrl": {"type": "string"}
    },
    "required": ["sessionId", "direction", "callerNumber", "destinationNumber", "status"]
}

# Pydantic models for data validation
class VoiceRecipient(BaseModel):
    phone_number: str
    country_code: str = "TZ"
    
    @field_validator('phone_number')
    def validate_phone_number(cls, v, info):
        try:
            country_code = info.data.get('country_code', 'TZ') if hasattr(info, 'data') else 'TZ'
            phone_obj = parse(v, country_code)
            if not is_valid_number(phone_obj):
                raise ValueError("Invalid phone number")
            return format_number(phone_obj, PhoneNumberFormat.E164)
        except Exception as e:
            raise ValueError(f"Invalid phone number: {e}")

class VoiceCall(BaseModel):
    caller_number: str
    recipient: VoiceRecipient
    call_type: Literal["incoming", "outgoing"] = "outgoing"
    max_duration: int = Field(default=300, ge=1, le=3600)  # Max 1 hour
    record_call: bool = False
    callback_url: Optional[str] = None
    
    @field_validator('max_duration')
    def validate_duration(cls, v):
        if v <= 0:
            raise ValueError("Duration must be positive")
        if v > 3600:
            raise ValueError("Duration too long (max 3600 seconds)")
        return v
    
    @field_validator('callback_url')
    def validate_callback_url(cls, v):
        if v and not v.startswith(('http://', 'https://')):
            raise ValueError("Callback URL must start with http:// or https://")
        return v

class VoiceAction(BaseModel):
    action_type: Literal["say", "play", "getInput", "dial", "record", "redirect", "reject", "hangup"]
    parameters: Dict[str, Any] = Field(default_factory=dict)
    
    @field_validator('parameters')
    def validate_parameters(cls, v, info):
        action_type = info.data.get('action_type') if hasattr(info, 'data') else None
        
        if action_type == "say":
            if "text" not in v:
                raise ValueError("Say action requires 'text' parameter")
        elif action_type == "play":
            if "url" not in v:
                raise ValueError("Play action requires 'url' parameter")
        elif action_type == "getInput":
            if "timeout" not in v:
                v["timeout"] = 30
            if "numDigits" not in v:
                v["numDigits"] = 1
        elif action_type == "dial":
            if "phoneNumbers" not in v:
                raise ValueError("Dial action requires 'phoneNumbers' parameter")
        
        return v

class VoiceResponse(BaseModel):
    success: bool
    session_id: Optional[str] = None
    call_id: Optional[str] = None
    status: Optional[str] = None
    recording_url: Optional[str] = None
    duration: Optional[int] = None
    error_message: Optional[str] = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class VoiceSession(BaseModel):
    session_id: str
    caller_number: str
    recipient_number: str
    start_time: datetime
    end_time: Optional[datetime] = None
    status: str
    actions: List[VoiceAction] = Field(default_factory=list)
    recording_url: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)

class Voice:
    def __init__(self):
        """Initialize Voice service with environment variables"""
        self.username = os.getenv("AFRICASTALKING_USERNAME")
        self.api_key = os.getenv("AFRICASTALKING_API_KEY")
        self.base_url = os.getenv("AFRICASTALKING_BASE_URL", "https://voice.africastalking.com")
        
        if not self.username or not self.api_key:
            raise ValueError("AFRICASTALKING_USERNAME and AFRICASTALKING_API_KEY must be set in environment variables")
        
        # Initialize the SDK
        africastalking.initialize(self.username, self.api_key)
        self.voice = africastalking.Voice
        
        logger.info("Voice service initialized successfully")

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=4, max=10),
        retry_error_callback=lambda retry_state: logger.warning(f"Retry attempt {retry_state.attempt_number}")
    )
    def make_call(self, voice_call: VoiceCall) -> VoiceResponse:
        """
        Make a voice call with retry logic and comprehensive error handling
        
        Args:
            voice_call: Validated voice call data
            
        Returns:
            VoiceResponse: Response object with status and error information
        """
        try:
            logger.info(f"Making voice call from {voice_call.caller_number} to {voice_call.recipient.phone_number}")
            
            # Prepare call parameters
            call_params = {
                'callFrom': voice_call.caller_number,
                'callTo': voice_call.recipient.phone_number
            }
            
            if voice_call.record_call:
                call_params['record'] = True
            
            if voice_call.callback_url:
                call_params['callbackUrl'] = voice_call.callback_url
            
            logger.info(f"Making voice call with parameters: {call_params}")
            
            # Make the call - Africa's Talking SDK expects positional arguments with optional keyword parameters
            kwargs = {}
            if voice_call.record_call:
                kwargs['record'] = True
            if voice_call.callback_url:
                kwargs['callbackUrl'] = voice_call.callback_url
            
            response = self.voice.call(voice_call.caller_number, [voice_call.recipient.phone_number], **kwargs)
            
            # Validate response against schema
            try:
                jsonschema.validate(response, VOICE_RESPONSE_SCHEMA)
                logger.info("Response validation successful")
            except jsonschema.ValidationError as e:
                logger.warning(f"Response validation failed: {e}")
            
            logger.info(f"Voice call initiated successfully: {response}")
            
            return VoiceResponse(
                success=True,
                session_id=response.get('sessionId'),
                call_id=response.get('sessionId'),  # Using sessionId as call_id
                status=response.get('status'),
                recording_url=response.get('recordingUrl'),
                duration=response.get('durationInSeconds')
            )
            
        except Exception as e:
            error_msg = f"Failed to make voice call: {str(e)}"
            logger.error(error_msg)
            return VoiceResponse(
                success=False,
                error_message=error_msg
            )

    def generate_voice_instructions(self, actions: List[VoiceAction]) -> str:
        """
        Generate voice instructions (XML) for call flow
        
        Args:
            actions: List of voice actions to execute
            
        Returns:
            XML string containing voice instructions
        """
        try:
            logger.info(f"Generating voice instructions for {len(actions)} actions")
            
            xml_instructions = '<?xml version="1.0" encoding="UTF-8"?><Response>'
            
            for action in actions:
                if action.action_type == "say":
                    xml_instructions += f'<Say>{action.parameters["text"]}</Say>'
                elif action.action_type == "play":
                    xml_instructions += f'<Play>{action.parameters["url"]}</Play>'
                elif action.action_type == "getInput":
                    xml_instructions += f'<GetInput timeout="{action.parameters["timeout"]}" numDigits="{action.parameters["numDigits"]}"/>'
                elif action.action_type == "dial":
                    xml_instructions += f'<Dial phoneNumbers="{action.parameters["phoneNumbers"]}"/>'
                elif action.action_type == "record":
                    xml_instructions += '<Record/>'
                elif action.action_type == "redirect":
                    xml_instructions += f'<Redirect>{action.parameters["url"]}</Redirect>'
                elif action.action_type == "reject":
                    xml_instructions += '<Reject/>'
                elif action.action_type == "hangup":
                    xml_instructions += '<Hangup/>'
            
            xml_instructions += '</Response>'
            
            logger.info(f"Generated voice instructions: {xml_instructions}")
            return xml_instructions
            
        except Exception as e:
            logger.error(f"Failed to generate voice instructions: {str(e)}")
            return '<Response><Say>Error generating instructions</Say><Hangup/></Response>'

    def create_voice_session(self, caller_number: str, recipient_number: str) -> VoiceSession:
        """
        Create a new voice session
        
        Args:
            caller_number: The caller's phone number
            recipient_number: The recipient's phone number
            
        Returns:
            VoiceSession object
        """
        try:
            session_id = f"voice_session_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{hash(caller_number + recipient_number) % 10000:04d}"
            
            session = VoiceSession(
                session_id=session_id,
                caller_number=caller_number,
                recipient_number=recipient_number,
                start_time=datetime.now(timezone.utc),
                status="initialized"
            )
            
            logger.info(f"Created voice session: {session_id}")
            return session
            
        except Exception as e:
            logger.error(f"Failed to create voice session: {str(e)}")
            raise

    def handle_call_callback(self, callback_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Handle call callback from Africans Talking
        
        Args:
            callback_data: Callback data from the voice service
            
        Returns:
            Response data for the callback
        """
        try:
            logger.info(f"Handling voice callback: {callback_data}")
            
            session_id = callback_data.get('sessionId')
            status = callback_data.get('status')
            direction = callback_data.get('direction')
            
            # Log callback information
            logger.info(f"Call callback - Session: {session_id}, Status: {status}, Direction: {direction}")
            
            # Generate response based on status
            if status == "ringing":
                response_data = {
                    "action": "continue",
                    "instructions": self.generate_voice_instructions([
                        VoiceAction(action_type="say", parameters={"text": "Please wait while we connect your call."})
                    ])
                }
            elif status == "inProgress":
                response_data = {
                    "action": "continue",
                    "instructions": self.generate_voice_instructions([
                        VoiceAction(action_type="say", parameters={"text": "Call is in progress."})
                    ])
                }
            elif status == "completed":
                response_data = {
                    "action": "hangup",
                    "instructions": self.generate_voice_instructions([VoiceAction(action_type="hangup")])
                }
            else:
                response_data = {
                    "action": "hangup",
                    "instructions": self.generate_voice_instructions([
                        VoiceAction(action_type="say", parameters={"text": "Call ended unexpectedly."}),
                        VoiceAction(action_type="hangup")
                    ])
                }
            
            logger.info(f"Callback response: {response_data}")
            return response_data
            
        except Exception as e:
            logger.error(f"Failed to handle call callback: {str(e)}")
            return {"action": "hangup", "instructions": "<Response><Hangup/></Response>"}

    def get_call_recording(self, call_id: str, save_path: Optional[str] = None) -> str:
        """
        Download call recording
        
        Args:
            call_id: The call ID
            save_path: Optional path to save the recording
            
        Returns:
            Path to the downloaded recording file
        """
        try:
            logger.info(f"Downloading recording for call ID: {call_id}")
            
            # This would typically make a real API call to get the recording URL
            # For demonstration, we'll simulate the process
            recording_url = f"https://api.africastalking.com/voice/recordings/{call_id}"
            
            # Download the recording
            headers = {
                'Accept': 'audio/mp3',
                'Authorization': f'Bearer {self.generate_auth_token()}'
            }
            
            # Simulate download - in real implementation, use requests.get()
            if save_path:
                # Ensure directory exists
                Path(save_path).parent.mkdir(parents=True, exist_ok=True)
                
                # Simulate saving
                with open(save_path, 'wb') as f:
                    f.write(b"simulated recording data")
                
                logger.info(f"Recording saved to: {save_path}")
                return save_path
            else:
                # Save to temporary file
                with tempfile.NamedTemporaryFile(suffix='.mp3', delete=False) as tmp_file:
                    tmp_file.write(b"simulated recording data")
                    temp_path = tmp_file.name
                
                logger.info(f"Recording saved to temporary file: {temp_path}")
                return temp_path
                
        except Exception as e:
            logger.error(f"Failed to download call recording: {str(e)}")
            raise

    def generate_auth_token(self) -> str:
        """
        Generate JWT authentication token for API calls
        
        Returns:
            JWT token string
        """
        try:
            payload = {
                'username': self.username,
                'iat': datetime.now(timezone.utc),
                'exp': datetime.now(timezone.utc) + timedelta(hours=1)
            }
            
            token = jwt.encode(payload, self.api_key, algorithm='HS256')
            logger.info("Generated authentication token successfully")
            return token
            
        except Exception as e:
            logger.error(f"Failed to generate auth token: {str(e)}")
            raise

    def get_call_history(self, start_date: datetime = None, end_date: datetime = None) -> List[Dict[str, Any]]:
        """
        Get call history for a date range
        
        Args:
            start_date: Start date for history (optional)
            end_date: End date for history (optional)
            
        Returns:
            List of call records
        """
        try:
            logger.info(f"Getting call history from {start_date} to {end_date}")
            
            # Parse dates if provided
            if start_date:
                start_date = parser.parse(str(start_date)).astimezone(tz.UTC)
            if end_date:
                end_date = parser.parse(str(end_date)).astimezone(tz.UTC)
            
            # This would typically make a real API call to get call history
            # For demonstration, we'll return sample data
            history = [
                {
                    'session_id': 'voice_session_20250109_123056_1234',
                    'caller_number': '+255759957800',
                    'recipient_number': '+25577797800',
                    'status': 'completed',
                    'duration': 120,
                    'start_time': datetime.now(timezone.utc).isoformat(),
                    'recording_url': 'https://api.africastalking.com/voice/recordings/session123'
                },
                {
                    'session_id': 'voice_session_20250109_121045_5678',
                    'caller_number': '+255654321000',
                    'recipient_number': '+255759957800',
                    'status': 'completed',
                    'duration': 85,
                    'start_time': datetime.now(timezone.utc).isoformat(),
                    'recording_url': 'https://api.africastalking.com/voice/recordings/session456'
                }
            ]
            
            logger.info(f"Retrieved {len(history)} call records")
            return history
            
        except Exception as e:
            logger.error(f"Failed to get call history: {str(e)}")
            return []

def main():
    """Example usage of the Voice service"""
    try:
        # Initialize Voice service
        voice_service = Voice()
        
        # Example 1: Make a simple voice call
        print("=== Making Simple Voice Call ===")
        recipient = VoiceRecipient(phone_number="+255759957800")
        voice_call = VoiceCall(
            caller_number="+25577797800",
            recipient=recipient,
            #record_call=True,
            max_duration=300
        )
        
        response = voice_service.make_call(voice_call)
        print(f"Call response: {response}")
        
        # Example 2: Create voice session with actions
        print(f"\n=== Creating Voice Session with Actions ===")
        session = voice_service.create_voice_session(
            caller_number="+25577797800",
            recipient_number="+255759957800"
        )
        
        # Add voice actions to the session
        actions = [
            VoiceAction(action_type="say", parameters={"text": "Hello! Welcome to our voice service."}),
            VoiceAction(action_type="getInput", parameters={"text": "Please press 1 for sales or 2 for support", "timeout": 10, "numDigits": 1}),
            VoiceAction(action_type="say", parameters={"text": "Thank you for your call. Goodbye!"}),
            VoiceAction(action_type="hangup")
        ]
        
        session.actions.extend(actions)
        print(f"Created session with {len(actions)} actions")
        
        # Example 3: Generate voice instructions
        print(f"\n=== Generating Voice Instructions ===")
        instructions = voice_service.generate_voice_instructions(actions)
        print(f"Voice instructions: {instructions}")
        
        # Example 4: Handle call callback
        print(f"\n=== Handling Call Callback ===")
        callback_data = {
            "sessionId": "test_session_123",
            "status": "ringing",
            "direction": "outgoing",
            "callerNumber": "+25577797800",
            "destinationNumber": "+255759957800"
        }
        
        callback_response = voice_service.handle_call_callback(callback_data)
        print(f"Callback response: {callback_response}")
        
        # Example 5: Get call recording (if call was successful)
        if response.success and response.recording_url:
            print(f"\n=== Getting Call Recording ===")
            recording_path = voice_service.get_call_recording(response.session_id, "test_recording.mp3")
            print(f"Recording saved to: {recording_path}")
        
        # Example 6: Get call history
        print(f"\n=== Getting Call History ===")
        history = voice_service.get_call_history()
        
        for call in history:
            print(f"Call: {call['session_id']} - {call['caller_number']} to {call['recipient_number']}")
        
    except Exception as e:
        logger.error(f"Application error: {str(e)}")
        print(f"Error: {str(e)}")

if __name__ == '__main__':
    main()
