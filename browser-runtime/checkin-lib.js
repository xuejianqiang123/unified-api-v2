// 签到：URL 构造与上游响应判定（纯函数，便于单测）。
//
// 关键（2026-11-26 夜间抓包推翻旧结论）：
//   签到失败的确定性差异不是账号活动态，而是纯 Go 链路缺 a_bogus / 动态 msToken /
//   web_id / tea_uuid，且版本参数落后两代。这些值在豆包页面内由字节 JS 自动注入，
//   所以签到必须走页面内 fetch（与 chat / quota 同一条链路），不能在 Go 侧拼参数。
const crypto = require('crypto');
const { QUERY_TEMPLATE } = require('./build-request');

const CHECKIN_PATH = 'https://www.doubao.com/alice/ug/campaign/landing/checkin';
const DEFAULT_SCENE = 'pc_incentive_task_mvp_v3';

// 签到专用 query 覆盖（2026-11-27 成功抓包逐字段对齐）。
// 只作用于签到 URL，绝不回写 QUERY_TEMPLATE——chat / quota 已实测可用，
// 它们继续用 browser / 3.47.1 原模板，避免为了签到把可用链路改坏。
// web_platform=desktop、runtime_version=5.75.94、runtime=web 是 23:48 真实客户端
// 成功签到请求里带、而共享模板缺失/取错的参数。
const CHECKIN_QUERY_OVERRIDES = {
  web_platform: 'desktop',
  runtime_version: '5.75.94',
  runtime: 'web',
};

// buildCheckinURL 用页面真实 query 模板 + 签到专用覆盖构造 URL。
// web_tab_id 每次换新 UUID，降低豆包侧 is_replay 判定概率（与 chat 一致）。
// msToken：调用方传入账号级抓包值时显式拼入（覆盖页面注入的短值）；
//          不传则留空，由页面 JS 按运行时注入（回退路径）。
// a_bogus：始终不在这里拼——页面 JS 会基于含 msToken 的最终 URL 重新签名，
//          构造期硬编码会导致签名与 URL 不匹配（CDP 抓包已确证）。
function buildCheckinURL(deviceId, msToken) {
  const q = Object.assign({}, QUERY_TEMPLATE, CHECKIN_QUERY_OVERRIDES);
  q.web_tab_id = crypto.randomUUID();
  if (deviceId) q.device_id = deviceId;
  if (msToken) q.msToken = msToken;
  const qs = Object.entries(q)
    .map(([k, v]) => encodeURIComponent(k) + '=' + encodeURIComponent(String(v)))
    .join('&');
  return CHECKIN_PATH + '?' + qs;
}

// buildCheckinBody body 只有 scene（社区 issue #32 抓包实测，不要 biz_params）。
function buildCheckinBody(scene) {
  return JSON.stringify({ scene: scene || DEFAULT_SCENE });
}

// parseCheckinResponse 判定上游响应：返回 { data, error }。
// 与 quota 同口径：HTTP 非 200 / 业务 code 非 0 / data 为空都当失败，
// 不能把 null 当成功，避免上层误判签到成功。
function parseCheckinResponse(status, text) {
  if (status !== 200) return { data: null, error: '上游 HTTP ' + status };
  let payload;
  try { payload = JSON.parse(text); }
  catch (e) { return { data: null, error: '上游响应非 JSON: ' + e.message }; }
  if (!payload || typeof payload !== 'object') return { data: null, error: '上游响应为空对象' };

  const code = Number(payload.code || 0);
  if (code !== 0) {
    const msg = payload.msg || payload.message || payload.error?.message || '未知错误';
    return { data: null, error: '上游业务码 ' + code + ': ' + msg };
  }
  if (!payload.data || typeof payload.data !== 'object') {
    return { data: null, error: '上游 data 为空（签到结果不可用）' };
  }
  return { data: payload.data, error: '' };
}

module.exports = { buildCheckinURL, buildCheckinBody, parseCheckinResponse, CHECKIN_PATH, DEFAULT_SCENE, CHECKIN_QUERY_OVERRIDES };
