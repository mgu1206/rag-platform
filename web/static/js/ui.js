/**
 * DOM rendering helpers
 */
const UI = (() => {
  const $messages = () => document.getElementById("messages");
  const $sessionList = () => document.getElementById("session-list");

  // marked.js 설정 (v12: setOptions → use)
  if (typeof marked !== "undefined") {
    try {
      marked.use({ breaks: true, gfm: true });
    } catch (e) {
      console.warn("[marked] 설정 실패:", e);
    }
  }

  function _md(text) {
    if (typeof marked !== "undefined") {
      return marked.parse(text || "");
    }
    // fallback
    const d = document.createElement("div");
    d.textContent = text || "";
    return d.innerHTML.replace(/\n/g, "<br>");
  }

  // ── Sidebar ──────────────────────────────────────

  function renderSessionList(sessions, activeId, { onSelect, onDelete }) {
    const list = $sessionList();
    list.innerHTML = "";
    sessions.forEach((s) => {
      const el = document.createElement("div");
      el.className = "session-item" + (s.id === activeId ? " active" : "");
      el.innerHTML = `
        <span class="session-title">${_esc(s.title)}</span>
        <button class="btn-delete" title="삭제">&times;</button>
      `;
      el.querySelector(".session-title").addEventListener("click", () => onSelect(s.id));
      el.querySelector(".btn-delete").addEventListener("click", (e) => {
        e.stopPropagation();
        onDelete(s.id);
      });
      list.appendChild(el);
    });
  }

  // ── Messages ─────────────────────────────────────

  function renderMessages(messages) {
    const container = $messages();
    container.innerHTML = "";
    if (messages.length === 0) {
      container.innerHTML = _emptyStateHTML();
      return;
    }
    messages.forEach((msg) => {
      container.appendChild(_createMessageEl(msg));
    });
    _scrollToBottom();
  }

  function appendMessage(msg) {
    const container = $messages();
    const empty = container.querySelector(".empty-state");
    if (empty) empty.remove();
    container.appendChild(_createMessageEl(msg));
    _scrollToBottom();
  }

  // ── Streaming ─────────────────────────────────────

  const _stepLabels = {
    retrieving: "문서 검색 중...",
    reranking:  "리랭킹 중...",
    generating: "답변 생성 중...",
  };

  // 스트리밍 중 누적 raw 텍스트
  let _streamingText = "";

  function showStreamingMessage() {
    const container = $messages();
    const empty = container.querySelector(".empty-state");
    if (empty) empty.remove();

    _streamingText = "";

    const el = document.createElement("div");
    el.className = "message message-assistant";
    el.id = "streaming-msg";
    el.innerHTML = `
      <div class="streaming-status">${_stepLabels.retrieving}</div>
      <div class="message-content streaming-content"></div>
    `;
    container.appendChild(el);
    _scrollToBottom();
  }

  function updateStreamingStatus(step) {
    const el = document.querySelector("#streaming-msg .streaming-status");
    if (el) el.textContent = _stepLabels[step] || step;
  }

  function appendDelta(text) {
    // status 레이블 제거
    const statusEl = document.querySelector("#streaming-msg .streaming-status");
    if (statusEl) statusEl.remove();

    _streamingText += text;

    const el = document.querySelector("#streaming-msg .streaming-content");
    if (!el) return;
    // 누적 텍스트를 마크다운 렌더링
    el.innerHTML = _md(_streamingText);
    _scrollToBottom();
  }

  function finalizeStreamingMessage(answer, citations, elapsed, debug) {
    const el = document.getElementById("streaming-msg");
    if (!el) return;

    _streamingText = "";
    el.removeAttribute("id");

    let html = `<div class="message-content md-body">${_md(answer)}</div>`;
    if (citations && citations.length > 0) {
      html += _renderCitations(citations);
    }
    html += _renderMeta(elapsed, debug);
    el.innerHTML = html;
    _scrollToBottom();
  }

  // ── Helpers ──────────────────────────────────────

  function _createMessageEl(msg) {
    const el = document.createElement("div");
    el.className = `message message-${msg.role}`;

    if (msg.role === "user") {
      el.innerHTML = `<div class="message-content">${_esc(msg.content).replace(/\n/g, "<br>")}</div>`;
    } else {
      let html = `<div class="message-content md-body">${_md(msg.content)}</div>`;
      if (msg.citations && msg.citations.length > 0) {
        html += _renderCitations(msg.citations);
      }
      html += _renderMeta(msg.elapsed, msg.debug);
      el.innerHTML = html;
    }
    return el;
  }

  function _renderMeta(elapsed, debug) {
    const parts = [];
    if (elapsed != null) parts.push(`${elapsed.toFixed(1)}초`);
    if (debug) {
      if (debug.model) parts.push(debug.model);
      if (debug.llm_time) parts.push(`LLM ${debug.llm_time}s`);
      if (debug.tokens) {
        const t = debug.tokens;
        parts.push(`in:${t.input} out:${t.output}` + (t.cache_read ? ` cache:${t.cache_read}` : ""));
      }
      if (debug.retries > 0) parts.push(`재시도:${debug.retries}`);
      if (debug.empty_responses > 0) parts.push(`빈응답:${debug.empty_responses}`);
      if (debug.error) parts.push(`ERR: ${debug.error}`);
    }
    if (parts.length === 0) return "";
    return `<div class="message-meta">${parts.join(" · ")}</div>`;
  }

  function _renderCitations(citations) {
    const seen = new Set();
    const unique = [];
    citations.forEach((c) => {
      const key = `${c.doc_name}|${c.section}`;
      if (!seen.has(key)) { seen.add(key); unique.push(c); }
    });
    const items = unique.map((c) => {
      const section = c.section ? ` › ${_esc(c.section)}` : "";
      if (c.confluence_url) {
        return `<li><a href="${_esc(c.confluence_url)}" target="_blank" rel="noopener">${_esc(c.doc_name)}${section}</a></li>`;
      }
      return `<li>${_esc(c.doc_name)}${section}</li>`;
    }).join("");
    return `<details class="citations">
      <summary>출처 ${unique.length}건</summary>
      <ul>${items}</ul>
    </details>`;
  }

  function _esc(str) {
    const d = document.createElement("div");
    d.textContent = str || "";
    return d.innerHTML;
  }

  function _scrollToBottom() {
    const container = $messages();
    container.scrollTop = container.scrollHeight;
  }

  function _emptyStateHTML() {
    return `<div class="empty-state" id="empty-state">
      <h2>Dobby wants free...</h2>
      <p>사내 문서 기반 Q&amp;A 어시스턴트</p>
      <p class="hint">질문을 입력하여 시작하세요</p>
    </div>`;
  }

  return {
    renderSessionList,
    renderMessages,
    appendMessage,
    showStreamingMessage,
    updateStreamingStatus,
    appendDelta,
    finalizeStreamingMessage,
  };
})();
