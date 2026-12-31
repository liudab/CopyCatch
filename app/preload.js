'use strict';
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('api', {
  // 平台标记：渲染层据此落 html.mac-vibrancy（macOS 原生磨砂雾面档）
  platform: process.platform,
  selectSource: (kind) => ipcRenderer.invoke('select-source', kind),
  runDetection: (opts) => ipcRenderer.invoke('run-detection', opts),
  runDbOp: (opts) => ipcRenderer.invoke('run-db-op', opts),
  stopDetection: () => ipcRenderer.invoke('stop-detection'),
  readResults: (p) => ipcRenderer.invoke('read-results', p),
  openPath: (p) => ipcRenderer.invoke('open-path', p),
  onProgress: (cb) => ipcRenderer.on('progress', (_e, msg) => cb(msg)),
  mediaUrl: (p) => 'media:///' + String(p).replace(/\\/g, '/'),
  readTextFile: (p) => ipcRenderer.invoke('read-text-file', p),
  writeTextFile: (p, t) => ipcRenderer.invoke('write-text-file', p, t),
  saveConfigPath: (p) => ipcRenderer.invoke('save-config-path', p),

  // 窗口外观（无边框后）：三键走闭集合动作名；缩放读实际值/设预设档
  windowAction: (action) => ipcRenderer.invoke('window-action', action),
  getWindowState: () => ipcRenderer.invoke('window-state'),
  onWindowState: (cb) => ipcRenderer.on('window-state', (_e, s) => cb(s)),
  getZoom: () => ipcRenderer.invoke('zoom'),
  setZoom: (z) => ipcRenderer.invoke('zoom', z),
  // 缩放预设档词表（主进程 main.js 是单一来源，这里只镜像给下拉用）
  getZoomPresets: () => [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2, 2.5, 3, 4],

  // 透明磨砂背景层（LabPan 方案）：截屏由主进程完成（含自窗排除），
  // 渲染层只拿几何与图像；move 高频事件由 rAF 合并，refresh 防抖重截
  captureBackdrop: (reason) => ipcRenderer.invoke('capture-backdrop', reason),
  onBackdropMove: (cb) => ipcRenderer.on('backdrop-move', (_e, v) => cb(v)),
  onBackdropRefresh: (cb) => ipcRenderer.on('backdrop-refresh', (_e, reason) => cb(reason)),
  getAppearance: () => ipcRenderer.invoke('get-appearance'),
  setTransparency: (on) => ipcRenderer.invoke('set-transparency', on),
});
