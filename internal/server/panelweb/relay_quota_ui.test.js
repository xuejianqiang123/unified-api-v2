// 中转站额度面板前端回归测试。
//
// 判据：
//  1. 中转站页每个站点必须渲染额度区（近 N 小时 / 本周 + 剩余重置时间）；
//  2. 额度耗尽要有醒目标记（用户靠它判断"该切了"）；
//  3. 未配置额度账号时给出配置入口，而不是显示空白；
//  4. 设置凭据的输入框必须是 password 类型（不把站点密码明文显示在页面上）。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');

test('站点渲染包含额度区，且展示窗口与本周两档', () => {
  // 取 renderRelayEndpoints 到下一个顶层 function 之间的片段（避免被内嵌 `\n}` 截断）
  const start = html.indexOf('function renderRelayEndpoints(endpoints)');
  assert.ok(start >= 0, '缺少 renderRelayEndpoints');
  const rest = html.slice(start + 10);
  const nextFn = rest.indexOf('\nfunction ');
  const body = nextFn >= 0 ? rest.slice(0, nextFn) : rest;
  assert.match(body, /renderRelayQuota/, '站点渲染未接入额度区');
  // 额度区函数本身要覆盖窗口与本周两档
  const qFn = html.match(/function renderRelayQuota\(ep\)\{[\s\S]*?\n\}/);
  assert.ok(qFn, '缺少 renderRelayQuota');
  assert.match(qFn[0], /近 |window_hours/, '额度区应展示窗口维度');
  assert.match(qFn[0], /本周|weekly/, '额度区应包含本周维度');
});

test('额度耗尽有醒目标记', () => {
  assert.match(html, /exhausted/, '缺少 exhausted 判据的渲染');
  const hasBadge = /已耗尽|额度用尽|耗尽/.test(html);
  assert.ok(hasBadge, '缺少「已耗尽」文案');
});

test('提供额度账号配置入口，密码框为 password 类型', () => {
  assert.match(html, /openRelayQuota|relayQuota/, '缺少额度账号设置函数');
  const pwd = html.match(/<input[^>]*id="[^"]*quota[^"]*pass[^"]*"[^>]*>/i);
  assert.ok(pwd, '缺少额度密码输入框');
  assert.match(pwd[0], /type="password"/, '额度密码框必须是 password 类型，不能明文展示');
});

test('额度请求走正确端点', () => {
  for (const p of ['/relay/quota/credential', '/relay/quota/refresh', '/relay/quota/clear']) {
    assert.ok(html.includes(p), '缺少端点调用: ' + p);
  }
});