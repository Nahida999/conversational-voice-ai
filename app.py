import sqlite3
import json
from pathlib import Path
from flask import request
import os
import uuid

from flask import Flask, jsonify
from flask_cors import CORS
from dotenv import load_dotenv
from elevenlabs.client import ElevenLabs

load_dotenv()

app = Flask(__name__)

DB_PATH = Path(__file__).with_name("conversations.db")

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                messages TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}
        if "client_key" not in columns:
            conn.execute("ALTER TABLE conversations ADD COLUMN client_key TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS conversations_client_key ON conversations(client_key)")

init_db()

CORS(app, origins=[
    "http://localhost:5173",
    "http://127.0.0.1:5173"
])

api_key = os.getenv("ELEVENLABS_API_KEY")
agent_id = os.getenv("AGENT_ID")

if not api_key or not agent_id:
    raise ValueError("Missing API key or Agent ID.")

client = ElevenLabs(api_key=api_key)


@app.route("/")
def home():
    return jsonify({
        "project": "Conversational Voice AI",
        "status": "Backend is running"
    })


@app.route("/api/signed-url", methods=["POST"])
def get_signed_url():
    try:
        response = client.conversational_ai.conversations.get_signed_url(
            agent_id=agent_id
        )

        return jsonify({
            "signed_url": response.signed_url
        })

    except Exception as error:
        app.logger.error(type(error).__name__)

        return jsonify({
            "error": "Unable to connect to voice assistant"
        }), 500

# Save
@app.route("/api/conversations", methods=["POST"])
def save_conversation():
    data = request.get_json(silent=True) or {}
    messages = data.get("messages")

    if not isinstance(messages, list) or not messages:
        return jsonify({"error": "No messages to save"}), 400

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO conversations (messages) VALUES (?)",
            (json.dumps(messages),)
        )

    return jsonify({
        "message": "Conversation saved successfully"
    }), 201


# history
@app.route("/api/conversations", methods=["GET"])
def get_conversations():
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row

        rows = conn.execute("""
            SELECT * FROM conversations
            ORDER BY id DESC
        """).fetchall()

    return jsonify([
        {
            "id": row["id"],
            "client_key": row["client_key"],
            "messages": json.loads(row["messages"]),
            "created_at": row["created_at"]
        }
        for row in rows
    ])


# Automatic saving: one stable key per voice session, safe to retry.
@app.route("/api/conversations/auto/<client_key>", methods=["PUT", "DELETE"])
def autosave_conversation(client_key):
    try:
        if str(uuid.UUID(client_key)) != client_key:
            raise ValueError()
    except ValueError:
        return jsonify({"error": "Invalid conversation key"}), 400

    if request.method == "DELETE":
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM conversations WHERE client_key = ?", (client_key,))
        return jsonify({"message": "Conversation deleted"})

    data = request.get_json(silent=True) or {}
    messages = data.get("messages") if isinstance(data, dict) else None
    if not isinstance(messages, list) or not messages or any(
        not isinstance(m, dict) or m.get("role") not in ("You", "Assistant")
        or not isinstance(m.get("text"), str) for m in messages
    ):
        return jsonify({"error": "Invalid messages"}), 400

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM conversations WHERE client_key = ?", (client_key,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO conversations (client_key, messages) VALUES (?, ?)",
                         (client_key, json.dumps(messages)))
        elif len(messages) >= len(json.loads(row["messages"])):
            conn.execute("UPDATE conversations SET messages = ? WHERE client_key = ?",
                         (json.dumps(messages), client_key))
        row = conn.execute("SELECT * FROM conversations WHERE client_key = ?", (client_key,)).fetchone()
        result = {"id": row["id"], "client_key": row["client_key"],
                  "messages": json.loads(row["messages"]), "created_at": row["created_at"]}
    return jsonify(result)


# Update a conversation originally saved before automatic saving was introduced.
@app.route("/api/conversations/<int:conversation_id>", methods=["PUT"])
def update_conversation(conversation_id):
    data = request.get_json(silent=True) or {}
    messages = data.get("messages") if isinstance(data, dict) else None
    if not isinstance(messages, list) or not messages or any(
        not isinstance(m, dict) or m.get("role") not in ("You", "Assistant")
        or not isinstance(m.get("text"), str) for m in messages
    ):
        return jsonify({"error": "Invalid messages"}), 400

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        if row is None:
            return jsonify({"error": "Conversation not found"}), 404
        if len(messages) >= len(json.loads(row["messages"])):
            conn.execute("UPDATE conversations SET messages = ? WHERE id = ?", (json.dumps(messages), conversation_id))
        row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        result = {"id": row["id"], "client_key": row["client_key"],
                  "messages": json.loads(row["messages"]), "created_at": row["created_at"]}
    return jsonify(result)


# delete
@app.route("/api/conversations/<int:conversation_id>", methods=["DELETE"])
def delete_conversation(conversation_id):
    with sqlite3.connect(DB_PATH) as conn:
        result = conn.execute(
            "DELETE FROM conversations WHERE id = ?",
            (conversation_id,)
        )

    if result.rowcount == 0:
        return jsonify({"error": "Conversation not found"}), 404

    return jsonify({
        "message": "Conversation deleted successfully"
    })

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)