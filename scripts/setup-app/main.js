'use strict';

const { app, BrowserWindow, ipcMain } = require('electron');
const http = require('http');
const { spawn, execSync } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');

// ── Configuration ──────────────────────────────────────────────────────────────

const https = require('https');

const INSTALL_DIR = path.join(os.homedir(), 'rag-platform');
const SOURCE_DIR = app.isPackaged
  ? path.join(process.resourcesPath, 'app-source')
  : path.resolve(__dirname, '../..');

const BUNDLE_DIR = app.isPackaged
  ? path.join(process.resourcesPath, 'bundle')
  : path.join(__dirname, 'bundle');

// ── Python Installer ────────────────────────────────────────────────────────
const PYTHON_VERSION = '3.13.2';
const PYTHON_MAJOR_MINOR = '313';
const PYTHON_INSTALLER_NAME = `python-${PYTHON_VERSION}-amd64.exe`;
const PYTHON_DOWNLOAD_URL = `https://www.python.org/ftp/python/${PYTHON_VERSION}/${PYTHON_INSTALLER_NAME}`;
const PYTHON_TARGET_DIR = path.join(
  process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local'),
  'Programs', 'Python', `Python${PYTHON_MAJOR_MINOR}`
);

// ── Node.js Installer ──────────────────────────────────────────────────────
const NODE_VERSION = '22.14.0';
const NODE_INSTALLER_NAME = `node-v${NODE_VERSION}-x64.msi`;
const NODE_DOWNLOAD_URL = `https://nodejs.org/dist/v${NODE_VERSION}/${NODE_INSTALLER_NAME}`;

const STEP_LABELS = [
  '환경 확인 & 설치',    // Step 0: Check python/node, install if missing
  '파일 복사',           // Step 1: Copy src/web/scripts/config dirs + root files
  '가상환경 생성',       // Step 2: Create .venv, ensure pip works
  'GPU 감지 & PyTorch',  // Step 3: Detect GPU, install appropriate torch
  'Python 의존성',       // Step 4: pip install -r requirements.txt
  'npm 패키지',          // Step 5: npm install --omit=dev
  'OpenCode 인증',       // Step 6: Auth via temp .bat with start /wait
  'LLM 모델 설정',      // Step 7: Start opencode serve, fetch models, wait for user selection
  '트레이 앱 & 서버 시작', // Step 8: Register tray, start servers, wait for ready
];
const STEP_WEIGHTS = [10, 5, 8, 25, 20, 10, 7, 12, 8];
const TOTAL_WEIGHT = STEP_WEIGHTS.reduce((a, b) => a + b, 0);

const RAG_PORT = 7860;
const OC_PORT = 4096;

console.log(`[mode] BUNDLE_DIR: ${BUNDLE_DIR}`);
console.log(`[mode] Offline bundle: ${hasOfflineBundle() ? 'YES' : 'NO'}`);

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

function isPortOpen(port) {
  const net = require('net');
  return new Promise(resolve => {
    const sock = new net.Socket();
    sock.setTimeout(1000);
    sock.once('connect', () => { sock.destroy(); resolve(true); });
    sock.once('error', () => resolve(false));
    sock.once('timeout', () => { sock.destroy(); resolve(false); });
    sock.connect(port, '127.0.0.1');
  });
}

function hasOfflineBundle() {
  return fs.existsSync(path.join(BUNDLE_DIR, 'wheels'))
      && fs.existsSync(path.join(BUNDLE_DIR, 'node_modules'));
}
const OFFLINE = hasOfflineBundle();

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

// ── Python Installer ──────────────────────────────────────────────────────────

/**
 * Download a file via HTTPS with redirect following.
 * onProgress(percent) is called periodically.
 */
function downloadFile(url, destPath, onProgress) {
  return new Promise((resolve, reject) => {
    const doRequest = (reqUrl) => {
      const mod = reqUrl.startsWith('https') ? https : http;
      mod.get(reqUrl, { timeout: 30000 }, (res) => {
        if (res.statusCode >= 300 && res.statusCode < 400 && res.headers.location) {
          doRequest(res.headers.location);
          return;
        }
        if (res.statusCode !== 200) {
          reject(new Error(`다운로드 실패: HTTP ${res.statusCode}`));
          return;
        }
        const total = parseInt(res.headers['content-length'], 10) || 0;
        let downloaded = 0;
        const file = fs.createWriteStream(destPath);
        res.on('data', (chunk) => {
          downloaded += chunk.length;
          if (onProgress && total > 0) {
            onProgress(Math.round((downloaded / total) * 100));
          }
        });
        res.pipe(file);
        file.on('finish', () => file.close(resolve));
        file.on('error', (err) => { fs.unlink(destPath, () => {}); reject(err); });
        res.on('error', (err) => { fs.unlink(destPath, () => {}); reject(err); });
      }).on('error', reject);
    };
    doRequest(url);
  });
}

/**
 * Install Python silently using the official Windows installer.
 * Returns the path to python.exe.
 */
async function installPython(onStatus) {
  // 1. Find or download the installer
  let installerPath = '';

  // Check bundled installer first
  const bundledInstaller = path.join(BUNDLE_DIR, 'python-installer', PYTHON_INSTALLER_NAME);
  if (fs.existsSync(bundledInstaller)) {
    installerPath = bundledInstaller;
    onStatus('번들된 Python 설치 프로그램 사용');
  } else {
    // Download from python.org
    installerPath = path.join(os.tmpdir(), PYTHON_INSTALLER_NAME);
    onStatus('Python 설치 프로그램 다운로드 중...');
    await downloadFile(PYTHON_DOWNLOAD_URL, installerPath, (pct) => {
      onStatus(`Python 다운로드 중... ${pct}%`);
    });
  }

  // 2. Run installer silently (with timeout)
  onStatus('Python 설치 중... (1~2분 소요)');
  const installArgs = [
    '/passive',               // progress bar only, no user interaction
    'InstallAllUsers=0',
    'PrependPath=1',
    `TargetDir=${PYTHON_TARGET_DIR}`,
    'Include_launcher=0',
    'Include_test=0',
    'Include_doc=0',
  ];
  await new Promise((resolve, reject) => {
    if (cancelled) return reject(new Error('취소됨'));
    const proc = spawn(installerPath, installArgs, {
      cwd: os.tmpdir(),
      shell: false,
      windowsHide: false,     // let the progress window show
      stdio: 'ignore',
    });
    currentChild = proc;

    // 5-minute timeout — installer shouldn't take longer
    const timer = setTimeout(() => {
      try { proc.kill(); } catch {}
      reject(new Error('Python 설치 타임아웃 (5분 초과). 수동으로 python.org에서 설치해 주세요.'));
    }, 5 * 60 * 1000);

    proc.on('close', (code) => {
      clearTimeout(timer);
      currentChild = null;
      if (cancelled) reject(new Error('취소됨'));
      else if (code === 0) resolve();
      else reject(new Error(`Python 설치 실패 (exit code ${code}). 수동으로 python.org에서 설치해 주세요.`));
    });
    proc.on('error', (e) => {
      clearTimeout(timer);
      currentChild = null;
      reject(e);
    });
  });

  // 3. Cleanup temp installer
  if (installerPath !== bundledInstaller) {
    try { fs.unlinkSync(installerPath); } catch {}
  }

  // 4. Verify installation
  const pythonExe = path.join(PYTHON_TARGET_DIR, 'python.exe');
  if (!fs.existsSync(pythonExe)) {
    throw new Error(`Python 설치 실패 — ${pythonExe} 를 찾을 수 없습니다. 수동으로 python.org에서 설치해 주세요.`);
  }

  onStatus(`Python ${PYTHON_VERSION} 설치 완료`);
  return pythonExe;
}

/**
 * Install Node.js silently using the official MSI installer.
 */
async function installNode(onStatus) {
  // 1. Find or download the installer
  let installerPath = '';

  const bundledInstaller = path.join(BUNDLE_DIR, 'node-installer', NODE_INSTALLER_NAME);
  if (fs.existsSync(bundledInstaller)) {
    installerPath = bundledInstaller;
    onStatus('번들된 Node.js 설치 프로그램 사용');
  } else {
    installerPath = path.join(os.tmpdir(), NODE_INSTALLER_NAME);
    onStatus('Node.js 설치 프로그램 다운로드 중...');
    await downloadFile(NODE_DOWNLOAD_URL, installerPath, (pct) => {
      onStatus(`Node.js 다운로드 중... ${pct}%`);
    });
  }

  // 2. Run MSI installer silently
  onStatus('Node.js 설치 중... (1~2분 소요)');
  await new Promise((resolve, reject) => {
    if (cancelled) return reject(new Error('취소됨'));
    const proc = spawn('msiexec', ['/i', installerPath, '/passive', '/norestart'], {
      cwd: os.tmpdir(),
      shell: false,
      windowsHide: false,
      stdio: 'ignore',
    });
    currentChild = proc;

    const timer = setTimeout(() => {
      try { proc.kill(); } catch {}
      reject(new Error('Node.js 설치 타임아웃 (5분 초과). 수동으로 nodejs.org에서 설치해 주세요.'));
    }, 5 * 60 * 1000);

    proc.on('close', (code) => {
      clearTimeout(timer);
      currentChild = null;
      if (cancelled) reject(new Error('취소됨'));
      else if (code === 0) resolve();
      else reject(new Error(`Node.js 설치 실패 (exit code ${code}). 수동으로 nodejs.org에서 설치해 주세요.`));
    });
    proc.on('error', (e) => {
      clearTimeout(timer);
      currentChild = null;
      reject(e);
    });
  });

  // 3. Cleanup temp installer
  if (installerPath !== bundledInstaller) {
    try { fs.unlinkSync(installerPath); } catch {}
  }

  // 4. Verify — refresh PATH from registry since current process doesn't see new PATH
  const nodePath = findNodeAfterInstall();
  if (!nodePath) {
    throw new Error('Node.js 설치 실패 — node.exe를 찾을 수 없습니다. 수동으로 nodejs.org에서 설치해 주세요.');
  }

  onStatus(`Node.js ${NODE_VERSION} 설치 완료`);
  return nodePath;
}

/**
 * After MSI install, node is in Program Files but not in current process PATH.
 * Search common locations to find node.exe.
 */
function findNodeAfterInstall() {
  // Try current PATH first (in case it's already there)
  try {
    const p = execSync('where node 2>nul', { encoding: 'utf8' }).trim().split('\n')[0].trim();
    if (p && fs.existsSync(p)) return path.dirname(p);
  } catch {}

  // Check standard install locations
  const candidates = [
    path.join(process.env.ProgramFiles || 'C:\\Program Files', 'nodejs'),
    path.join(process.env['ProgramFiles(x86)'] || 'C:\\Program Files (x86)', 'nodejs'),
  ];
  for (const dir of candidates) {
    if (fs.existsSync(path.join(dir, 'node.exe'))) return dir;
  }
  return null;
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

  // 4. Kill ALL processes from rag-platform install directory via PowerShell
  //    (python, pythonw, electron, node, opencode, etc.)
  //    Exclude the current process (setup app) and its children
  try {
    const myPid = process.pid;
    const escapedInstallDir = INSTALL_DIR.replace(/\\/g, '\\\\');
    const psCmd = `
      Get-CimInstance Win32_Process | Where-Object {
        $_.ProcessId -ne ${myPid} -and $_.ParentProcessId -ne ${myPid} -and (
          ($_.ExecutablePath -and $_.ExecutablePath -like '${escapedInstallDir}*') -or
          ($_.CommandLine -and $_.CommandLine -like '*${escapedInstallDir}*')
        )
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
    execSync('ping -n 5 127.0.0.1 >nul', { windowsHide: true });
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

    // Resolved python command — updated by Step 0
    let pythonCmd = 'python';

    // Step 0: Check environment — install Python if missing
    await step(0, async () => {
      let pyVer, nodeVer;

      // Try 'python' first, then 'py -3' as fallback (handles Windows Store alias issues)
      const candidates = ['python', 'py -3', 'python3'];
      let found = false;
      for (const cmd of candidates) {
        try {
          pyVer = execSync(`${cmd} --version 2>&1`, { encoding: 'utf8' }).trim();
          // Verify it's real Python (not Windows Store redirect)
          const realPath = execSync(
            `${cmd} -c "import sys; print(sys.executable)" 2>&1`,
            { encoding: 'utf8' }
          ).trim();
          if (realPath.toLowerCase().includes('windowsapps')) continue;
          pythonCmd = cmd;
          found = true;
          break;
        } catch { /* try next */ }
      }

      // Auto-install Python if not found
      if (!found) {
        sendStatus('Python이 감지되지 않음 — 자동 설치 시작...');
        const pythonExe = await installPython((msg) => sendStatus(msg));
        pythonCmd = pythonExe;
        pyVer = execSync(`"${pythonExe}" --version 2>&1`, { encoding: 'utf8' }).trim();
      }

      try {
        nodeVer = execSync('node --version 2>&1', { encoding: 'utf8' }).trim();
      } catch {
        if (OFFLINE) {
          nodeVer = '(오프라인 — 불필요)';
        } else {
          sendStatus('Node.js가 감지되지 않음 — 자동 설치 시작...');
          const nodeDir = await installNode((msg) => sendStatus(msg));
          // Add to current process PATH so subsequent spawn calls can find node/npm
          process.env.PATH = nodeDir + ';' + process.env.PATH;
          nodeVer = execSync(`"${path.join(nodeDir, 'node.exe')}" --version 2>&1`, { encoding: 'utf8' }).trim();
        }
      }
      sendStatus(`${pyVer}, Node.js ${nodeVer}${OFFLINE ? ' [오프라인]' : ''}`);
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
      // electron-builder excludes package.json from extraResources — ensure tray app entry point exists
      const trayPkg = path.join(INSTALL_DIR, 'scripts', 'electron', 'package.json');
      if (!fs.existsSync(trayPkg)) {
        fs.mkdirSync(path.dirname(trayPkg), { recursive: true });
        fs.writeFileSync(trayPkg, JSON.stringify({ name: 'rag-platform-tray', version: '1.0.0', main: 'main.js' }, null, 2));
      }
      return `${INSTALL_DIR}`;
    });

    // Step 2: Create venv
    await step(2, async () => {
      const venvPath = path.join(INSTALL_DIR, '.venv');
      const venvPython = path.join(venvPath, 'Scripts', 'python.exe');
      const venvPip = path.join(venvPath, 'Scripts', 'pip.exe');
      // Parse pythonCmd: 'py -3' → ['py', '-3'], full path → [path]
      const cmdParts = pythonCmd.includes(path.sep) ? [pythonCmd] : pythonCmd.split(' ');

      if (fs.existsSync(venvPython) && fs.existsSync(venvPip)) {
        try {
          execSync(`"${venvPip}" --version`, { encoding: 'utf8', timeout: 10000 });
          sendStatus('가상환경 이미 존재');
          return '이미 존재';
        } catch {
          sendStatus('가상환경 손상 감지 — 재생성...');
          fs.rmSync(venvPath, { recursive: true, force: true });
        }
      }

      if (!fs.existsSync(venvPython)) {
        let created = false;

        // Try 1: built-in venv module
        sendStatus('가상환경 생성 중...');
        try {
          await runCommand(cmdParts[0], [...cmdParts.slice(1), '-m', 'venv', venvPath]);
          created = true;
        } catch (e1) {
          console.log('[step2] venv failed:', e1.message);
          fs.rmSync(venvPath, { recursive: true, force: true });
        }

        // Try 2: virtualenv package (more robust, handles broken venv module)
        if (!created) {
          sendStatus('virtualenv으로 재시도...');
          try {
            await runCommand(cmdParts[0], [...cmdParts.slice(1), '-m', 'pip', 'install', '--user', 'virtualenv']);
            await runCommand(cmdParts[0], [...cmdParts.slice(1), '-m', 'virtualenv', venvPath]);
            created = true;
          } catch (e2) {
            console.log('[step2] virtualenv failed:', e2.message);
            fs.rmSync(venvPath, { recursive: true, force: true });
          }
        }

        // Try 3: venv --without-pip + get-pip.py
        if (!created) {
          sendStatus('최소 가상환경 생성 시도...');
          try {
            await runCommand(cmdParts[0], [...cmdParts.slice(1), '-m', 'venv', '--without-pip', venvPath]);
            created = true;
          } catch (e3) {
            fs.rmSync(venvPath, { recursive: true, force: true });
            throw new Error(`가상환경 생성 실패. Python을 python.org에서 재설치해주세요.\n(${e3.message})`);
          }
        }
      }

      // Ensure pip is available
      sendStatus('pip 설치 확인 중...');
      if (!fs.existsSync(venvPip)) {
        const getPipPath = path.join(INSTALL_DIR, '_get-pip.py');
        await runCommand('curl', ['-sL', 'https://bootstrap.pypa.io/get-pip.py', '-o', getPipPath]);
        await runCommand(venvPython, [getPipPath]);
        try { fs.unlinkSync(getPipPath); } catch {}
      } else {
        try {
          await runCommand(venvPython, ['-m', 'ensurepip', '--upgrade']);
        } catch { /* ok if ensurepip missing */ }
        await runCommand(venvPython, ['-m', 'pip', 'install', '--upgrade', 'pip']);
      }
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
      const wheelsDir = path.join(BUNDLE_DIR, 'wheels');
      const offlineFlags = OFFLINE ? ['--no-index', '--find-links', wheelsDir] : [];
      switch (gpuType) {
        case 'cuda':
          sendStatus(`NVIDIA GPU: ${gpuInfo} — PyTorch + CUDA 설치 중...`);
          await runCommand(pip, [
            'install', ...offlineFlags, 'torch',
            ...(OFFLINE ? [] : ['--extra-index-url', 'https://download.pytorch.org/whl/cu128'])
          ], { onOutput: pipStatus });
          return `NVIDIA GPU: ${gpuInfo}`;
        case 'directml':
          sendStatus(`AMD GPU: ${gpuInfo} — PyTorch + DirectML 설치 중...`);
          await runCommand(pip, ['install', ...offlineFlags, 'torch', 'torch-directml'], { onOutput: pipStatus });
          return `AMD GPU: ${gpuInfo}`;
        default:
          sendStatus('GPU 미감지 — CPU 모드 PyTorch 설치 중...');
          await runCommand(pip, ['install', ...offlineFlags, 'torch'], { onOutput: pipStatus });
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
      const wheelsDir = path.join(BUNDLE_DIR, 'wheels');
      const installArgs = OFFLINE
        ? ['install', '--no-index', '--find-links', wheelsDir, '-r', reqFile]
        : ['install', '-r', reqFile];
      await runCommand(pip, installArgs, {
        onOutput: line => sendStatus(line.slice(0, 80))
      });
      return '설치 완료';
    });

    // Step 5: npm packages (OpenCode LLM server)
    await step(5, async () => {
      const destNM = path.join(INSTALL_DIR, 'node_modules');

      if (OFFLINE) {
        // 오프라인: 번들된 node_modules 복사 (robocopy로 빠르게)
        sendStatus('node_modules 복사 중...');
        const bundledNM = path.join(BUNDLE_DIR, 'node_modules');
        try {
          await runCommand('robocopy', [bundledNM, destNM, '/E', '/MT:8', '/NFL', '/NDL', '/NJH', '/NJS'], {
            shell: true,
            onOutput: line => sendStatus(`복사 중... ${line.slice(0, 60)}`)
          });
        } catch (e) {
          // robocopy: exit codes 0-7 are success
          if (e.message && /Exit code [0-7]$/.test(e.message)) {
            // success — robocopy uses non-zero codes for info
          } else if (e.message && /Exit code \d+/.test(e.message)) {
            const code = parseInt(e.message.match(/Exit code (\d+)/)[1]);
            if (code <= 7) { /* success */ }
            else throw e;
          } else {
            // Fallback: use copyDirSync
            sendStatus('robocopy 실패 — 직접 복사 중...');
            copyDirSync(bundledNM, destNM);
          }
        }
      } else {
        // 온라인: npm install
        sendStatus('npm 패키지 설치 중...');
        for (let attempt = 1; attempt <= 3; attempt++) {
          try {
            await runCommand('npm', ['install', '--omit=dev'], {
              cwd: INSTALL_DIR, shell: true,
              onOutput: line => sendStatus(line.slice(0, 80))
            });
            break;
          } catch (e) {
            if (e.message.includes('EBUSY') && attempt < 3) {
              sendStatus(`파일 잠금 감지 — ${attempt * 3}초 후 재시도 (${attempt}/3)...`);
              killExistingProcesses();
              await sleep(attempt * 3000);
            } else {
              throw e;
            }
          }
        }
      }

      // Verify electron was installed
      const electronExe = path.join(destNM, 'electron', 'dist', 'electron.exe');
      if (!fs.existsSync(electronExe)) {
        throw new Error('electron 설치 실패 — node_modules/electron/dist/electron.exe 없음');
      }
      return OFFLINE ? '복사 완료' : '설치 완료';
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

    // Step 8: Register tray app & start servers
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

      // Start tray app (which auto-starts servers via --autostart)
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

      // Wait for both servers to come up (up to 60 seconds)
      sendStatus('서버 시작 대기 중...');
      let serversReady = false;
      for (let i = 0; i < 60; i++) {
        if (cancelled) throw new Error('취소됨');
        const ragUp = await isPortOpen(RAG_PORT);
        const ocUp = await isPortOpen(OC_PORT);
        if (ragUp && ocUp) {
          serversReady = true;
          break;
        }
        const waiting = [];
        if (!ocUp) waiting.push('OpenCode');
        if (!ragUp) waiting.push('RAG');
        sendStatus(`서버 시작 대기 중... (${waiting.join(', ')})`);
        await sleep(1000);
      }

      if (serversReady) {
        return '서버 시작 완료';
      } else {
        return '트레이 등록 완료 (서버 시작 지연)';
      }
    });

    // Write install marker
    fs.writeFileSync(path.join(INSTALL_DIR, '.installed'), new Date().toISOString(), 'utf8');

    // Done — no auto-quit, wait for user to click the button
    sendToRenderer('complete', { message: '설치가 완료되었습니다! 브라우저에서 자동으로 열립니다.' });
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
  // (python, pythonw, electron, node, tray app, etc.)
  // Exclude the current process (setup app) and its children
  try {
    const myPid = process.pid;
    const escapedDir = INSTALL_DIR.replace(/\\/g, '\\\\');
    const psCmd = [
      'Get-CimInstance Win32_Process',
      '| Where-Object {',
      '  $_.ProcessId -ne ' + myPid + ' -and $_.ParentProcessId -ne ' + myPid + ' -and (',
      '  ($_.ExecutablePath -and $_.ExecutablePath -like \'' + escapedDir + '*\') -or',
      '  ($_.CommandLine -and $_.CommandLine -like \'*' + escapedDir + '*\')',
      '  )',
      '}',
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
