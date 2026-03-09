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

  /**
   * SSE 스트리밍 질의. 연결 실패 시 POST /api/query 로 폴백.
   */
  function queryStream(question, sessionId, callbacks) {
    const params = new URLSearchParams({ question });
    if (sessionId) params.set("session_id", sessionId);
    const url = `/api/query/stream?${params.toString()}`;
    const es = new EventSource(url);

    let opened = false;

    es.addEventListener("status", (e) => {
      opened = true;
      const data = JSON.parse(e.data);
      if (callbacks.onStatus) callbacks.onStatus(data);
    });

    es.addEventListener("delta", (e) => {
      opened = true;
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
        return;
      }

      // SSE 연결 자체가 실패 — POST 폴백
      if (!opened) {
        _queryFallback(question, sessionId, callbacks);
      } else {
        if (callbacks.onError) callbacks.onError({ message: "SSE 연결이 끊어졌습니다." });
      }
    });

    return es;
  }

  /**
   * SSE 실패 시 POST /api/query 로 폴백.
   * 상태 표시 → 결과 한번에 반환.
   */
  async function _queryFallback(question, sessionId, callbacks) {
    if (callbacks.onStatus) callbacks.onStatus({ step: "질의 처리 중..." });

    try {
      const resp = await fetch("/api/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          question,
          session_id: sessionId || null,
        }),
      });

      if (!resp.ok) {
        let msg;
        if (resp.status === 503) {
          msg = "인덱싱이 완료되지 않았습니다. 초기 설정에서 인덱싱을 먼저 실행하세요.";
        } else {
          const detail = await resp.text().catch(() => "");
          msg = `서버 오류 (${resp.status}): ${detail}`;
        }
        if (callbacks.onError) callbacks.onError({ message: msg });
        return;
      }

      const data = await resp.json();
      if (callbacks.onDone) callbacks.onDone(data);
    } catch (err) {
      if (callbacks.onError) callbacks.onError({ message: `요청 실패: ${err.message}` });
    }
  }

  return { createSession, deleteSession, query, queryStream, health };
})();
