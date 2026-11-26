// 配额查询：URL 构造与上游响应判定（纯函数，便于单测）。
// 关键：上游用 HTTP 200 + 业务 code 表达登录过期/异常，不能只看 HTTP 状态
// 就把 data:null 当成 0 额度——那会让面板显示"0"而不是真实原因。
const { QUERY_TEMPLATE } = require('./build-request');

const QUOTA_PATH = 'https://www.doubao.com/alice/commerce/sale/subscription/quota/summary/';

// chat 专属的一次性字段（每次请求重新生成，配额请求不该复用）。
const CHAT_ONLY_KEYS = ['web_tab_id'];

// buildQuotaURL 用页面真实 query 模板构造配额 URL。
// device_id 传账号专属值；为空时保留模板默认（页面实抓值）。
function buildQuotaURL(deviceId) {
  const q = Object.assign({}, QUERY_TEMPLATE);
  if (deviceId) q.device_id = deviceId;
  for (const k of CHAT_ONLY_KEYS) delete q[k];
  const qs = Object.entries(q)
    .map(([k, v]) => encodeURIComponent(k) + '=' + encodeURIComponent(String(v)))
    .join('&');
  return QUOTA_PATH + '?' + qs;
}

// parseQuotaResponse 判定上游响应：返回 {data, error}。
// data 是解析后的 JSON object；error 非空时必须透传给面板，不返回空额度。
function parseQuotaResponse(status, text) {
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
    return { data: null, error: '上游 data 为空（额度不可用）' };
  }
  return { data: payload.data, error: '' };
}

module.exports = { buildQuotaURL, parseQuotaResponse, QUOTA_PATH };
