
import os
import signal

from dotenv import load_dotenv
from elevenlabs.client import ElevenLabs
from elevenlabs.conversational_ai.conversation import Conversation
from elevenlabs.conversational_ai.default_audio_interface import DefaultAudioInterface

load_dotenv()

api_key = os.getenv("ELEVENLABS_API_KEY")
agent_id = os.getenv("AGENT_ID")

if not api_key or not agent_id:
    raise ValueError("Missing API key or Agent ID.")

client = ElevenLabs(api_key=api_key)

conversation = Conversation(
    client,
    agent_id,
    requires_auth=True,
    audio_interface=DefaultAudioInterface(),
    callback_agent_response=lambda response: print(
        f"Assistant: {response}"
    ),
    callback_user_transcript=lambda transcript: print(
        f"You: {transcript}"
    ),
)

signal.signal(
    signal.SIGINT,
    lambda sig, frame: conversation.end_session()
)

print("Conversational Voice AI")
print("Starting conversation...")
print("Press Ctrl+C to exit.\n")

conversation.start_session()
conversation.wait_for_session_end()