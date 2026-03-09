/**
 * localStorage CRUD for chat sessions.
 *
 * Schema:
 *   xcath_sessions  — JSON map of {id: sessionObj}
 *   xcath_active    — active session id string
 */
function _fallbackUUID() {
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
  });
}

const Storage = (() => {
  const SESSIONS_KEY = "xcath_sessions";
  const ACTIVE_KEY = "xcath_active";

  function _read() {
    try {
      return JSON.parse(localStorage.getItem(SESSIONS_KEY)) || {};
    } catch {
      return {};
    }
  }

  function _write(sessions) {
    localStorage.setItem(SESSIONS_KEY, JSON.stringify(sessions));
  }

  function getAllSessions() {
    const sessions = _read();
    return Object.values(sessions).sort((a, b) => b.updatedAt - a.updatedAt);
  }

  function getSession(id) {
    return _read()[id] || null;
  }

  function createSession() {
    let id;
    try {
      id = (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function")
        ? crypto.randomUUID()
        : _fallbackUUID();
    } catch (e) {
      id = _fallbackUUID();
    }
    const now = Date.now();
    const session = {
      id,
      title: "새 채팅",
      opencodeSessionId: null,
      messages: [],
      createdAt: now,
      updatedAt: now,
    };
    const sessions = _read();
    sessions[id] = session;
    _write(sessions);
    setActiveSession(id);
    return session;
  }

  function updateSession(id, updates) {
    const sessions = _read();
    if (!sessions[id]) return null;
    Object.assign(sessions[id], updates, { updatedAt: Date.now() });
    _write(sessions);
    return sessions[id];
  }

  function addMessage(sessionId, message) {
    const sessions = _read();
    const session = sessions[sessionId];
    if (!session) return null;
    message.timestamp = message.timestamp || Date.now();
    session.messages.push(message);
    session.updatedAt = Date.now();
    // Auto-title from first user message
    if (session.title === "새 채팅" && message.role === "user") {
      session.title = message.content.slice(0, 30) + (message.content.length > 30 ? "…" : "");
    }
    _write(sessions);
    return session;
  }

  function deleteSession(id) {
    const sessions = _read();
    delete sessions[id];
    _write(sessions);
    if (getActiveSession() === id) {
      const remaining = Object.values(sessions).sort((a, b) => b.updatedAt - a.updatedAt);
      setActiveSession(remaining.length > 0 ? remaining[0].id : null);
    }
  }

  function getActiveSession() {
    return localStorage.getItem(ACTIVE_KEY);
  }

  function setActiveSession(id) {
    if (id) {
      localStorage.setItem(ACTIVE_KEY, id);
    } else {
      localStorage.removeItem(ACTIVE_KEY);
    }
  }

  return {
    getAllSessions,
    getSession,
    createSession,
    updateSession,
    addMessage,
    deleteSession,
    getActiveSession,
    setActiveSession,
  };
})();
