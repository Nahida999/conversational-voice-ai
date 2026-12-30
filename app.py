import hashlib
import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, g, jsonify, request
from flask_cors import CORS
from elevenlabs.client import ElevenLabs

load_dotenv()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024
app.config["VOICE_ENABLED"] = os.getenv("VOICE_ENABLED", "false").lower() == "true"
DB_PATH = Path(os.getenv("DATABASE_PATH", str(Path(__file__).with_name("conversations.db"))))

# These are additional demo safeguards, not an ElevenLabs billing limit.
# On Render Free, the local SQLite database can reset.
VISITOR_DAILY_LIMIT = int(os.getenv("DEMO_VISITOR_DAILY_LIMIT", "2"))
DAILY_LIMIT = int(os.getenv("DEMO_DAILY_LIMIT", "3"))
MONTHLY_LIMIT = int(os.getenv("DEMO_MONTHLY_LIMIT", "5"))

origins = ["http://localhost:5173", "http://127.0.0.1:5173"]
origins += [origin.strip().rstrip("/") for origin in
            os.getenv("FRONTEND_ORIGIN", "").split(",") if origin.strip()]
CORS(app, resources={r"/api/*": {"origins": origins}},
     allow_headers=["Content-Type", "X-Visitor-Token"],
     methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])

api_key = os.getenv("ELEVENLABS_API_KEY")
agent_id = os.getenv("AGENT_ID")
client = ElevenLabs(api_key=api_key) if api_key and agent_id else None


def init_db():
    with sqlite3.connect(DB_PATH, timeout=15) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                messages TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                client_key TEXT,
                owner_id TEXT
            )
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
        if "client_key" not in columns:
            conn.execute("ALTER TABLE conversations ADD COLUMN client_key TEXT")
        if "owner_id" not in columns:
            conn.execute("ALTER TABLE conversations ADD COLUMN owner_id TEXT")
        # Old, unowned history stays in the database, but is never served publicly.
        conn.execute("DROP INDEX IF EXISTS conversations_client_key")
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS conversations_owner_key
            ON conversations(owner_id, client_key)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS demo_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id TEXT NOT NULL,
                requested_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS demo_request_time ON demo_requests(requested_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS demo_request_owner ON demo_requests(owner_id, requested_at)")


init_db()


@app.before_request
def identify_visitor():
    if not request.path.startswith("/api/") or request.method == "OPTIONS":
        return
    token = request.headers.get("X-Visitor-Token", "")
    if re.fullmatch(r"[a-f0-9]{64}", token) is None:
        return jsonify({"error": "Missing visitor identity. Refresh the page."}), 401
    # The unguessable bearer token remains in the browser; only its hash is stored.
    g.owner_id = hashlib.sha256(token.encode("ascii")).hexdigest()


@app.after_request
def prevent_api_caching(response):
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"error": "Conversation is too large to save."}), 413


@app.route("/")
def home():
    return jsonify({"project": "Conversational Voice AI",
                    "status": "Backend is running"})


def reserve_demo_request():
    """Atomically reserve a signed-URL request before contacting ElevenLabs."""
    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    month = now.strftime("%Y-%m")
    with sqlite3.connect(DB_PATH, timeout=15) as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Remove records from past months to keep the demo database small.
        conn.execute("DELETE FROM demo_requests WHERE requested_at < ?", (month,))
        monthly = conn.execute("SELECT COUNT(*) FROM demo_requests").fetchone()[0]
        daily = conn.execute(
            "SELECT COUNT(*) FROM demo_requests WHERE requested_at LIKE ?", (day + "%",)
        ).fetchone()[0]
        personal = conn.execute(
            "SELECT COUNT(*) FROM demo_requests WHERE owner_id = ? AND requested_at LIKE ?",
            (g.owner_id, day + "%")
        ).fetchone()[0]
        if monthly >= MONTHLY_LIMIT:
            return "The shared monthly demo limit has been reached."
        if daily >= DAILY_LIMIT:
            return "Today's shared demo limit has been reached. Please return tomorrow."
        if personal >= VISITOR_DAILY_LIMIT:
            return "This browser's daily demo limit has been reached. Please return tomorrow."
        # Failed requests also count, preventing unlimited retries against the provider.
        conn.execute("INSERT INTO demo_requests(owner_id, requested_at) VALUES (?, ?)",
                     (g.owner_id, now.isoformat()))
    return None


@app.route("/api/signed-url", methods=["POST"])
def get_signed_url():
    # Keep public voice disabled until provider-side duration and billing controls are set.
    if not app.config["VOICE_ENABLED"]:
        return jsonify({"error": "The public voice demo is not enabled yet."}), 503
    if client is None:
        return jsonify({"error": "The voice assistant is not configured."}), 503
    try:
        limit_message = reserve_demo_request()
        if limit_message:
            return jsonify({"error": limit_message}), 429
        response = client.conversational_ai.conversations.get_signed_url(agent_id=agent_id)
        return jsonify({"signed_url": response.signed_url})
    except Exception as error:
        # Never log or return the provider key, signed URL or sensitive response.
        app.logger.error("Voice request failed: %s", type(error).__name__)
        return jsonify({"error": "Unable to connect to the voice assistant."}), 502


def get_messages():
    data = request.get_json(silent=True)
    messages = data.get("messages") if isinstance(data, dict) else None
    if not isinstance(messages, list) or not 1 <= len(messages) <= 300:
        return None
    if any(not isinstance(m, dict) or m.get("role") not in ("You", "Assistant")
           or not isinstance(m.get("text"), str) or len(m["text"]) > 8000
           for m in messages):
        return None
    return [{"role": m["role"], "text": m["text"]} for m in messages]


def serialize(row):
    return {"id": row["id"], "client_key": row["client_key"],
            "messages": json.loads(row["messages"]), "created_at": row["created_at"]}


def storage_limit(conn):
    # Bound new records on a small free demo; updates/deletes remain available.
    owned = conn.execute("SELECT COUNT(*) FROM conversations WHERE owner_id = ?",
                         (g.owner_id,)).fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM conversations WHERE owner_id IS NOT NULL").fetchone()[0]
    return owned >= 100 or total >= 1000


@app.route("/api/conversations", methods=["POST"])
def save_conversation():
    messages = get_messages()
    if messages is None:
        return jsonify({"error": "Invalid messages"}), 400
    with sqlite3.connect(DB_PATH, timeout=15) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if storage_limit(conn):
            return jsonify({"error": "Demo conversation storage is full."}), 429
        conn.execute("INSERT INTO conversations (owner_id, messages) VALUES (?, ?)",
                     (g.owner_id, json.dumps(messages)))
    return jsonify({"message": "Conversation saved successfully"}), 201


@app.route("/api/conversations", methods=["GET"])
def get_conversations():
    with sqlite3.connect(DB_PATH, timeout=15) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT * FROM conversations WHERE owner_id = ? ORDER BY id DESC
        """, (g.owner_id,)).fetchall()
    return jsonify([serialize(row) for row in rows])


@app.route("/api/conversations/auto/<client_key>", methods=["PUT", "DELETE"])
def autosave_conversation(client_key):
    try:
        if str(uuid.UUID(client_key)) != client_key:
            raise ValueError()
    except ValueError:
        return jsonify({"error": "Invalid conversation key"}), 400

    if request.method == "DELETE":
        with sqlite3.connect(DB_PATH, timeout=15) as conn:
            conn.execute("DELETE FROM conversations WHERE owner_id = ? AND client_key = ?",
                         (g.owner_id, client_key))
        return jsonify({"message": "Conversation deleted"})

    messages = get_messages()
    if messages is None:
        return jsonify({"error": "Invalid messages"}), 400

    with sqlite3.connect(DB_PATH, timeout=15) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM conversations WHERE owner_id = ? AND client_key = ?",
                           (g.owner_id, client_key)).fetchone()
        if row is None:
            if storage_limit(conn):
                return jsonify({"error": "Demo conversation storage is full."}), 429
            conn.execute("INSERT INTO conversations (owner_id, client_key, messages) VALUES (?, ?, ?)",
                         (g.owner_id, client_key, json.dumps(messages)))
        elif len(messages) >= len(json.loads(row["messages"])):
            conn.execute("UPDATE conversations SET messages = ? WHERE owner_id = ? AND client_key = ?",
                         (json.dumps(messages), g.owner_id, client_key))
        row = conn.execute("SELECT * FROM conversations WHERE owner_id = ? AND client_key = ?",
                           (g.owner_id, client_key)).fetchone()
        result = serialize(row)
    return jsonify(result)


@app.route("/api/conversations/<int:conversation_id>", methods=["PUT", "DELETE"])
def change_conversation(conversation_id):
    if request.method == "DELETE":
        with sqlite3.connect(DB_PATH, timeout=15) as conn:
            result = conn.execute("DELETE FROM conversations WHERE owner_id = ? AND id = ?",
                                  (g.owner_id, conversation_id))
        if result.rowcount == 0:
            return jsonify({"error": "Conversation not found"}), 404
        return jsonify({"message": "Conversation deleted successfully"})

    messages = get_messages()
    if messages is None:
        return jsonify({"error": "Invalid messages"}), 400
    with sqlite3.connect(DB_PATH, timeout=15) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM conversations WHERE owner_id = ? AND id = ?",
                           (g.owner_id, conversation_id)).fetchone()
        if row is None:
            return jsonify({"error": "Conversation not found"}), 404
        if len(messages) >= len(json.loads(row["messages"])):
            conn.execute("UPDATE conversations SET messages = ? WHERE owner_id = ? AND id = ?",
                         (json.dumps(messages), g.owner_id, conversation_id))
        row = conn.execute("SELECT * FROM conversations WHERE owner_id = ? AND id = ?",
                           (g.owner_id, conversation_id)).fetchone()
        result = serialize(row)
    return jsonify(result)


if __name__ == "__main__":
    # Local testing only: preserve the existing ability to run python app.py.
    # An explicit VOICE_ENABLED=false also disables the local voice demo.
    if "VOICE_ENABLED" not in os.environ:
        app.config["VOICE_ENABLED"] = True
    app.run(host="127.0.0.1", port=5000)
