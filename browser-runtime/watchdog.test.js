'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');

const root = path.resolve(__dirname, '..');
const watchdog = fs.readFileSync(path.join(root, 'tools', 'watchdog.cmd'), 'utf8');

test('watchdog 守护 8909 端口（与 8900 同等对待）', () => {
  assert.match(watchdog, /:8909 .*LISTENING/, 'watchdog.cmd 未检查 8909 监听');
});

test('watchdog 启动 sidecar 时走隐藏启动器，不产生控制台窗口', () => {
  assert.match(watchdog, /start-hidden\.vbs/, 'watchdog.cmd 未调用隐藏启动器');
  const vbs = fs.readFileSync(path.join(__dirname, 'start-hidden.vbs'), 'utf8');
  assert.match(vbs, /\.Run\s+.*,\s*0\s*,/, 'VBS 未以窗口样式 0 隐藏启动');
});

test('watchdog 在 sidecar 启动前做进程守卫，避免冷启动期抢端口', () => {
  assert.match(watchdog, /watchdog-sidecar\.ps1/, 'watchdog.cmd 未调用 sidecar 守卫脚本');
  const ps1 = fs.readFileSync(path.join(__dirname, 'watchdog-sidecar.ps1'), 'utf8');
  assert.match(ps1, /Get-NetTCPConnection[\s\S]*8909/, '守卫脚本未检查 8909 监听');
  assert.match(ps1, /CommandLine[\s\S]*server\.js/, '守卫脚本未检查 node 进程命令行');
});

test('部署脚本不重复注册 BrowserRuntime 登录任务（由 watchdog 统一管理）', () => {
  const deploy = fs.readFileSync(path.join(root, 'deploy.ps1'), 'utf8');
  assert.ok(!/Register-ScheduledTask[\s\S]{0,120}BrowserRuntime/.test(deploy),
    'deploy.ps1 仍在注册 BrowserRuntime，会与 watchdog 重复启动');
  assert.match(deploy, /Start-ScheduledTask[\s\S]{0,80}UnifiedAPIV2-Watchdog/,
    'deploy.ps1 未在部署后触发 watchdog');
});

test('端口判活不用恒真的 if errorlevel 0', () => {
  assert.ok(!/if\s+errorlevel\s+0\b/i.test(watchdog), 'cmd 的 "if errorlevel 0" 恒为真，会导致分支永不执行');
});

test('隐藏启动器保持纯 ASCII（cmd/vbs 在本机按 ANSI 解析）', () => {
  for (const f of ['tools/watchdog.cmd', 'run-browser-runtime.cmd', 'browser-runtime/start-hidden.vbs']) {
    const buf = fs.readFileSync(path.join(root, f));
    assert.ok(buf.every(b => b < 128), `${f} 含非 ASCII 字节`);
  }
});
