'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('api', {
  selectSource: (kind) => ipcRenderer.invoke('select-source', kind),
  runDetection: (opts) => ipcRenderer.invoke('run-detection', opts),
  runDbOp: (opts) => ipcRenderer.invoke('run-db-op', opts),
  stopDetection: () => ipcRenderer.invoke('stop-detection'),
  readResults: (p) => ipcRenderer.invoke('read-results', p),
  openPath: (p) => ipcRenderer.invoke('open-path', p),
  onProgress: (cb) => ipcRenderer.on('progress', (_e, msg) => cb(msg)),
  mediaUrl: (p) => 'media:///' + String(p).replace(/\\/g, '/'),
});
