'use strict';

const { app, BrowserWindow, Tray, Menu, nativeImage, ipcMain, shell } = require('electron');
const net = require('net');
const http = require('http');
const { spawn, execSync } = require('child_process');
const path = require('path');
const fs = require('fs');
const os = require('os');

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const PROJECT_ROOT = path.resolve(__dirname, '../..');
const VENV_PYTHON = path.join(PROJECT_ROOT, '.venv', 'Scripts', 'python.exe');
const RUN_WEB = path.join(PROJECT_ROOT, 'run_web.py');

const RAG_PORT = 7860;
const OC_PORT = 4096;
const POLL_INTERVAL = 5000;

// ---------------------------------------------------------------------------
// CLI Argument Parsing
// ---------------------------------------------------------------------------

const args = process.argv.slice(2);
const mode = args.includes('--uninstall') ? 'uninstall' : 'tray';
const autostart = args.includes('--autostart');

// ---------------------------------------------------------------------------
// Single Instance Lock
// ---------------------------------------------------------------------------

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
}

// ---------------------------------------------------------------------------
// Shared Helpers
// ---------------------------------------------------------------------------

function isPortOpen(port) {
  return new Promise(resolve => {
    const sock = new net.Socket();
    sock.setTimeout(1000);
    sock.once('connect', () => { sock.destroy(); resolve(true); });
    sock.once('error', () => resolve(false));
    sock.once('timeout', () => { sock.destroy(); resolve(false); });
    sock.connect(port, '127.0.0.1');
  });
}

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

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function killPort(port) {
  try {
    const result = execSync(
      'netstat -ano | findstr LISTENING | findstr :' + port,
      { encoding: 'utf8', windowsHide: true }
    );
    for (const line of result.trim().split('\n')) {
      const parts = line.trim().split(/\s+/);
      const pid = parts[parts.length - 1];
      if (/^\d+$/.test(pid) && parseInt(pid) > 0) {
        try { execSync('taskkill /F /PID ' + pid, { windowsHide: true }); } catch (_) {}
      }
    }
  } catch (_) {}
}

// ---------------------------------------------------------------------------
// Tray Mode
// ---------------------------------------------------------------------------

let tray = null;
let running = false;
let starting = false;   // guard against concurrent startServers() calls
let ocProc = null;
let ragProc = null;
let pollTimer = null;

function createTrayIcon(isRunning) {
  const size = 16;
  const buf = Buffer.alloc(size * size * 4);
  const color = isRunning ? [34, 197, 94, 255] : [107, 114, 128, 255];
  for (let i = 0; i < size * size; i++) {
    buf[i * 4] = color[0];
    buf[i * 4 + 1] = color[1];
    buf[i * 4 + 2] = color[2];
    buf[i * 4 + 3] = color[3];
  }
  return nativeImage.createFromBuffer(buf, { width: size, height: size });
}

function updateTray() {
  if (!tray) return;
  tray.setImage(createTrayIcon(running));
  tray.setToolTip(running ? 'RAG Platform - \uc2e4\ud589 \uc911' : 'RAG Platform - \uc911\uc9c0\ub428');
  tray.setContextMenu(buildContextMenu());
}

function buildContextMenu() {
  return Menu.buildFromTemplate([
    {
      label: starting ? '\uc11c\ubc84 \uc2dc\uc791 \uc911...' : '\uc11c\ubc84 \uc2dc\uc791',
      enabled: !running && !starting,
      click: startServers,
    },
    {
      label: '\uc11c\ubc84 \uc885\ub8cc',
      enabled: running && !starting,
      click: stopServers,
    },
    {
      label: '\uc6f9 \uc5f4\uae30',
      enabled: running,
      click: openBrowser,
    },
    { type: 'separator' },
    {
      label: '\uc885\ub8cc',
      click: quitApp,
    },
  ]);
}

function openBrowser() {
  shell.openExternal('http://localhost:' + RAG_PORT);
}

async function startServers() {
  if (running || starting) return;
  starting = true;

  try {
    // Skip if ports are already in use (external process or previous spawn)
    const ocAlready = await isPortOpen(OC_PORT);
    const ragAlready = await isPortOpen(RAG_PORT);

    // Start OpenCode LLM server only if not already running
    if (!ocAlready) {
      // Kill any leftover process on the port first
      killPort(OC_PORT);
      ocProc = spawn('npx', ['opencode', 'serve'], {
        cwd: PROJECT_ROOT,
        shell: true,
        stdio: 'ignore',
        windowsHide: true,
      });
      ocProc.on('error', () => {});
      ocProc.on('exit', () => { ocProc = null; });

      // Wait for OpenCode port to be ready (up to 30 seconds)
      for (let i = 0; i < 30; i++) {
        if (await isPortOpen(OC_PORT)) break;
        await sleep(1000);
      }
    }

    // Start RAG web server only if not already running
    if (!ragAlready) {
      killPort(RAG_PORT);
      ragProc = spawn(VENV_PYTHON, [RUN_WEB], {
        cwd: PROJECT_ROOT,
        stdio: 'ignore',
        windowsHide: true,
      });
      ragProc.on('error', () => {});
      ragProc.on('exit', () => { ragProc = null; });

      // Wait for RAG port to be ready (up to 30 seconds)
      for (let i = 0; i < 30; i++) {
        if (await isPortOpen(RAG_PORT)) break;
        await sleep(1000);
      }
    }

    running = await isPortOpen(RAG_PORT) && await isPortOpen(OC_PORT);
    updateTray();

    if (running) {
      openBrowser();
    }
  } catch (_) {}
  starting = false;
}

async function stopServers() {
  if (!running) return;

  try {
    // Graceful shutdown via API
    try {
      await httpPost('http://localhost:' + RAG_PORT + '/api/admin/shutdown');
    } catch (_) {}

    await sleep(2000);

    // Terminate managed subprocesses
    for (const proc of [ragProc, ocProc]) {
      if (proc) {
        try { proc.kill(); } catch (_) {}
      }
    }
    ragProc = null;
    ocProc = null;

    // Kill any remaining listeners on the ports
    killPort(RAG_PORT);
    killPort(OC_PORT);

    running = false;
    updateTray();
  } catch (_) {
    running = false;
    updateTray();
  }
}

async function pollStatus() {
  const ragUp = await isPortOpen(RAG_PORT);
  const ocUp = await isPortOpen(OC_PORT);
  const newState = ragUp && ocUp;

  if (newState !== running) {
    running = newState;
    updateTray();
  }
}

function quitApp() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }

  // Kill managed processes synchronously on quit
  for (const proc of [ragProc, ocProc]) {
    if (proc) {
      try { proc.kill(); } catch (_) {}
    }
  }
  ragProc = null;
  ocProc = null;

  if (tray) {
    tray.destroy();
    tray = null;
  }

  app.quit();
}

function initTrayMode() {
  // Prevent app from quitting when no windows are open
  app.on('window-all-closed', (e) => { e.preventDefault(); });

  tray = new Tray(createTrayIcon(false));
  tray.setToolTip('RAG Platform - \uc911\uc9c0\ub428');
  tray.setContextMenu(buildContextMenu());

  // Double-click handler
  tray.on('double-click', () => {
    if (running) {
      openBrowser();
    } else {
      startServers();
    }
  });

  // Check if servers are already running
  (async () => {
    const ragUp = await isPortOpen(RAG_PORT);
    const ocUp = await isPortOpen(OC_PORT);
    if (ragUp && ocUp) {
      running = true;
      updateTray();
    }
  })();

  // Auto-start servers if requested
  if (autostart) {
    (async () => {
      // Small delay to let initial check complete
      await sleep(1000);
      if (!running) {
        startServers();
      }
    })();
  }

  // Start polling for server status
  pollTimer = setInterval(pollStatus, POLL_INTERVAL);

  app.on('before-quit', () => {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    for (const proc of [ragProc, ocProc]) {
      if (proc) {
        try { proc.kill(); } catch (_) {}
      }
    }
  });
}

// ---------------------------------------------------------------------------
// Uninstall Mode
// ---------------------------------------------------------------------------

let uninstallWin = null;
let uninstallRunning = false;

function initUninstallMode() {
  uninstallWin = new BrowserWindow({
    width: 500,
    height: 600,
    resizable: false,
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  uninstallWin.loadFile(path.join(__dirname, 'uninstall.html'));

  uninstallWin.on('closed', () => {
    uninstallWin = null;
    app.quit();
  });

  // -- IPC Handlers --

  ipcMain.handle('start-uninstall', async () => {
    if (uninstallRunning) return;
    uninstallRunning = true;

    try {
      await runUninstallSteps();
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
}

function sendToRenderer(channel, data) {
  if (uninstallWin && !uninstallWin.isDestroyed()) {
    uninstallWin.webContents.send(channel, data);
  }
}

async function runUninstallSteps() {
  const steps = [
    { label: '\uc11c\ubc84 \uc885\ub8cc', fn: uninstallStopServer },
    { label: '\uc2dc\uc791\ud504\ub85c\uadf8\ub7a8 \ud574\uc81c', fn: uninstallRemoveStartup },
    { label: '\ubc14\ub85c\uac00\uae30 \uc81c\uac70', fn: uninstallRemoveShortcuts },
    { label: '\uc124\uce58 \ud3f4\ub354 \uc0ad\uc81c', fn: uninstallRemoveFolder },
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
  sendToRenderer('uninstall-complete', { message: '\uc0ad\uc81c\uac00 \uc644\ub8cc\ub418\uc5c8\uc2b5\ub2c8\ub2e4.' });
}

async function uninstallStopServer() {
  // Graceful shutdown via API
  try {
    await httpPost('http://localhost:' + RAG_PORT + '/api/admin/shutdown');
  } catch (_) {}

  await sleep(2000);

  // Kill ports
  killPort(RAG_PORT);
  killPort(OC_PORT);

  // Kill python/pythonw processes from rag-platform venv
  try {
    const psCmd = [
      'Get-CimInstance Win32_Process',
      "-Filter \"name='python.exe' or name='pythonw.exe'\"",
      '| Where-Object { $_.ExecutablePath -like \'*rag-platform*\' }',
      '| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }',
    ].join(' ');
    execSync('powershell -NoProfile -Command "' + psCmd + '"', { windowsHide: true });
  } catch (_) {}
}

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
      try { fs.unlinkSync(p); } catch (_) {}
    }
  }
}

async function uninstallRemoveFolder() {
  // Cannot delete self while running. Create a temp bat that waits and deletes.
  const cleanupBat = path.join(os.tmpdir(), 'rag_cleanup.bat');
  const batContent = '@echo off\r\ntimeout /t 2 /nobreak >nul\r\nrd /s /q "' + PROJECT_ROOT + '"\r\ndel "%~f0"\r\n';
  fs.writeFileSync(cleanupBat, batContent);

  spawn('cmd', ['/c', cleanupBat], {
    detached: true,
    stdio: 'ignore',
    windowsHide: true,
  }).unref();

  // Give a moment for the renderer to receive the complete event, then quit
  await sleep(1500);
  app.quit();
}

// ---------------------------------------------------------------------------
// App Lifecycle
// ---------------------------------------------------------------------------

app.whenReady().then(() => {
  if (mode === 'uninstall') {
    initUninstallMode();
  } else {
    initTrayMode();
  }
});

app.on('second-instance', () => {
  // If a second instance is launched, focus the uninstall window if it exists
  if (uninstallWin) {
    if (uninstallWin.isMinimized()) uninstallWin.restore();
    uninstallWin.focus();
  } else if (mode === 'tray' && running) {
    openBrowser();
  }
});
