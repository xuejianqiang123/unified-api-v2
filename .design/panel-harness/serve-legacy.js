// legacy 复用 mock 夹具（临时工具，不在仓库内；仅用于旧面板跑实物取证）
// 端口 8932——与现役 8931 M2 夹具完全隔离，serve.js 一行未动。
// 形状铁则（team-lead 原令）：以旧 HTML（panel/index.html，2026-12-01 换壳正位）的读取代码为准，不是新契约。
// 每个响应的字段都注明 legacy 读取行号（panel/index.html = Go panelweb/index.html 适配版，2176 行）。
// 每个请求落一行日志 = 「为跑起来做的最小数据适配」的留痕证据。
const http = require("http");
const fs = require("fs");

const PORT = Number(process.env.PORT || 8932);
const HTML = "D:/AI-Workspaces/unified-api/unified-api-v2/python_migration/unified_api/panel/index.html";

// ---- 时间口径：Go 时代 ISO8601 +08:00（fmtTime :497-502 直接 new Date(iso)） ----
function iso8(ms) {
  const d = new Date(ms + 8 * 3600e3);
  const p = (n) => String(n).padStart(2, "0");
  return d.getUTCFullYear() + "-" + p(d.getUTCMonth() + 1) + "-" + p(d.getUTCDate()) +
    "T" + p(d.getUTCHours()) + ":" + p(d.getUTCMinutes()) + ":" + p(d.getUTCSeconds()) + "+08:00";
}
const NOW = Date.now();
const H = 3600e3;

// ---- GET /overview (:543-611) + /activity (:543, :598-608, :981-987, :1593-1618) ----
function overview() {
  // d.usage (:546-552)；d.workbuddy/d.doubao.data (:544，读而未用，保持存在)
  return {
    usage: { today_req: 1284, total_req: 96431, today_tokens: 1820443, total_tokens: 15233810 },
    workbuddy: {}, doubao: { data: {} },
    // d.provider_order.order/source (:570,:573,:592)；默认序 ['doubao','workbuddy','trae']
    provider_order: { order: ["doubao", "workbuddy", "trae"], source: "config" },
    // d.providers[n].healthy/total/enabled (:570,:577-580)；p.relay 存在即追加行 (:574)
    providers: {
      doubao: { healthy: 1, total: 1 },
      workbuddy: { healthy: 3, total: 3 },
      trae: { healthy: 1, total: 1 },
      loomy: { healthy: 1, total: 1 },
      codearts: { healthy: 1, total: 1 },
      relay: { healthy: 3, total: 5, enabled: true },
    },
    selection_mode: "weighted", // :563 act.selection_mode || d.selection_mode
  };
}
function activity() {
  return {
    selection_mode: "weighted", // :987
    in_flight: { doubao: 0, workbuddy: 2, trae: 0, relay: 1, loomy: 0, codearts: 0 }, // :570,:589
    last5m: { workbuddy: { requests: 23 }, doubao: { requests: 41 }, ok: 61 }, // :598-600
    window: { count: 37, capacity: 500 }, // :606-607
    // renderRecent (:523-536)：at/provider/alias/model_name/model/account/status/superseded/ms/tokens/stream
    recent: [
      { at: iso8(NOW - 2 * 60e3), provider: "doubao", alias: "deepseek-v4-flash", model_name: "deepseek-v4.1-flash", model: "9", account: "main", status: 200, superseded: false, ms: 1841, tokens: 2213, stream: true },
      { at: iso8(NOW - 6 * 60e3), provider: "workbuddy", alias: "claude-sonnet-4-5", model_name: "claude-sonnet-4-5", model: "", account: "阿强(12345678)", status: 200, superseded: false, ms: 3211, tokens: 5120, stream: false },
      { at: iso8(NOW - 11 * 60e3), provider: "relay", alias: "deepseek-v4-flash", model_name: "deepseek-v4.1-flash-pay10pct", model: "", account: "智能网关 / sk-***A9x2", status: 200, superseded: false, ms: 2450, tokens: 1830, stream: true },
      { at: iso8(NOW - 18 * 60e3), provider: "trae", alias: "claude-sonnet-4-5", model_name: "claude-sonnet-4-5", model: "", account: "", status: 200, superseded: false, ms: 4102, tokens: 8930, stream: true },
      { at: iso8(NOW - 24 * 60e3), provider: "doubao", alias: "deepseek-v4-flash", model_name: "deepseek-v4.1-flash", model: "9", account: "account2", status: 429, superseded: true, ms: 312, tokens: 0, stream: false },
      { at: iso8(NOW - 25 * 60e3), provider: "workbuddy", alias: "deepseek-v4-flash", model_name: "deepseek-v4-flash", model: "", account: "Momo(22345678)", status: 200, superseded: false, ms: 2760, tokens: 1440, stream: false },
    ],
    // act.accounts[*].provider/account/in_flight/requests/ok/fail/avg_ms/last_at (:982-983, :1130-1136)
    accounts: [
      { provider: "workbuddy", account: "阿强(12345678)", in_flight: 1, requests: 412, ok: 408, fail: 4, avg_ms: 2841, last_at: iso8(NOW - 6 * 60e3) },
      { provider: "workbuddy", account: "Momo(22345678)", in_flight: 1, requests: 268, ok: 261, fail: 7, avg_ms: 3120, last_at: iso8(NOW - 25 * 60e3) },
      { provider: "doubao", account: "main", in_flight: 0, requests: 1284, ok: 1269, fail: 15, avg_ms: 1712, last_at: iso8(NOW - 2 * 60e3) },
      { provider: "doubao", account: "account2", in_flight: 0, requests: 412, ok: 398, fail: 14, avg_ms: 2031, last_at: iso8(NOW - 24 * 60e3) },
    ],
    // act.models[*] (:1599-1608)：model/provider/alias/requests/ok/fail/avg_ms/tokens/last_at
    models: [
      { model: "deepseek-v4.1-flash", provider: "doubao", alias: "deepseek-v4-flash", requests: 1696, ok: 1667, fail: 29, avg_ms: 1802, tokens: 2410333, last_at: iso8(NOW - 2 * 60e3) },
      { model: "claude-sonnet-4-5", provider: "workbuddy", alias: "claude-sonnet-4-5", requests: 680, ok: 669, fail: 11, avg_ms: 3011, tokens: 5220410, last_at: iso8(NOW - 6 * 60e3) },
      { model: "deepseek-v4.1-flash-pay10pct", provider: "relay", alias: "deepseek-v4-flash", requests: 214, ok: 210, fail: 4, avg_ms: 2380, tokens: 610233, last_at: iso8(NOW - 11 * 60e3) },
    ],
  };
}

// ---- GET /accounts (:965-1010, askCheckin :1736-1739, doubaoWebLogin :1326-1327) ----
function accounts() {
  return {
    // d.workbuddy[].uid/nickname/priority/disabled/manual_disabled/cooling (:995-999)
    workbuddy: [
      { uid: "1234567890abcdef", nickname: "阿强", priority: 1, disabled: false, cooling: false },
      { uid: "2234567890abcd01", nickname: "Momo", priority: 2, disabled: false, cooling: true },
      { uid: "3234567890abcd02", nickname: "", priority: 3, disabled: true, cooling: false },
    ],
    // d.doubao.accounts[].name/note/priority/disabled/cooling (:1003-1009)
    doubao: {
      accounts: [
        { name: "main", note: "公司主力", priority: 1, disabled: false, cooling: false },
        { name: "account2", note: "", priority: 0, disabled: false, cooling: false },
      ],
    },
    // d.trae.accounts 供 askCheckin (:1739) / doubaoWebLogin 轮询比对 (:1327)
    trae: { accounts: [{ id: "2091742335607939", label: "本机 cn" }] },
  };
}

// ---- GET /pool (:970, wbMeta :990-992, loadTasks :1662-1684) ----
function pool() {
  return {
    workbuddy: {
      // wbMeta：credits/cool_remaining_sec/consecutive_fails (:990-992)
      accounts: [
        { uid: "1234567890abcdef", nickname: "阿强", credits: 2841, cool_remaining_sec: 0, consecutive_fails: 0 },
        { uid: "2234567890abcd01", nickname: "Momo", credits: 1936, cool_remaining_sec: 212, consecutive_fails: 2 },
        { uid: "3234567890abcd02", nickname: "", credits: 402, cool_remaining_sec: 0, consecutive_fails: 0 },
      ],
      // checkins[].started_at/finished_at/ok/already/fail/skipped/results[] (:1662-1684)
      checkins: [
        {
          started_at: iso8(NOW - 5 * H), finished_at: iso8(NOW - 5 * H + 41e3),
          ok: 2, already: 1, fail: 0, skipped: 0, results: [],
        },
        {
          started_at: iso8(NOW - 29 * H), finished_at: iso8(NOW - 29 * H + 38e3),
          ok: 3, already: 0, fail: 0, skipped: 0, results: [],
        },
      ],
    },
  };
}

// ---- GET /trae/accounts (:1049-1066, loadTasks :1651-1655/:1693-1699) ----
function traeAccounts() {
  return {
    base_url: "http://127.0.0.1:8091", // :1049 window.__traeBase
    accounts: [
      {
        id: "2091742335607939", label: "本机 cn", source: "local", created_at: Math.floor((NOW - 72 * H) / 1000),
        is_valid: true, model_enabled: true, checked_in: true,
        credits: 2732.7, account_credits: { remaining: 2732.7 }, // :1051-1054
      },
    ],
  };
}

// ---- GET /loomy/accounts (:1012-1020) ----
function loomyAccounts() {
  return {
    accounts: [
      { name: "loomy-main", note: "Edge profile 导入", created_at: Math.floor((NOW - 240 * H) / 1000), permanent: 1280, daily: 120, credit_err: "" },
    ],
  };
}

// ---- GET /codearts/accounts (:1023-1046) ----
function codeartsAccounts() {
  return {
    accounts: [
      {
        name: "codearts-main", err: "", credits: 540, expiring: 30, expiring_known: true,
        package: "基础包", basic: 400, bonus: 140, on_demand: 0,
        expires_at: new Date(NOW + 240 * H).toISOString(), // :1041 STS 至
      },
    ],
  };
}

// ---- GET /relay/status (:639-645 根级 / :663-706 keys / :782-819 quota) ----
// 根级 d.enabled/d.healthy/d.total/d.endpoints——mock 与 Go 同形（真后端是 {ok,data} 信封，见差异清单）
function relayStatus() {
  return {
    enabled: true, healthy: 3, total: 5, // :644
    endpoints: [
      {
        name: "智能网关", base_url: "https://api.ai778899.top/v1", // :671
        model_map: { "deepseek-v4-flash": "deepseek-v4.1-flash-pay10pct" }, // :664
        priority: 1, // :666
        quota_configured: true, quota_user: "138****2210", // :784/:790（ep.quota_user 回显）
        // ep.quota[*] (:795-807)：enabled/window_used/window_limit/weekly_used/weekly_limit/
        // level_name/window_hours/window_reset_in/week_reset_in/exhausted/err
        quota: {
          enabled: true, window_used: 8, window_limit: 10, weekly_used: 22, weekly_limit: 30,
          level_name: "白银权益", window_hours: 5, window_reset_in: 2 * H / 1000,
          week_reset_in: 4 * 24 * 3600, exhausted: false, err: "",
        },
        // keys[*] (:684-704)：masked/fingerprint/name/priority/disabled/cooling/cool_kind/
        // cool_remaining_sec/success_count/err_total/last_used/last_err/consec_fails(:1077)
        keys: [
          {
            masked: "sk-***A9x2", fingerprint: "fc89db99637031db", name: "主机", priority: 1,
            disabled: false, cooling: false, cool_kind: "", cool_remaining_sec: 0,
            success_count: 519, err_total: 0, last_used: iso8(NOW - 11 * 60e3), last_err: "", consec_fails: 0,
          },
        ],
      },
      {
        name: "棱镜API", base_url: "https://prismdraw.com/v1",
        model_map: { "deepseek-v4-flash": "deepseek-v4.1-flash" },
        priority: 2,
        quota_configured: true, quota_user: "hi@prismdraw.com",
        quota: {
          enabled: true, window_used: 10, window_limit: 10, weekly_used: 30, weekly_limit: 30,
          level_name: "白银权益", window_hours: 5, window_reset_in: 3 * H / 1000,
          week_reset_in: 4 * 24 * 3600, exhausted: true, err: "",
        },
        keys: [
          {
            masked: "sk-***7hK1", fingerprint: "a3c1e5f70924b8dd", name: "主机", priority: 1,
            disabled: false, cooling: true, cool_kind: "quota", cool_remaining_sec: 9120, // :684 欠费冷却
            success_count: 214, err_total: 2, last_used: iso8(NOW - 3 * H), last_err: "", consec_fails: 2,
          },
          {
            masked: "sk-***mN4c", fingerprint: "be04d2a86f1c3390", name: "", priority: 0,
            disabled: true, cooling: false, cool_kind: "", cool_remaining_sec: 0,
            success_count: 8, err_total: 3, last_used: iso8(NOW - 46 * H),
            last_err: "model_not_found: woken 报 model_not_found（上游未开放该模型）", consec_fails: 3,
          },
        ],
      },
      {
        name: "备用站", base_url: "https://backup.example.com/v1",
        model_map: {}, priority: 3,
        quota_configured: false, quota_user: "", // :784-787 未配置额度 hint
        quota: null,
        keys: [],
      },
    ],
  };
}

// ---- GET /keys (:1545-1549) / /models (:1565-1572) ----
function keysInfo() {
  return {
    api_url: location_host + "/v1", // keyRow「API 地址」(:1546)；mock 里用实际 host 拼
    api_key: "sk-unified-7f3a9c2e8b41d650",
    models: ["deepseek-v4-flash", "claude-sonnet-4-5"],
  };
}
let location_host = "http://127.0.0.1:" + PORT;
function modelsInfo() {
  return {
    aliases: [ // a.alias/providers|provider/model/context_length/failover/auto_order (:1569-1572)
      { alias: "deepseek-v4-flash", providers: ["doubao", "relay"], model: "deepseek-v4-flash", context_length: "128k", failover: true, auto_order: 1 },
      { alias: "claude-sonnet-4-5", providers: ["workbuddy", "trae"], model: "claude-sonnet-4-5", context_length: "200k", failover: true, auto_order: 2 },
      { alias: "qwen3-coder", providers: ["loomy"], model: "qwen3-coder", context_length: "256k", failover: false, auto_order: 3 },
    ],
  };
}

// ---- GET /logs (:1611-1618) / /checkin (:1646-1650,:1685-1689) / /quota (:1508-1530) ----
function logsInfo() {
  return {
    doubao_usage: {
      usage: [ // r.name/key_id/requests/today_requests/today_tokens/last_ts(:1615-1618)
        { name: "main", requests: 1284, today_requests: 96, today_tokens: 182044, last_ts: Math.floor((NOW - 2 * 60e3) / 1000) },
        { name: "account2", key_id: "auto", requests: 412, today_requests: 18, today_tokens: 41203, last_ts: Math.floor((NOW - 24 * 60e3) / 1000) },
      ],
    },
  };
}
function checkinInfo() {
  return {
    workbuddy: { next: iso8(NOW + 17 * H) }, // :1646 c.workbuddy.next
    doubao: { enabled: true, hour: 9 }, // :1647-1649 dbS.enabled/dbS.hour
    doubao_log: {
      records: [ // r.ts/name/status/reward/message/days (:1685-1689,:1716-1729)
        { ts: Math.floor((NOW - 5 * H) / 1000), name: "main", status: "ok", reward: "+15 积分", message: "", days: 12 },
        { ts: Math.floor((NOW - 5 * H) / 1000), name: "account2", status: "already", message: "今日已签", days: 5 },
      ],
    },
  };
}
function quotaInfo() {
  return {
    accounts: [ // a.name/remaining/total/used/error (:1510,:1518-1529)
      { name: "main", remaining: 137, total: 200, used: 63 },
      { name: "account2", remaining: 24, total: 200, used: 176 },
    ],
  };
}

// ---- 写端点：Go 根级 {ok:true}（legacy 读 r.ok/r.err :746/:758/:895 等） ----
function writeOk(extra) { return Object.assign({ ok: true }, extra || {}); }

const GETS = {
  "/overview": overview,
  "/activity": activity,
  "/accounts": accounts,
  "/pool": pool,
  "/trae/accounts": traeAccounts,
  "/loomy/accounts": loomyAccounts,
  "/codearts/accounts": codeartsAccounts,
  "/relay/status": relayStatus,
  "/keys": keysInfo,
  "/models": modelsInfo,
  "/logs": logsInfo,
  "/checkin": checkinInfo,
  "/quota": quotaInfo,
};

const server = http.createServer((req, res) => {
  const u = new URL(req.url, "http://x");
  let body = "";
  req.on("data", (c) => (body += c));
  req.on("end", () => {
    console.log("[legacy-mock]", req.method, u.pathname, body ? body.slice(0, 200) : "");
    res.setHeader("Content-Type", "application/json; charset=utf-8");
    // legacy api() 拼 '/api/panel'+path（:437-445）——查表用剥掉前缀的短路径
    const p = u.pathname.startsWith("/api/panel") ? u.pathname.slice("/api/panel".length) || "/" : u.pathname;
    if (req.method === "GET" && GETS[p]) {
      res.end(JSON.stringify(GETS[p]()));
      return;
    }
    if (req.method === "GET" && (u.pathname === "/" || u.pathname === "/login")) {
      // /login：Go 侧是独立登录页（panelLoginHTML）；mock 只落一个占位 stub（不截图，非适配面）
      res.setHeader("Content-Type", "text/html; charset=utf-8");
      if (u.pathname === "/") {
        res.end(fs.readFileSync(HTML));
      } else {
        res.end("<!doctype html><meta charset=utf-8><title>登录</title><p>legacy /login 占位 stub（Go 侧为独立登录页）</p>");
      }
      return;
    }
    if (req.method === "POST" && u.pathname === "/api/panel/login") {
      res.end(JSON.stringify(writeOk()));
      return;
    }
    if (req.method === "POST" && u.pathname === "/api/panel/test") {
      // 测试台 (:1785-1793)：非流式读 d.choices[0].message.content
      res.end(JSON.stringify({ ok: true, choices: [{ message: { content: "（mock）测试台回声：请求已收到。" } }] }));
      return;
    }
    if (req.method === "POST" && u.pathname === "/api/panel/relay/key/test") {
      // testRelayKey 读 r.status/r.message (:952-960)
      res.end(JSON.stringify({ ok: true, status: 200, message: "连接正常（deepseek-v4-flash · 412ms）" }));
      return;
    }
    if (req.method === "POST" && u.pathname === "/api/panel/checkin") {
      // askCheckin 读 d.workbuddy.ok/d.doubao_ok/d.trae.ok (:1745-1748)
      res.end(JSON.stringify({ ok: true, workbuddy: { ok: true }, doubao_ok: true, trae: { ok: true } }));
      return;
    }
    if (req.method === "POST" && u.pathname === "/api/panel/pool/mode") {
      let m = "weighted";
      try { m = JSON.parse(body).mode || m; } catch (_) {}
      res.end(JSON.stringify(writeOk({ mode: m }))); // cycleMode 读 r.mode (:1223)
      return;
    }
    if (req.method === "POST") {
      res.end(JSON.stringify(writeOk()));
      return;
    }
    res.statusCode = 404;
    res.end(JSON.stringify({ ok: false, err: "unknown endpoint " + req.method + " " + u.pathname }));
  });
});
server.listen(PORT, "127.0.0.1", () => console.log("[legacy-mock] listening 127.0.0.1:" + PORT));
