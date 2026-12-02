// 面板渲染自检夹具服务器（临时工具，不在仓库内；仅用于截图自检）
// AUTH=1 自动带会话；STATE=ok|empty|error|missingfile
const http = require("http");
const fs = require("fs");
const crypto = require("crypto");

const PORT = Number(process.env.PORT || 8931);
const AUTH = process.env.AUTH === "1";
const STATE = process.env.STATE || "ok";
const HTML = "D:/AI-Workspaces/unified-api/unified-api-v2/python_migration/unified_api/panel/index.html";

// summary 计数语义（契约 v1.2.3）：count=rows 长度；enabled=行级 enabled:true 计数；
// healthy=行级 status:"healthy" 计数（cooling/failed/unknown 不计入）——两计数正交不互相挪用。
// 契约时间口径：ISO8601 秒级 +08:00（如 2026-11-29T10:42:07+08:00）
function iso8(d) {
  const t = new Date(d.getTime() + 8 * 3600e3);
  const p = (n) => String(n).padStart(2, "0");
  return t.getUTCFullYear() + "-" + p(t.getUTCMonth() + 1) + "-" + p(t.getUTCDate()) +
    "T" + p(t.getUTCHours()) + ":" + p(t.getUTCMinutes()) + ":" + p(t.getUTCSeconds()) + "+08:00";
}
// relay 原样透传口径：带小数秒的 ISO +08:00
function iso8frac(d) {
  return iso8(d).replace("+08:00", "." + String(d.getMilliseconds()).padStart(3, "0") + "+08:00");
}
function plus(ms) { return iso8(new Date(Date.now() + ms)); }

function accounts() {
  const now = iso8(new Date());
  const trae = {
    pool: "trae", source: "trae/data/accounts.json", exists: true, updated_at: now,
    status: "healthy", status_reason: null,
    quota: { value: 2632.7, unit: "点" },
    summary: { count: 1, enabled: 1, healthy: 1 },
    rows: [{
      id: "2091742335607939", label: "本机 cn · 2091742335607939", masked_credential: "***18ea1b",
      status: "healthy", enabled: true, updated_at: now,
      quota: { value: 2632.7, unit: "点" }, credits_expiring: null, cool_until: null,
      last_err: null, success_count: null, err_total: null, status_reason: null
    }]
  };
  const relay = {
    pool: "relay", source: "data/relay.json", exists: true, updated_at: now,
    status: "failed", status_reason: null,
    quota: { value: 1, unit: "个 key" },
    summary: { count: 3, enabled: 2, healthy: 1 },
    rows: [
      {
        id: "fc89db99637031db", label: "智能网关 / sk-***A9x2", masked_credential: "***A9x2Qz",
        status: "healthy", enabled: true, updated_at: now,
        quota: null, credits_expiring: null, cool_until: null,
        last_err: null, success_count: 519, err_total: 0, status_reason: null
      },
      {
        id: "a3c1e5f70924b8dd", label: "棱镜API / sk-***7hK1", masked_credential: "***7hK1Lp",
        status: "cooling", enabled: true, updated_at: now,
        quota: null, credits_expiring: null, cool_until: iso8frac(new Date(Date.now() + 2 * 3600e3)),
        last_err: "[rate_limit] 请求过于频繁，请稍后再试", success_count: 214, err_total: 2, status_reason: null
      },
      {
        id: "be04d2a86f1c3390", label: "woken / sk-***mN4c", masked_credential: "***mN4cRt",
        status: "failed", enabled: false, updated_at: now,
        quota: null, credits_expiring: null, cool_until: null,
        last_err: "[insufficient_user_quota] 当前余额为负 2.3357 元，无法使用权益抵扣",
        success_count: 325, err_total: 3, status_reason: "disabled"
      }
    ]
  };
  const doubao = {
    pool: "doubao", source: "doubao2api/accounts.json", exists: true, updated_at: now,
    status: "unknown", status_reason: null, quota: null,
    summary: { count: 2, enabled: 2, healthy: 0 },
    rows: [
      { id: "web-7f70686f", label: "web-7f70686f", masked_credential: "***6f8a1c", status: "unknown", enabled: true, updated_at: now, quota: null, credits_expiring: null, cool_until: null, last_err: null, success_count: null, err_total: null, status_reason: null },
      { id: "local-225d1f7a", label: "local-225d1f7a", masked_credential: "***1f7ad2", status: "unknown", enabled: true, updated_at: now, quota: null, credits_expiring: null, cool_until: null, last_err: null, success_count: null, err_total: null, status_reason: null }
    ]
  };
  const loomy = {
    pool: "loomy", source: "loomy/accounts.json", exists: true, updated_at: now,
    status: "unknown", status_reason: null, quota: null,
    summary: { count: 1, enabled: 1, healthy: 0 },
    rows: [
      { id: "local", label: "local", masked_credential: "***y21Gk9", status: "unknown", enabled: true, updated_at: now, quota: null, credits_expiring: null, cool_until: null, last_err: null, success_count: null, err_total: null, status_reason: null }
    ]
  };
  const codearts = {
    pool: "codearts", source: "codearts/accounts.json", exists: true, updated_at: now,
    status: "healthy", status_reason: null, quota: null,
    summary: { count: 2, enabled: 2, healthy: 2 },
    rows: [
      { id: "e5f2a1c3", label: "本机导入 · Default", masked_credential: "***c3a901", status: "healthy", enabled: true, updated_at: now, quota: null, credits_expiring: null, cool_until: null, last_err: null, success_count: null, err_total: null, status_reason: null },
      { id: "b7d4c2e8", label: "本机导入 · Backup", masked_credential: "***2e8840", status: "healthy", enabled: true, updated_at: now, quota: null, credits_expiring: null, cool_until: null, last_err: null, success_count: null, err_total: null, status_reason: null }
    ]
  };
  if (STATE === "missingfile") {
    // exists=false 钉死形状：不猜不补（rows=[]、quota=null、updated_at=null、summary 全 0）
    trae.exists = false; trae.updated_at = null; trae.status = "unknown"; trae.status_reason = null;
    trae.quota = null; trae.summary = { count: 0, enabled: 0, healthy: 0 }; trae.rows = [];
  }
  return [trae, relay, doubao, loomy, codearts];
}

function json(res, code, obj) {
  res.writeHead(code, { "Content-Type": "application/json; charset=utf-8" });
  res.end(JSON.stringify(obj));
}
let accountsCalls = 0;

/* ===================== M2 mock：relay/status + 8 写端点（契约 §3.2/§3.6 形状；内存可变态） ===================== */
// RELSTATE=ok|empty|error 控制 GET relay/status；写端点改内存态，重读即见（不乐观更新口径可验证）
function fp16(key) { return crypto.createHash("sha256").update(String(key), "utf8").digest("hex").slice(0, 16); }
function maskKey(key) {
  const s = String(key);
  return s.length >= 8 ? s.slice(0, 3) + "***" + s.slice(-4) : s.slice(0, 1) + "***";
}
const ZERO = "0001-01-01T00:00:00Z";
function mkKey(key, opts) {
  const o = opts || {};
  return {
    _key: key, fingerprint: fp16(key),
    name: o.name || "", priority: o.priority || 0, enabled: o.enabled !== false,
    cool_until: o.cool_until || ZERO, cool_kind: o.cool_kind || "", consec_fails: o.consec_fails || 0,
    success_count: o.success_count || 0, err_total: o.err_total || 0, last_err: o.last_err || "",
    last_success: o.last_success || ZERO, last_used: o.last_used || ZERO
  };
}
// 运行态归零 8 项（契约 §3.2④：重建后新条目从零起步）
function zeroState(k) {
  k.cool_until = ZERO; k.cool_kind = ""; k.consec_fails = 0; k.success_count = 0;
  k.err_total = 0; k.last_err = ""; k.last_success = ZERO; k.last_used = ZERO;
}
function seedRelay() {
  const soon = (s) => iso8frac(new Date(Date.now() + s * 1000));
  const ago = (s) => iso8frac(new Date(Date.now() - s * 1000));
  return {
    endpoints: [
      {
        name: "智能网关", base_url: "https://api.smart-gw.example/v1",
        model_map: { "gpt-4o": "gpt-4o-2024-11-20" }, priority: 0, quota_configured: true,
        // E2 夹具分数式：窗口 8/10 · 周 22/30（额度 8/10，不琥珀）
        quota: { enabled: true, window_used: 2, weekly_used: 8, window_reset_in: 1800, week_reset_in: 86400,
          window_limit: 10, weekly_limit: 30, level_name: "Free", next_level_name: "", next_level_at: 0,
          fetched_at: iso8(new Date()), err: "", window_exhausted: false, weekly_exhausted: false },
        keys: [
          mkKey("sk-plain-demo-0001A9x2", { name: "主力 key", priority: 1, success_count: 519, err_total: 0, last_used: ago(3600), last_success: ago(3600) }),
          mkKey("sk-plain-demo-00027hK1", { priority: 0, cool_until: soon(750), cool_kind: "rate", consec_fails: 1, success_count: 214, err_total: 2, last_err: "[rate_limit] 请求过于频繁，请稍后再试", last_used: ago(600) }),
          mkKey("sk-plain-demo-0003mN4c", { enabled: false, success_count: 325, err_total: 3, last_err: "[insufficient_user_quota] 当前余额为负 2.3357 元，无法使用权益抵扣", last_used: ago(7200) })
        ]
      },
      {
        name: "棱镜API", base_url: "https://api.prism.example/openai",
        model_map: {}, priority: 0, quota_configured: true,
        // E2 低额度琥珀：窗口 0.5/10 · 周 0.5/30（双侧 ≤20%）
        quota: { enabled: true, window_used: 9.5, weekly_used: 29.5, window_reset_in: 600, week_reset_in: 3600,
          window_limit: 10, weekly_limit: 30, level_name: "Free", next_level_name: "", next_level_at: 0,
          fetched_at: iso8(new Date()), err: "", window_exhausted: false, weekly_exhausted: false },
        keys: [
          mkKey("sk-plain-demo-0004pQ7z", { priority: 2, cool_until: soon(3600), cool_kind: "auth", consec_fails: 3, err_total: 5, last_err: "[invalid_api_key] key 被上游拒绝", last_used: ago(600) }),
          mkKey("sk-plain-demo-0005tR3w", { priority: 0, cool_until: soon(300), cool_kind: "", consec_fails: 1, success_count: 88, err_total: 1, last_used: ago(900) })
        ]
      },
      { name: "备用站", base_url: "https://api.spare.example/v1", model_map: {}, priority: 0, quota_configured: false, quota: null, keys: [] }
    ]
  };
}
let relay = seedRelay();
function keyView(k) {
  const now = Date.now();
  const until = Date.parse(k.cool_until);
  const cooling = k.cool_until !== ZERO && isFinite(until) && until > now;
  return {
    fingerprint: k.fingerprint, label: maskKey(k._key), name: k.name, priority: k.priority,
    state: !k.enabled ? "disabled" : (cooling ? "cooling" : "healthy"),
    enabled: k.enabled, cool_until: k.cool_until,
    cool_remaining_sec: cooling ? Math.max(0, Math.floor((until - now) / 1000)) : 0,
    // E5 消费铁则：非冷却期恒空串（UI 不得拿 cool_kind 判状态）
    cool_kind: cooling ? k.cool_kind : "",
    consec_fails: k.consec_fails, success_count: k.success_count, err_total: k.err_total,
    last_err: k.last_err, last_success: k.last_success, last_used: k.last_used
  };
}
function statusData() {
  const endpoints = relay.endpoints.map((ep) => {
    const keys = ep.keys.map(keyView);
    return {
      name: ep.name, base_url: ep.base_url, model_map: ep.model_map, priority: ep.priority,
      key_counts: { healthy: keys.filter((x) => x.state === "healthy").length, total: keys.length },
      quota_configured: ep.quota_configured, quota: ep.quota, keys: keys
    };
  });
  const all = [];
  for (const e of endpoints) for (const k of e.keys) all.push(k);
  return { endpoints: endpoints, summary: { endpoints: endpoints.length, keys: all.length, healthy_keys: all.filter((k) => k.state === "healthy").length } };
}
function readBody(req) {
  return new Promise((resolve) => {
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => { try { resolve(JSON.parse(b || "{}")); } catch (e) { resolve(null); } });
  });
}
function epByName(name) { return relay.endpoints.find((e) => e.name === name) || null; }
function keyByFp(fp) {
  for (const ep of relay.endpoints) {
    const k = ep.keys.find((x) => x.fingerprint === fp);
    if (k) return { ep: ep, k: k };
  }
  return null;
}
function relayWrite(p, body, res) {
  const err = (status, code, msg) => json(res, status, { ok: false, error: { code: code, message: msg } });
  const ok = (data) => json(res, 200, { ok: true, data: data });
  const validPrio = (v) => Number.isInteger(v) && v >= 0;
  console.log("[relay-write]", p, JSON.stringify(body));   // TC-UI-1 取证：请求体原样落日志（priority 键有无可见）

  if (p === "/api/panel/relay/endpoint/add") {
    const name = String(body.name || "").trim();
    const url = String(body.base_url || "");
    if (!name || name.length > 64) return err(400, "invalid_request", "站点名不能为空或超长");
    if (!/^https?:\/\/\S+$/.test(url)) return err(400, "invalid_request", "地址要以 http:// 或 https:// 开头");
    if (epByName(name)) return err(409, "endpoint_exists", "已经有叫这个名字的站点");
    relay.endpoints.push({ name: name, base_url: url, model_map: body.model_map || {}, priority: 0, quota_configured: false, quota: null, keys: [] });
    return ok({ name: name, key_count: 0 });
  }
  if (p === "/api/panel/relay/endpoint/update") {
    const ep = epByName(String(body.name || ""));
    if (!ep) return err(404, "endpoint_not_found", "站点不存在");
    const newName = body.new_name !== undefined ? String(body.new_name).trim() : ep.name;
    const url = String(body.base_url || "");
    if (!newName || newName.length > 64) return err(400, "invalid_request", "站点名不能为空或超长");
    if (!/^https?:\/\/\S+$/.test(url)) return err(400, "invalid_request", "地址要以 http:// 或 https:// 开头");
    if (newName !== ep.name && epByName(newName)) return err(409, "endpoint_exists", "已经有叫这个名字的站点");
    ep.name = newName; ep.base_url = url;
    // relay.py:1068 取证：model_map 缺省/空 = 清空（UI 预填现值回传，清空=显式）
    ep.model_map = body.model_map || {};
    return ok({ name: ep.name });
  }
  if (p === "/api/panel/relay/endpoint/remove") {
    const i = relay.endpoints.findIndex((e) => e.name === String(body.name || ""));
    if (i < 0) return err(404, "endpoint_not_found", "站点不存在");
    const removed = relay.endpoints[i].keys.length;
    const name = relay.endpoints[i].name;
    relay.endpoints.splice(i, 1);
    return ok({ name: name, removed_keys: removed });
  }
  if (p === "/api/panel/relay/key/add") {
    const ep = epByName(String(body.endpoint || ""));
    if (!ep) return err(404, "endpoint_not_found", "站点不存在");
    if (body.priority !== undefined && !validPrio(body.priority)) return err(400, "invalid_request", "优先级是 0 或正整数");
    if (body.replaces_fingerprint) {
      // 修改 = 原子重建（契约 §3.2）：旧条目命中才动；换值撞已有 = 409 旧条目不动
      const old = ep.keys.find((x) => x.fingerprint === String(body.replaces_fingerprint));
      if (!old) return err(404, "key_not_found", "替换目标不存在");
      const oldFp = old.fingerprint;
      const nk = body.key ? String(body.key) : old._key;
      const newFp = fp16(nk);
      if (ep.keys.some((x) => x.fingerprint === newFp && x.fingerprint !== oldFp)) return err(409, "key_exists", "这个 key 已经在了");
      old._key = nk; old.fingerprint = newFp;
      old.name = body.name !== undefined ? String(body.name) : old.name;
      old.priority = body.priority !== undefined ? body.priority : old.priority;   // 缺省 = 沿用不重排
      zeroState(old);   // 运行态归零 8 项
      return ok({ fingerprint: newFp, label: maskKey(nk), replaces: oldFp });
    }
    const key = String(body.key || "").trim();
    if (!key) return err(400, "invalid_request", "key 不能为空");
    const newFp = fp16(key);
    if (ep.keys.some((x) => x.fingerprint === newFp)) return err(409, "key_exists", "这个 key 已经在了");
    ep.keys.push(mkKey(key, { name: body.name !== undefined ? String(body.name) : "", priority: body.priority !== undefined ? body.priority : 0 }));
    return ok({ fingerprint: newFp, label: maskKey(key) });
  }
  if (p === "/api/panel/relay/key/remove") {
    const hit = keyByFp(String(body.fingerprint || ""));
    if (!hit) return err(404, "key_not_found", "key 不存在");
    hit.ep.keys.splice(hit.ep.keys.indexOf(hit.k), 1);
    return ok({ fingerprint: hit.k.fingerprint });
  }
  if (p === "/api/panel/relay/key/toggle") {
    const hit = keyByFp(String(body.fingerprint || ""));
    if (!hit) return err(404, "key_not_found", "key 不存在");
    if (typeof body.disabled !== "boolean") return err(400, "invalid_request", "disabled 必须是布尔");
    hit.k.enabled = !body.disabled;
    if (hit.k.enabled) { hit.k.cool_until = ZERO; hit.k.cool_kind = ""; hit.k.consec_fails = 0; }   // 启用清冷却/失败计数
    return ok({ fingerprint: hit.k.fingerprint, disabled: body.disabled });
  }
  if (p === "/api/panel/relay/key/priority") {
    const hit = keyByFp(String(body.fingerprint || ""));
    if (!hit) return err(404, "key_not_found", "key 不存在");
    if (!validPrio(body.priority)) return err(400, "invalid_request", "优先级是 0 或正整数");
    hit.k.priority = body.priority;
    return ok({ fingerprint: hit.k.fingerprint, priority: body.priority });
  }
  return err(404, "not_found", "no such route");
}

const server = http.createServer(async (req, res) => {
  const u = new URL(req.url, "http://x");
  const authed = AUTH || /wb2api_panel=1/.test(req.headers.cookie || "");

  if (u.pathname === "/api/panel/login" && req.method === "POST") {
    res.setHeader("Set-Cookie", "wb2api_panel=fixture; Path=/; HttpOnly; SameSite=Strict; Max-Age=86400");
    return json(res, 200, { ok: true, data: { expires_at: plus(86400e3) } });
  }
  if (u.pathname === "/api/panel/logout") {
    res.setHeader("Set-Cookie", "wb2api_panel=; Path=/; HttpOnly; Max-Age=0");
    return json(res, 200, { ok: true, data: {} });
  }
  if (u.pathname === "/api/panel/session") {
    if (!authed) return json(res, 401, { ok: false, error: { code: "panel_unauthorized", message: "未登录" } });
    return json(res, 200, { ok: true, data: { username: "admin", expires_at: plus(86400e3) } });
  }
  if (u.pathname === "/api/panel/accounts") {
    if (!authed) return json(res, 401, { ok: false, error: { code: "panel_unauthorized", message: "未登录" } });
    if (STATE === "error") return json(res, 500, { ok: false, error: { code: "internal_error", message: "boom" } });
    if (STATE === "empty") return json(res, 200, { ok: true, data: { pools: [] } });
    accountsCalls++;
    if (STATE === "errorafter" && accountsCalls > 1) {
      // 第二次调用起接口 500：测快照保留 + 全局时间戳置灰 + 「异常」不重算
      return json(res, 500, { ok: false, error: { code: "internal_error", message: "boom" } });
    }
    if (STATE === "missingafter" && accountsCalls > 1) {
      // 第二次调用起 trae 数据源坏：测前端客户端快照顶替 + banner 快照时刻
      const pools = accounts();
      const t = pools[0];
      t.exists = false; t.updated_at = null; t.status = "unknown"; t.status_reason = null;
      t.quota = null; t.summary = { count: 0, enabled: 0, healthy: 0 }; t.rows = [];
      return json(res, 200, { ok: true, data: { pools } });
    }
    return json(res, 200, { ok: true, data: { pools: accounts() } });
  }
  if (u.pathname === "/api/panel/relay/status" && req.method === "GET") {
    if (!authed) return json(res, 401, { ok: false, error: { code: "panel_unauthorized", message: "未登录" } });
    if (process.env.RELSTATE === "error") return json(res, 500, { ok: false, error: { code: "internal_error", message: "boom" } });
    if (process.env.RELSTATE === "empty") return json(res, 200, { ok: true, data: { endpoints: [], summary: { endpoints: 0, keys: 0, healthy_keys: 0 } } });
    return json(res, 200, { ok: true, data: statusData() });
  }
  if (u.pathname.indexOf("/api/panel/relay/") === 0 && req.method === "POST") {
    if (!authed) return json(res, 401, { ok: false, error: { code: "panel_unauthorized", message: "未登录" } });
    const body = await readBody(req);
    if (!body) return json(res, 400, { ok: false, error: { code: "invalid_request", message: "请求体不是 JSON" } });
    return relayWrite(u.pathname, body, res);
  }
  if (u.pathname === "/__probe") {
    // iframe 内视口不受 Edge 最小窗口宽度钳制，可测真实 375/768 版式
    const html = `<!doctype html><meta charset=utf-8><style>body{margin:0;background:#3a3a3c}iframe{border:0;display:block;background:#fff}#label{font:12px monospace;color:#fff;padding:4px;white-space:pre-wrap}#out{font:11px monospace;color:#fff;background:#000;margin:0;padding:6px;white-space:pre-wrap}</style>
<div id="label">loading…</div><pre id="out"></pre><iframe id="f"></iframe>
<script>
const w = Number(new URLSearchParams(location.search).get("w") || 375);
const hParam = Number(new URLSearchParams(location.search).get("h") || 0);
const f = document.getElementById("f");
f.style.width = w + "px";
f.style.height = (hParam || 2000) + "px";
f.src = new URLSearchParams(location.search).get("path") || "/";
f.onload = () => setTimeout(() => {
  const d = f.contentDocument;
  if (new URLSearchParams(location.search).get("x") === "1") {
    const b = d.querySelector('[data-toggle="1"]') || d.querySelector('[data-toggle="0"]');
    if (b) b.click();
  }
  if (new URLSearchParams(location.search).get("r") === "1") {
    const rb = d.getElementById("btn-refresh");
    if (rb) rb.click();
  }
  const vw = d.documentElement.clientWidth;
  const scrollW = d.scrollingElement.scrollWidth;
  const bad = [];
  d.querySelectorAll("*").forEach(el => {
    const r = el.getBoundingClientRect();
    if (r.right > vw + 1 && r.width > 0 && r.height > 0) {
      const cls = String(el.className && el.className.baseVal !== undefined ? el.className.baseVal : el.className || "").split(" ")[0];
      bad.push(el.tagName + "." + cls + " w=" + Math.round(r.width) + " right=" + Math.round(r.right));
    }
  });
  f.style.height = hParam ? f.style.height : (Math.max(1200, d.scrollingElement.scrollHeight) + "px");
  // 量化指标：按钮命中区（含 padding 的 border-box）+ 输入框 computed 字号（QA F2/F3 复检口径）
  const br = d.getElementById("btn-refresh");
  let hit = "none";
  if (br) { const r = br.getBoundingClientRect(); hit = Math.round(r.width) + "x" + Math.round(r.height); }
  const r2 = d.querySelector("#btn-retry, #btn-retry-2");
  let hitR = "none";
  if (r2) { const rr = r2.getBoundingClientRect(); hitR = (r2.id || "retry") + ":" + Math.round(rr.width) + "x" + Math.round(rr.height); }
  const inp = d.querySelector(".field input");
  const fs = inp ? getComputedStyle(inp).fontSize : "-";
  document.getElementById("label").textContent = "IFRAME w=" + w + " vw=" + vw + " scrollW=" + scrollW + " overflowN=" + bad.length + "\\nhit=" + hit + " hitR=" + hitR + " inputFs=" + fs;
  document.getElementById("out").textContent = bad.slice(0, 30).join("\\n");
  setTimeout(() => { if (!hParam) f.style.height = Math.max(1200, d.scrollingElement.scrollHeight) + "px"; }, 500);
}, 1200);
</script>`;
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    return res.end(html);
  }
  if (u.pathname === "/" || u.pathname === "/login") {
    if (AUTH && !authed) res.setHeader("Set-Cookie", "wb2api_panel=fixture; Path=/; HttpOnly; SameSite=Strict; Max-Age=86400");
    let html = fs.readFileSync(HTML, "utf-8");
    if (process.env.DEBUG === "1") {
      html = html.replace("</body>", `<script>
setTimeout(() => {
  const vw = document.documentElement.clientWidth;
  const bad = [];
  document.querySelectorAll("*").forEach(el => {
    const r = el.getBoundingClientRect();
    if (r.right > vw + 1 && el.closest("[style*='z-index:99999']") === null) {
      bad.push(el.tagName + "." + String(el.className || "").split(" ")[0] + " w=" + Math.round(r.width) + " right=" + Math.round(r.right));
    }
  });
  const d = document.createElement("div");
  d.style.cssText = "position:fixed;left:0;top:0;z-index:99999;background:#c00;color:#fff;font:11px monospace;padding:6px;white-space:pre-wrap;width:365px";
  d.textContent = "vw=" + vw + " scrollW=" + document.scrollingElement.scrollWidth + "\\n" + bad.slice(0, 25).join("\\n");
  document.body.appendChild(d);
}, 600);
</script></body>`);
    }
    if (process.env.REFRESH === "1") {
      html = html.replace("</body>", `<script>
setTimeout(() => {
  const rb = document.getElementById("btn-refresh");
  if (rb) rb.click();
}, 600);
</script></body>`);
    }
    if (process.env.EXPAND === "1") {
      html = html.replace("</body>", `<script>
setTimeout(() => {
  const b = document.querySelector('[data-toggle="1"]');
  if (b) b.click();
}, 400);
</script></body>`);
    }
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    return res.end(html);
  }
  res.writeHead(404); res.end();
});
server.listen(PORT, "127.0.0.1", () => console.log("fixture listening " + PORT + " AUTH=" + AUTH + " STATE=" + STATE));
