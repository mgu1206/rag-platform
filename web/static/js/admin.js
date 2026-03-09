/**
 * Admin panel — index status, reindexing, settings management
 */
const Admin = (() => {
  let _isOpen = false;
  let _isIndexing = false;
  let _es = null; // SSE EventSource for reindex stream

  // ── DOM helpers ─────────────────────────────────

  const $ = (sel) => document.querySelector(sel);
  const $panel = () => $("#admin-panel");
  const $overlay = () => $("#admin-overlay");

  // ── Open / Close ────────────────────────────────

  function open() {
    const ov = $overlay();
    const pn = $panel();
    ov.style.display = "block";
    pn.style.display = "flex";
    ov.classList.add("active");
    pn.classList.add("active");
    _isOpen = true;
    _loadStatus();
    _loadSettings();
  }

  function close() {
    const ov = $overlay();
    const pn = $panel();
    ov.classList.remove("active");
    pn.classList.remove("active");
    ov.style.display = "none";
    pn.style.display = "none";
    _isOpen = false;
    _stopStream();
  }

  function toggle() {
    _isOpen ? close() : open();
  }

  // ── Status ──────────────────────────────────────

  async function _loadStatus() {
    try {
      const resp = await fetch("/api/admin/status");
      if (!resp.ok) throw new Error(resp.status);
      const data = await resp.json();
      $("#stat-doc-count").textContent = data.doc_count ?? "-";
      $("#stat-chunk-count").textContent = data.chunk_count ?? "-";
      $("#stat-last-build").textContent = data.last_build ?? "-";
      $("#stat-index-size").textContent =
        data.index_size_mb != null ? data.index_size_mb.toFixed(1) + " MB" : "-";
    } catch (e) {
      console.warn("[admin] status 로드 실패:", e);
    }
  }

  // ── Settings ────────────────────────────────────

  async function _loadSettings() {
    try {
      const resp = await fetch("/api/admin/settings");
      if (!resp.ok) throw new Error(resp.status);
      const data = await resp.json();
      $("#set-company-name").value = data.company_name ?? "";
      $("#set-llm-base-url").value = data.llm_base_url ?? "";
      $("#set-llm-model").value = data.llm_model ?? "";
      $("#set-source-root").value = data.source_root ?? "";
    } catch (e) {
      console.warn("[admin] settings 로드 실패:", e);
    }
  }

  async function _saveSettings() {
    const body = {
      company_name: $("#set-company-name").value.trim(),
      llm_base_url: $("#set-llm-base-url").value.trim(),
      llm_model: $("#set-llm-model").value.trim(),
      source_root: $("#set-source-root").value.trim(),
    };
    const $btn = $("#btn-save-settings");
    $btn.disabled = true;
    $btn.textContent = "저장 중...";
    try {
      const resp = await fetch("/api/admin/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!resp.ok) throw new Error(resp.status);
      $btn.textContent = "저장 완료!";
      setTimeout(() => {
        $btn.textContent = "저장";
        $btn.disabled = false;
      }, 1500);
    } catch (e) {
      $btn.textContent = "저장 실패";
      setTimeout(() => {
        $btn.textContent = "저장";
        $btn.disabled = false;
      }, 1500);
      console.error("[admin] settings 저장 실패:", e);
    }
  }

  // ── Reindex ─────────────────────────────────────

  function _reindex(full) {
    if (_isIndexing) return;
    _isIndexing = true;
    _setIndexingUI(true);

    // Start reindex
    fetch("/api/admin/reindex", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ full: !!full }),
    })
      .then((r) => {
        if (!r.ok) throw new Error(r.status);
        // Start SSE stream for progress
        _startStream();
      })
      .catch((e) => {
        _appendLog("[오류] 인덱싱 시작 실패: " + e.message);
        _isIndexing = false;
        _setIndexingUI(false);
      });
  }

  function _startStream() {
    _stopStream();
    const $log = $("#index-log");
    $log.textContent = "";
    _setProgress(0);

    _es = new EventSource("/api/admin/reindex/stream");

    _es.addEventListener("log", (e) => {
      try {
        const data = JSON.parse(e.data);
        _appendLog(data.message || e.data);
      } catch {
        _appendLog(e.data);
      }
    });

    _es.addEventListener("progress", (e) => {
      try {
        const data = JSON.parse(e.data);
        if (data.percent != null) _setProgress(data.percent);
      } catch {}
    });

    _es.addEventListener("done", (e) => {
      try {
        const data = JSON.parse(e.data);
        if (data.message) _appendLog(data.message);
      } catch {}
      _setProgress(100);
      _appendLog("인덱싱 완료. 파이프라인 리로드 중...");
      _stopStream();

      // Reload pipeline, then refresh status
      fetch("/api/admin/reload", { method: "POST" })
        .then(() => _appendLog("파이프라인 리로드 완료."))
        .catch(() => _appendLog("[경고] 파이프라인 리로드 실패"))
        .finally(() => {
          _isIndexing = false;
          _setIndexingUI(false);
          _loadStatus();
        });
    });

    _es.addEventListener("error", (e) => {
      if (e.data) {
        try {
          const data = JSON.parse(e.data);
          _appendLog("[오류] " + (data.message || "알 수 없는 오류"));
        } catch {
          _appendLog("[오류] 스트림 오류");
        }
      } else {
        // SSE connection closed
        _appendLog("[오류] SSE 연결 종료");
      }
      _stopStream();
      _isIndexing = false;
      _setIndexingUI(false);
    });
  }

  function _stopStream() {
    if (_es) {
      _es.close();
      _es = null;
    }
  }

  // ── UI helpers ──────────────────────────────────

  function _setIndexingUI(busy) {
    $("#btn-incremental").disabled = busy;
    $("#btn-full-rebuild").disabled = busy;
    const $progress = $("#index-progress");
    $progress.style.display = busy ? "block" : "block"; // keep visible after done
  }

  function _setProgress(percent) {
    const $bar = $("#index-progress-bar");
    $bar.style.width = Math.min(100, Math.max(0, percent)) + "%";
  }

  function _appendLog(msg) {
    const $log = $("#index-log");
    $log.style.display = "block";
    const ts = new Date().toLocaleTimeString("ko-KR", { hour12: false });
    $log.textContent += `[${ts}] ${msg}\n`;
    $log.scrollTop = $log.scrollHeight;
  }

  // ── Init (called once on DOMContentLoaded) ─────

  function init() {
    // Admin button
    const btnAdmin = document.getElementById("btn-admin");
    if (btnAdmin) btnAdmin.addEventListener("click", toggle);

    // Close button
    const btnClose = document.getElementById("admin-close");
    if (btnClose) btnClose.addEventListener("click", close);

    // Overlay click to close
    const overlay = $overlay();
    if (overlay) overlay.addEventListener("click", close);

    // Reindex buttons
    const btnInc = document.getElementById("btn-incremental");
    if (btnInc) btnInc.addEventListener("click", () => _reindex(false));

    const btnFull = document.getElementById("btn-full-rebuild");
    if (btnFull) btnFull.addEventListener("click", () => _reindex(true));

    // Save settings
    const btnSave = document.getElementById("btn-save-settings");
    if (btnSave) btnSave.addEventListener("click", _saveSettings);

    // Shutdown
    const btnShutdown = document.getElementById("btn-shutdown");
    if (btnShutdown) btnShutdown.addEventListener("click", _shutdown);
  }

  async function _shutdown() {
    if (!confirm("서버를 종료하시겠습니까?")) return;
    try {
      await fetch("/api/admin/shutdown", { method: "POST" });
      document.body.innerHTML =
        '<div style="display:flex;align-items:center;justify-content:center;height:100vh;font-family:sans-serif;">' +
        '<div style="text-align:center;"><h2>서버가 종료되었습니다</h2><p>브라우저를 닫아도 됩니다.</p></div></div>';
    } catch (e) {
      console.error("[admin] shutdown 실패:", e);
    }
  }

  document.addEventListener("DOMContentLoaded", init);

  return { open, close, toggle };
})();
