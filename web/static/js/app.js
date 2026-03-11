/**
 * App orchestration — event handlers, session/query lifecycle
 *
 * 스트리밍 상태를 세션 단위로 관리하여 세션 전환 시에도
 * 응답이 정상적으로 저장·표시되도록 한다.
 */
(function () {
  const $input = () => document.getElementById("query-input");
  const $sendBtn = () => document.getElementById("btn-send");
  const $form = () => document.getElementById("query-form");
  const $newChatBtn = () => document.getElementById("btn-new-chat");

  /**
   * 세션별 스트리밍 상태.
   * key: localSessionId
   * value: { es: EventSource|null, chunks: string[], busy: bool }
   */
  const _streams = {};

  function _getStream(id) {
    if (!_streams[id]) _streams[id] = { es: null, chunks: [], busy: false };
    return _streams[id];
  }

  function _isAnyBusy() {
    return Object.values(_streams).some((s) => s.busy);
  }

  function _activeSessionBusy() {
    const id = Storage.getActiveSession();
    return id && _streams[id] && _streams[id].busy;
  }

  // ── Init ──────────────────────────────────────────

  function init() {
    try {
      if (Storage.getAllSessions().length === 0) {
        Storage.createSession();
      }
      if (!Storage.getActiveSession()) {
        const first = Storage.getAllSessions()[0];
        if (first) Storage.setActiveSession(first.id);
      }
    } catch (e) {
      console.error("[init] Storage 초기화 실패:", e);
    }

    _bindEvents();
    _updateSendBtn();
    _refreshUI();
  }

  function _bindEvents() {
    try {
      $newChatBtn().addEventListener("click", _onNewChat);
      $form().addEventListener("submit", _onSubmit);
      $input().addEventListener("input", _onInputChange);
      $input().addEventListener("change", _onInputChange); // 붙여넣기/자동완성 대응
      $input().addEventListener("keydown", _onKeydown);
    } catch (e) {
      console.error("[_bindEvents] 이벤트 바인딩 실패:", e);
    }
  }

  // ── Event Handlers ────────────────────────────────

  function _onNewChat() {
    Storage.createSession();
    _refreshUI();
    $input().focus();
  }

  function _onSubmit(e) {
    e.preventDefault();
    if (_activeSessionBusy()) return;

    const question = $input().value.trim();
    if (!question) return;

    $input().value = "";
    $input().style.height = "auto";
    _updateSendBtn();
    _sendQuery(question);
  }

  function _onInputChange() {
    _updateSendBtn();
    _autoResize();
  }

  function _onKeydown(e) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      $form().dispatchEvent(new Event("submit"));
    }
  }

  function _updateSendBtn() {
    $sendBtn().disabled = !$input().value.trim() || _activeSessionBusy();
  }

  function _autoResize() {
    const el = $input();
    el.style.height = "auto";
    el.style.height = Math.min(el.scrollHeight, 150) + "px";
  }

  // ── Query Flow ────────────────────────────────────

  function _sendQuery(question) {
    const localId = Storage.getActiveSession();
    if (!localId) return;

    const session = Storage.getSession(localId);
    if (!session) return;

    const stream = _getStream(localId);
    stream.busy = true;
    stream.chunks = [];
    _updateSendBtn();

    // 유저 메시지 저장 + 표시
    const userMsg = { role: "user", content: question };
    Storage.addMessage(localId, userMsg);
    UI.appendMessage(userMsg);
    UI.showStreamingMessage();

    const isActiveNow = () => Storage.getActiveSession() === localId;

    stream.es = Api.queryStream(question, session.opencodeSessionId, {
      onStatus(data) {
        if (isActiveNow()) UI.updateStreamingStatus(data.step);
      },

      onDelta(data) {
        stream.chunks.push(data.text);
        if (isActiveNow()) UI.appendDelta(data.text);
      },

      onDone(data) {
        // 서버 session_id 갱신
        if (data.session_id && data.session_id !== session.opencodeSessionId) {
          Storage.updateSession(localId, { opencodeSessionId: data.session_id });
        }

        // localStorage에 메시지 저장 (항상)
        const botMsg = {
          role: "assistant",
          content: data.answer,
          citations: data.citations,
          elapsed: data.elapsed,
          debug: data.debug || null,
        };
        Storage.addMessage(localId, botMsg);

        // UI 갱신 (현재 보고 있는 세션일 때만)
        if (isActiveNow()) {
          UI.finalizeStreamingMessage(data.answer, data.citations, data.elapsed, data.debug);
        }

        _cleanupStream(localId);
        _updateSendBtn();
        _refreshSidebar();
        if (isActiveNow()) $input().focus();
      },

      onError(data) {
        const errMsg = {
          role: "assistant",
          content: `오류가 발생했습니다: ${data.message}`,
          citations: [],
        };
        Storage.addMessage(localId, errMsg);

        if (isActiveNow()) {
          UI.finalizeStreamingMessage(errMsg.content, [], null);
        }

        _cleanupStream(localId);
        _updateSendBtn();
        _refreshSidebar();
        if (isActiveNow()) $input().focus();
      },
    });
  }

  function _cleanupStream(localId) {
    const stream = _streams[localId];
    if (stream) {
      if (stream.es) stream.es.close();
      stream.es = null;
      stream.busy = false;
      stream.chunks = [];
    }
  }

  // ── UI Refresh ────────────────────────────────────

  function _refreshUI() {
    _refreshSidebar();
    _refreshMessages();
  }

  function _refreshSidebar() {
    const sessions = Storage.getAllSessions();
    const activeId = Storage.getActiveSession();
    UI.renderSessionList(sessions, activeId, {
      onSelect: (id) => {
        Storage.setActiveSession(id);
        _refreshUI();
        $input().focus();
      },
      onDelete: (id) => {
        _cleanupStream(id);

        const session = Storage.getSession(id);
        if (session && session.opencodeSessionId) {
          Api.deleteSession(session.opencodeSessionId).catch((e) => {
            console.warn("[deleteSession] 서버 세션 삭제 실패 (무시):", e.message);
          });
        }
        Storage.deleteSession(id);

        if (Storage.getAllSessions().length === 0) {
          Storage.createSession();
        }
        _refreshUI();
      },
    });
  }

  function _refreshMessages() {
    const activeId = Storage.getActiveSession();
    if (!activeId) {
      UI.renderMessages([]);
      return;
    }
    const session = Storage.getSession(activeId);
    UI.renderMessages(session ? session.messages : []);

    // 이 세션이 스트리밍 중이면 현재까지 받은 delta를 복원
    const stream = _streams[activeId];
    if (stream && stream.busy) {
      UI.showStreamingMessage();
      if (stream.chunks.length > 0) {
        UI.appendDelta(stream.chunks.join(""));
      }
    }
  }

  // ── Bootstrap ─────────────────────────────────────
  document.addEventListener("DOMContentLoaded", init);
})();
