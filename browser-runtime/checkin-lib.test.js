// Validation-First: 签到 URL 构造与响应判定（不触碰真实账号）。
const test = require('node:test');
const assert = require('node:assert/strict');
const { buildCheckinURL, buildCheckinBody, parseCheckinResponse } = require('./checkin-lib');

test('buildCheckinURL 用页面真实参数、每次换 web_tab_id', () => {
  const a = new URL(buildCheckinURL(''));
  const b = new URL(buildCheckinURL(''));
  assert.equal(a.origin + a.pathname, 'https://www.doubao.com/alice/ug/campaign/landing/checkin');
  assert.equal(a.searchParams.get('aid'), '497858');
  assert.equal(a.searchParams.get('version_code'), '20800');
  assert.equal(a.searchParams.get('web_platform'), 'browser');
  // 浏览器页面实抓值，不再是旧代码硬编码的 2.32.6 / 5.72.66
  assert.equal(a.searchParams.get('pc_version'), '3.47.1');
  assert.notEqual(a.searchParams.get('web_tab_id'), b.searchParams.get('web_tab_id'));
  // 签名参数不在这里拼——由页面内字节 JS 注入
  assert.equal(a.searchParams.get('a_bogus'), null);
  assert.equal(a.searchParams.has('msToken'), false);
});

test('buildCheckinURL 覆盖 device_id', () => {
  const u = new URL(buildCheckinURL('dev-123'));
  assert.equal(u.searchParams.get('device_id'), 'dev-123');
});

test('buildCheckinBody 只有 scene，不含 biz_params', () => {
  assert.deepEqual(JSON.parse(buildCheckinBody('')), { scene: 'pc_incentive_task_mvp_v3' });
  assert.deepEqual(JSON.parse(buildCheckinBody('custom_scene')), { scene: 'custom_scene' });
});

test('parseCheckinResponse 识别成功签到回执', () => {
  const raw = JSON.stringify({
    code: 0, msg: '',
    data: { checked_in: true, checkin_date: '2026-11-26', continuous_days: 2,
      idempotent: false, reward_amount: 200, reward_code: 'quota_grant', reward_status: 3 },
  });
  const out = parseCheckinResponse(200, raw);
  assert.equal(out.error, '');
  assert.equal(out.data.checked_in, true);
  assert.equal(out.data.continuous_days, 2);
  assert.equal(out.data.reward_amount, 200);
});

test('parseCheckinResponse 透传业务码 710010702 而非当成功', () => {
  const raw = JSON.stringify({ code: 710010702, msg: '系统错误', data: null });
  const out = parseCheckinResponse(200, raw);
  assert.match(out.error, /710010702/);
  assert.equal(out.data, null);
});

test('parseCheckinResponse 非 200 / 非 JSON / data 为空都明确报错', () => {
  assert.match(parseCheckinResponse(403, 'forbidden').error, /403/);
  assert.match(parseCheckinResponse(200, '<html>').error, /JSON/);
  assert.match(parseCheckinResponse(200, '{"code":0,"data":null}').error, /data 为空/);
});
