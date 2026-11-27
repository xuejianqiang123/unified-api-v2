// Validation-First：签到 query 必须对齐 2026-11-26 成功抓包的参数形状。
// 关键：这些覆盖只对签到生效，chat/quota 仍用 query-template.json 原模板。
const test = require('node:test');
const assert = require('node:assert/strict');
const { buildCheckinURL } = require('./checkin-lib');
const { QUERY_TEMPLATE } = require('./build-request');

const MS = 'bKZQFPP27f-TEST-VALUE'; // 测试用假值，不用真实凭据

test('签到 URL 覆盖 web_platform/runtime_version/runtime 对齐成功抓包', () => {
  const u = new URL(buildCheckinURL('', ''));
  assert.equal(u.searchParams.get('web_platform'), 'desktop');
  assert.equal(u.searchParams.get('runtime_version'), '5.75.94');
  assert.equal(u.searchParams.get('runtime'), 'web');
});

test('签到 URL 显式注入账号级 msToken；不提供时不拼（回退页面注入）', () => {
  const withMs = new URL(buildCheckinURL('', MS));
  assert.equal(withMs.searchParams.get('msToken'), MS);
  assert.equal((withMs.href.match(/msToken=/g) || []).length, 1, 'msToken 不得重复');

  const noMs = new URL(buildCheckinURL('', ''));
  assert.equal(noMs.searchParams.has('msToken'), false);
});

test('签到覆盖不污染共享模板（chat/quota 仍用 browser/3.47.1）', () => {
  assert.equal(QUERY_TEMPLATE.web_platform, 'browser');
  assert.equal(QUERY_TEMPLATE.pc_version, '3.47.1');
  assert.equal(QUERY_TEMPLATE.runtime_version, undefined);
  const q = new URL(buildCheckinURL('', '')).searchParams;
  // 未覆盖字段仍来自模板
  assert.equal(q.get('aid'), QUERY_TEMPLATE.aid);
  assert.equal(q.get('pc_version'), QUERY_TEMPLATE.pc_version);
});

test('a_bogus 不在构造期拼入——留给页面 JS 基于最终 URL 重签', () => {
  const u = new URL(buildCheckinURL('', MS));
  assert.equal(u.searchParams.has('a_bogus'), false);
});
