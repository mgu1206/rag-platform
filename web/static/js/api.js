/**
 * Server API wrapper
 */
const Api = (() => {
  async function createSession() {
    const resp = await fetch("/api/sessions", { method: "POST" });
    if (!resp.ok) throw new Error(`세션 생성 실패: ${resp.status}`);
    return resp.json(); // {session_id}
  }

  async function deleteSession(sessionId) {
    const resp = await fetch("/api/sessions/" + sessionId, { method: "DELETE" });
    if (!resp.ok) throw new Error("세션 삭제 실패: " + resp.status)
  }

  async function query(question, sessionId, questionType) {
    const body = {
      question,
      session_id: sessionId || null,
      question_type: questionType || null,
    };
    const resp = await fetch("/api/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      const detail = await resp.text();
      throw new Error(`질의 실패 (${resp.status}): ${detail}`);
    }
    return resp.json();
  }

  async function health() {
    const resp = await fetch("/api/health");
    if (!resp.ok) throw new Error(`상태 확인 실패: ${resp.status}`);
    return resp.json();
  }

  function queryStream(question, sessionId, callbacks) {
    const params = new URLSearchParams({ question });
    if (sessionId) params.set("session_id", sessionId);
    const url = `/api/query/stream?${params.toString()}`;
    const es = new EventSource(url);

    es.addEventListener("status", (e) => {
      const data = JSON.parse(e.data);
      if (callbacks.onStatus) callbacks.onStatus(data);
    });

    es.addEventListener("delta", (e) => {
      const data = JSON.parse(e.data);
      if (callbacks.onDelta) callbacks.onDelta(data);
    });

    es.addEventListener("done", (e) => {
      const data = JSON.parse(e.data);
      es.close();
      if (callbacks.onDone) callbacks.onDone(data);
    });

    es.addEventListener("error", (e) => {
      es.close();
      if (e.data) {
        try {
          const data = JSON.parse(e.data);
          if (callbacks.onError) callbacks.onError(data);
        } catch {
          if (callbacks.onError) callbacks.onError({ message: "SSE 응답 파싱 오류" });
        }
      } else {
        if (callbacks.onError) callbacks.onError({ message: "SSE 연결 오류" });
      }
    });

    return es;
  }

  return { createSession, deleteSession, query, queryStream, health };
})();
