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

// buildCheckinURL 用页面真实 query 模板构造签到 URL。
// web_tab_id 每次换新 UUID，降低豆包侧 is_replay 判定概率（与 chat 一致）。
// a_bogus / msToken 不在这里拼：页面内 fetch 时字节 JS 自动注入。
function buildCheckinURL(deviceId) {
  const q = Object.assign({}, QUERY_TEMPLATE);
  q.web_tab_id = crypto.randomUUID();
  if (deviceId) q.device_id = deviceId;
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

module.exports = { buildCheckinURL, buildCheckinBody, parseCheckinResponse, CHECKIN_PATH, DEFAULT_SCENE };
