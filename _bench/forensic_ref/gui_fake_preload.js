'use strict';
// GUI 截图验证用假桥：只实现渲染层启动与取证页渲染需要的方法
const { contextBridge } = require('electron');
const fs = require('fs');
contextBridge.exposeInMainWorld('api', {
  platform: process.platform,
  selectSource: async () => null,
  runDetection: async () => ({ ok: false, error: 'screenshot harness' }),
  runDbOp: async () => ({ ok: false }),
  stopDetection: async () => {},
  readResults: async (p) => {
    const txt = fs.readFileSync(p, 'utf-8');
    const r = JSON.parse(txt);
    console.log('[fake-bridge] readResults', p, txt.length, typeof r, r && r.version);
    return r;
  },
  openPath: async () => {},
  onProgress: () => {},
  mediaUrl: (p) => 'media:///' + String(p).split('\\').join('/'),
  readTextFile: async () => '',
  writeTextFile: async () => true,
  saveConfigPath: async () => {},
  windowAction: async () => {},
  getWindowState: async () => ({ maximized: false, fullscreen: false }),
  onWindowState: () => {},
  getZoom: async () => 1,
  setZoom: async () => {},
  getZoomPresets: () => [0.5, 0.75, 1, 1.25, 1.5, 1.75, 2, 2.5, 3, 4],
  captureBackdrop: async () => null,
  onBackdropMove: () => {},
  onBackdropRefresh: () => {},
  getAppearance: async () => ({ transparency: false }),
  setTransparency: async () => {},
});
