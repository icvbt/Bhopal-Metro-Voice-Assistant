import sqlite3
from pathlib import Path
from datetime import datetime

from flask import Flask, render_template, jsonify

app = Flask(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "voice_agent.db"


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

    pending = conn.execute(
        "SELECT COUNT(*) FROM calls WHERE outcome = 'PENDING'"
    ).fetchone()[0]

    if total > 0:
        success_rate = round((successful / total) * 100, 1)
    else:
        success_rate = 0

    average_duration = conn.execute(
        """
        SELECT AVG(
            (julianday(ended_at) - julianday(started_at)) * 86400
        )
        FROM calls
        WHERE ended_at IS NOT NULL
        """
    ).fetchone()[0]

    total_duration = conn.execute(
        """
        SELECT SUM(
            (julianday(ended_at) - julianday(started_at)) * 86400
        )
        FROM calls
        WHERE ended_at IS NOT NULL
        """
    ).fetchone()[0]

    conn.close()

    return {
        "total": total,
        "successful": successful,
        "failed": failed,
        "pending": pending,
        "success_rate": success_rate,
        "average_duration": round(average_duration or 0, 1),
        "total_duration": round(total_duration or 0, 1),
    }


def get_calls():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    rows = conn.execute(
        """
        SELECT
            id,
            room_name,
            started_at,
            ended_at,
            outcome
        FROM calls
        ORDER BY id DESC
        LIMIT 20
        """
    ).fetchall()

    calls = []

    for row in rows:

        duration = "-"

        if row["started_at"] and row["ended_at"]:
            try:
                start = datetime.fromisoformat(row["started_at"])
                end = datetime.fromisoformat(row["ended_at"])

                seconds = int(
                    (end - start).total_seconds()
                )

                minutes = seconds // 60
                remaining_seconds = seconds % 60

                duration = f"{minutes}m {remaining_seconds}s"

            except Exception:
                duration = "-"

        calls.append({
            "id": row["id"],
            "room_name": row["room_name"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "duration": duration,
            "outcome": row["outcome"],
        })

    conn.close()

    return calls


@app.route("/")
def dashboard():
    stats = get_stats()
    calls = get_calls()

    return render_template(
        "dashboard.html",
        stats=stats,
        calls=calls
    )


@app.route("/api/stats")
def api_stats():
    return jsonify(get_stats())


@app.route("/health")
def health():
    return jsonify({
        "status": "healthy"
    })


if __name__ == "__main__":
    print(
        "📊 Analytics dashboard running on "
        "http://localhost:8001"
    )

    app.run(
        host="0.0.0.0",
        port=8001,
        debug=True
    )
