/**
 * Admin panel — index status, reindexing, settings management
 */
const Admin = (() => {
  let _isOpen = false;
  let _isIndexing = false;
  let _es = null;
  let _modelList = null; // null = not loaded, [] = loaded empty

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
    _modelList = null; // 매번 모델 목록 새로 로드
    _loadStatus();
    _loadSettings();
    _checkIndexing();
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
      const $path = $("#stat-source-root");
      if ($path) $path.value = data.source_root || "";
    } catch (e) {
      console.warn("[admin] status load fail:", e);
    }
  }

  // ── Models (dropdown) ─────────────────────────────

  async function _fetchModels(baseUrl) {
    try {
      const url = "/api/setup/opencode/models?base_url=" + encodeURIComponent(baseUrl);
      const resp = await fetch(url);
      if (!resp.ok) throw new Error(resp.status);
      const data = await resp.json();
      return data.models || [];
    } catch (e) {
      console.warn("[admin] model list fail:", e);
      return [];
    }
  }

  function _populateSelect(selectEl, models, currentValue) {
    selectEl.innerHTML = "";
    if (models.length === 0) {
      const opt = document.createElement("option");
      opt.value = currentValue || "";
      opt.textContent = currentValue || "(모델 없음)";
      selectEl.appendChild(opt);
      return;
    }
    const ids = models.map((m) => m.id);
    if (currentValue && !ids.includes(currentValue)) {
      const opt = document.createElement("option");
      opt.value = currentValue;
      opt.textContent = currentValue;
      selectEl.appendChild(opt);
    }
    for (const m of models) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.name || m.id;
      selectEl.appendChild(opt);
    }
    selectEl.value = currentValue || "";
  }

  // ── Settings ────────────────────────────────────

  async function _loadSettings() {
    try {
      const resp = await fetch("/api/admin/settings");
      if (!resp.ok) throw new Error(resp.status);
      const data = await resp.json();

      $("#set-llm-base-url").value = data.llm_base_url || "";

      // Load models using the base URL from settings
      const baseUrl = data.llm_base_url || "http://localhost:4096";
      if (_modelList === null) {
        _modelList = await _fetchModels(baseUrl);
      }
      _populateSelect($("#set-classify-llm-model"), _modelList, data.classify_llm_model || "");
      _populateSelect($("#set-decomp-llm-model"), _modelList, data.decomp_llm_model || "");
      _populateSelect($("#set-llm-model"), _modelList, data.llm_model || "");
    } catch (e) {
      console.warn("[admin] settings load fail:", e);
    }
  }

  async function _saveSettings() {
    const body = {
      llm_base_url: $("#set-llm-base-url").value.trim(),
      classify_llm_model: $("#set-classify-llm-model").value.trim(),
      decomp_llm_model: $("#set-decomp-llm-model").value.trim(),
      llm_model: $("#set-llm-model").value.trim(),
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
      console.error("[admin] settings save fail:", e);
    }
  }

  // ── Reindex ─────────────────────────────────────

  function _reindex(full) {
    if (_isIndexing) return;
    _isIndexing = true;
    _setIndexingUI(true);

    fetch("/api/admin/reindex", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ full: !!full }),
    })
      .then((r) => {
        if (!r.ok) throw new Error(r.status);
        _startStream();
      })
      .catch((e) => {
        _showStatus("[오류] 인덱싱 시작 실패: " + e.message);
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

    _es.addEventListener("progress", (e) => {
      try {
        const data = JSON.parse(e.data);
        const step = data.step || "";
        const current = data.current || 0;
        const total = data.total || 0;
        const message = data.message || "";
        if (total > 0) {
          _setProgress(Math.round((current / total) * 100));
          _showStatus(`${step} (${current}/${total})`);
        } else if (message) {
          _showStatus(message);
        } else if (step) {
          _showStatus(step);
        }
      } catch {}
    });

    _es.addEventListener("done", (e) => {
      let msg = "인덱싱 완료";
      try { msg = JSON.parse(e.data).message || msg; } catch {}
      _setProgress(100);
      _showStatus("파이프라인 리로드 중...");
      _stopStream();

      fetch("/api/admin/reload", { method: "POST" })
        .then(() => _showStatus(msg))
        .catch(() => _showStatus("[경고] 파이프라인 리로드 실패"))
        .finally(() => {
          _isIndexing = false;
          _setIndexingUI(false);
          _loadStatus();
        });
    });

    _es.addEventListener("error", (e) => {
      if (e.data) {
        try {
          _showStatus("[오류] " + (JSON.parse(e.data).message || "알 수 없는 오류"));
        } catch {
          _showStatus("[오류] 스트림 오류");
        }
      } else {
        _showStatus("[오류] SSE 연결 종료");
      }
      _stopStream();
      _isIndexing = false;
      _setIndexingUI(false);
    });
  }

  function _stopStream() {
    if (_es) { _es.close(); _es = null; }
  }

  // ── Check if indexing is already running ────────────

  async function _checkIndexing() {
    if (_isIndexing) return; // already tracking
    try {
      const resp = await fetch("/api/admin/reindex/status");
      if (!resp.ok) return;
      const data = await resp.json();
      if (data.indexing) {
        _isIndexing = true;
        _setIndexingUI(true);
        _showStatus("인덱싱 진행 중...");
        _startStream();
      }
    } catch {}
  }

  // ── Clear index ───────────────────────────────────

  async function _clearIndex() {
    if (_isIndexing) return;
    if (!confirm("인덱싱 데이터를 모두 제거하시겠습니까?\n제거 후 초기 설정 화면으로 이동합니다.")) return;
    try {
      const resp = await fetch("/api/admin/clear-index", { method: "POST" });
      if (!resp.ok) throw new Error(resp.status);
      window.location.href = "/setup.html";
    } catch (e) {
      alert("인덱스 제거 실패: " + e.message);
    }
  }

  // ── Go to setup ────────────────────────────────────

  async function _gotoSetup() {
    if (!confirm("모든 인덱싱 데이터가 제거됩니다.\n초기 설정으로 이동하시겠습니까?")) return;
    try {
      await fetch("/api/admin/clear-index", { method: "POST" });
    } catch {}
    window.location.href = "/setup.html";
  }

  // ── UI helpers ──────────────────────────────────

  function _setIndexingUI(busy) {
    const ids = ["btn-incremental", "btn-full-rebuild", "btn-clear-index"];
    ids.forEach((id) => { const el = $("#" + id); if (el) el.disabled = busy; });
    const $progress = $("#index-progress");
    if ($progress) $progress.style.display = busy ? "block" : "block";
  }

  function _setProgress(pct) {
    const $bar = $("#index-progress-bar");
    if ($bar) $bar.style.width = Math.min(100, Math.max(0, pct)) + "%";
  }

  function _showStatus(msg) {
    const $log = $("#index-log");
    if ($log) { $log.style.display = "block"; $log.textContent = msg; }
  }

  // ── Shutdown ──────────────────────────────────

  async function _shutdown() {
    if (!confirm("서버를 종료하시겠습니까?")) return;
    try {
      await fetch("/api/admin/shutdown", { method: "POST" });
      document.body.innerHTML =
        '<div style="display:flex;align-items:center;justify-content:center;height:100vh;font-family:sans-serif;">' +
        '<div style="text-align:center;"><h2>서버가 종료되었습니다</h2><p>브라우저를 닫아도 됩니다.</p></div></div>';
    } catch (e) {
      console.error("[admin] shutdown fail:", e);
    }
  }

  // ── Init ──────────────────────────────────────

  function init() {
    const bind = (id, fn) => {
      const el = document.getElementById(id);
      if (el) el.addEventListener("click", fn);
    };
    bind("btn-admin", toggle);
    bind("admin-close", close);
    bind("btn-incremental", () => _reindex(false));
    bind("btn-full-rebuild", () => _reindex(true));
    bind("btn-clear-index", _clearIndex);
    bind("btn-save-settings", _saveSettings);
    bind("btn-shutdown", _shutdown);

    const overlay = $overlay();
    if (overlay) overlay.addEventListener("click", close);

    const btnSetup = document.getElementById("btn-goto-setup");
    if (btnSetup) {
      btnSetup.addEventListener("click", (e) => {
        e.preventDefault();
        _gotoSetup();
      });
    }
  }

  document.addEventListener("DOMContentLoaded", init);
  return { open, close, toggle };
})();
