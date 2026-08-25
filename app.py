import os
import sqlite3
import time
import logging

import requests
from flask import Flask, request, jsonify

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
DELAY_HOURS = float(os.environ.get("DELAY_HOURS", "2"))
DELAY_SECONDS = int(DELAY_HOURS * 3600)

API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"
DB_PATH = os.path.join(os.path.dirname(__file__), "pending.db")

app = Flask(__name__)


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS pending_requests (
               chat_id INTEGER,
               user_id INTEGER,
               user_name TEXT,
               requested_at INTEGER,
               approve_at INTEGER,
               PRIMARY KEY (chat_id, user_id)
           )"""
    )
    return conn


@app.route("/", methods=["GET"])
def health():
    return "Bot is running."


@app.route(f"/webhook/{WEBHOOK_SECRET}", methods=["POST"])
def webhook():
    update = request.get_json(force=True, silent=True) or {}
    log.info(f"Update received: {update.get('update_id')}")

    join_req = update.get("chat_join_request")
    if join_req:
        chat_id = join_req["chat"]["id"]
        user = join_req["from"]
        user_id = user["id"]
        user_name = user.get("first_name", "") + " " + user.get("last_name", "")
        now = int(time.time())
        approve_at = now + DELAY_SECONDS

        conn = get_db()
        conn.execute(
            """INSERT OR REPLACE INTO pending_requests
               (chat_id, user_id, user_name, requested_at, approve_at)
               VALUES (?, ?, ?, ?, ?)""",
            (chat_id, user_id, user_name.strip(), now, approve_at),
        )
        conn.commit()
        conn.close()
        log.info(f"Queued approval for {user_name} ({user_id}) in chat {chat_id} "
                  f"-> approve at {approve_at}")

    return jsonify(ok=True)


@app.route("/ping", methods=["GET"])
def ping():
    """Called periodically by an external cron/pinger. Approves any
    requests whose delay has elapsed, and keeps the service awake."""
    now = int(time.time())
    conn = get_db()
    cur = conn.execute(
        "SELECT chat_id, user_id, user_name FROM pending_requests WHERE approve_at <= ?",
        (now,),
    )
    due = cur.fetchall()

    approved, failed = [], []
    for chat_id, user_id, user_name in due:
        try:
            resp = requests.post(
                f"{API_URL}/approveChatJoinRequest",
                json={"chat_id": chat_id, "user_id": user_id},
                timeout=15,
            )
            data = resp.json()
            if data.get("ok"):
                conn.execute(
                    "DELETE FROM pending_requests WHERE chat_id=? AND user_id=?",
                    (chat_id, user_id),
                )
                approved.append(user_name)
                log.info(f"Approved {user_name} ({user_id}) in chat {chat_id}")
            else:
                # e.g. request already withdrawn/expired -> drop it so we don't retry forever
                conn.execute(
                    "DELETE FROM pending_requests WHERE chat_id=? AND user_id=?",
                    (chat_id, user_id),
                )
                failed.append({"user": user_name, "error": data.get("description")})
                log.warning(f"Could not approve {user_name}: {data.get('description')}")
        except Exception as e:
            failed.append({"user": user_name, "error": str(e)})
            log.error(f"Error approving {user_name}: {e}")

    conn.commit()
    conn.close()
    return jsonify(ok=True, approved=approved, failed=failed, checked=len(due))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))