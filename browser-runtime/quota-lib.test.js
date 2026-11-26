// Validation-First: 配额查询的 URL 构造与上游响应判定。
const test = require('node:test');
const assert = require('node:assert/strict');
const { buildQuotaURL, parseQuotaResponse } = require('./quota-lib');

test('buildQuotaURL 用页面真实参数、去掉 chat 一次性字段', () => {
  const u = new URL(buildQuotaURL('7710693130502276648'));
  assert.equal(u.origin + u.pathname, 'https://www.doubao.com/alice/commerce/sale/subscription/quota/summary/');
  assert.equal(u.searchParams.get('aid'), '497858');
  assert.equal(u.searchParams.get('web_platform'), 'browser');
  assert.equal(u.searchParams.get('device_id'), '7710693130502276648');
  // chat 专属的一次性字段不应出现在配额请求里
  assert.equal(u.searchParams.get('web_tab_id'), null);
});

test('buildQuotaURL 空 device_id 时不覆盖模板默认', () => {
  const u = new URL(buildQuotaURL(''));
  assert.ok(u.searchParams.get('device_id'));
});

test('parseQuotaResponse 识别正常额度数据', () => {
  const raw = JSON.stringify({ data: { x: { window_limits: [{ total_amount: '100', used_amount: '20' }] } }, code: 0 });
  const out = parseQuotaResponse(200, raw);
  assert.equal(out.error, '');
  assert.ok(out.data);
});

test('parseQuotaResponse 透传业务错误码（登录过期）而非当成功', () => {
  const raw = JSON.stringify({ data: null, code: 710012001, msg: '登录已过期，请重新登录' });
  const out = parseQuotaResponse(200, raw);
  assert.match(out.error, /710012001/);
  assert.match(out.error, /登录已过期/);
});

test('parseQuotaResponse 非 200 与非 JSON 都明确报错', () => {
  assert.match(parseQuotaResponse(403, 'forbidden').error, /403/);
  assert.match(parseQuotaResponse(200, '<html>').error, /JSON/);
});
