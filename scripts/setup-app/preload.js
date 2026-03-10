'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('setupAPI', {
  // Queries
  getMode: () => ipcRenderer.invoke('get-mode'),
  setMode: (mode) => ipcRenderer.invoke('set-mode', mode),

  // Install
  startInstall: () => ipcRenderer.invoke('start-install'),
  startReinstall: () => ipcRenderer.invoke('start-reinstall'),
  cancelInstall: () => ipcRenderer.invoke('cancel-install'),
  submitLlmConfig: (config) => ipcRenderer.invoke('submit-llm-config', config),
  refreshModels: () => ipcRenderer.invoke('refresh-models'),

  // Uninstall
  startUninstall: () => ipcRenderer.invoke('start-uninstall'),
  cancelUninstall: () => ipcRenderer.invoke('cancel-uninstall'),

  // Common
  closeWindow: () => ipcRenderer.invoke('close-window'),

  // Install events
  onStep: (cb) => ipcRenderer.on('step', (_e, d) => cb(d)),
  onProgress: (cb) => ipcRenderer.on('progress', (_e, d) => cb(d)),
  onStatus: (cb) => ipcRenderer.on('status', (_e, d) => cb(d)),
  onComplete: (cb) => ipcRenderer.on('complete', (_e, d) => cb(d)),
  onError: (cb) => ipcRenderer.on('error', (_e, d) => cb(d)),
  onLlmConfig: (cb) => ipcRenderer.on('llm-config', (_e, d) => cb(d)),

  // Uninstall events
  onUninstallStep: (cb) => ipcRenderer.on('uninstall-step', (_e, d) => cb(d)),
  onUninstallProgress: (cb) => ipcRenderer.on('uninstall-progress', (_e, d) => cb(d)),
  onUninstallComplete: (cb) => ipcRenderer.on('uninstall-complete', (_e, d) => cb(d)),
  onUninstallError: (cb) => ipcRenderer.on('uninstall-error', (_e, d) => cb(d)),
});
