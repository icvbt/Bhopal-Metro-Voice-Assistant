# Bhopal Metro Voice Assistant

A voice-first AI assistant powered by **Anthropic Claude** that helps Bhopal Metro passengers with verified metro information and personalized journey reminders.

---

## 1. Project Overview

The **Bhopal Metro Voice Assistant** is a production-style voice AI project built for the **Anthropic Impact Lab**. It answers passenger phone calls, understands Hindi, English, or Hinglish speech, and responds with a natural voice — using information drawn exclusively from a locally curated, verified Bhopal Metro dataset rather than from model memory.

Passengers can ask about stations, fares, timetables, and departure times. The assistant registers first-time callers, remembers them across calls, and is designed to place **automated outbound reminder calls** before a registered journey departs.

## 2. Problem Statement

Bhopal Metro recently began commercial operations on its first priority corridor. Passengers — especially those less comfortable with apps or English-only websites — have no easy way to get reliable answers to simple questions:

- "What is the fare from AIIMS to Subhash Nagar?"
- "When is the last train today?"
- "Is Karond Circle station open?"

General-purpose chatbots frequently answer such questions from stale training data, inventing fares and timings that sound plausible but are wrong. Meanwhile, new commuters forget departure times and miss trains because nothing proactively reminds them.

## 3. Solution

A single voice agent that combines three things:

1. **Anthropic Claude** as the reasoning layer — it understands free-form, multilingual speech and decides which tool to use.
2. **Verified local metro data** — fares, timetables, and station status transcribed directly from official MPMRCL publications, served to Claude through function tools so answers are grounded, never guessed.
3. **Telephony-grade infrastructure** — LiveKit media transport, Deepgram speech recognition, Murf voice output, and an outbound calling path over SIP for proactive reminders.

## 4. Key Features

### Implemented today

| Feature | Status |
| --- | --- |
| Bhopal Metro station information (codes, names, order) | ✅ Working |
| Verified fare lookup between any two operational stations | ✅ Working |
| Metro schedules — first/last trains, frequency, weekday vs Sunday/holiday | ✅ Working |
| Station availability/status — refuses non-operational stations | ✅ Working |
| Next-departure queries computed from official timetables | ✅ Working |
| Natural voice conversation (Hindi / English / Hinglish) | ✅ Working |
| First-time caller registration and user memory (SQLite) | ✅ Working |
| Human escalation requests with reference IDs | ✅ Working |
| Outbound call placement over SIP/Linphone (dispatch-based) | ✅ Working |

### Designed architecture, under development

| Feature | Status |
| --- | --- |
| Journey details captured during the call and persisted | 🚧 Planned |
| Reminder scheduler that watches upcoming journeys | 🚧 Planned |
| Fully automated outbound reminder calls at T-minus N minutes | 🚧 Planned |

Ticket booking is **not** implemented and is not claimed anywhere in this project. There is **no** real-time metro API integration — none exists publicly (see Section 6).

## 5. How It Works / Architecture

```
            Caller (phone)
                 │
        Linphone / SIP trunk ──► LiveKit (real-time media)
                                        │
                     ┌──────────────────┼────────────────────┐
                     ▼                  ▼                    ▼
              Deepgram STT       Anthropic Claude         Murf TTS
              (speech→text)      (reasoning + tools)      (text→voice)
                                        │
               ┌─────────────────────────┼─────────────────────┐
               ▼                         ▼                     ▼
      bhopal_metro.json          SQLite voice_agent.db    Outbound agent
      (canonical dataset)        users · escalations ·    + dial dispatch
               │                 calls                    over SIP trunk
               ▼
   bhopal_metro.db (generated) ──► metro_database.py
```

**Call flow (inbound):**
1. The caller's audio arrives through the Linphone/SIP trunk into a LiveKit room.
2. **Deepgram Nova-3** transcribes speech; Silero VAD and a multilingual turn detector manage conversational turns.
3. **Anthropic Claude (Claude Sonnet)** reasons about the request and invokes the appropriate metro tool (`lookup_fare`, `get_next_departure`, …).
4. Tools query the verified local dataset or SQLite; Claude composes the answer.
5. **Murf Falcon TTS** speaks the reply back to the caller.

## 6. Bhopal Metro Data

Metro reference data lives in the canonical JSON file [`backend/data/bhopal_metro.json`](backend/data/bhopal_metro.json). The runtime reads the generated SQLite database `backend/data/bhopal_metro.db` through [`backend/src/metro_database.py`](backend/src/metro_database.py); the two databases are separate, and `voice_agent.db` (users/escalations/calls) is never touched by the metro importer.

- **Locally curated from authoritative MPMRCL sources.** Every fare, timetable entry, and station status was transcribed directly from official publications of the Madhya Pradesh Metro Rail Corporation (fare chart PDF, weekday timetables, Sunday/holiday timetable, project pages). Source URLs and a `last_verified` date are embedded in the dataset itself.
- **No public API exists.** Our research confirmed that MPMRCL publishes no developer API, and no GTFS/GTFS-RT feed for Bhopal Metro is available in public transit-data catalogs.
- **Local dataset over unreliable third parties.** Popular aggregator websites disagree with each other and with MPMRCL on fares and timings. We therefore refuse to scrape them; the curated JSON is the single source of truth, validated at import time (symmetric fare matrix, consistent schedules, corridor integrity, facility links, alias collisions).
- **Honest status modeling.** Stations carry explicit statuses (`operational`, `under_construction`, `approved`, `planned`). Only the Subhash Nagar ↔ AIIMS priority corridor is operational; tools never present planned stations as usable.
- **Offers are date-checked in Asia/Kolkata.** Promotional offers have `valid_from` and inclusive `valid_through` dates; expired or not-yet-effective offers are not reported as active, while their records remain in the database.
- **Generated, versioned database.** The importer builds STRICT tables (SQLite 3.37+ required) in one validated transaction, records source versions and change history, and backs up the previous database to `backend/data/backups/` before an explicit update. Generated databases and backups are not manually edited.
- **Safe startup.** `start_app.ps1` and `start_app.sh` run `--startup`: a missing database is built automatically, a matching source SHA exits without changes, and a stale existing database stops startup with explicit import instructions (no silent re-import or backup).

Bootstrap or update explicitly (from the repository root):

PowerShell:

```powershell
cd backend
uv run python scripts/import_bhopal_metro.py --dry-run
uv run python scripts/import_bhopal_metro.py
```

Linux:

```bash
(cd backend && uv run python scripts/import_bhopal_metro.py --dry-run)
(cd backend && uv run python scripts/import_bhopal_metro.py)
```

## 7. Reminder Workflow

The end-to-end reminder experience is designed as follows:

```
Caller → registration → journey details → reminder → scheduler → outbound SIP call
```

1. **Caller** dials the assistant (SIP → LiveKit).
2. **Registration** — first-time callers give their name and preferences; these are stored in the `users` table via the `save_user_memory` tool. *(implemented)*
3. **Journey details** — the caller states origin, destination, and travel time; Claude validates both stations against the verified dataset. *(station validation implemented; journey persistence planned)*
4. **Reminder** — the caller asks to be reminded N minutes before departure. *(planned)*
5. **Scheduler** — a background scheduler watches pending reminders. *(planned)*
6. **Outbound SIP call** — when a reminder is due, the system creates a LiveKit room, attaches the caller's phone number as metadata, and dispatches the outbound agent, which places the call through the SIP trunk and delivers the reminder by voice. *(outbound leg implemented; automatic triggering planned)*

## 8. Technology Stack

| Layer | Technology |
| --- | --- |
| LLM / reasoning | **Anthropic Claude** (Claude Sonnet, via `livekit-agents[anthropic]`) |
| Speech-to-text | Deepgram Nova-3 |
| Text-to-speech | Murf Falcon (`livekit-murf`) |
| Voice agent framework | LiveKit Agents SDK (~1.4) |
| Real-time transport | LiveKit (Cloud / self-hosted) |
| Telephony | SIP trunk via Linphone; LiveKit outbound dispatch |
| VAD / turn detection | Silero VAD; LiveKit multilingual turn detector |
| Metro data | Local curated JSON + Python access layer (no external API) |
| Persistence | SQLite (`voice_agent.db`) |
| Backend language | Python 3.10+, managed with `uv` |
| Frontend | Next.js (React + TypeScript), LiveKit Agents UI components, Tailwind CSS |
| Dashboards / webhooks | Flask (call analytics dashboard, LiveKit webhook receiver) |

## 9. Project Structure

```
├── README.md                        # This document
├── linphone-guide.md                # Outbound calls over Linphone (SIP setup)
├── start_app.sh / start_app.ps1     # Start all services (LiveKit + backend + frontend)
│
├── backend/
│   ├── src/
│   │   ├── agent.py                 # Inbound voice assistant (entrypoint):
│   │   │                            #   SYSTEM_PROMPT, metro tools, memory,
│   │   │                            #   escalation, pipeline config
│   │   ├── metro_database.py        # Read-only SQLite access to the
│   │   │                            #   generated metro database
│   │   ├── database.py              # SQLite: users, escalations
│   │   ├── analytics.py             # Call outcome tracking helpers
│   │   ├── analytics_agent.py       # Analytics specialist handoff agent
│   │   ├── webhook_server.py        # Flask receiver for LiveKit webhooks
│   │   └── telephony/
│   │       └── outbound/
│   │           ├── agent.py         # Outbound worker (agent_name: outbound-agent)
│   │           ├── dial.py          # Dispatch script that triggers an outbound call
│   │           └── outbound-trunk.json
│   ├── scripts/
│   │   └── import_bhopal_metro.py   # Validate JSON and build/update metro DB
│   ├── data/
│   │   ├── bhopal_metro.json        # Canonical verified metro dataset
│   │   └── bhopal_metro.db          # Generated runtime database
│   ├── dashboard/app.py             # Flask dashboard over call analytics
│   ├── tests/
│   │   ├── test_agent.py            # LLM-judged end-to-end agent tests
│   │   ├── test_metro_database.py   # Runtime data-layer tests
│   │   ├── test_metro_import.py     # Migration/backup/startup tests
│   │   └── test_metro_database_parity.py  # JSON-vs-SQLite parity tests
│   └── pyproject.toml               # Dependencies (uv)
│
└── frontend/                        # Next.js voice UI (LiveKit Agents UI)
    ├── app-config.ts                # Branding and feature config
    ├── app/                         # Pages + LiveKit token endpoint
    └── components/                  # agents-ui blocks, app views
```

## 10. Setup and Installation

Prerequisites: **Python 3.10+**, [uv](https://docs.astral.sh/uv/), Node.js with [pnpm](https://pnpm.io/), and a LiveKit account (Cloud or self-hosted).

```bash
# Backend
cd backend
uv sync
uv run python scripts/import_bhopal_metro.py --startup   # create DB if missing
uv run python src/agent.py download-files   # first time only (VAD/turn-detector models)

# Frontend
cd ../frontend
pnpm install
```

## 11. Environment Variables

Copy the examples and fill in your own values. **Never commit real keys.**

```bash
cp backend/.env.example backend/.env.local
cp frontend/.env.example frontend/.env.local
```

### Backend (`backend/.env.local`) — variable names used by the code

| Variable | Used for |
| --- | --- |
| `LIVEKIT_URL` | LiveKit server endpoint |
| `LIVEKIT_API_KEY` | LiveKit authentication |
| `LIVEKIT_API_SECRET` | LiveKit authentication |
| `MURF_API_KEY` | Murf text-to-speech |
| `DEEPGRAM_API_KEY` | Deepgram speech-to-text |
| `ANTHROPIC_API_KEY` | Anthropic Claude (LLM plugin) |
| `LIVEKIT_SIP_OUTBOUND_TRUNK_ID` | Outbound SIP trunk (telephony only, optional) |
| `TRANSFER_TO_NUMBER` | Human-transfer number (telephony only, optional) |

### Frontend (`frontend/.env.local`)

| Variable | Used for |
| --- | --- |
| `LIVEKIT_URL` | LiveKit server endpoint (same project as backend) |
| `LIVEKIT_API_KEY` | LiveKit authentication |
| `LIVEKIT_API_SECRET` | LiveKit authentication |
| `AGENT_NAME` | Optional explicit agent dispatch (set to `my-agent`) |

## 12. Running the Backend

```bash
cd backend
uv run python src/agent.py dev        # development worker
uv run python src/agent.py console    # terminal-only testing (no audio)
```

To run everything at once (local LiveKit optional, backend, frontend; includes the safe metro DB startup check):

```bash
./start_app.sh       # macOS/Linux
./start_app.ps1      # Windows PowerShell
```

If `bhopal_metro.json` changed, run the explicit importer shown in Section 6 before starting; startup intentionally will not update or back up an existing stale database.

Open the browser UI (Next.js default `http://localhost:3000`) and start talking, or dial in over SIP.

## 13. Running Outbound Calls (Reminder Delivery Leg)

The outbound telephony worker waits to be dispatched into a room with a phone number attached. Set up a SIP trunk once by following [`linphone-guide.md`](linphone-guide.md), then:

```bash
# Terminal 1 — outbound worker
cd backend
uv run python src/telephony/outbound/agent.py dev

# Terminal 2 — trigger a call
uv run python src/telephony/outbound/dial.py --to +15551234567
```

> **Note:** A standalone reminder *scheduler* service (which would fire these calls automatically at T-minus-N minutes) is designed but **not yet implemented** — see Sections 7 and 16.

## 14. Testing

```bash
cd backend
uv run python -m pytest                       # full suite: data layer + LLM-judged agent tests
uv run python -m pytest tests/test_metro_database.py   # fast, offline data-layer tests only
uv run python -m pytest tests/test_metro_database.py tests/test_metro_import.py tests/test_metro_database_parity.py
```

- `test_metro_database.py` validates station resolution (e.g., "AIIMS", "AIIMS Metro", "AMSB" → same station), exact official fares, schedule windows, and rejection of non-operational/unknown stations.
- `test_metro_import.py` validates fresh imports, safe startup/no-op behavior, backup and history preservation, rollback, aliases/fares/departures/facility validation, SQLite version guard, and `voice_agent.db` protection.
- `test_metro_database_parity.py` compares every public data lookup exhaustively against the canonical JSON, including departure boundaries and offer validity across Asia/Kolkata date rollovers.
- `test_agent.py` runs real conversations against the agent and uses an **LLM-as-judge** to evaluate responses (requires LiveKit credentials).

Linting:

```bash
cd backend && uv run ruff check .
cd frontend && pnpm lint && pnpm format:check
```

## 15. Example Conversation

Station, fare, schedule, and departure questions work today:

> **User:** "AIIMS se Subhash Nagar ka kitna kiraya hai?"
> **Assistant:** *(calls `lookup_fare("AIIMS", "Subhash Nagar")*)* "AIIMS se Subhash Nagar tak base fare ₹40 hai — yeh MPMRCL ka official fare hai."
>
> **User:** "Aaj ki last train kab hai?"
> **Assistant:** *(calls `get_next_departure(...)`)* "Aaj ki last train Subhash Nagar ki taraf 7:30 PM ko milegi."

The full journey-reminder experience (target flow, currently in development):

> **User:** "I'm travelling from AIIMS to Subhash Nagar tomorrow at 8 AM."
> **Assistant:** validates both stations against the verified dataset and saves the journey.
>
> **User:** "Remind me 30 minutes before."
> **Assistant:** creates the reminder.
>
> *Later, 30 minutes before departure:* the scheduler dispatches the outbound agent, which calls the passenger over SIP and delivers the reminder by voice.

## 16. Project Goals / Future Improvements

- **Automated reminder scheduling** — persist journeys, watch departure times, and auto-dispatch outbound reminder calls.
- **Live metro service updates** — integrate an official MPMRCL API or GTFS feed the moment one becomes available; until then the verified offline dataset remains the safest source.
- **More passenger services** — lost-and-found guidance, first/last-mile connectivity info, multilingual IVR menus.
- **Better reminder delivery options** — SMS/WhatsApp fallbacks alongside voice calls.
- **Richer analytics** — extend the existing dashboard with reminder success rates.

## 17. Anthropic / Claude

**Anthropic Claude is the brain of this assistant.** Claude Sonnet powers every conversational turn: it handles code-switched Hindi/English/Hinglish input, disambiguates station names ("AIIMS Bhopal" vs "AMSB"), asks clarifying questions, and decides when to call tools.

Its system prompt enforces strict **grounding rules**: fares, timings, station availability, departures, and routes must come exclusively from the metro tools — never from model memory. When a tool cannot confirm something, Claude says the information is unavailable instead of guessing, and attributes answers to MPMRCL where appropriate.

Through function tools, Claude reads:

- the **verified metro dataset** (`bhopal_metro.json` via `metro_database.py`) for stations, fares, schedules, statuses, and next departures;
- **caller context and journey state** (SQLite-backed memory tools) so repeat callers are recognized and future journeys/reminders can reference saved details.

This tool-grounded design is what makes the assistant safe for factual transit information: Claude provides the reasoning and natural conversation, while every operational fact traces back to an auditable, officially sourced dataset.

---

Built as part of the **Anthropic Impact Lab**.
