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

# Public URL of this service, e.g. https://telegram-bot-f5w6.onrender.com
# Used to build the link to static/welcome.jpg so Telegram can fetch it.
APP_BASE_URL = os.environ.get("APP_BASE_URL", "").rstrip("/")

WELCOME_CAPTION = (
    "🎉 Welcome to the group!\n\n"
    "You've been approved and are now a member.\n\n"
    "A quick note on what this group is about: Algorithmic trading (algo trading) "
    "is the use of computer programs to automatically place trades based on "
    "predefined rules. These rules can be based on price, volume, technical "
    "indicators, news, machine learning models, or statistical relationships.\n\n"
    "Feel free to explore, and reach out if you have questions. Glad to have you here!"
)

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
    conn.execute(
        """CREATE TABLE IF NOT EXISTS channel_state (
               chat_id INTEGER PRIMARY KEY,
               last_welcome_message_id INTEGER
           )"""
    )
    return conn


@app.route("/", methods=["GET"])
def health():
    return "Bot is running."


def send_welcome(chat_id, user_id, user_name):
    """After approval: post a welcome photo+caption in the channel (always
    works, since the bot is admin there — and this also makes the channel
    show up in the new member's chat list immediately). Also try a direct
    DM to the user, which only succeeds if they've messaged the bot before;
    failures there are expected and silently ignored."""
    photo_url = f"{APP_BASE_URL}/static/welcome.jpg"

    # 1. Delete the previous welcome message in this channel, if any
    conn = get_db()
    row = conn.execute(
        "SELECT last_welcome_message_id FROM channel_state WHERE chat_id=?", (chat_id,)
    ).fetchone()
    if row and row[0]:
        try:
            resp = requests.post(
                f"{API_URL}/deleteMessage",
                json={"chat_id": chat_id, "message_id": row[0]},
                timeout=15,
            )
            data = resp.json()
            if not data.get("ok"):
                log.info(f"Could not delete previous welcome message: {data.get('description')}")
        except Exception as e:
            log.error(f"Error deleting previous welcome message: {e}")

    # 2. Post the new welcome message in the channel, tagging the new member
    mention = f'<a href="tg://user?id={user_id}">{user_name or "there"}</a>'
    channel_caption = f"{mention}, {WELCOME_CAPTION}"
    new_message_id = None
    try:
        resp = requests.post(
            f"{API_URL}/sendPhoto",
            json={
                "chat_id": chat_id,
                "photo": photo_url,
                "caption": channel_caption,
                "parse_mode": "HTML",
            },
            timeout=15,
        )
        data = resp.json()
        if data.get("ok"):
            new_message_id = data["result"]["message_id"]
        else:
            log.warning(f"Channel welcome post failed: {data.get('description')}")
    except Exception as e:
        log.error(f"Error posting channel welcome: {e}")

    # 3. Remember this message so it gets deleted next time
    if new_message_id:
        conn.execute(
            """INSERT INTO channel_state (chat_id, last_welcome_message_id)
               VALUES (?, ?)
               ON CONFLICT(chat_id) DO UPDATE SET last_welcome_message_id=excluded.last_welcome_message_id""",
            (chat_id, new_message_id),
        )
        conn.commit()
    conn.close()

    # 4. Try a direct DM (best-effort; fails silently if user never /start'd the bot)
    try:
        resp = requests.post(
            f"{API_URL}/sendPhoto",
            json={
                "chat_id": user_id,
                "photo": photo_url,
                "caption": WELCOME_CAPTION,
            },
            timeout=15,
        )
        data = resp.json()
        if data.get("ok"):
            log.info(f"DM welcome sent to {user_name} ({user_id})")
        else:
            log.info(f"DM welcome skipped for {user_name} ({user_id}): {data.get('description')}")
    except Exception as e:
        log.error(f"Error sending DM welcome: {e}")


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
                send_welcome(chat_id, user_id, user_name)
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