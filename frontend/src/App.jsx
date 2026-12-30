import { useState, useEffect, useRef, useCallback } from "react";
import { ConversationProvider, useConversation } from "@elevenlabs/react";
import { motion } from "framer-motion";
import { AudioLines, Mic, PhoneOff, Plus, MessageSquare, Trash2 } from "lucide-react";
import "./App.css";
import "./ConversationHistory.css";

// Set VITE_API_URL to the HTTPS Flask service URL when building for production.
const API_BASE = (import.meta.env.VITE_API_URL || (import.meta.env.DEV ? "http://127.0.0.1:5000" : "")).replace(/\/+$/, "");
const API = `${API_BASE}/api`;
const VISITOR_KEY = "voice-ai-visitor-v1";
const STORAGE_KEY = "voice-ai-workspace-v3";

function visitorToken() {
  let token = localStorage.getItem(VISITOR_KEY);
  if (!/^[a-f0-9]{64}$/.test(token || "")) {
    const bytes = crypto.getRandomValues(new Uint8Array(32));
    token = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
    localStorage.setItem(VISITOR_KEY, token);
  }
  return token;
}

async function visitorFetch(url, options = {}) {
  if (!API_BASE) throw new Error("The deployed backend URL is not configured.");
  const headers = new Headers(options.headers);
  headers.set("X-Visitor-Token", visitorToken());
  return fetch(url, { ...options, headers, cache: "no-store" });
}
const newKey = () => `client:${crypto.randomUUID()}`;
const rowKey = (row) => row.client_key ? `client:${row.client_key}` : `db:${row.id}`;
const recordEndpoint = (key) => key.startsWith("client:") ? `auto/${key.slice(7)}` : key.slice(3);

function readWorkspace() {
  try {
    const value = JSON.parse(localStorage.getItem(STORAGE_KEY));
    if (value && typeof value.pending === "object" && value.pending) return value;
  } catch { /* An unavailable cache must not prevent startup. */ }
  return { selected: null, pending: {} };
}

function titleFor(item) {
  const first = item.messages.find((message) => message.role === "You" && message.text.trim());
  const title = first?.text.trim() || "Voice conversation";
  return title.length > 45 ? `${title.slice(0, 45)}…` : title;
}

function VoiceAssistant() {
  const [workspace, setWorkspace] = useState(readWorkspace);
  const workspaceRef = useRef(workspace);
  const [history, setHistory] = useState([]);
  const [loading, setLoading] = useState(true);
  const [starting, setStarting] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState("");
  const [historyError, setHistoryError] = useState("");
  const [saveError, setSaveError] = useState("");
  const [cacheError, setCacheError] = useState("");
  const [historyActive, setHistoryActive] = useState(false);
  const [historyVisible, setHistoryVisible] = useState(true);
  const activeKey = useRef(null);
  const activeRecord = useRef(null);
  const mainRef = useRef(null);
  const flight = useRef(null);
  const deletingKey = useRef(null);
  const version = useRef(0);
  const deletedKeys = useRef(new Set());
  const sidebarRef = useRef(null);
  const transcriptRef = useRef(null);
  const endRef = useRef(null);
  const liveMessages = useRef([]);

  // Write the pending transcript immediately, before any network request.
  const commit = useCallback((change) => {
    const next = change(workspaceRef.current);
    workspaceRef.current = next;
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
      setCacheError("");
    } catch {
      setCacheError("Browser storage is unavailable. Keep this page open until saving finishes.");
    }
    setWorkspace(next);
  }, []);

  // Only one save request at a time. Stable keys avoid duplicate conversations.
  const flushPending = useCallback(() => {
    if (flight.current) return flight.current;
    const pending = Object.keys(workspaceRef.current.pending).filter(key => key !== deletingKey.current);
    if (!pending.length) return Promise.resolve();
    setSaving(true);
    flight.current = (async () => {
      try {
        while (true) {
          const entry = Object.entries(workspaceRef.current.pending).find(([key]) => key !== deletingKey.current);
          if (!entry) break;
          const [key, snapshot] = entry;
          const response = await visitorFetch(`${API}/conversations/${recordEndpoint(key)}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ messages: snapshot.messages }),
            signal: AbortSignal.timeout(10000)
          });
          if (!response.ok) throw new Error("Save failed");
          const row = await response.json();
          version.current += 1;
          setHistory(previous => [row, ...previous.filter(item => rowKey(item) !== key)]);
          commit(current => {
            if (current.pending[key] !== snapshot) return current;
            const next = { ...current.pending };
            delete next[key];
            return { ...current, pending: next };
          });
          setSaveError("");
        }
      } catch {
        setSaveError("Not yet saved to SQLite. Retrying automatically.");
      } finally {
        setSaving(false);
        flight.current = null;
      }
    })();
    return flight.current;
  }, [commit]);

  const loadHistory = useCallback(async () => {
    setLoading(true);
    const requestVersion = version.current;
    try {
      const response = await visitorFetch(`${API}/conversations`, { signal: AbortSignal.timeout(90000) });
      if (!response.ok) throw new Error("History request failed");
      const rows = await response.json();
      if (!Array.isArray(rows)) throw new Error("Invalid history response");
      setHistory(previous => {
        const available = rows.filter(row => !deletedKeys.current.has(rowKey(row)));
        if (requestVersion === version.current) return available;
        const existing = new Set(previous.map(rowKey));
        return [...previous, ...available.filter(row => !existing.has(rowKey(row)))];
      });
      setHistoryError("");
      if (!workspaceRef.current.selected) {
        const pendingKey = Object.keys(workspaceRef.current.pending)[0];
        commit(current => ({ ...current, selected: pendingKey || (rows[0] ? rowKey(rows[0]) : newKey()) }));
      }
    } catch {
      setHistoryError("Unable to load saved history. Check the connection and select View History to retry.");
    } finally {
      setLoading(false);
    }
  }, [commit]);

  useEffect(() => {
    void loadHistory();
    void flushPending();
    const timer = setInterval(flushPending, 2500);
    window.addEventListener("online", flushPending);
    return () => {
      clearInterval(timer);
      window.removeEventListener("online", flushPending);
    };
  }, [loadHistory, flushPending]);

  // Preserve the existing working ElevenLabs callbacks and WebSocket connection.
  const conversation = useConversation({
    onMessage: (message) => {
      const key = activeKey.current;
      if (!key || key === deletingKey.current || typeof message.message !== "string" || !message.message.trim()) return;
      liveMessages.current = [...liveMessages.current, {
        role: message.role === "user" || message.source === "user" ? "You" : "Assistant",
        text: message.message
      }];
      commit(current => ({
        ...current,
        pending: { ...current.pending, [key]: {
          ...activeRecord.current,
          created_at: activeRecord.current.created_at,
          messages: liveMessages.current
        } }
      }));
      void flushPending();
    },
    onError: () => setError("Conversation error. Please try again.")
  });

  const connected = conversation.status === "connected";
  const busy = starting || stopping || connected || conversation.status === "connecting" || conversation.status === "disconnecting";
  const items = new Map(history.map(row => [rowKey(row), row]));
  Object.entries(workspace.pending).forEach(([key, row]) => items.set(key, row));
  const rows = [...items.entries()].sort((a, b) => {
    const timestamp = (row) => Date.parse(row.created_at.includes("T") ? row.created_at : row.created_at.replace(" ", "T") + "Z");
    return timestamp(b[1]) - timestamp(a[1]);
  });
  const selectedRow = items.get(workspace.selected);
  const messages = selectedRow?.messages || [];
  const selectedPending = Boolean(workspace.pending[workspace.selected]);

  useEffect(() => {
    if (connected) endRef.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [messages.length, connected]);

  function selectConversation(key) {
    if (busy || deleting) return;
    commit(current => ({ ...current, selected: key }));
    setHistoryActive(true);
    setHistoryVisible(true);
    setError("");
    requestAnimationFrame(() => mainRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }));
  }

  function newConversation() {
    if (busy || deleting) return;
    commit(current => ({ ...current, selected: newKey() }));
    setHistoryActive(false);
    setError("");
    window.scrollTo({ top: 0, behavior: "smooth" });
    void flushPending();
  }

  function viewHistory() {
    setHistoryVisible(true);
    setHistoryActive(true);
    requestAnimationFrame(() => {
      sidebarRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
      sidebarRef.current?.focus({ preventScroll: true });
    });
    void loadHistory();
  }

  function closeHistory() {
    setHistoryVisible(false);
    setHistoryActive(false);
  }

  function closeConversation() {
    // Closing only clears the open view; it never deletes the saved record.
    if (busy || deleting) return;
    newConversation();
  }


     async function startConversation() {
  if (busy || deleting || loading || historyError) return;

  setError("");
  setStarting(true);

  try {
    const response = await visitorFetch(`${API}/signed-url`, {
      method: "POST",
      signal: AbortSignal.timeout(90000)
    });

    if (!response.ok) {
      const detail = await response.json().catch(() => ({}));
      setError(detail.error || "Unable to connect to the voice assistant.");
      return;
    }

    const data = await response.json();

    const key = workspaceRef.current.selected || newKey();

    const prior =
      workspaceRef.current.pending[key] || selectedRow;

    const previousMessages = prior?.messages || [];

    commit(current => ({
      ...current,
      selected: key
    }));

    activeKey.current = key;

    activeRecord.current = {
      id: prior?.id,
      client_key: key.startsWith("client:")
        ? key.slice(7)
        : null,
      created_at: prior?.created_at || new Date().toISOString()
    };

    liveMessages.current = [...previousMessages];

    await conversation.startSession({
      signedUrl: data.signed_url,
      connectionType: "websocket",

      dynamicVariables: {
        session_greeting: previousMessages.length > 0
          ? "Welcome back! I'm happy to see you again. Shall we continue where we left off?"
          : "Hello! I'm your intelligent voice assistant. How can I help you today?",

        conversation_history: previousMessages.length > 0
          ? previousMessages
              .slice(-40)
              .map(m => `${m.role}: ${m.text}`)
              .join("\n")
              .slice(-12000)
          : "No previous conversation."
      }
    });

  } catch {
    setError("Unable to start conversation.");
  } finally {
    setStarting(false);
  }
}

  async function stopConversation() {
    setStopping(true);
    try { await conversation.endSession(); }
    catch { setError("Unable to end the conversation. Please try again."); }
    finally { setStopping(false); void flushPending(); }
  }

  async function deleteConversation(key, item) {
    if (busy || deleting || !window.confirm(`Delete “${titleFor(item)}”?`)) return;
    setDeleting(true);
    deletingKey.current = key;
    try {
      // Wait for a running save so it cannot recreate the deleted row.
      await flight.current;
      const endpoint = recordEndpoint(key);
      const response = await visitorFetch(`${API}/conversations/${endpoint}`, { method: "DELETE", signal: AbortSignal.timeout(90000) });
      if (!response.ok && response.status !== 404) throw new Error("Delete failed");
      if (activeKey.current === key) activeKey.current = null;
      deletedKeys.current.add(key);
      version.current += 1;
      setHistory(previous => previous.filter(row => rowKey(row) !== key));
      commit(current => {
        const pending = { ...current.pending };
        delete pending[key];
        return { ...current, pending, selected: current.selected === key ? newKey() : current.selected };
      });
      setHistoryError("");
    } catch { setHistoryError("Unable to delete conversation. Please retry."); }
    finally { deletingKey.current = null; setDeleting(false); }
  }

  return (
    <div className="voice-layout voice-workspace">
      <aside className={`sidebar voice-sidebar ${historyActive ? "history-active" : ""}`} ref={sidebarRef} tabIndex={-1}>
        <h2>Voice AI</h2>
        <button className="new-conversation" onClick={newConversation} disabled={busy || deleting}><Plus size={18} /> New Conversation</button>
        <div className="history-heading"><h3>Conversation History</h3><button className="history-refresh" onClick={historyVisible ? closeHistory : viewHistory} aria-expanded={historyVisible} aria-controls="saved-conversation-list">{historyVisible ? "Hide" : "Show"}</button></div>
        {historyError && <p className="history-error" role="alert">{historyError}</p>}
        {historyVisible && <div id="saved-conversation-list" className="history-list">
          {loading && rows.length === 0 && <p>Loading history…</p>}
          {!loading && rows.length === 0 && <p>No conversations yet.</p>}
          {rows.map(([key, item]) => (
            <div className={`history-item ${workspace.selected === key ? "selected" : ""}`} key={key}>
              <button className="history-select" disabled={busy || deleting} onClick={() => selectConversation(key)} aria-current={workspace.selected === key ? "true" : undefined}>
                <MessageSquare size={17} />
                <span><strong>{titleFor(item)}</strong><small>{item.created_at.slice(0, 10)}{workspace.pending[key] ? " · Pending save" : ""}</small></span>
              </button>
              <button className="history-delete" disabled={busy || deleting} onClick={() => deleteConversation(key, item)} aria-label={`Delete ${titleFor(item)}`} title="Delete conversation"><Trash2 size={17} /></button>
            </div>
          ))}
        </div>}
        {busy && <p className="history-hint">End the live session before switching conversations.</p>}
      </aside>
      <main className="assistant voice-main" ref={mainRef}>
        <h1>Conversational Voice AI</h1>
        <motion.div className="voice-orb" animate={{ scale: conversation.isSpeaking ? [1, 1.12, 1] : 1 }} transition={{ duration: 1, repeat: conversation.isSpeaking ? Infinity : 0 }}><AudioLines size={75} /></motion.div>
        <p className="status">{starting ? "Connecting…" : stopping ? "Disconnecting…" : connected ? conversation.isSpeaking ? "Speaking…" : "Listening…" : selectedRow ? "Conversation ended" : "Ready to connect"}</p>
        <div className="controls">
          <button className="start-button" onClick={startConversation} disabled={busy || deleting || loading || Boolean(historyError) || (!selectedRow && Boolean(workspace.selected?.startsWith("db:")))}><Mic size={20} /> {selectedRow ? "Continue Conversation" : "Start Conversation"}</button>
          <button className="stop-button" onClick={stopConversation} disabled={!connected || stopping}><PhoneOff size={20} /> End Conversation</button>
        </div>
        {error && <p className="error" role="alert">{error}</p>}
        <p className="history-hint">Voice is processed by ElevenLabs. Avoid sensitive personal information. History is linked to this browser and may be lost if the demo server restarts.</p>
        <div className="history-controls voice-history-controls">
          <button onClick={flushPending} disabled={!selectedPending || saving || deleting}>{selectedPending ? saving ? "Saving…" : "Retry Save" : messages.length ? "Saved ✓" : "Auto-save on"}</button>
          <button className={historyActive && historyVisible ? "active-history-button" : ""} aria-expanded={historyVisible} aria-controls="saved-conversation-list" onClick={historyActive && historyVisible ? closeHistory : viewHistory}>{historyActive && historyVisible ? "Close History" : "View History"}</button>
          {selectedRow && <button className="close-conversation" onClick={closeConversation} disabled={busy || deleting}>Close Conversation</button>}
        </div>
        {cacheError && <p className="history-error" role="alert">{cacheError}</p>}
        {saveError && <p className="history-error" role="alert">{saveError}</p>}
        {messages.length > 0 && !selectedPending && <p className="notification" role="status">Conversation saved automatically.</p>}
        <section className="transcript" ref={transcriptRef}>
          <h2>{selectedRow ? titleFor(selectedRow) : "New conversation"}</h2>
          {selectedRow && !busy && <p className="history-hint">Continue this conversation or choose New Conversation to start a separate one.</p>}
          {messages.length === 0 && <p>Start a conversation to see your transcript here.</p>}
          {messages.map((message, index) => (
            <div key={index} className={`message ${message.role === "You" ? "user-message" : "ai-message"}`}><strong>{message.role}</strong><p>{message.text}</p></div>
          ))}
          <div ref={endRef} />
        </section>
      </main>
    </div>
  );
}

export default function App() {
  return <ConversationProvider><VoiceAssistant /></ConversationProvider>;
}
