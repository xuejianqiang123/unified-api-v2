
"use strict";
/* =====================================================================
 * 字段映射：契约信封（docs/面板契约-20261129.md §1.3）+ 行级扩展（待
 * 后端「实现注记」定稿；改名只动这一处）。扩展字段缺失时按设计 §7 显示「—」。
 * ===================================================================== */
const FIELD = {
  // —— 契约信封 ——
  pool: "pool", source: "source", exists: "exists", updatedAt: "updated_at",
  summary: "summary", rows: "rows",
  id: "id", label: "label", masked: "masked_credential",
  status: "status", enabled: "enabled",
  // —— 行级扩展（后端定稿 2026-11-30，见契约「实现注记」）——
  quota: "quota",                 // {value, unit} | null
  // [pending-type-decision]（契约 v1.2 §C）：现实恒 null；类型（点数 or 时刻）待源补齐后
  // 由架构师定案、后端同步，再落渲染。当前分支休眠；null 不显示 0（只在 >0 时出「今日到期」短语）。
  creditsExpiring: "credits_expiring",
  coolUntil: "cool_until",
  lastErr: "last_err",
  success: "success_count", fails: "err_total",
  statusReason: "status_reason"   // 池级 all_disabled|token_expired|negative_balance；行级 disabled|token_expired|negative_balance；null
};

const COPY = {
  h1: "账号池总览",
  dash: "—",
  noQuota: "该池暂不记录额度",
  emptyPool: "还没有账号。用 CLI 导入后这里会出现",
  emptyAll: "五个池子都还没有账号。导入方式见 docs/文件运维手册.md",
  errApi: "/api/panel/accounts 没响应",   // 设计 §7 勘误（2026-11-29）：错误文案端点名用 /api/panel/accounts
  refreshing: "更新中…",
  loginFail: "用户名或密码不对",
  sessionExpired: "登录已过期，请重新登录",
  tipQuota: "剩余额度/时长：trae 与号池显示点数；relay 显示可用 key 数；豆包 / Loomy / CodeArts 暂不记录额度，显示 —"
};
const WORD = { ok: "健康", cooling: "冷却", failed: "失效", unknown: "未知" };
const RANK = { failed: 3, cooling: 2, unknown: 1, ok: 0 };
// status_reason → 证据短语（池级 all_disabled / 行级 disabled，契约 §8.2 + 设计 §4.3）
const REASON_PHRASE = {
  all_disabled: "全部停用", disabled: "已停用",
  token_expired: "凭证过期", negative_balance: "余额为负"
};
const LOW_QUOTA = 100;   // 低额度阈值（设计 §4.3：100 点，后端可配是后续事）
const MANUAL_URL = "docs/文件运维手册.md";

/* ===================== 工具 ===================== */
const $ = (id) => document.getElementById(id);
function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
function fmtNum(n) {
  if (typeof n !== "number" || !isFinite(n)) return null;
  return new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 }).format(n);
}
function pad2(n) { return String(n).padStart(2, "0"); }
function fmtHMS(d) { return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds()); }
function fmtHM(d) { return pad2(d.getHours()) + ":" + pad2(d.getMinutes()); }
function parseTime(s) {
  if (!s) return null;
  const d = new Date(s);
  return isNaN(d.getTime()) ? null : d;
}
function nextDay4am(now) {           // 与 pool.py::next_day_4am 同语义
  const d = new Date(now);
  if (d.getHours() < 4) { d.setHours(4, 0, 0, 0); return d; }
  d.setDate(d.getDate() + 1); d.setHours(4, 0, 0, 0); return d;
}
function fmtCountdown(ms) {
  const mins = Math.max(0, Math.round(ms / 60000));
  const h = Math.floor(mins / 60), m = mins % 60;
  if (h === 0) return m + " 分后";
  return h + " 小时 " + m + " 分后";
}
function normStatus(s) {
  const v = String(s || "").toLowerCase();
  if (v === "ok" || v === "healthy") return "ok";
  if (v === "cooling" || v === "cool" || v === "cooldown") return "cooling";
  if (v === "failed" || v === "fail" || v === "invalid") return "failed";
  return "unknown";
}
function worstStatus(list) {
  return list.reduce((w, s) => (RANK[s] > RANK[w] ? s : w), "ok");
}
function stHtml(status, word) {
  return '<span class="st st-' + status + '"><span class="dot" aria-hidden="true"></span>' +
         '<span class="st-word">' + esc(word || WORD[status]) + "</span></span>";
}

/* ===================== 状态 ===================== */
const state = {
  view: "login",          // login | main
  pools: null,            // 上次成功的 pools 数据（失败时保留）
  lastGoodAt: null,       // 快照时刻（Date）
  firstLoadDone: false,
  refreshing: false,
  error: null,            // { kind: "api" | "file", source?: string, hasSnapshot: bool }
  sessionExpired: false,
  expanded: new Set(),    // 展开的池索引
  // 客户端快照缓存（后端「不猜不补」：exists=false 时 rows=[]/quota=null，快照只能由前端自留）
  snapshots: new Map(),   // 池名 → { entry, at: Date|成功响应时刻 }
  fileSnapAt: null        // 本次数据源错误所顶替的快照时刻（banner 用）
};

/* ===================== API（统一信封，契约 §1.1） ===================== */
async function api(path, opts) {
  let res;
  try {
    res = await fetch(path, Object.assign({ credentials: "same-origin" }, opts));
  } catch (e) {
    const err = new Error("network");
    err.code = "network_error";
    throw err;
  }
  let body = null;
  try { body = await res.json(); } catch (e) { /* 非 JSON 兜底 */ }
  if (res.ok && body && body.ok === true) return body.data;
  const err = new Error((body && body.error && body.error.message) || ("HTTP " + res.status));
  err.code = (body && body.error && body.error.code) || ("http_" + res.status);
  err.status = res.status;
  // login_locked 的 retry_after_seconds 契约定案：顶层 data 槽（实现注记 2026-11-30）；error 槽一并读是防御性兜底
  err.retryAfter = (body && body.data && body.data.retry_after_seconds) ??
                   (body && body.error && body.error.retry_after_seconds) ?? null;
  throw err;
}

function handleAuthError(e) {
  if (e.code === "panel_unauthorized" || e.status === 401) {
    state.sessionExpired = true;
    showLogin();
    return true;
  }
  return false;
}

/* ===================== 视图切换 ===================== */
function showLogin() {
  state.view = "login";
  $("view-login").classList.remove("hidden");
  $("view-main").classList.add("hidden");
  $("topbar").classList.add("hidden");
  $("session-bar").classList.toggle("hidden", !state.sessionExpired);
}
function showMain() {
  state.view = "main";
  state.sessionExpired = false;
  $("view-login").classList.add("hidden");
  $("view-main").classList.remove("hidden");
  $("topbar").classList.remove("hidden");
}

/* ===================== 渲染：KPI ===================== */
function renderKPI(pools) {
  const list = pools || [];
  const nPools = list.length;
  let nAccounts = 0, nBad = 0;
  for (const p of list) {
    const s = p[FIELD.summary] || {};
    nAccounts += s.count || 0;
    nBad += Math.max(0, (s.count || 0) - (s.healthy || 0));
  }
  $("kpi-pools").textContent = pools ? String(nPools) : COPY.dash;
  $("kpi-accounts").textContent = pools ? String(nAccounts) : COPY.dash;
  const bad = $("kpi-bad");
  bad.textContent = pools ? String(nBad) : COPY.dash;
  bad.classList.toggle("is-danger", nBad > 0);
}
function renderDaycut() {
  const now = new Date();
  $("kpi-daycut-sub").textContent = fmtCountdown(nextDay4am(now) - now);
}

/* ===================== 渲染：派生 ===================== */
function deriveRow(r, now) {
  const coolRaw = r[FIELD.coolUntil] || null;
  const coolUntil = parseTime(coolRaw);
  return {
    raw: r,
    id: r[FIELD.id] || "",
    label: r[FIELD.label] || "",
    masked: r[FIELD.masked] || "",
    status: normStatus(r[FIELD.status]),
    enabled: r[FIELD.enabled] !== false,
    cooling: !!(coolUntil && coolUntil.getTime() > now.getTime()),
    coolUntil, coolRaw,
    lastErr: r[FIELD.lastErr] || null,
    quota: r[FIELD.quota] || null,
    expiring: typeof r[FIELD.creditsExpiring] === "number" ? r[FIELD.creditsExpiring] : null,
    success: typeof r[FIELD.success] === "number" ? r[FIELD.success] : null,
    fails: typeof r[FIELD.fails] === "number" ? r[FIELD.fails] : null,
    reason: r[FIELD.statusReason] || null
  };
}
// 时间取服务器字面钟面（ISO +08:00 自带偏移）；浏览器时区不同时也不跑偏
function rawHM(s) {
  const m = String(s || "").match(/T(\d{2}:\d{2})/);
  return m ? m[1] : null;
}
function coolPhrase(d, raw) {
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const day = 86400000;
  const t = d.getTime();
  const hm = rawHM(raw) || fmtHM(d);
  if (t < today + day) return "冷却至 " + hm;
  if (t < today + 2 * day) return "明 " + hm + " 恢复";
  return (d.getMonth() + 1) + "月" + d.getDate() + "日 " + hm + " 恢复";
}
function isNegativeBalance(row) {
  return row.reason === "negative_balance" ||
    (row.lastErr && (row.lastErr.indexOf("insufficient_user_quota") >= 0 || row.lastErr.indexOf("余额为负") >= 0));
}
function isTokenExpired(row) {
  return row.reason === "token_expired" ||
    (row.lastErr && (row.lastErr.indexOf("凭证过期") >= 0 || row.lastErr.indexOf("token") >= 0 && row.lastErr.indexOf("expir") >= 0));
}
function derivePool(p, now) {
  const rowsRaw = Array.isArray(p[FIELD.rows]) ? p[FIELD.rows] : [];
  const rows = rowsRaw.map((r) => deriveRow(r, now));
  const summary = p[FIELD.summary] || {};
  const count = typeof summary.count === "number" ? summary.count : rows.length;
  const enabled = typeof summary.enabled === "number" ? summary.enabled : rows.filter((r) => r.enabled).length;
  const healthy = typeof summary.healthy === "number" ? summary.healthy : rows.filter((r) => r.status === "ok").length;
  // 设计 §4.4：数据源读不到（exists=false）→ 该池行红「失效」，快照数字保留，细节由「最近错误」列承担
  const exists = p[FIELD.exists] !== false;
  const status = !exists ? "failed"
    : (p[FIELD.status] ? normStatus(p[FIELD.status]) : worstStatus(rows.map((r) => r.status)));

  // 池级读数（后端逐池映射：trae=剩余点数、relay=可用 key 数、其余 null → 「—」）
  const quota = p[FIELD.quota] && typeof p[FIELD.quota].value === "number" ? p[FIELD.quota] : null;
  const expiring = rows.reduce((a, r) => a + (r.expiring || 0), 0);

  // 状态说明 = 状态词的证据短语（设计 §4.3/§7）。池级 status_reason 由后端定案，优先；否则行级回推
  const parts = [];
  const poolReason = p[FIELD.statusReason] || null;
  if (!exists) {
    // 设计 §4.3 勘误：exists=false 的失效证据短语 =「读不到 <文件名>」（状态说明列；完整路径在顶部提示条）
    const base = String(p[FIELD.source] || "").split(/[\\/]/).pop() || "accounts.json";
    parts.push("读不到 " + base);
  } else if (status === "failed") {
    if (poolReason && REASON_PHRASE[poolReason]) parts.push(REASON_PHRASE[poolReason]);
    else if (rows.length && rows.every((r) => !r.enabled)) parts.push("全部停用");
    else if (rows.some(isNegativeBalance)) parts.push("余额为负");
    else if (rows.some(isTokenExpired)) parts.push("凭证过期");
    // 无对应判定短语时不编词：证据留「—」，细节由「最近错误」列承担
  }
  const coolingRows = exists ? rows.filter((r) => r.cooling) : [];
  if (coolingRows.length) {
    const latestRow = coolingRows.reduce((m, r) => (!m || r.coolUntil > m.coolUntil ? r : m), null);
    if (latestRow) parts.push(coolPhrase(latestRow.coolUntil, latestRow.coolRaw));
  }
  // pending-type-decision 分支（休眠）：credits_expiring 恒 null 时不渲染任何数字/短语
  if (expiring > 0) parts.push("其中 " + fmtNum(expiring) + " 点今日到期");

  // 最近错误：失效行优先（设计 §4.2 示例即余额为负），再退非 ok 行、任意行
  const errRow = rows.find((r) => r.status === "failed" && r.lastErr) ||
                 rows.find((r) => r.status !== "ok" && r.lastErr) ||
                 rows.find((r) => r.lastErr) || null;

  return {
    raw: p, rows, status,
    name: p[FIELD.pool] || COPY.dash,
    source: p[FIELD.source] || "",
    exists,
    updatedAt: parseTime(p[FIELD.updatedAt]),
    count, enabled, healthy,
    quota, expiring,
    evidence: parts.length ? parts.join(" · ") : null,
    // 最近错误 = 行级 last_err（设计 §4.2 列语义）；数据源错误的「读不到」短语在状态说明列，不占此列
    lastErr: errRow ? errRow.lastErr : null
  };
}

/* ===================== 渲染：主表 ===================== */
function quotaCellHtml(d) {
  if (!d.quota) {
    return '<div class="reading is-none">' + COPY.dash + "</div>" +
           '<div class="sub-note">' + COPY.noQuota + "</div>";
  }
  const low = (d.quota.unit === "点" && d.quota.value < LOW_QUOTA) || d.expiring > 0;
  const v = fmtNum(d.quota.value);
  // 「其中 X 点今日到期」按 §4.2 只进「状态说明」列，此处不重复
  return '<div class="reading' + (low ? " is-low" : "") + '"><span>' + esc(v) + "</span>" +
         '<span class="unit">' + esc(d.quota.unit) + "</span></div>";
}
function detailRowsHtml(d) {
  return d.rows.map((r) => {
    const id8 = r.id ? r.id.slice(0, 8) : COPY.dash;
    const counts = (r.success == null && r.fails == null) ? null :
      (r.success == null ? "—" : r.success) + " / " + (r.fails == null ? "—" : r.fails);
    const quota = r.quota
      ? '<div class="a-quota">' + esc(fmtNum(r.quota.value)) + " " + esc(r.quota.unit) + "</div>"
      : '<div class="a-quota is-none">' + COPY.dash + "</div>";
    return '<div class="acct">' +
      '<div class="a-id-wrap"><div class="a-label">' + esc(r.label || r.id || COPY.dash) + "</div>" +
      '<div class="a-id"><span>' + esc(id8) + "</span><span>" + esc(r.masked || COPY.dash) + "</span>" +
      '<button class="copy-btn" type="button" data-copy="' + esc(r.id) + '" title="复制账号 ID" aria-label="复制账号 ID">' +
      '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>' +
      "</button>" +
      '<span class="copy-flash" data-flash></span></div></div>' +
      quota +
      "<div>" + stHtml(r.status) +
      (r.reason && REASON_PHRASE[r.reason] ? ' <span class="a-reason">' + esc(REASON_PHRASE[r.reason]) + "</span>" : "") +
      "</div>" +
      '<div class="a-err" title="' + esc(r.lastErr || "") + '">' + esc(r.lastErr || COPY.dash) + "</div>" +
      '<div class="a-counts' + (counts ? "" : " is-none") + '">' + esc(counts || COPY.dash) + "</div>" +
      "</div>";
  }).join("");
}
function renderTable() {
  const body = $("pools-body");
  const pools = state.pools;

  if (!pools) { body.innerHTML = ""; return; }
  if (pools.length === 0) {
    // 全空：表格位置完整空态（一句说明 + 下一步，链接用 accent）
    body.innerHTML = '<tr><td colspan="6"><div class="empty-block">' +
      esc(COPY.emptyAll.replace("docs/文件运维手册.md", "")) +
      '<a href="' + esc(MANUAL_URL) + '">docs/文件运维手册.md</a></div></td></tr>';
    return;
  }

  const now = new Date();
  const frag = pools.map((p, i) => {
    const d = derivePool(p, now);
    const open = state.expanded.has(i);
    const errText = d.lastErr || "";
    const detail = '<tr class="detail-row' + (open ? " is-open" : "") + '" id="detail-row-' + i + '">' +
      '<td colspan="6"><div class="detail-wrap" id="detail-wrap-' + i + '"' + (open ? ' style="height:auto"' : "") + '>' +
      '<div class="detail-inner">' +
      '<div class="detail-head"><span>账号明细</span><span>' +
      (d.updatedAt ? "数据更新 " + fmtHMS(d.updatedAt) : "") + "</span></div>" +
      (d.rows.length ? detailRowsHtml(d) : '<div class="a-err">' + esc(COPY.emptyPool) + "</div>") +
      "</div></div></td></tr>";

    return '<tr class="pool-row' + (open ? " is-open" : "") + '" data-row="' + i + '">' +
      '<td class="c-pool">' +
      '<div class="pool-name">' + stHtml(d.status) + esc(d.name) + "</div>" +
      '<div class="pool-meta">' + esc(d.count) + " 个账号</div>" +
      "</td>" +
      '<td class="c-health"><div class="ratio">' + esc(d.healthy) + "/" + esc(d.count) + "</div>" +
      '<div class="sub-note" style="text-align:left">可用/总数</div></td>' +
      '<td class="c-quota">' + quotaCellHtml(d) + "</td>" +
      '<td class="c-status"><div class="evidence' + (d.evidence ? "" : " is-none") + '">' +
      (d.status === "failed" ? '<svg class="tri" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg>' : "") +
      esc(d.evidence || COPY.dash) + "</div>" +
      '<div class="mid-err" title="' + esc(errText) + '">' + esc(errText || COPY.dash) + "</div></td>" +
      '<td class="c-err"><div class="err-cell" title="' + esc(errText) + '">' +
      esc(errText || COPY.dash) + "</div></td>" +
      /* ≤640 第二行组合行：健康 列读数 · 状态说明 · 最近错误（字段不丢，只是换行） */
      '<td class="c-m2"><div class="m2">' +
      (d.status === "failed" ? '<svg class="m2-tri" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg>' : "") +
      esc("健康 " + d.healthy + "/" + d.count) +
      (d.evidence ? " · " + esc(d.evidence) : "") +
      (errText ? " · " + esc(errText) : "") +
      "</div></td>" +
      '<td class="c-exp"><button class="chev" type="button" data-toggle="' + i + '" aria-expanded="' + (open ? "true" : "false") + '" aria-controls="detail-wrap-' + i + '" aria-label="展开 ' + esc(d.name) + ' 明细">' +
      '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>' +
      "</button></td>" +
      "</tr>" + detail;
  }).join("");

  body.innerHTML = frag;
}
function renderSkeleton() {
  const bar = (w) => '<div class="sk-bar" style="width:' + w + '"></div>';
  const row = '<tr class="pool-row" aria-hidden="true">' +
    '<td class="c-pool">' + bar(120) + "</td>" +
    '<td class="c-health">' + bar(40) + "</td>" +
    '<td class="c-quota">' + bar(80) + "</td>" +
    '<td class="c-status">' + bar(140) + "</td>" +
    '<td class="c-err">' + bar(100) + "</td>" +
    '<td class="c-exp">' + bar(20) + "</td>" +
    "</tr>";
  $("pools-body").innerHTML = row + row + row + row + row;
}
function renderErrorBlock() {
  $("pools-body").innerHTML = '<tr><td colspan="6"><div class="err-block">' +
    '<div class="msg"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg>' +
    "<span>" + esc(COPY.errApi) + "</span></div>" +
    '<div><button class="btn btn-strong" type="button" id="btn-retry-2">重试</button></div>' +
    "</div></td></tr>";
  $("btn-retry-2").addEventListener("click", () => loadAccounts({ refresh: true }));
}

/* ===================== 渲染：错误条 + 元行 ===================== */
function renderBanner() {
  const el = $("banner");
  const e = state.error;
  if (!e) { el.classList.add("hidden"); return; }
  // 「显示 HH:MM 的快照」时刻：数据源错误取被顶替快照的缓存时刻；接口错误取上次成功响应时刻
  const snapAt = e.kind === "file" ? state.fileSnapAt : state.lastGoodAt;
  const snap = snapAt ? " · 显示 " + fmtHMS(snapAt) + " 的快照" : "";
  $("banner-text").textContent = (e.kind === "file" ? "读不到 " + e.source : COPY.errApi) + snap;
  el.classList.remove("hidden");
}
function renderMeta() {
  const ts = $("meta-ts");
  if (state.lastGoodAt) {
    ts.textContent = "更新于 " + fmtHMS(state.lastGoodAt);
    // 设计 §4.4 勘误：接口错误 = 面板失明 → 全局时间戳置灰（刷新中同）
    ts.classList.toggle("is-dim", state.refreshing || (state.error && state.error.kind === "api"));
  } else {
    ts.textContent = "更新于 —";
    ts.classList.add("is-dim");
  }
  $("meta-loading").classList.toggle("hidden", !state.refreshing);
}

/* ===================== 数据加载 ===================== */
async function loadAccounts(opts) {
  const refresh = !!(opts && opts.refresh);
  if (refresh) {
    state.refreshing = true;
    $("refresh-icon").classList.add("spin");
    renderMeta();
  } else if (!state.firstLoadDone) {
    renderSkeleton();
  }
  try {
    const data = await api("/api/panel/accounts", { method: "GET" });
    const pools = (data && Array.isArray(data.pools)) ? data.pools : [];

    // exists=false 钉死形状（后端不猜不补：rows=[]、quota=null、updated_at=null、summary 全 0）。
    // 设计 §4.4「失败时数据不许消失——保留上次快照」：用前端缓存的上次成功池数据顶替，
    // 快照时刻取客户端上次成功响应时刻（后端不给旧值）。
    const now = new Date();
    let fileSnapAt = null;
    const merged = pools.map((p) => {
      const name = p[FIELD.pool];
      if (p[FIELD.exists] !== false) {
        state.snapshots.set(name, { entry: p, at: now });
        return p;
      }
      const snap = state.snapshots.get(name);
      if (!snap) return p;   // 首次加载即坏、无快照：如实空态，banner 不带「快照」
      if (!fileSnapAt) fileSnapAt = snap.at;
      return Object.assign({}, snap.entry, {
        [FIELD.pool]: name,
        [FIELD.source]: p[FIELD.source] || snap.entry[FIELD.source],
        [FIELD.exists]: false
      });
    });
    state.pools = merged;
    state.fileSnapAt = fileSnapAt;
    state.lastGoodAt = now;
    state.error = null;
    state.firstLoadDone = true;

    // 源文件读不到的池：设计 §4.4 错误（数据源）——就地提示 + 重试（保留行）
    const broken = merged.find((p) => p[FIELD.exists] === false);
    if (broken) {
      state.error = { kind: "file", source: broken[FIELD.source] || "", hasSnapshot: !!fileSnapAt };
    }
    renderKPI(merged);
    renderTable();
  } catch (e) {
    if (handleAuthError(e)) return;
    state.firstLoadDone = true;
    state.error = { kind: "api", hasSnapshot: !!state.pools };
    if (!state.pools) {
      // 首屏即失败、无快照：表内居中完整错误态
      renderKPI(null);
      renderErrorBlock();
    }
    // 有旧数据：数据不许消失，只提示 + 重试
  } finally {
    state.refreshing = false;
    $("refresh-icon").classList.remove("spin");
    renderMeta();
    renderBanner();
    renderDaycut();
  }
}

/* ===================== 行展开（200ms 高度；reduced-motion 由 token 降 0） ===================== */
function toggleRow(i, btn) {
  const wrap = $("detail-wrap-" + i);
  const row = document.querySelector('tr.pool-row[data-row="' + i + '"]');
  const detailRow = $("detail-row-" + i);
  if (!wrap || !row || !detailRow) return;
  const open = state.expanded.has(i);
  if (open) {
    wrap.style.height = wrap.scrollHeight + "px";
    void wrap.offsetHeight;
    wrap.style.height = "0px";
    state.expanded.delete(i);
    row.classList.remove("is-open");
    detailRow.classList.remove("is-open");
  } else {
    wrap.style.height = wrap.scrollHeight + "px";
    state.expanded.add(i);
    row.classList.add("is-open");
    detailRow.classList.add("is-open");
    wrap.addEventListener("transitionend", function done(ev) {
      if (ev.propertyName !== "height") return;
      wrap.removeEventListener("transitionend", done);
      if (state.expanded.has(i)) wrap.style.height = "auto";
    });
  }
  if (btn) btn.setAttribute("aria-expanded", open ? "false" : "true");
}

/* ===================== 复制（就地反馈，预留宽度不挤版） ===================== */
async function doCopy(btn) {
  const text = btn.getAttribute("data-copy") || "";
  const flash = btn.parentElement && btn.parentElement.querySelector("[data-flash]");
  let ok = true;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      ok = document.execCommand("copy");
      document.body.removeChild(ta);
    }
  } catch (e) { ok = false; }
  if (flash) {
    flash.textContent = ok ? "已复制" : "复制失败";
    setTimeout(() => { flash.textContent = ""; }, 1500);
  }
}

/* ===================== Tooltip（可关 / 翻转有终态 / 不被裁剪） ===================== */
const tipEl = $("tooltip");
let tipTrigger = null;
function positionTip(trigger) {
  const r = trigger.getBoundingClientRect();
  const t = tipEl.getBoundingClientRect();
  const margin = 8;
  let top = r.top - t.height - margin;
  if (top < margin) top = r.bottom + margin;         // 贴上边向下翻转（一次定终态）
  let left = Math.min(Math.max(margin, r.left + r.width / 2 - t.width / 2), window.innerWidth - t.width - margin);
  tipEl.style.top = top + "px";
  tipEl.style.left = left + "px";
}
function openTip(trigger, text, keyboard) {
  tipEl.textContent = text;
  tipEl.classList.remove("hidden");
  positionTip(trigger);
  trigger.setAttribute("aria-expanded", "true");
  tipTrigger = trigger;
  if (keyboard) tipEl.focus();
}
function closeTip(returnFocus) {
  if (tipEl.classList.contains("hidden")) return;
  tipEl.classList.add("hidden");
  if (tipTrigger) tipTrigger.setAttribute("aria-expanded", "false");
  if (returnFocus && tipTrigger) tipTrigger.focus();
  tipTrigger = null;
}

/* ===================== 登录 / 登出 ===================== */
let lockTimer = null;
function setLoginError(msg) { $("login-err").textContent = msg || ""; }
async function doLogin(ev) {
  ev.preventDefault();
  const username = $("username").value.trim();
  const password = $("password").value;
  setLoginError("");
  if (lockTimer) { clearInterval(lockTimer); lockTimer = null; }
  try {
    await api("/api/panel/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password })
    });
    state.sessionExpired = false;
    showMain();
    renderDaycut();
    loadAccounts({ refresh: false });
  } catch (e) {
    if (e.code === "invalid_credentials") {
      setLoginError(COPY.loginFail);
    } else if (e.code === "login_locked") {
      // 契约缺口：retry_after_seconds 槽位未定案，api() 两处兼容读取
      let left = typeof e.retryAfter === "number" ? e.retryAfter : 60;
      const paint = () => { setLoginError("登录已锁定，" + left + " 秒后可重试"); };
      paint();
      lockTimer = setInterval(() => {
        left -= 1;
        if (left <= 0) {
          clearInterval(lockTimer); lockTimer = null;
          setLoginError("");
        } else paint();
      }, 1000);
    } else if (e.code === "panel_disabled") {
      setLoginError("面板未启用（panel 配置缺失或有误）");
    } else if (e.code === "invalid_request") {
      setLoginError(e.message || COPY.loginFail);
    } else {
      setLoginError("连不上服务，请确认网关在运行");
    }
  }
}
async function doLogout() {
  try { await api("/api/panel/logout", { method: "POST" }); } catch (e) { /* 登出尽力而为 */ }
  state.sessionExpired = false;
  state.pools = null;
  state.lastGoodAt = null;
  state.error = null;
  state.firstLoadDone = false;
  state.expanded.clear();
  showLogin();
}

/* ===================== 启动 ===================== */
async function boot() {
  renderDaycut();
  try {
    await api("/api/panel/session", { method: "GET" });
    showMain();
    renderKPI(null);
    loadAccounts({ refresh: false });
  } catch (e) {
    if (e.code === "panel_unauthorized" || e.status === 401) {
      state.sessionExpired = false;   // 首次进入登录页不提示过期
      showLogin();
    } else if (e.code === "panel_disabled") {
      state.sessionExpired = false;
      showLogin();
      setLoginError("面板未启用（panel 配置缺失或有误）");
    } else {
      showLogin();
    }
  }
}

/* 事件绑定 */
$("login-form").addEventListener("submit", doLogin);
$("btn-logout").addEventListener("click", doLogout);
$("btn-refresh").addEventListener("click", () => loadAccounts({ refresh: true }));
$("btn-retry").addEventListener("click", () => loadAccounts({ refresh: true }));

$("pools-body").addEventListener("click", (ev) => {
  const copyBtn = ev.target.closest(".copy-btn");
  if (copyBtn) { ev.stopPropagation(); doCopy(copyBtn); return; }
  const chev = ev.target.closest(".chev");
  if (chev) {
    ev.stopPropagation();
    toggleRow(Number(chev.getAttribute("data-toggle")), chev);
    return;
  }
  const row = ev.target.closest("tr.pool-row");
  if (row && row.hasAttribute("data-row")) {
    const i = Number(row.getAttribute("data-row"));
    toggleRow(i, row.querySelector(".chev"));
  }
});

/* 表头 ⓘ（全页唯一自定义 tooltip；hover + 键盘焦点可达） */
const tipTriggerBtn = $("quota-info");
tipTriggerBtn.addEventListener("click", () => {
  if (tipEl.classList.contains("hidden")) openTip(tipTriggerBtn, COPY.tipQuota, true);
  else closeTip(true);
});
tipTriggerBtn.addEventListener("mouseenter", () => openTip(tipTriggerBtn, COPY.tipQuota, false));
tipTriggerBtn.addEventListener("mouseleave", () => { if (document.activeElement !== tipEl) closeTip(false); });
tipTriggerBtn.addEventListener("focus", () => openTip(tipTriggerBtn, COPY.tipQuota, true));
tipTriggerBtn.addEventListener("blur", () => { if (document.activeElement !== tipEl) closeTip(false); });
document.addEventListener("click", (ev) => {
  if (!tipEl.classList.contains("hidden") && !tipEl.contains(ev.target) && ev.target !== tipTriggerBtn && !tipTriggerBtn.contains(ev.target)) {
    closeTip(false);
  }
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && !tipEl.classList.contains("hidden")) closeTip(true);
});
window.addEventListener("scroll", () => closeTip(false), { passive: true });

/* 日切倒计时（每次打开都在变；30s 刷一次） */
setInterval(renderDaycut, 30000);

boot();
