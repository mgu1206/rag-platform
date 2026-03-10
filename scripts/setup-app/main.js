'use strict';

const { app, BrowserWindow, ipcMain } = require('electron');
const http = require('http');
const { spawn, execSync } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');

// ── Configuration ──────────────────────────────────────────────────────────────

const INSTALL_DIR = path.join(os.homedir(), 'rag-platform');
const SOURCE_DIR = app.isPackaged
  ? path.join(process.resourcesPath, 'app-source')
  : path.resolve(__dirname, '../..');

const STEP_LABELS = [
  '환경 확인',           // Step 0: Check python + node versions
  '파일 복사',           // Step 1: Copy src/web/scripts/config dirs + root files
  '가상환경 생성',       // Step 2: Create .venv, ensure pip works
  'GPU 감지 & PyTorch',  // Step 3: Detect GPU, install appropriate torch
  'Python 의존성',       // Step 4: pip install -r requirements.txt
  'npm 패키지',          // Step 5: npm install --omit=dev
  'OpenCode 인증',       // Step 6: Auth via temp .bat with start /wait
  'LLM 모델 설정',      // Step 7: Start opencode serve, fetch models, wait for user selection
  '트레이 앱 등록',      // Step 8: Rename uninstall.bat, run create_shortcuts.ps1, launch tray
];
const STEP_WEIGHTS = [3, 5, 8, 25, 20, 10, 7, 12, 3];
const TOTAL_WEIGHT = STEP_WEIGHTS.reduce((a, b) => a + b, 0);

const RAG_PORT = 7860;
const OC_PORT = 4096;

// ── Mode Detection ─────────────────────────────────────────────────────────────

function detectMode() {
  const args = process.argv.slice(2);
  // Explicit flags override auto-detection
  if (args.includes('--install')) return 'install';
  if (args.includes('--uninstall')) return 'uninstall';

  // Auto-detect via marker file written at end of successful install
  const marker = path.join(INSTALL_DIR, '.installed');
  return fs.existsSync(marker) ? 'installed' : 'fresh';
}

let mode = detectMode();

// ── State ──────────────────────────────────────────────────────────────────────

let win = null;
let stepStates = new Array(9).fill('pending');
let stepMessages = new Array(9).fill('');
let currentPercent = 0;
let lastStatus = '';
let cancelled = false;
let currentChild = null;
let llmConfigResolve = null;
let ocProc = null;

// ── Single Instance Lock ───────────────────────────────────────────────────────

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
}

app.on('second-instance', () => {
  if (win) {
    if (win.isMinimized()) win.restore();
    win.focus();
  }
});

// ── IPC Send Helper ────────────────────────────────────────────────────────────

function sendToRenderer(channel, data) {
  if (win && !win.isDestroyed()) {
    win.webContents.send(channel, data);
  }
}

// ── Install: Step/Progress/Status Helpers ──────────────────────────────────────

function sendStep(index, state, message) {
  stepStates[index] = state;
  if (message) stepMessages[index] = message;
  sendToRenderer('step', { index, state, message: message || '' });
}

function sendProgress(percent) {
  currentPercent = percent;
  sendToRenderer('progress', { percent });
}

function sendStatus(message) {
  lastStatus = message;
  sendToRenderer('status', { message });
}

// ── Helpers ────────────────────────────────────────────────────────────────────

const sleep = ms => new Promise(r => setTimeout(r, ms));

/**
 * Spawn a child process and return a promise that resolves with stdout on exit 0.
 * opts.onOutput is called with each meaningful output line for status display.
 */
function runCommand(exe, args, opts = {}) {
  return new Promise((resolve, reject) => {
    if (cancelled) return reject(new Error('취소됨'));
    const proc = spawn(exe, args, {
      cwd: opts.cwd || INSTALL_DIR,
      shell: opts.shell || false,
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    currentChild = proc;
    let stderr = '';
    let stdout = '';
    proc.stdout.on('data', d => {
      stdout += d.toString();
      if (opts.onOutput) {
        // Extract last meaningful line for status display
        const lines = d.toString().split('\n').filter(l => l.trim());
        if (lines.length > 0) opts.onOutput(lines[lines.length - 1].trim());
      }
    });
    proc.stderr.on('data', d => {
      stderr += d.toString();
      if (opts.onOutput) {
        const lines = d.toString().split('\n').filter(l => l.trim() && !l.trim().startsWith('[notice]'));
        if (lines.length > 0) opts.onOutput(lines[lines.length - 1].trim());
      }
    });
    proc.on('close', code => {
      currentChild = null;
      if (cancelled) reject(new Error('취소됨'));
      else if (code === 0) resolve(stdout);
      else {
        // Filter out pip [notice] lines to preserve actual error messages
        const errLines = stderr.split('\n').filter(l => !l.trim().startsWith('[notice]'));
        const errMsg = errLines.join('\n').trim().slice(0, 500) || `Exit code ${code}`;
        reject(new Error(errMsg));
      }
    });
    proc.on('error', e => { currentChild = null; reject(e); });
  });
}

/**
 * Simple HTTP GET request — used for fetching models from OpenCode API.
 */
function httpGet(url) {
  return new Promise((resolve, reject) => {
    const req = http.get(url, { timeout: 8000 }, res => {
      let data = '';
      res.on('data', d => { data += d; });
      res.on('end', () => resolve(data));
      res.on('error', reject);
    });
    req.on('error', reject);
    req.on('timeout', () => { req.destroy(); reject(new Error('Timeout')); });
  });
}

/**
 * Simple HTTP POST request — used for graceful shutdown.
 */
function httpPost(url, timeout) {
  timeout = timeout || 5000;
  return new Promise((resolve, reject) => {
    const u = new URL(url);
    const req = http.request({
      hostname: u.hostname,
      port: u.port,
      path: u.pathname,
      method: 'POST',
      timeout: timeout,
    }, res => {
      res.on('data', () => {});
      res.on('end', resolve);
    });
    req.on('error', reject);
    req.on('timeout', () => { req.destroy(); reject(new Error('timeout')); });
    req.end();
  });
}

/**
 * Recursively copy a directory.
 */
function copyDirSync(src, dest) {
  if (!fs.existsSync(src)) return;
  fs.mkdirSync(dest, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    const s = path.join(src, entry.name);
    const d = path.join(dest, entry.name);
    if (entry.isDirectory()) copyDirSync(s, d);
    else fs.copyFileSync(s, d);
  }
}

/**
 * Merge new variables into the .env file, preserving existing entries.
 */
function saveEnvFile(newVars) {
  const envPath = path.join(INSTALL_DIR, '.env');
  const existing = {};
  if (fs.existsSync(envPath)) {
    for (const line of fs.readFileSync(envPath, 'utf8').split('\n')) {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith('#') || !trimmed.includes('=')) continue;
      const eqIdx = trimmed.indexOf('=');
      const key = trimmed.slice(0, eqIdx).trim();
      const val = trimmed.slice(eqIdx + 1).trim();
      existing[key] = val;
    }
  }
  Object.assign(existing, newVars);
  const lines = ['# RAG 시스템 설정 (자동 생성)'];
  for (const [k, v] of Object.entries(existing)) {
    lines.push(`${k}=${v}`);
  }
  lines.push('');
  fs.writeFileSync(envPath, lines.join('\n'), 'utf8');
}

// ── Model Fetching ─────────────────────────────────────────────────────────────

/**
 * 3-tier model fetching from OpenCode API:
 * 1. /config/providers
 * 2. /provider (connected providers)
 * 3. /v1/models (OpenAI compatible fallback)
 */
async function fetchModels() {
  // 1st: /config/providers
  try {
    const raw = await httpGet('http://localhost:4096/config/providers');
    console.log('[fetchModels] /config/providers raw:', raw.slice(0, 500));
    const data = JSON.parse(raw);
    const models = extractFromProviders(data);
    console.log('[fetchModels] /config/providers extracted:', models.length, 'models');
    if (models.length > 0) return models;
  } catch (e) { console.log('[fetchModels] /config/providers error:', e.message); }
  // 2nd: /provider (connected providers)
  try {
    const raw = await httpGet('http://localhost:4096/provider');
    console.log('[fetchModels] /provider raw:', raw.slice(0, 500));
    const data = JSON.parse(raw);
    const models = extractFromProvider(data);
    console.log('[fetchModels] /provider extracted:', models.length, 'models');
    if (models.length > 0) return models;
  } catch (e) { console.log('[fetchModels] /provider error:', e.message); }
  // 3rd: /v1/models (OpenAI compatible fallback)
  try {
    const raw = await httpGet('http://localhost:4096/v1/models');
    console.log('[fetchModels] /v1/models raw:', raw.slice(0, 500));
    const data = JSON.parse(raw);
    return (data.data || []).map(m => ({ id: m.id, name: m.id }));
  } catch (e) { console.log('[fetchModels] /v1/models error:', e.message); }
  return [];
}

/**
 * Extract models from /config/providers response.
 * Handles both dict and array formats for providers and their models.
 */
function extractFromProviders(data) {
  const models = [];
  const seen = new Set();
  const providers = data.providers || {};

  // providers as dict: { providerID: { models: dict|array } }
  if (providers && typeof providers === 'object' && !Array.isArray(providers)) {
    for (const [provId, provInfo] of Object.entries(providers)) {
      if (!provInfo || typeof provInfo !== 'object') continue;
      const pm = provInfo.models || {};
      if (pm && typeof pm === 'object' && !Array.isArray(pm)) {
        // models is dict: { modelId: { name: "..." } }
        for (const [modelId, info] of Object.entries(pm)) {
          if (!seen.has(modelId)) {
            seen.add(modelId);
            const name = (info && typeof info === 'object') ? (info.name || modelId) : modelId;
            models.push({ id: modelId, name });
          }
        }
      } else if (Array.isArray(pm)) {
        for (const m of pm) {
          const mid = (typeof m === 'object') ? (m.id || m.modelID || '') : String(m);
          if (mid && !seen.has(mid)) {
            seen.add(mid);
            models.push({ id: mid, name: (typeof m === 'object') ? (m.name || mid) : mid });
          }
        }
      }
    }
  }
  // providers as array
  else if (Array.isArray(providers)) {
    for (const p of providers) {
      if (!p || typeof p !== 'object') continue;
      const pm = p.models || {};
      if (pm && typeof pm === 'object' && !Array.isArray(pm)) {
        // models is dict: { modelId: { name: "..." } }
        for (const [modelId, info] of Object.entries(pm)) {
          if (!seen.has(modelId)) {
            seen.add(modelId);
            const name = (info && typeof info === 'object') ? (info.name || modelId) : modelId;
            models.push({ id: modelId, name });
          }
        }
      } else if (Array.isArray(pm)) {
        for (const m of pm) {
          const mid = (typeof m === 'object') ? (m.id || m.modelID || '') : String(m);
          if (mid && !seen.has(mid)) {
            seen.add(mid);
            models.push({ id: mid, name: (typeof m === 'object') ? (m.name || mid) : mid });
          }
        }
      }
    }
  }

  // Also extract from default field
  const defaults = data.default || {};
  if (defaults && typeof defaults === 'object' && !Array.isArray(defaults)) {
    for (const [, modelId] of Object.entries(defaults)) {
      if (typeof modelId === 'string' && !seen.has(modelId)) {
        seen.add(modelId);
        models.push({ id: modelId, name: modelId });
      }
    }
  }
  return models;
}

/**
 * Extract models from /provider response.
 * Filters to connected providers only.
 */
function extractFromProvider(data) {
  const models = [];
  const seen = new Set();
  const connected = new Set(data.connected || []);
  for (const p of (data.all || [])) {
    if (!p || typeof p !== 'object') continue;
    const provId = p.id || '';
    if (connected.size > 0 && !connected.has(provId)) continue;
    const pm = p.models || {};
    if (pm && typeof pm === 'object' && !Array.isArray(pm)) {
      for (const [modelId, info] of Object.entries(pm)) {
        if (!seen.has(modelId)) {
          seen.add(modelId);
          const name = (info && typeof info === 'object') ? (info.name || modelId) : modelId;
          models.push({ id: modelId, name });
        }
      }
    } else if (Array.isArray(pm)) {
      for (const m of pm) {
        const mid = (typeof m === 'object') ? (m.id || m.modelID || '') : String(m);
        if (mid && !seen.has(mid)) {
          seen.add(mid);
          models.push({ id: mid, name: (typeof m === 'object') ? (m.name || mid) : mid });
        }
      }
    }
  }
  return models;
}

// ── Pre-install Cleanup ────────────────────────────────────────────────────────

/**
 * Kill running RAG server, tray app, and OpenCode server before install.
 */
function killExistingProcesses() {
  // 1. Graceful RAG server shutdown
  try {
    const req = http.request({ hostname: '127.0.0.1', port: RAG_PORT, path: '/api/admin/shutdown', method: 'POST', timeout: 3000 });
    req.on('error', () => {});
    req.end();
  } catch {}

  // 2. Kill port 7860 (RAG server)
  killPort(RAG_PORT);

  // 3. Kill port 4096 (OpenCode server)
  killPort(OC_PORT);

  // 4. Kill ALL pythonw.exe and python.exe from rag-platform venv via PowerShell
  //    (wmic is deprecated/removed on Windows 11)
  try {
    const psCmd = `
      Get-CimInstance Win32_Process | Where-Object {
        ($_.Name -eq 'pythonw.exe' -or $_.Name -eq 'python.exe') -and
        $_.ExecutablePath -and $_.ExecutablePath -like '*rag-platform*'
      } | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
      }
    `.replace(/\n/g, ' ');
    execSync(`powershell -NoProfile -Command "${psCmd}"`, {
      encoding: 'utf8', timeout: 10000, windowsHide: true
    });
  } catch {}

  // 5. Wait for file handles to be released
  try {
    execSync('ping -n 3 127.0.0.1 >nul', { windowsHide: true });
  } catch {}
}

/**
 * Kill all processes listening on the given port.
 */
function killPort(port) {
  try {
    const result = execSync(
      `netstat -ano | findstr LISTENING | findstr :${port}`,
      { encoding: 'utf8', windowsHide: true }
    );
    for (const line of result.trim().split('\n')) {
      const parts = line.trim().split(/\s+/);
      const pid = parts[parts.length - 1];
      if (/^\d+$/.test(pid) && parseInt(pid) > 0) {
        try { execSync(`taskkill /F /PID ${pid}`, { windowsHide: true }); } catch {}
      }
    }
  } catch {}
}

// ── Install Flow (9 Steps) ─────────────────────────────────────────────────────

async function runInstall() {
  let doneWeight = 0;

  async function step(index, fn) {
    if (cancelled) throw new Error('취소됨');
    sendStep(index, 'running');
    try {
      const msg = await fn();
      sendStep(index, 'done', msg || '');
    } catch (e) {
      sendStep(index, 'failed', e.message);
      sendToRenderer('error', { message: `[오류] ${e.message}`, step: index });
      throw e;
    }
    doneWeight += STEP_WEIGHTS[index];
    sendProgress(Math.round((doneWeight / TOTAL_WEIGHT) * 100));
  }

  try {
    // Pre-install: kill running server, tray, OpenCode
    sendStatus('기존 프로세스 종료 중...');
    killExistingProcesses();

    // Step 0: Check environment
    await step(0, async () => {
      let pyVer, nodeVer;
      try {
        pyVer = execSync('python --version 2>&1', { encoding: 'utf8' }).trim();
      } catch {
        throw new Error('Python이 설치되어 있지 않습니다.');
      }
      try {
        nodeVer = execSync('node --version 2>&1', { encoding: 'utf8' }).trim();
      } catch {
        throw new Error('Node.js가 설치되어 있지 않습니다.');
      }
      sendStatus(`${pyVer}, Node.js ${nodeVer}`);
      return `${pyVer}, Node.js ${nodeVer}`;
    });

    // Step 1: Copy files
    await step(1, async () => {
      fs.mkdirSync(INSTALL_DIR, { recursive: true });
      sendStatus('파일 복사 중...');
      for (const dir of ['src', 'web', 'scripts', 'config']) {
        copyDirSync(path.join(SOURCE_DIR, dir), path.join(INSTALL_DIR, dir));
      }
      for (const f of [
        'requirements.txt', 'package.json', 'run_web.py',
        '.gitignore', '.ragignore', 'CLAUDE.md', 'README.md', 'uninstall.bat'
      ]) {
        const src = path.join(SOURCE_DIR, f);
        if (fs.existsSync(src)) {
          fs.copyFileSync(src, path.join(INSTALL_DIR, f));
        }
      }
      const envSrc = path.join(SOURCE_DIR, '.env');
      if (fs.existsSync(envSrc)) {
        fs.copyFileSync(envSrc, path.join(INSTALL_DIR, '.env'));
      }
      return `${INSTALL_DIR}`;
    });

    // Step 2: Create venv
    await step(2, async () => {
      const venvPath = path.join(INSTALL_DIR, '.venv');
      const venvPython = path.join(venvPath, 'Scripts', 'python.exe');
      const venvPip = path.join(venvPath, 'Scripts', 'pip.exe');
      if (fs.existsSync(venvPython) && fs.existsSync(venvPip)) {
        // pip가 정상 동작하는지 확인
        try {
          execSync(`"${venvPip}" --version`, { encoding: 'utf8', timeout: 10000 });
          sendStatus('가상환경 이미 존재');
          return '이미 존재';
        } catch {
          sendStatus('pip 손상 감지 — 복구 중...');
        }
      }
      if (!fs.existsSync(venvPython)) {
        sendStatus('가상환경 생성 중...');
        await runCommand('python', ['-m', 'venv', venvPath]);
      }
      // pip 확실히 설치/복구
      sendStatus('pip 설치 확인 중...');
      await runCommand(venvPython, ['-m', 'ensurepip', '--upgrade']);
      await runCommand(venvPython, ['-m', 'pip', 'install', '--upgrade', 'pip']);
      return '생성 완료';
    });

    // Step 3: GPU detection & PyTorch
    await step(3, async () => {
      let gpuType = 'cpu';
      let gpuInfo = '';
      try {
        gpuInfo = execSync(
          'nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits 2>&1',
          { encoding: 'utf8' }
        ).trim();
        gpuType = 'cuda';
      } catch {}
      if (gpuType === 'cpu') {
        try {
          const wmic = execSync('wmic path win32_videocontroller get name 2>&1', { encoding: 'utf8' });
          if (/radeon/i.test(wmic)) {
            gpuType = 'directml';
            gpuInfo = 'AMD Radeon';
          }
        } catch {}
      }

      const pip = path.join(INSTALL_DIR, '.venv', 'Scripts', 'pip.exe');
      const pipStatus = line => sendStatus(line.slice(0, 80));
      switch (gpuType) {
        case 'cuda':
          sendStatus(`NVIDIA GPU: ${gpuInfo} — PyTorch + CUDA 설치 중...`);
          await runCommand(pip, [
            'install', 'torch',
            '--extra-index-url', 'https://download.pytorch.org/whl/cu128'
          ], { onOutput: pipStatus });
          return `NVIDIA GPU: ${gpuInfo}`;
        case 'directml':
          sendStatus(`AMD GPU: ${gpuInfo} — PyTorch + DirectML 설치 중...`);
          await runCommand(pip, ['install', 'torch', 'torch-directml'], { onOutput: pipStatus });
          return `AMD GPU: ${gpuInfo}`;
        default:
          sendStatus('GPU 미감지 — CPU 모드 PyTorch 설치 중...');
          await runCommand(pip, ['install', 'torch'], { onOutput: pipStatus });
          return 'CPU 모드';
      }
    });

    // Step 4: Python dependencies
    await step(4, async () => {
      sendStatus('Python 의존성 설치 중...');
      const pip = path.join(INSTALL_DIR, '.venv', 'Scripts', 'pip.exe');
      const reqFile = path.join(INSTALL_DIR, 'requirements.txt');
      if (!fs.existsSync(reqFile)) {
        throw new Error(`requirements.txt 파일을 찾을 수 없습니다: ${reqFile}`);
      }
      await runCommand(pip, ['install', '-r', reqFile], {
        onOutput: line => sendStatus(line.slice(0, 80))
      });
      return '설치 완료';
    });

    // Step 5: npm packages (OpenCode LLM server)
    await step(5, async () => {
      sendStatus('npm 패키지 설치 중...');
      await runCommand('npm', ['install', '--omit=dev'], {
        cwd: INSTALL_DIR, shell: true,
        onOutput: line => sendStatus(line.slice(0, 80))
      });
      // Verify electron was installed
      const electronExe = path.join(INSTALL_DIR, 'node_modules', 'electron', 'dist', 'electron.exe');
      if (!fs.existsSync(electronExe)) {
        throw new Error('electron 설치 실패 — node_modules/electron/dist/electron.exe 없음');
      }
      return '설치 완료';
    });

    // Step 6: OpenCode auth
    await step(6, async () => {
      const appData = process.env.APPDATA || path.join(os.homedir(), 'AppData', 'Roaming');
      const authFile = path.join(appData, 'opencode', 'auth.json');
      if (fs.existsSync(authFile) && fs.statSync(authFile).size > 2) {
        sendStatus('이미 인증됨');
        return '이미 인증됨';
      }
      sendStatus('별도 창에서 인증을 완료하세요...');
      // Auth is an interactive TUI — must run in a visible console window
      const authBat = path.join(os.tmpdir(), 'rag_auth.bat');
      fs.writeFileSync(authBat,
        `@echo off\r\nchcp 65001 >nul\r\ntitle OpenCode 인증\r\ncd /d "${INSTALL_DIR}"\r\nnpx opencode auth login\r\n`
      );
      execSync(`start /wait "" "${authBat}"`, { stdio: 'ignore', shell: true });
      try { fs.unlinkSync(authBat); } catch {}
      const authDir = path.join(appData, 'opencode');
      fs.mkdirSync(authDir, { recursive: true });
      const srcAuth = path.join(authDir, 'antigravity-accounts.json');
      if (fs.existsSync(srcAuth)) {
        fs.copyFileSync(srcAuth, authFile);
      }
      return '인증 완료';
    });

    // Step 7: LLM model configuration (interactive)
    await step(7, async () => {
      sendStatus('OpenCode 서버 시작 중...');
      ocProc = spawn('cmd', ['/c', 'npx', 'opencode', 'serve'], {
        cwd: INSTALL_DIR, stdio: 'ignore', windowsHide: true
      });

      // Wait for health check on port 4096
      let healthy = false;
      for (let i = 0; i < 30; i++) {
        if (cancelled) throw new Error('취소됨');
        try {
          const resp = await httpGet('http://localhost:4096/global/health');
          if (JSON.parse(resp).healthy) { healthy = true; break; }
        } catch {}
        await sleep(1000);
      }
      if (!healthy) {
        try { ocProc.kill(); } catch {}
        throw new Error('OpenCode 서버 시작 실패 (30초 타임아웃)');
      }

      sendStatus('LLM 모델 목록 조회 중...');
      const models = await fetchModels();
      if (models.length === 0) {
        try { ocProc.kill(); } catch {}
        throw new Error('사용 가능한 모델이 없습니다. 인증을 확인하세요.');
      }

      // Send models to renderer and wait for user selection
      sendToRenderer('llm-config', { models });
      sendStatus('모델을 선택하세요...');

      const llmConfig = await new Promise(resolve => { llmConfigResolve = resolve; });
      if (cancelled) throw new Error('취소됨');

      // Save selected models to .env
      saveEnvFile({
        LLM_BASE_URL: 'http://localhost:4096',
        LLM_MODEL: llmConfig.query,
        CLASSIFY_LLM_MODEL: llmConfig.classify,
        QUERY_DECOMP_MODEL: llmConfig.decomp,
      });

      try { ocProc.kill(); } catch {}
      ocProc = null;
      return '모델 설정 완료';
    });

    // Step 8: Register tray app
    await step(8, async () => {
      // Move uninstall.bat -> _uninstall.bat
      const uninstSrc = path.join(INSTALL_DIR, 'uninstall.bat');
      const uninstDst = path.join(INSTALL_DIR, '_uninstall.bat');
      if (fs.existsSync(uninstSrc)) {
        fs.renameSync(uninstSrc, uninstDst);
      }

      // Run create_shortcuts.ps1
      const ps1 = path.join(INSTALL_DIR, 'scripts', 'create_shortcuts.ps1');
      if (fs.existsSync(ps1)) {
        sendStatus('바로가기 생성 중...');
        await runCommand('powershell', [
          '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ps1, INSTALL_DIR
        ]);
      }

      // Start tray app
      const electronExe = path.join(INSTALL_DIR, 'node_modules', 'electron', 'dist', 'electron.exe');
      const electronApp = path.join(INSTALL_DIR, 'scripts', 'electron');
      if (fs.existsSync(electronExe)) {
        sendStatus('트레이 앱 시작 중...');
        spawn(electronExe, [electronApp, '--tray', '--autostart'], {
          detached: true, stdio: 'ignore', cwd: INSTALL_DIR
        }).unref();
      } else {
        sendStatus('electron.exe 없음 — 트레이 앱 건너뜀');
        console.log('[step8] electron.exe not found at:', electronExe);
      }
      return fs.existsSync(electronExe) ? '등록 완료' : 'electron.exe 없음';
    });

    // Write install marker
    fs.writeFileSync(path.join(INSTALL_DIR, '.installed'), new Date().toISOString(), 'utf8');

    // Done
    sendToRenderer('complete', { message: '설치가 완료되었습니다!' });
    setTimeout(() => app.quit(), 5000);
  } catch (e) {
    // Clean up OpenCode process if still running
    if (ocProc) { try { ocProc.kill(); } catch {} }
    if (!cancelled) {
      sendToRenderer('error', { message: `설치 실패: ${e.message}` });
    }
  }
}

// ── Uninstall Flow (4 Steps) ───────────────────────────────────────────────────

async function runUninstall() {
  // Remove marker immediately so re-launch shows install mode
  const marker = path.join(INSTALL_DIR, '.installed');
  try { fs.unlinkSync(marker); } catch {}

  const steps = [
    { label: '서버 종료', fn: uninstallStopServer },
    { label: '시작프로그램 해제', fn: uninstallRemoveStartup },
    { label: '바로가기 제거', fn: uninstallRemoveShortcuts },
    { label: '설치 폴더 삭제', fn: uninstallRemoveFolder },
  ];

  for (let i = 0; i < steps.length; i++) {
    const pct = Math.round((i / steps.length) * 100);
    sendToRenderer('uninstall-step', { index: i, status: 'running' });
    sendToRenderer('uninstall-progress', { percent: pct });

    try {
      await steps[i].fn();
      sendToRenderer('uninstall-step', { index: i, status: 'done' });
    } catch (err) {
      sendToRenderer('uninstall-step', { index: i, status: 'failed' });
      // Continue with best-effort uninstall
    }
  }

  sendToRenderer('uninstall-progress', { percent: 100 });
  sendToRenderer('uninstall-complete', { message: '삭제가 완료되었습니다.' });
  setTimeout(() => app.quit(), 3000);
}

/**
 * Step 0: Stop servers — graceful shutdown, kill ports, kill python processes.
 */
async function uninstallStopServer() {
  // Graceful shutdown via API
  try {
    await httpPost('http://localhost:' + RAG_PORT + '/api/admin/shutdown');
  } catch {}

  await sleep(2000);

  // Kill ports
  killPort(RAG_PORT);
  killPort(OC_PORT);

  // Kill ALL processes running from inside the rag-platform install dir
  // (python, pythonw, electron, node, etc.)
  try {
    const escapedDir = INSTALL_DIR.replace(/\\/g, '\\\\');
    const psCmd = [
      'Get-CimInstance Win32_Process',
      '| Where-Object { $_.ExecutablePath -and $_.ExecutablePath -like \'' + escapedDir + '*\' }',
      '| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }',
    ].join(' ');
    execSync('powershell -NoProfile -Command "' + psCmd + '"', {
      windowsHide: true, timeout: 15000
    });
  } catch {}

  // Wait for file handles to be released
  await sleep(2000);
}

/**
 * Step 1: Remove startup entry.
 */
async function uninstallRemoveStartup() {
  const appData = process.env.APPDATA || path.join(os.homedir(), 'AppData', 'Roaming');
  const startupBat = path.join(
    appData,
    'Microsoft', 'Windows', 'Start Menu', 'Programs', 'Startup',
    'RAG Platform.bat'
  );
  if (fs.existsSync(startupBat)) {
    fs.unlinkSync(startupBat);
  }
}

/**
 * Step 2: Remove desktop shortcuts.
 */
async function uninstallRemoveShortcuts() {
  const desktop = path.join(os.homedir(), 'Desktop');
  const names = [
    'RAG Platform.bat',
    'RAG Platform Uninstall.bat',
    'RAG Platform.lnk',
    'RAG Platform Uninstall.lnk',
  ];
  for (const name of names) {
    const p = path.join(desktop, name);
    if (fs.existsSync(p)) {
      try { fs.unlinkSync(p); } catch {}
    }
  }
}

/**
 * Step 3: Delete install folder.
 * Try direct deletion first; if locked files remain, fall back to a
 * detached bat that waits and retries with rd /s /q.
 */
async function uninstallRemoveFolder() {
  if (!fs.existsSync(INSTALL_DIR)) return;

  // Attempt 1: direct delete
  try {
    fs.rmSync(INSTALL_DIR, { recursive: true, force: true });
    if (!fs.existsSync(INSTALL_DIR)) return;
  } catch {}

  // Attempt 2: wait for handles, retry
  await sleep(2000);
  try {
    fs.rmSync(INSTALL_DIR, { recursive: true, force: true });
    if (!fs.existsSync(INSTALL_DIR)) return;
  } catch {}

  // Attempt 3: detached bat fallback (survives app exit)
  const cleanupBat = path.join(os.tmpdir(), 'rag_cleanup.bat');
  const batContent = '@echo off\r\ntimeout /t 3 /nobreak >nul\r\nrd /s /q "' + INSTALL_DIR + '"\r\ndel "%~f0"\r\n';
  fs.writeFileSync(cleanupBat, batContent);
  spawn('cmd', ['/c', cleanupBat], {
    detached: true, stdio: 'ignore', windowsHide: true
  }).unref();
}

// ── IPC Handlers ───────────────────────────────────────────────────────────────

ipcMain.handle('get-mode', () => mode);

ipcMain.handle('set-mode', (_event, newMode) => {
  mode = newMode;
  if (win && !win.isDestroyed()) {
    const isInstall = (newMode === 'install');
    win.setSize(isInstall ? 700 : 500, isInstall ? 600 : 550);
    win.center();
  }
});

ipcMain.handle('start-install', () => {
  // Resize window for install progress view
  if (win && !win.isDestroyed()) {
    win.setSize(700, 780);
    win.center();
  }
  return runInstall();
});

ipcMain.handle('start-reinstall', async () => {
  // Resize window for progress view
  if (win && !win.isDestroyed()) {
    win.setSize(700, 780);
    win.center();
  }
  // Silent uninstall (no UI events for uninstall steps)
  const marker = path.join(INSTALL_DIR, '.installed');
  try { fs.unlinkSync(marker); } catch {}
  try { await uninstallStopServer(); } catch {}
  try { await uninstallRemoveStartup(); } catch {}
  try { await uninstallRemoveShortcuts(); } catch {}
  try {
    if (fs.existsSync(INSTALL_DIR)) {
      fs.rmSync(INSTALL_DIR, { recursive: true, force: true });
    }
  } catch {}
  // Wait for cleanup
  await sleep(1000);
  // Now run install
  return runInstall();
});

ipcMain.handle('cancel-install', () => {
  cancelled = true;
  if (currentChild) { try { currentChild.kill(); } catch {} }
  if (ocProc) { try { ocProc.kill(); } catch {} }
  if (llmConfigResolve) {
    llmConfigResolve({ classify: '', decomp: '', query: '' });
    llmConfigResolve = null;
  }
});

ipcMain.handle('submit-llm-config', (_event, config) => {
  if (llmConfigResolve) {
    llmConfigResolve(config);
    llmConfigResolve = null;
  }
});

ipcMain.handle('refresh-models', async () => {
  try {
    const models = await fetchModels();
    sendToRenderer('llm-config', { models });
    return { ok: true };
  } catch (e) {
    return { error: e.message };
  }
});

let uninstallRunning = false;
ipcMain.handle('start-uninstall', async () => {
  if (uninstallRunning) return;
  uninstallRunning = true;
  try {
    await runUninstall();
  } catch (err) {
    sendToRenderer('uninstall-error', { message: err.message || String(err) });
  }
});

ipcMain.handle('cancel-uninstall', () => {
  app.quit();
});

ipcMain.handle('close-window', () => {
  app.quit();
});

// ── Window Creation ────────────────────────────────────────────────────────────

function createWindow() {
  win = new BrowserWindow({
    width: 500,
    height: 550,
    resizable: false,
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  win.loadFile(path.join(__dirname, 'index.html'));

  win.on('closed', () => {
    win = null;
    // If install/uninstall is not running, just quit
    app.quit();
  });
}

// ── App Lifecycle ──────────────────────────────────────────────────────────────

app.whenReady().then(() => {
  createWindow();
});

// Graceful cleanup on quit
app.on('before-quit', () => {
  if (ocProc) { try { ocProc.kill(); } catch {} }
  if (currentChild) { try { currentChild.kill(); } catch {} }
});
