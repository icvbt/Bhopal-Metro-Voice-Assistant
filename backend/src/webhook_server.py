import os
from pathlib import Path

from flask import Flask, request, jsonify
from dotenv import load_dotenv

from livekit import api

from analytics import start_call, finish_call


# ============================================================
# LOAD ENVIRONMENT VARIABLES
# ============================================================

BASE_DIR = Path(
    "/Users/divyampatel/Desktop/murf-livekit-starter/backend"
)

ENV_FILE = BASE_DIR / ".env.local"

print(f"🔎 Loading environment from: {ENV_FILE}")
print(f"🔎 .env.local exists: {ENV_FILE.exists()}")

load_dotenv(
    dotenv_path=ENV_FILE,
    override=True
)

LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET")

print(
    f"🔑 LIVEKIT_API_KEY loaded: "
    f"{bool(LIVEKIT_API_KEY)}"
)

print(
    f"🔐 LIVEKIT_API_SECRET loaded: "
    f"{bool(LIVEKIT_API_SECRET)}"
)


# ============================================================
# CHECK CREDENTIALS
# ============================================================

if not LIVEKIT_API_KEY or not LIVEKIT_API_SECRET:
    raise RuntimeError(
        "LIVEKIT_API_KEY and LIVEKIT_API_SECRET "
        "could not be loaded from backend/.env.local"
    )


# ============================================================
# FLASK APP
# ============================================================

app = Flask(__name__)


# ============================================================
# LIVEKIT WEBHOOK VERIFIER
# ============================================================

token_verifier = api.TokenVerifier(
    LIVEKIT_API_KEY,
    LIVEKIT_API_SECRET
)

receiver = api.WebhookReceiver(
    token_verifier
)


# ============================================================
# HEALTH CHECK
# ============================================================

@app.route("/health", methods=["GET"])
def health():

    return jsonify({
        "status": "healthy"
    })


# ============================================================
# LIVEKIT WEBHOOK
# ============================================================

@app.route("/livekit/webhook", methods=["POST"])
def livekit_webhook():

    try:

        # Get Authorization header
        authorization = request.headers.get(
            "Authorization"
        )

        if not authorization:
            print("❌ Missing Authorization header")

            return jsonify({
                "error": "Missing Authorization header"
            }), 401


        # Verify and decode LiveKit webhook
        event = receiver.receive(
            request.data,
            authorization
        )

        event_type = event.event

        print(
            f"\n📡 LiveKit event received: "
            f"{event_type}"
        )


        # ====================================================
        # ROOM STARTED
        # ====================================================

        if event_type == "room_started":

            if event.room:

                room_name = event.room.name

                start_call(room_name)

                print(
                    f"🟢 Call started: "
                    f"{room_name}"
                )


        # ====================================================
        # ROOM FINISHED
        # ====================================================

        elif event_type == "room_finished":

            if event.room:

                room_name = event.room.name

                finish_call(
                    room_name,
                    "SUCCESS"
                )

                print(
                    f"🔴 Call finished: "
                    f"{room_name} → SUCCESS"
                )


        # ====================================================
        # OTHER EVENTS
        # ====================================================

        else:

            print(
                f"ℹ️ Event ignored: "
                f"{event_type}"
            )


        return jsonify({
            "status": "ok"
        })


    except Exception as e:

        print(
            f"❌ Webhook verification failed: {e}"
        )

        return jsonify({
            "error": "Invalid webhook"
        }), 401


# ============================================================
# START SERVER
# ============================================================

if __name__ == "__main__":

    print(
        "\n🚀 LiveKit webhook server running "
        "on http://localhost:8000\n"
    )

    app.run(
        host="0.0.0.0",
        port=8000,
        debug=True
    )