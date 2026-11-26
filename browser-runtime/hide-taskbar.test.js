// 回归锁定：任务栏图标曾在「有头隐藏」方案下重新出现。
// 根因：新 context 的顶层窗口在 page.goto 期间才创建，只在 newContext 后隐藏会漏网；
// 且 Edge 可能在运行中重建窗口/重置样式。契约：goto 后补一次 + 定时异步巡检。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, 'engine.js'), 'utf8');

test('goto 之后必须补一次任务栏隐藏（新窗口在导航期间才创建）', () => {
  const gotoLine = src.indexOf("await page.goto('https://www.doubao.com/chat/'");
  assert.ok(gotoLine > 0, '找不到 page.goto');
  const afterGoto = src.slice(gotoLine, gotoLine + 400);
  assert.match(afterGoto, /hideTaskbar\(/, 'goto 之后没有补隐藏，任务栏图标会漏网');
});

test('启动后必须有定时巡检，覆盖延迟创建与样式重置', () => {
  assert.match(src, /setInterval\(\(\) => \{[\s\S]{0,160}hideTaskbarAsync\(/, '缺少定时巡检');
  assert.match(src, /\.unref\(\)/, '巡检定时器未 unref，会阻塞进程退出');
});

test('巡检走异步 execFile，不阻塞串行请求队列', () => {
  assert.match(src, /function hideTaskbarAsync\(/, '缺少异步隐藏函数');
  assert.match(src, /execFile\('powershell\.exe'/, '巡检未使用 execFile');
});

test('巡检只报告实际改动数，稳定态不刷日志', () => {
  const ps1 = fs.readFileSync(path.join(__dirname, 'hide-taskbar.ps1'), 'utf8');
  assert.match(ps1, /\[switch\]\$ReportChanged/, 'PS 脚本缺少 ReportChanged 开关');
  assert.match(src, /hideTaskbarArgs\(pid, true\)/, '巡检未启用 ReportChanged');
  assert.match(src, /fixed=\$\{n\}/, '巡检没有漏网修复日志');
});

test('必须调用 ITaskbarList.DeleteTab 清除已缓存按钮', () => {
  const ps1 = fs.readFileSync(path.join(__dirname, 'hide-taskbar.ps1'), 'utf8');
  assert.match(ps1, /ITaskbarList/, '缺少 ITaskbarList COM 接口');
  assert.match(ps1, /DeleteTab\(/, '缺少 DeleteTab 调用——explorer 缓存的按钮不会因改样式而消失');
  assert.match(ps1, /TaskbarListClass/, '缺少 COM 类定义');
});

test('stop 时清理巡检定时器', () => {
  const stopLine = src.indexOf('async stop()');
  assert.ok(stopLine > 0, '找不到 stop()');
  assert.match(src.slice(stopLine, stopLine + 300), /clearInterval\(this\.hideTimer\)/, 'stop 未清理巡检');
});
