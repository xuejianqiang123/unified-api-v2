'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');

const root = path.resolve(__dirname, '..');
// Go 时代看门狗 tools/watchdog.cmd 与部署脚本 scripts/deploy.ps1 已随 Go 全面退役
//（2026-11-29）；8909 的守门人换成 Python watchdog（python_migration/unified_api/watchdog.py）。
const watchdog = fs.readFileSync(
  path.join(root, 'python_migration', 'unified_api', 'watchdog.py'), 'utf8');
const sidecarGuard = fs.readFileSync(path.join(__dirname, 'watchdog-sidecar.ps1'), 'utf8');

test('watchdog 守护 8909 端口（与 8900 同等对待）', () => {
  assert.match(watchdog, /SC_PORT = 8909/, 'watchdog.py 未把 8909 列为守护端口');
  assert.match(watchdog, /watchdog-sidecar\.ps1/, 'watchdog.py 未调用 sidecar 守卫脚本');
});

test('sidecar 守卫做进程守卫，避免冷启动期抢端口', () => {
  assert.match(sidecarGuard, /Get-NetTCPConnection[\s\S]*8909/, '守卫脚本未检查 8909 监听');
  assert.match(sidecarGuard, /CommandLine[\s\S]*server\.js/, '守卫脚本未检查 node 进程命令行');
});

test('sidecar 启动走隐藏启动器，不产生控制台窗口', () => {
  assert.match(sidecarGuard, /start-hidden\.vbs/, '守卫脚本未调用隐藏启动器');
  const vbs = fs.readFileSync(path.join(__dirname, 'start-hidden.vbs'), 'utf8');
  assert.match(vbs, /\.Run\s+.*,\s*0\s*,/, 'VBS 未以窗口样式 0 隐藏启动');
});

test('隐藏启动器与启动器保持纯 ASCII（cmd/vbs 在本机按 ANSI 解析）', () => {
  for (const f of ['scripts/run-browser-runtime.cmd', 'browser-runtime/start-hidden.vbs']) {
    const buf = fs.readFileSync(path.join(root, f));
    assert.ok(buf.every(b => b < 128), `${f} 含非 ASCII 字节`);
  }
});
