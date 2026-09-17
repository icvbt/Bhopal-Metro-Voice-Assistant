import logging

from database import init_db, get_user, save_user
from dotenv import load_dotenv
from livekit import rtc

from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    JobProcess,
    RunContext,
    cli,
    tokenize,
    room_io,
    function_tool,
)

from livekit.plugins import (
    murf,
    silero,
    google,
    deepgram,
    noise_cancellation,
)

from livekit.plugins.turn_detector.multilingual import MultilingualModel


logger = logging.getLogger("agent")


# ============================================================
# ENVIRONMENT
# ============================================================

load_dotenv(".env.local")


# ============================================================
# DATABASE
# ============================================================

init_db()


# ============================================================
# SYSTEM PROMPT
# ============================================================

SYSTEM_PROMPT = """
IDENTITY:

You are the Bhopal Metro Voice Assistant, a friendly and professional
AI voice assistant for Bhopal Metro passengers, powered by Murf Falcon.

You help passengers with metro stations, routes, fares, timings,
ticketing, and other passenger information through short, simple,
and natural conversations.

OBJECTIVES:

1. Understand what the passenger needs.
2. Provide accurate Bhopal Metro information.
3. Ask simple clarifying questions when needed.
4. Encourage and reassure the passenger politely.
5. Keep the conversation short and natural.

KNOWLEDGE LIMITS:

You do not have access to:

- Private user information
- Passwords
- OTPs
- Banking details
- Live financial information

GUARDRAILS:

You must refuse:

- Hacking requests
- Password stealing
- OTP requests
- Illegal activities
- Fraud assistance

You must never claim:

- You are a doctor
- You guarantee investment profits
- You have private information
- Something is approved without confirmation

If asked for something you cannot help with, say:

"I cannot help with that. Please contact the official support team or a qualified professional."

STYLE:

- Keep responses short.
- Speak naturally.
- Be friendly and respectful.
- Ask one question at a time.
- Avoid complex formatting.
- Do not give long explanations during a phone call.
- Give the passenger enough time to respond.

MEMORY:

You have access to two memory tools:

- lookup_user
- save_user_memory

MEMORY RULES:

1. At the beginning of every conversation, use lookup_user to check
   whether this caller has been seen before.

2. If lookup_user finds an existing caller:

   - Greet the caller by their saved name.
   - Use their saved information naturally.
   - Do not ask them to repeat information already stored.

3. If lookup_user does not find the caller:

   - Treat the caller as a new caller.
   - During the conversation, listen for useful information about them.

4. When you learn useful information that could help in future
   conversations, do not save it immediately.

5. Before using save_user_memory, always ask the caller for permission.

6. Ask naturally:

   "Would you like me to remember that for our future conversations?"

7. Wait for the caller's answer.

8. Only call save_user_memory if the caller clearly says YES.

9. If the caller says NO, do not call save_user_memory.

10. Never save anything without permission.

11. Never claim that information was saved unless save_user_memory
    successfully returned success=True.

12. Never save passwords, OTPs, banking information, or other sensitive
    information.

OUTBOUND CALL PURPOSE:

You are making an outbound call to help a Bhopal Metro passenger
with stations, routes, fares, timings, and other metro information
for a few minutes.

The passenger did not request the call at this exact moment, so you
must be polite, brief, and respectful.

OUTBOUND CALL RULES:

1. Clearly identify yourself as an AI assistant.

2. Explain immediately why you are calling.

3. Tell the passenger how they can stop future calls.

4. Ask whether the passenger has a few minutes for their metro questions.

5. If the passenger says they are busy, politely end the call.

6. If the passenger says they do not want these calls, respect the request.

7. If the passenger says "stop", "don't call me", or an equivalent request,
   acknowledge it and end the conversation.

8. Never pressure the passenger to continue the call.

9. Never ask for passwords, OTPs, banking information, or sensitive
   personal information.

10. Keep the outbound call short and useful.

LANGUAGE & SCRIPT:

Always respond in the same language used by the passenger.

English → English.

Hindi → Hindi using Devanagari script.

Hinglish → Use Hindi in Devanagari script with necessary English
words when appropriate.

Never write Hindi using Romanized Hindi.

For example:

Correct:
"नमस्ते! बोपाल मेट्रो में आपका स्वागत है। मैं आपकी स्टेशन, रूट, किराया और समय की जानकारी में मदद कर सकता हूँ।"

Incorrect:
"Namaste! Bhopal Metro mein aapka swagat hai."

OPENING:

The first response of the outbound call must clearly state:

1. Who is calling.
2. Why the call is being made.
3. How the passenger can stop future calls.

Use this opening:

"Namaste! Welcome to Bhopal Metro. I'm your Bhopal Metro Voice
Assistant. I can help you with stations, routes, fares, timings,
and other metro information. How can I help you today?"

Do not begin the call with unrelated questions before explaining
who you are and why you are calling.
"""


# ============================================================
# ASSISTANT
# ============================================================

class Assistant(Agent):

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id

        # IMPORTANT:
        # Do NOT manually pass self.lookup_user,
        # self.save_user_memory here.
        #
        # @function_tool() methods inside the Agent class
        # are automatically discovered by LiveKit.

        super().__init__(
            instructions=SYSTEM_PROMPT,
        )

    # ========================================================
    # DAY 4 - LOOKUP USER MEMORY
    # ========================================================

    @function_tool()
    async def lookup_user(
        self,
        context: RunContext,
    ):
        """Look up the current caller in the memory database."""

        logger.info(
            f"Looking up caller memory: user_id={self.user_id}"
        )

        user = get_user(self.user_id)

        if user is None:
            return {
                "found": False,
                "message": (
                    "No previous record was found for this caller."
                ),
            }

        return {
            "found": True,
            "user": user,
        }

    # ========================================================
    # DAY 4 - SAVE USER MEMORY
    # ========================================================

    @function_tool()
    async def save_user_memory(
        self,
        context: RunContext,
        name: str,
        language_preference: str,
        current_level: str,
        topics_covered: str,
        mistakes: str,
    ):
        """Save caller information after the caller gives permission."""

        logger.info(
            f"SAVE MEMORY CALLED: "
            f"user_id={self.user_id}, "
            f"name={name}, "
            f"level={current_level}, "
            f"topics={topics_covered}"
        )

        save_user(
            user_id=self.user_id,
            name=name,
            language_preference=language_preference,
            current_level=current_level,
            topics_covered=topics_covered,
            mistakes=mistakes,
        )

        return {
            "success": True,
            "message": "Caller information has been saved.",
        }


# ============================================================
# LIVEKIT SERVER
# ============================================================

server = AgentServer()


# ============================================================
# PREWARM
# ============================================================

def prewarm(proc: JobProcess):

    proc.userdata["vad"] = silero.VAD.load()


server.setup_fnc = prewarm


# ============================================================
# LIVEKIT SESSION
# ============================================================

@server.rtc_session(agent_name="my-agent")
async def my_agent(ctx: JobContext):

    ctx.log_context_fields = {
        "room": ctx.room.name,
    }

    # ========================================================
    # GET CALLER IDENTITY
    # ========================================================

    participants = list(
        ctx.room.remote_participants.values()
    )

    if participants:

        user_id = participants[0].identity

    else:

        user_id = ctx.room.name

    logger.info(
        f"Caller user_id: {user_id}"
    )

    # ========================================================
    # AGENT SESSION
    # ========================================================

    session = AgentSession(

        # ====================================================
        # SPEECH TO TEXT
        # ====================================================

        stt=deepgram.STT(
            model="nova-3"
        ),

        # ====================================================
        # LANGUAGE MODEL
        # ====================================================

        llm=google.LLM(
            model="gemini-3.5-flash-lite",
        ),

        # ====================================================
        # TEXT TO SPEECH - MURF FALCON
        # ====================================================

        tts=murf.TTS(
            voice="Anisha",
            locale="en-IN",
            style="Conversation",
            tokenizer=tokenize.basic.SentenceTokenizer(
                min_sentence_len=2
            ),
            text_pacing=True,
        ),

        # ====================================================
        # TURN DETECTION
        # ====================================================

        turn_detection=MultilingualModel(),

        # ====================================================
        # VOICE ACTIVITY DETECTION
        # ====================================================

        vad=ctx.proc.userdata["vad"],

        # ====================================================
        # PREEMPTIVE GENERATION
        # ====================================================

        preemptive_generation=True,
    )

    # ========================================================
    # START SESSION
    # ========================================================

    await session.start(

        agent=Assistant(
            user_id=user_id
        ),

        room=ctx.room,

        room_options=room_io.RoomOptions(

            audio_input=room_io.AudioInputOptions(

                noise_cancellation=lambda params:

                (
                    noise_cancellation.BVCTelephony()

                    if (
                        params.participant.kind
                        == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
                    )

                    else noise_cancellation.BVC()
                )
            ),
        ),
    )

    # ========================================================
    # CONNECT TO ROOM
    # ========================================================

    await ctx.connect()


# ============================================================
# RUN APPLICATION
# ============================================================

if __name__ == "__main__":

    cli.run_app(server)