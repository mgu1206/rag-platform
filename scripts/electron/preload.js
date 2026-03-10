'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('electronAPI', {
  startUninstall: () => ipcRenderer.invoke('start-uninstall'),
  cancelUninstall: () => ipcRenderer.invoke('cancel-uninstall'),
  closeWindow: () => ipcRenderer.invoke('close-window'),
  onStep: (cb) => ipcRenderer.on('uninstall-step', (_e, data) => cb(data)),
  onProgress: (cb) => ipcRenderer.on('uninstall-progress', (_e, data) => cb(data)),
  onComplete: (cb) => ipcRenderer.on('uninstall-complete', (_e, data) => cb(data)),
  onError: (cb) => ipcRenderer.on('uninstall-error', (_e, data) => cb(data)),
});
