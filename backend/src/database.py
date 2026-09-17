import sqlite3
import uuid
from datetime import datetime


DB_NAME = "voice_agent.db"


def get_connection():
    return sqlite3.connect(DB_NAME)


# --------------------------------------------------
# Initialize Database
# --------------------------------------------------

def init_db():
    conn = get_connection()
    cursor = conn.cursor()

    # Day 4 - Users / Memory
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            name TEXT,
            language_preference TEXT,
            current_level TEXT,
            topics_covered TEXT,
            mistakes TEXT,
            last_interaction TEXT
        )
    """)

    # Day 7 - Human Escalations
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS escalations (
            id TEXT PRIMARY KEY,
            user_name TEXT,
            issue TEXT NOT NULL,
            agent_checked TEXT,
            urgency TEXT,
            language TEXT,
            follow_up_method TEXT,
            status TEXT DEFAULT 'open',
            created_at TEXT
        )
    """)

    conn.commit()
    conn.close()


# --------------------------------------------------
# Day 4 - Get User
# --------------------------------------------------

def get_user(user_id):
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT
            user_id,
            name,
            language_preference,
            current_level,
            topics_covered,
            mistakes,
            last_interaction
        FROM users
        WHERE user_id = ?
    """, (user_id,))

    row = cursor.fetchone()

    conn.close()

    if row is None:
        return None

    return {
        "user_id": row[0],
        "name": row[1],
        "language_preference": row[2],
        "current_level": row[3],
        "topics_covered": row[4],
        "mistakes": row[5],
        "last_interaction": row[6],
    }


# --------------------------------------------------
# Day 4 - Save User
# --------------------------------------------------

def save_user(
    user_id,
    name,
    language_preference,
    current_level,
    topics_covered,
    mistakes,
):
    conn = get_connection()
    cursor = conn.cursor()

    last_interaction = datetime.now().isoformat()

    cursor.execute("""
        INSERT INTO users (
            user_id,
            name,
            language_preference,
            current_level,
            topics_covered,
            mistakes,
            last_interaction
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET
            name = excluded.name,
            language_preference = excluded.language_preference,
            current_level = excluded.current_level,
            topics_covered = excluded.topics_covered,
            mistakes = excluded.mistakes,
            last_interaction = excluded.last_interaction
    """, (
        user_id,
        name,
        language_preference,
        current_level,
        topics_covered,
        mistakes,
        last_interaction,
    ))

    conn.commit()
    conn.close()


# --------------------------------------------------
# Day 7 - Save Human Escalation
# --------------------------------------------------

def save_escalation(
    user_name,
    issue,
    agent_checked,
    urgency,
    language,
    follow_up_method,
):
    """
    Save a human-help request in the database.

    Only store useful information needed by the human.
    Do not store passwords, OTPs, PINs, account numbers,
    or the complete conversation.
    """

    escalation_id = "ESC-" + uuid.uuid4().hex[:8].upper()

    created_at = datetime.now().isoformat()

    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
        INSERT INTO escalations (
            id,
            user_name,
            issue,
            agent_checked,
            urgency,
            language,
            follow_up_method,
            status,
            created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        escalation_id,
        user_name,
        issue,
        agent_checked,
        urgency,
        language,
        follow_up_method,
        "open",
        created_at,
    ))

    conn.commit()
    conn.close()

    return escalation_id


# --------------------------------------------------
# Initialize database when this file is run directly
# --------------------------------------------------

if __name__ == "__main__":
    init_db()
    print("Database initialized successfully.")