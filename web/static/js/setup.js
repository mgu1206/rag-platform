/**
 * Setup Wizard Controller
 *
 * Steps:
 *   1. Document path (folder browser)
 *   2. Embedding model
 *   3. Scan & categorize
 *   4. Categorization results + indexing
 */
(() => {
  "use strict";

  // ── State ──────────────────────────────────────
  let currentStep = 1;
  const totalSteps = 4;
  let scanData = null;
  let indexingES = null;
  let categorizeES = null;
  let categorizationDone = false;
  let categorizationResult = null;
  let browserCurrentPath = null;

  // ── DOM Refs ───────────────────────────────────
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => document.querySelectorAll(sel);

  const els = {
    // Auth
    authBanner: $("#auth-banner"),
    authStatus: $("#auth-status"),
    // Banner
    banner: $("#configured-banner"),
    btnReconfigure: $("#btn-reconfigure"),
    stepIndicator: $("#step-indicator"),
    // Step 1
    docPath: $("#doc-path"),
    btnBrowse: $("#btn-browse"),
    btnScan: $("#btn-scan"),
    scanResults: $("#scan-results"),
    scanSummary: $("#scan-summary"),
    scanFolderList: $("#scan-folder-list"),
    errorDocPath: $("#error-doc-path"),
    btnNext1: $("#btn-next-1"),
    // Folder browser
    folderBrowser: $("#folder-browser"),
    browserCurrentPath: $("#browser-current-path"),
    btnBrowserUp: $("#btn-browser-up"),
    browserDrives: $("#browser-drives"),
    browserList: $("#browser-list"),
    btnBrowserSelect: $("#btn-browser-select"),
    btnBrowserCancel: $("#btn-browser-cancel"),
    // Step 2 — Embedding
    embedModel: $("#embed-model"),
    rerankerModel: $("#reranker-model"),
    errorEmbedModel: $("#error-embed-model"),
    errorRerankerModel: $("#error-reranker-model"),
    btnNext2: $("#btn-next-2"),
    // Step 3 — Categorize
    catPath: $("#cat-path"),
    catModeSelector: $("#cat-mode-selector"),
    btnStartCategorize: $("#btn-start-categorize"),
    categorizeControls: $("#categorize-controls"),
    catProgressSection: $("#cat-progress-section"),
    catProgressBar: $("#cat-progress-bar"),
    catProgressStatus: $("#cat-progress-status"),
    catLogArea: $("#cat-log-area"),
    btnNext3: $("#btn-next-3"),
    // Step 4 — Results & Indexing
    catTotal: $("#cat-total"),
    catInclude: $("#cat-include"),
    catExclude: $("#cat-exclude"),
    btnCatSelectAll: $("#btn-cat-select-all"),
    btnCatDeselectAll: $("#btn-cat-deselect-all"),
    catSelectedCount: $("#cat-selected-count"),
    catCategoryList: $("#cat-category-list"),
    sumPath: $("#sum-path"),
    sumEmbed: $("#sum-embed"),
    sumReranker: $("#sum-reranker"),
    btnStartIndex: $("#btn-start-index"),
    btnCancelIndex: $("#btn-cancel-index"),
    indexingControls: $("#indexing-controls"),
    progressSection: $("#progress-section"),
    progressBar: $("#progress-bar"),
    progressStatus: $("#progress-status"),
    logArea: $("#log-area"),
    completionMessage: $("#completion-message"),
    step4Nav: $("#step-4-nav"),
  };

  // ── Initialization ─────────────────────────────
  async function init() {
    bindEvents();
    await checkStatus();
  }

  let _statusRetryCount = 0;
  const _STATUS_MAX_RETRIES = 10;

  async function checkStatus() {
    try {
      const resp = await fetch("/api/setup/status");
      if (!resp.ok) return;
      const data = await resp.json();

      if (!data.opencode_server_running) {
        if (_statusRetryCount < _STATUS_MAX_RETRIES) {
          _statusRetryCount++;
          showAuthBanner("server_starting");
          setTimeout(() => checkStatus(), 3000);
          return;
        }
        showAuthBanner("server_down");
        return;
      }

      _statusRetryCount = 0;

      if (!data.opencode_available) {
        showAuthBanner("need_auth");
        return;
      }

      // 인증 완료 — 배너 숨기고 위자드 진행
      els.authBanner.style.display = "none";
      els.stepIndicator.style.display = "";
      $$(".setup-card").forEach((c) => c.style.display = "");

      if (data.configured) {
        els.banner.style.display = "flex";
      }
    } catch {
      // Server may not be reachable yet; proceed with setup
    }
  }

  function showAuthBanner(state, providers) {
    const icon = $("#auth-icon");
    const title = $("#auth-title");
    const msg = $("#auth-message");
    const actions = $("#auth-actions");
    const hint = $("#auth-hint");

    els.authBanner.style.display = "block";

    if (state === "server_starting") {
      els.authBanner.className = "auth-banner warning";
      icon.innerHTML = "&#8987;";
      title.textContent = "LLM 서버 시작 대기 중...";
      msg.innerHTML = `OpenCode 서버가 시작되고 있습니다. 잠시 기다려주세요. (${_statusRetryCount}/${_STATUS_MAX_RETRIES})`;
      actions.innerHTML = "";
      hint.textContent = "";
      els.stepIndicator.style.display = "none";
      $$(".setup-card").forEach((c) => c.style.display = "none");
      els.banner.style.display = "none";
      return;

    } else if (state === "server_down") {
      els.authBanner.className = "auth-banner warning";
      icon.innerHTML = "&#9888;";
      title.textContent = "LLM 서버 연결 실패";
      msg.innerHTML = "OpenCode LLM 서버에 연결할 수 없습니다.<br>서버를 시작한 후 새로고침하세요.";
      actions.innerHTML = '<button class="btn btn-secondary" onclick="location.reload()">새로고침</button>';
      hint.textContent = "서버 시작: npx opencode serve";
      els.stepIndicator.style.display = "none";
      $$(".setup-card").forEach((c) => c.style.display = "none");
      els.banner.style.display = "none";

    } else if (state === "need_auth") {
      els.authBanner.className = "auth-banner";
      icon.innerHTML = "&#128274;";
      title.textContent = "LLM 서버 인증 필요";
      msg.innerHTML = "OpenCode LLM 서버가 인증되지 않았습니다.<br>아래 버튼을 클릭하여 인증을 완료하세요.";
      actions.innerHTML = '<button class="btn btn-primary" id="btn-opencode-auth" type="button">인증 시작</button>';
      hint.textContent = "인증 완료 후 이 페이지가 자동으로 새로고침됩니다.";
      $("#btn-opencode-auth").addEventListener("click", handleOpencodeAuth);
      els.stepIndicator.style.display = "none";
      $$(".setup-card").forEach((c) => c.style.display = "none");
      els.banner.style.display = "none";

    } else if (state === "authenticated") {
      const providerNames = (providers || []).join(", ") || "연결됨";
      els.authBanner.className = "auth-banner authenticated";
      icon.innerHTML = "&#9989;";
      title.textContent = "LLM 서버 인증 완료";
      msg.innerHTML = `인증된 프로바이더: <strong>${providerNames}</strong>`;
      actions.innerHTML =
        '<button class="btn btn-primary" id="btn-auth-continue" type="button">설정 계속</button>' +
        '<button class="btn btn-secondary" id="btn-auth-logout" type="button">로그아웃</button>';
      hint.textContent = "";
      $("#btn-auth-continue").addEventListener("click", () => {
        els.authBanner.style.display = "none";
      });
      $("#btn-auth-logout").addEventListener("click", handleOpencodeLogout);
      els.stepIndicator.style.display = "";
      $$(".setup-card").forEach((c) => c.style.display = "");
    }
  }

  function hideAuthRequired() {
    els.authBanner.style.display = "none";
    els.stepIndicator.style.display = "";
    $$(".setup-card").forEach((c) => c.style.display = "");
  }

  let authPollTimer = null;

  async function handleOpencodeAuth() {
    const btn = $("#btn-opencode-auth");
    if (!btn) return;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span>인증 진행 중...';
    els.authStatus.textContent = "브라우저에서 로그인 페이지가 열립니다...";
    els.authStatus.className = "auth-status";

    try {
      const resp = await fetch("/api/setup/opencode/auth", { method: "POST" });
      if (!resp.ok) {
        const detail = await resp.text();
        throw new Error(detail);
      }
      const data = await resp.json();
      els.authStatus.textContent = data.message || "브라우저에서 로그인을 완료하세요.";
      startAuthPolling();
    } catch (err) {
      els.authStatus.textContent = `인증 시작 실패: ${err.message}`;
      els.authStatus.className = "auth-status fail";
      btn.disabled = false;
      btn.textContent = "인증 시작";
    }
  }

  async function handleOpencodeLogout() {
    const btn = $("#btn-auth-logout");
    if (!btn) return;
    btn.disabled = true;
    btn.textContent = "로그아웃 중...";
    try {
      const resp = await fetch("/api/setup/opencode/logout", { method: "POST" });
      if (!resp.ok) throw new Error(await resp.text());
      setTimeout(() => location.reload(), 500);
    } catch (err) {
      els.authStatus.textContent = `로그아웃 실패: ${err.message}`;
      els.authStatus.className = "auth-status fail";
      btn.disabled = false;
      btn.textContent = "로그아웃";
    }
  }

  function startAuthPolling() {
    if (authPollTimer) clearInterval(authPollTimer);
    authPollTimer = setInterval(async () => {
      try {
        const resp = await fetch("/api/setup/opencode/status");
        if (!resp.ok) return;
        const data = await resp.json();
        if (data.available) {
          clearInterval(authPollTimer);
          authPollTimer = null;
          els.authStatus.textContent = "인증 완료! 페이지를 새로고침합니다...";
          els.authStatus.className = "auth-status success";
          setTimeout(() => location.reload(), 1000);
        }
      } catch {
        // ignore polling errors
      }
    }, 3000);
  }

  // ── Event Binding ──────────────────────────────
  function bindEvents() {
    // Banner
    els.btnReconfigure.addEventListener("click", async () => {
      els.banner.style.display = "none";
      try {
        await fetch("/api/admin/unload", { method: "POST" });
      } catch { /* ignore */ }
    });

    // Step 1 — Browse & Scan
    els.btnBrowse.addEventListener("click", openBrowser);
    els.btnScan.addEventListener("click", handleScan);
    els.btnNext1.addEventListener("click", () => validateAndAdvance(1));

    // Folder browser
    els.btnBrowserUp.addEventListener("click", browserGoUp);
    els.btnBrowserSelect.addEventListener("click", browserSelectCurrent);
    els.btnBrowserCancel.addEventListener("click", closeBrowser);

    // Step 2 — Embedding
    els.btnNext2.addEventListener("click", () => validateAndAdvance(2));

    // Step 3 — Categorize
    $$("input[name='cat-mode']").forEach((radio) => {
      radio.addEventListener("change", () => {
        $$(".cat-mode-option").forEach((o) => o.classList.remove("selected"));
        radio.closest(".cat-mode-option").classList.add("selected");
      });
    });
    els.btnStartCategorize.addEventListener("click", handleStartCategorize);
    els.btnNext3.addEventListener("click", () => validateAndAdvance(3));

    // Step 4 — Results & Indexing
    els.btnCatSelectAll.addEventListener("click", () => toggleAllCatCategories(true));
    els.btnCatDeselectAll.addEventListener("click", () => toggleAllCatCategories(false));
    els.btnStartIndex.addEventListener("click", handleStartIndexing);
    els.btnCancelIndex.addEventListener("click", handleCancelIndexing);

    // Previous buttons
    $$("[data-prev]").forEach((btn) => {
      btn.addEventListener("click", () => {
        goToStep(parseInt(btn.dataset.prev, 10));
      });
    });
  }

  // ── Folder Browser ────────────────────────────
  async function openBrowser() {
    els.folderBrowser.style.display = "block";
    const startPath = els.docPath.value || null;
    await browseTo(startPath);
  }

  function closeBrowser() {
    els.folderBrowser.style.display = "none";
  }

  async function browseTo(path) {
    try {
      const url = path
        ? `/api/setup/browse?path=${encodeURIComponent(path)}`
        : "/api/setup/browse";
      const resp = await fetch(url);
      if (!resp.ok) {
        const detail = await resp.text();
        throw new Error(detail);
      }
      const data = await resp.json();
      browserCurrentPath = data.current;
      renderBrowser(data);
    } catch (err) {
      showError(els.errorDocPath, `폴더 탐색 오류: ${err.message}`);
    }
  }

  function renderBrowser(data) {
    els.browserCurrentPath.textContent = data.current;
    els.btnBrowserUp.disabled = !data.parent;

    // Drives (Windows)
    if (data.drives && data.drives.length > 0) {
      els.browserDrives.innerHTML = data.drives.map((d) =>
        `<button class="drive-btn" data-path="${escapeAttr(d.path)}">${escapeHtml(d.name)}</button>`
      ).join("");
      els.browserDrives.querySelectorAll(".drive-btn").forEach((btn) => {
        btn.addEventListener("click", () => browseTo(btn.dataset.path));
      });
    } else {
      els.browserDrives.innerHTML = "";
    }

    // Directory list
    const dirs = data.dirs || [];
    if (dirs.length === 0) {
      els.browserList.innerHTML = '<div class="browser-empty">하위 폴더 없음</div>';
    } else {
      els.browserList.innerHTML = dirs.map((d) => `
        <div class="browser-item" data-path="${escapeAttr(d.path)}">
          <span class="folder-icon">&#128193;</span>
          <span class="folder-name">${escapeHtml(d.name)}</span>
        </div>
      `).join("");
      els.browserList.querySelectorAll(".browser-item").forEach((item) => {
        item.addEventListener("dblclick", () => browseTo(item.dataset.path));
        item.addEventListener("click", () => {
          els.browserList.querySelectorAll(".browser-item").forEach((i) => i.classList.remove("selected"));
          item.classList.add("selected");
          browserCurrentPath = item.dataset.path;
          els.browserCurrentPath.textContent = item.dataset.path;
        });
      });
    }
  }

  async function browserGoUp() {
    try {
      const url = `/api/setup/browse?path=${encodeURIComponent(browserCurrentPath)}`;
      const resp = await fetch(url);
      if (!resp.ok) return;
      const data = await resp.json();
      if (data.parent) {
        await browseTo(data.parent);
      }
    } catch {
      // ignore
    }
  }

  function browserSelectCurrent() {
    if (!browserCurrentPath) return;
    els.docPath.value = browserCurrentPath;
    closeBrowser();
    els.btnScan.disabled = false;
    scanData = null;
    els.btnNext1.disabled = true;
    els.scanResults.style.display = "none";
  }

  // ── Step Navigation ────────────────────────────
  function goToStep(step) {
    if (step < 1 || step > totalSteps) return;
    currentStep = step;

    // Update panels
    $$(".step-panel").forEach((p) => p.classList.remove("active"));
    $(`#step-${step}`).classList.add("active");

    // Update step dots
    $$(".step-dot").forEach((dot) => {
      const s = parseInt(dot.dataset.step, 10);
      dot.classList.remove("active", "done");
      if (s === step) dot.classList.add("active");
      else if (s < step) dot.classList.add("done");
    });

    // Update step lines
    $$(".step-line").forEach((line) => {
      const l = parseInt(line.dataset.line, 10);
      line.classList.toggle("done", l < step);
    });

    // Step-specific hooks
    if (step === 3) populateStep3Info();
    if (step === 4) populateStep4();
  }

  // ── Validation ─────────────────────────────────
  function validateAndAdvance(step) {
    if (validateStep(step)) {
      goToStep(step + 1);
    }
  }

  function validateStep(step) {
    clearErrors();
    switch (step) {
      case 1:
        if (!els.docPath.value.trim()) {
          showError(els.errorDocPath, "경로를 선택해주세요.");
          els.docPath.classList.add("error");
          return false;
        }
        if (!scanData) {
          showError(els.errorDocPath, "먼저 스캔을 실행해주세요.");
          return false;
        }
        return true;

      case 2:
        if (!els.embedModel.value.trim()) {
          showError(els.errorEmbedModel, "임베딩 모델명을 입력해주세요.");
          els.embedModel.classList.add("error");
          return false;
        }
        if (!els.rerankerModel.value.trim()) {
          showError(els.errorRerankerModel, "리랭커 모델명을 입력해주세요.");
          els.rerankerModel.classList.add("error");
          return false;
        }
        return true;

      case 3:
        if (!categorizationDone) {
          return false;
        }
        return true;

      default:
        return true;
    }
  }

  function showError(el, msg) {
    el.textContent = msg;
    el.classList.add("visible");
  }

  function clearErrors() {
    $$(".form-error").forEach((e) => e.classList.remove("visible"));
    $$(".form-input").forEach((e) => e.classList.remove("error"));
  }

  // ── Step 1: Scan ───────────────────────────────
  async function handleScan() {
    const path = els.docPath.value.trim();
    if (!path) {
      showError(els.errorDocPath, "경로를 선택해주세요.");
      els.docPath.classList.add("error");
      return;
    }

    clearErrors();
    els.btnScan.disabled = true;
    els.btnScan.innerHTML = '<span class="spinner"></span>스캔 중...';

    try {
      const resp = await fetch("/api/setup/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
      });

      if (!resp.ok) {
        const detail = await resp.text();
        throw new Error(detail || `스캔 실패 (${resp.status})`);
      }

      scanData = await resp.json();
      renderScanResults(scanData);
      els.btnNext1.disabled = false;
    } catch (err) {
      showError(els.errorDocPath, `스캔 오류: ${err.message}`);
      scanData = null;
      els.scanResults.style.display = "none";
      els.btnNext1.disabled = true;
    } finally {
      els.btnScan.disabled = false;
      els.btnScan.textContent = "스캔";
    }
  }

  function renderScanResults(data) {
    const folders = data.folders || [];
    if (folders.length === 0) {
      els.scanSummary.textContent = "폴더가 발견되지 않았습니다.";
      els.scanFolderList.innerHTML = "";
      els.scanResults.style.display = "block";
      return;
    }

    const totalFiles = folders.reduce((s, f) => s + (f.file_count || 0), 0);
    const totalSize = folders.reduce((s, f) => s + (f.total_size || 0), 0);
    els.scanSummary.textContent = `${folders.length}개 폴더, ${totalFiles}개 파일, 총 ${formatSize(totalSize)}`;

    els.scanFolderList.innerHTML = folders.map((f) => `
      <div class="category-item">
        <span class="category-name">${escapeHtml(f.name)}</span>
        <span class="category-meta">${f.file_count || 0}개 파일 / ${formatSize(f.total_size || 0)}</span>
      </div>
    `).join("");

    els.scanResults.style.display = "block";
  }

  // ── Step 3: Categorize ────────────────────────
  function getSelectedCatMode() {
    const checked = $("input[name='cat-mode']:checked");
    return checked ? checked.value : "folder";
  }

  function populateStep3Info() {
    els.catPath.textContent = els.docPath.value.trim() || "-";
  }

  async function handleStartCategorize() {
    const mode = getSelectedCatMode();
    els.btnStartCategorize.disabled = true;
    els.btnStartCategorize.innerHTML = '<span class="spinner"></span>분류 중...';

    const payload = {
      path: els.docPath.value.trim(),
      mode,
    };

    try {
      const resp = await fetch("/api/setup/categorize", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      if (!resp.ok) {
        const detail = await resp.text();
        throw new Error(detail || `분류 시작 실패 (${resp.status})`);
      }

      const data = await resp.json();

      if (mode === "folder") {
        els.categorizeControls.style.display = "none";
        categorizationDone = true;
        els.btnNext3.disabled = false;
        appendCatLog(`폴더 기반 분류 완료: ${data.stats?.total || 0}개 파일 (${data.stats?.include || 0}개 포함, ${data.stats?.exclude || 0}개 제외)`);
        els.catProgressSection.style.display = "block";
        els.catProgressBar.style.width = "100%";
        els.catProgressBar.classList.add("done");
        els.catProgressStatus.textContent = "분류 완료";
      } else {
        els.categorizeControls.style.display = "none";
        els.catProgressSection.style.display = "block";
        connectCategorizeSSE();
      }

    } catch (err) {
      appendCatLog(`[오류] ${err.message}`);
      els.btnStartCategorize.disabled = false;
      els.btnStartCategorize.textContent = "분류 시작";
      els.catProgressSection.style.display = "block";
    }
  }

  function connectCategorizeSSE() {
    if (categorizeES) categorizeES.close();

    const es = new EventSource("/api/setup/categorize/stream");
    categorizeES = es;

    es.addEventListener("log", (e) => {
      try {
        const data = JSON.parse(e.data);
        appendCatLog(data.message || data.line || e.data);
      } catch {
        appendCatLog(e.data);
      }
    });

    es.addEventListener("progress", (e) => {
      try {
        const data = JSON.parse(e.data);
        const pct = data.percent || 0;
        els.catProgressBar.style.width = pct + "%";
        els.catProgressStatus.textContent = data.message || `진행 중... ${pct}%`;
        if (data.message) appendCatLog(data.message);
      } catch {
        // ignore parse errors
      }
    });

    es.addEventListener("done", (e) => {
      es.close();
      categorizeES = null;
      els.catProgressBar.style.width = "100%";
      els.catProgressBar.classList.add("done");
      els.catProgressStatus.textContent = "분류 완료";

      try {
        const data = JSON.parse(e.data);
        appendCatLog(data.message || "분류가 완료되었습니다.");
      } catch {
        appendCatLog("분류가 완료되었습니다.");
      }

      categorizationDone = true;
      els.btnNext3.disabled = false;
    });

    es.addEventListener("error", (e) => {
      if (e.data) {
        try {
          const data = JSON.parse(e.data);
          appendCatLog(`[오류] ${data.message || "알 수 없는 오류"}`);
        } catch {
          appendCatLog("[오류] SSE 연결 오류");
        }
      }
    });

    es.onerror = () => {
      if (es.readyState === EventSource.CLOSED) {
        if (!els.catProgressBar.classList.contains("done")) {
          appendCatLog("[연결 종료] 서버 연결이 끊어졌습니다.");
        }
      }
    };

    es.onmessage = (e) => {
      appendCatLog(e.data);
    };
  }

  function appendCatLog(text) {
    els.catLogArea.textContent += text + "\n";
    els.catLogArea.scrollTop = els.catLogArea.scrollHeight;
  }

  // ── Step 4: Results & Indexing ─────────────────
  async function populateStep4() {
    // Populate summary table
    els.sumPath.textContent = els.docPath.value.trim();
    els.sumEmbed.textContent = els.embedModel.value.trim();
    els.sumReranker.textContent = els.rerankerModel.value.trim();

    // Fetch categorization results
    try {
      const resp = await fetch("/api/setup/categorize/result");
      if (!resp.ok) throw new Error("분류 결과를 불러올 수 없습니다.");
      categorizationResult = await resp.json();
      renderCategoryResults(categorizationResult);
    } catch (err) {
      els.catCategoryList.innerHTML = `<div class="browser-empty">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderCategoryResults(data) {
    const files = data.files || {};

    // Group files by category_label
    const categoryMap = {};
    for (const [relPath, info] of Object.entries(files)) {
      const label = info.category_label || "미분류";
      if (!categoryMap[label]) {
        categoryMap[label] = { count: 0, includeCount: 0, excludeCount: 0 };
      }
      categoryMap[label].count++;
      if (info.decision === "EXCLUDE") {
        categoryMap[label].excludeCount++;
      } else {
        categoryMap[label].includeCount++;
      }
    }

    // Sort categories by file count descending
    const categories = Object.entries(categoryMap)
      .sort((a, b) => b[1].count - a[1].count);

    // Render category checkboxes
    els.catCategoryList.innerHTML = categories.map(([label, info], i) => {
      const allExcluded = info.includeCount === 0;
      return `
        <label class="category-item">
          <input type="checkbox" ${!allExcluded ? "checked" : ""}
                 data-index="${i}"
                 data-label="${escapeAttr(label)}"
                 data-count="${info.count}"
                 data-include="${info.includeCount}"
                 data-exclude="${info.excludeCount}">
          <span class="category-name">${escapeHtml(label)}</span>
          <span class="category-meta">${info.count}개 파일</span>
        </label>
      `;
    }).join("");

    els.catCategoryList.removeEventListener("change", updateCatSelectedCount);
    els.catCategoryList.addEventListener("change", updateCatSelectedCount);
    updateCatSelectedCount();
  }

  function toggleAllCatCategories(checked) {
    $$("#cat-category-list input[type=checkbox]").forEach((cb) => { cb.checked = checked; });
    updateCatSelectedCount();
  }

  function updateCatSelectedCount() {
    const allBoxes = $$("#cat-category-list input[type=checkbox]");
    const checkedBoxes = $$("#cat-category-list input[type=checkbox]:checked");
    els.catSelectedCount.textContent = `${checkedBoxes.length}/${allBoxes.length}개 선택됨`;

    let totalFiles = 0;
    let includeFiles = 0;
    let excludeFiles = 0;
    allBoxes.forEach((cb) => {
      totalFiles += parseInt(cb.dataset.count || 0, 10);
    });
    checkedBoxes.forEach((cb) => {
      includeFiles += parseInt(cb.dataset.count || 0, 10);
    });
    excludeFiles = totalFiles - includeFiles;

    els.catTotal.textContent = totalFiles;
    els.catInclude.textContent = includeFiles;
    els.catExclude.textContent = excludeFiles;
  }

  function getSelectedCatLabels() {
    const checkedBoxes = $$("#cat-category-list input[type=checkbox]:checked");
    return Array.from(checkedBoxes).map((cb) => cb.dataset.label);
  }

  function setCategoryControlsEnabled(enabled) {
    $$("#cat-category-list input[type=checkbox]").forEach((cb) => {
      cb.disabled = !enabled;
    });
    els.btnCatSelectAll.disabled = !enabled;
    els.btnCatDeselectAll.disabled = !enabled;
    if (!enabled) {
      els.catCategoryList.classList.add("disabled");
    } else {
      els.catCategoryList.classList.remove("disabled");
    }
  }

  async function handleCancelIndexing() {
    els.btnCancelIndex.disabled = true;
    els.btnCancelIndex.textContent = "취소 중...";
    try {
      await fetch("/api/admin/reindex/cancel", { method: "POST" });
    } catch {
      appendLog("[오류] 취소 요청 실패");
    }
  }

  function handleIndexingCancelled() {
    if (indexingES) {
      indexingES.close();
      indexingES = null;
    }
    els.progressBar.style.width = "0%";
    els.progressBar.classList.remove("done");
    els.progressSection.style.display = "none";
    els.indexingControls.style.display = "block";
    els.step4Nav.style.display = "flex";
    els.btnStartIndex.disabled = false;
    els.btnStartIndex.textContent = "인덱싱 시작";
    els.btnCancelIndex.disabled = false;
    els.btnCancelIndex.textContent = "취소";
    els.logArea.textContent = "";
    els.progressStatus.textContent = "준비 중...";
    setCategoryControlsEnabled(true);
  }

  async function handleStartIndexing() {
    els.btnStartIndex.disabled = true;
    els.btnStartIndex.innerHTML = '<span class="spinner"></span>저장 중...';
    setCategoryControlsEnabled(false);

    try {
      // 1. Save settings (LLM settings are already in .env from installer)
      const savePayload = {
        source_root: els.docPath.value.trim(),
        embedding_model: els.embedModel.value.trim(),
        reranker_model: els.rerankerModel.value.trim(),
        selected_categories: getSelectedCatLabels(),
      };

      const saveResp = await fetch("/api/setup/save", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(savePayload),
      });

      if (!saveResp.ok) {
        const detail = await saveResp.text();
        throw new Error(`설정 저장 실패: ${detail}`);
      }

      // 2. Start reindex
      const reindexResp = await fetch("/api/admin/reindex", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ full: true }),
      });

      if (!reindexResp.ok) {
        const detail = await reindexResp.text();
        throw new Error(`인덱싱 시작 실패: ${detail}`);
      }

      // 3. Show progress UI
      els.indexingControls.style.display = "none";
      els.progressSection.style.display = "block";
      els.step4Nav.style.display = "none";

      // 4. Connect SSE
      connectIndexSSE();

    } catch (err) {
      els.progressStatus.textContent = `오류: ${err.message}`;
      els.btnStartIndex.disabled = false;
      els.btnStartIndex.textContent = "인덱싱 시작";
      els.progressSection.style.display = "block";
    }
  }

  function connectIndexSSE() {
    if (indexingES) indexingES.close();

    const es = new EventSource("/api/admin/reindex/stream");
    indexingES = es;

    es.addEventListener("progress", (e) => {
      try {
        const data = JSON.parse(e.data);
        const step = data.step || "";
        const current = data.current || 0;
        const total = data.total || 0;
        const message = data.message || "";

        if (total > 0) {
          const pct = Math.round(current / total * 100);
          els.progressBar.style.width = pct + "%";
          els.progressStatus.textContent = `${step} (${current}/${total})`;
        } else if (message) {
          els.progressStatus.textContent = message;
        } else if (step) {
          els.progressStatus.textContent = step;
        }
      } catch {
        // ignore parse errors
      }
    });

    es.addEventListener("done", (e) => {
      es.close();
      indexingES = null;
      els.progressBar.style.width = "100%";
      els.progressBar.classList.add("done");

      let msg = "인덱싱이 완료되었습니다.";
      try {
        const data = JSON.parse(e.data);
        msg = data.message || msg;
      } catch {}
      els.progressStatus.textContent = msg;

      els.btnCancelIndex.style.display = "none";
      handleIndexingComplete();
    });

    es.addEventListener("error", (e) => {
      if (e.data) {
        try {
          const data = JSON.parse(e.data);
          const msg = data.message || "알 수 없는 오류";
          if (msg.includes("취소")) {
            handleIndexingCancelled();
            return;
          }
          els.progressStatus.textContent = `오류: ${msg}`;
        } catch {
          els.progressStatus.textContent = "SSE 연결 오류";
        }
      }
    });

    es.onerror = () => {
      if (es.readyState === EventSource.CLOSED) {
        if (!els.progressBar.classList.contains("done")) {
          els.progressStatus.textContent = "서버 연결이 끊어졌습니다.";
        }
      }
    };
  }

  async function handleIndexingComplete() {
    els.progressStatus.textContent = "파이프라인 재로드 중...";

    try {
      const resp = await fetch("/api/admin/reload", { method: "POST" });
      if (!resp.ok) {
        els.progressStatus.textContent = "파이프라인 재로드 실패. 서버를 재시작해주세요.";
      } else {
        els.progressStatus.textContent = "완료";
      }
    } catch {
      els.progressStatus.textContent = "파이프라인 재로드 요청 실패.";
    }

    els.completionMessage.style.display = "block";
  }

  function appendLog(text) {
    els.logArea.textContent += text + "\n";
    els.logArea.scrollTop = els.logArea.scrollHeight;
  }

  // ── Utility ────────────────────────────────────
  function formatSize(bytes) {
    if (bytes === 0) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
    const val = bytes / Math.pow(1024, i);
    return val.toFixed(i === 0 ? 0 : 1) + " " + units[i];
  }

  function escapeHtml(str) {
    const div = document.createElement("div");
    div.textContent = str;
    return div.innerHTML;
  }

  function escapeAttr(str) {
    return str.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/'/g, "&#39;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  // ── Boot ───────────────────────────────────────
  document.addEventListener("DOMContentLoaded", init);
})();
