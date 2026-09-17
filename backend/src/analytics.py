import sqlite3
from datetime import datetime

DB_PATH = "voice_agent.db"


def start_call(room_name):
    conn = sqlite3.connect(DB_PATH)

    conn.execute(
        """
        INSERT INTO calls (room_name, started_at, outcome)
        VALUES (?, ?, ?)
        """,
        (
            room_name,
            datetime.now().isoformat(),
            "PENDING",
        ),
    )

    conn.commit()
    conn.close()

    print(f"Call started: {room_name}")


def finish_call(room_name, outcome):
    conn = sqlite3.connect(DB_PATH)

    conn.execute(
        """
        UPDATE calls
        SET ended_at = ?, outcome = ?
        WHERE id = (
            SELECT id
            FROM calls
            WHERE room_name = ?
            ORDER BY id DESC
            LIMIT 1
        )
        """,
        (
            datetime.now().isoformat(),
            outcome,
            room_name,
        ),
    )

    conn.commit()
    conn.close()

    print(f"Call finished: {room_name} → {outcome}")


def get_stats():
    conn = sqlite3.connect(DB_PATH)

    total = conn.execute(
        "SELECT COUNT(*) FROM calls"
    ).fetchone()[0]

    successful = conn.execute(
        "SELECT COUNT(*) FROM calls WHERE outcome = 'SUCCESS'"
    ).fetchone()[0]

    failed = conn.execute(
        "SELECT COUNT(*) FROM calls WHERE outcome = 'FAILED'"
    ).fetchone()[0]

    conn.close()

    return {
        "total": total,
        "successful": successful,
        "failed": failed,
    }