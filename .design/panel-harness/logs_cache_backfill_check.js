// 日志页缓存回填执行判据（2026-12-09）。
//
// 用户反馈：切到 #logs 空白等几秒——后端实测 0.11s，但 fetch 往返前三个表全空。
// 静态字符串检查是假绿，本脚本从生产 index.html 抽出真实渲染函数
// renderLogsFromData + loadLogs 调度块，用 mock DOM 与可控延迟的 api() 执行，
// 断言：缓存命中首帧即渲染 / 快照标注 / 未命中骨架 / 失败不清空。
//
// 用法: node logs_cache_backfill_check.js <index.html 路径>
// 输出: JSON {ok, cases:[{name,pass,detail}]}；exit 1 表示有失败项。

const fs = require("fs");
const htmlPath = process.argv[2];
if (!htmlPath) { console.error("usage: node logs_cache_backfill_check.js <index.html>"); process.exit(2); }
const html = fs.readFileSync(htmlPath, "utf8");

// ---- 从 index.html 抽出真实源码块 ----
function slice(startMark, endMark, label) {
  const s = html.indexOf(startMark);
  const e = html.indexOf(endMark, s);
  if (s < 0 || e < 0 || e <= s) throw new Error("未找到 " + label + " 源码块");
  return html.slice(s, e);
}
// 渲染块：从超时常量声明到 `async function loadLogs` 之前（含 renderLogsError + renderLogsFromData）。
const renderSrc = slice("const LOGS_FETCH_TIMEOUT_MS = 8000;", "async function loadLogs", "renderLogsError/renderLogsFromData");
// loadLogs 调度块：从 `async function loadLogs()` 到其后第一个 `\n}\n` 结束（用 checkinHasWorkBuddy 注释作锚）。
const loadSrc = slice("async function loadLogs()", "// checkinHasWorkBuddy", "loadLogs")
  .replace(/\/\/ checkinHasWorkBuddy[\s\S]*$/, "");

// ---- 最小 DOM 替身 ----
function makeDom() {
  const ids = {};
  const mk = id => (ids[id] = ids[id] || { id, textContent: "", innerHTML: "", value: "" });
  return {
    ids,
    getElementById: id => mk(id),
    querySelector: () => null,
  };
}

// ---- 组装执行环境 ----
// 把 index.html 顶层相关变量/函数抽进来，补桩。
const makeFactory = (fetchTimeoutMs) => new Function("env", `
  const document = env.document;
  const api = env.api;
  const toast = env.toast;
  const esc = v => String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const emptyRow = (cols,msg) => '<tr><td colspan="'+cols+'" class="empty">'+esc(msg)+'</td></tr>';
  const tag = p => '<span class="tag">'+esc(p)+'</span>';
  const fmtDur = ms => ms==null?'—':(ms+'ms');
  const fmtTok = t => t==null?'—':String(t);
  const fmtTime = t => String(t??'—');
  const rowToRecent = it => Object.assign({},it,{model_name:it.model});
  const renderRecent = (el,rows,limit) => {
    el.__rows = rows.slice(0,limit);
    el.innerHTML = rows.length ? rows.map(r=>'<tr>'+esc(r.provider||'')+'</tr>').join('') : emptyRow(6,'无记录');
  };
  const renderLogRecent = () => {
    const act = logState||{recent:[]};
    const f = (document.getElementById('log-filter')||{}).value||'';
    const rows = (act.recent||[]).filter(e=>!f||e.provider===f);
    renderRecent(document.getElementById('log-recent'),rows,200);
  };
  const _filterValue = '';
  let logState = env.logState || null;
  let _logsCache = env._logsCache || null;
  ${renderSrc.replace("const LOGS_FETCH_TIMEOUT_MS = 8000;", "const LOGS_FETCH_TIMEOUT_MS = " + fetchTimeoutMs + ";")}
  ${loadSrc}
  return {
    loadLogs, renderLogsFromData,
    getLogState: () => logState,
    getCache: () => _logsCache,
  };
`);

function payload(label) {
  return {
    items: [{ at: "2026-12-09T19:00:00+08:00", provider: "codearts", model: "deepseek-v4.1-flash-1017",
              alias: "deepseek-v4-flash", account: "codearts", status: 200, ms: 900, tokens: 100, chars: 50 }],
    summary: { window: { count: 1, capacity: 500 }, models: [] },
    __label: label,
  };
}

const cases = [];
async function run(name, env, fn) {
  let pass = false, detail = "";
  try {
    const mod = makeFactory(env.fetchTimeoutMs || 8000)(env);
    // 判据级护栏：前端缺超时兜底时 fn 会永久挂起 → 5s 后判红并给出可诊断信息，
    // 而不是让 Node 事件循环空转静默 exit 0（假绿）。
    const got = await Promise.race([
      fn(mod, env),
      new Promise((_, rej) => setTimeout(() => rej(new Error("判据自身超时 5s：前端 fetch 无超时兜底")), 5000)),
    ]);
    pass = Boolean(got.ok); detail = got.detail;
  } catch (e) { detail = "throw: " + e.message; }
  cases.push({ name, pass, detail });
}

(async () => {
  // V1：缓存命中 → 首同步帧（api 未 resolve 前）log-recent 已有行。
  await run("V1 缓存命中首帧非空", { document: makeDom(), api: () => new Promise(() => {}), toast: () => {},
             _logsCache: payload("cached") },
    async (mod, env) => {
      mod.loadLogs(); // 不 await：api 永不 resolve
      const rows = env.document.getElementById("log-recent").__rows || [];
      return { ok: rows.length === 1, detail: "首帧 rows=" + rows.length };
    });

  // V1b：缓存回填必须带「上次快照」标注，不把旧数据伪装成实时。
  await run("V1b 缓存回填标注快照", { document: makeDom(), api: () => new Promise(() => {}), toast: () => {},
             _logsCache: Object.assign(payload("cached"), { __snapshotAt: "19:30:00" }) },
    async (mod, env) => {
      mod.loadLogs();
      const win = env.document.getElementById("log-window").textContent;
      return { ok: /上次快照/.test(win) && /19:30:00/.test(win), detail: win };
    });

  // V2：无缓存 → 骨架行非空、不含伪造 provider 数值。
  await run("V2 无缓存骨架非伪造", { document: makeDom(), api: () => new Promise(() => {}), toast: () => {} },
    async (mod, env) => {
      mod.loadLogs();
      const h = env.document.getElementById("log-recent").innerHTML;
      return { ok: /loading|骨架|加载|正在/.test(h) && !/codearts/.test(h), detail: h.slice(0, 120) };
    });

  // V3：fetch 回来 → 真数据覆盖 + 缓存更新为最新（带 __snapshotAt 供下次回填标注）。
  await run("V3 fetch 覆盖与缓存更新", { document: makeDom(), api: async () => payload("fresh"), toast: () => {} },
    async (mod, env) => {
      await mod.loadLogs();
      const rows = env.document.getElementById("log-recent").__rows || [];
      const win = env.document.getElementById("log-window").textContent;
      const cache = mod.getCache() || {};
      return { ok: rows.length === 1 && !/上次快照/.test(win) && cache.__label === "fresh" && !!cache.__snapshotAt,
               detail: "rows=" + rows.length + " win=" + win + " cache=" + cache.__label + " snap=" + cache.__snapshotAt };
    });

  // V4：fetch 失败 → 保留缓存表、有 toast、不清空。
  let toasted = false;
  await run("V4 失败保留缓存不清空", { document: makeDom(), api: async () => { throw new Error("boom"); },
             toast: () => { toasted = true; }, _logsCache: payload("cached") },
    async (mod, env) => {
      await mod.loadLogs();
      const el = env.document.getElementById("log-recent");
      const rows = el.__rows || [];
      // 查真 innerHTML 是否仍保留缓存行（不依赖 mock 的 __rows 残留，防假绿）。
      const kept = /codearts/.test(el.innerHTML || "");
      return { ok: rows.length === 1 && kept && toasted,
               detail: "rows=" + rows.length + " kept=" + kept + " toast=" + toasted };
    });

  // P1 结构判据（2026-12-10）：超时收敛后，loadLogs 不得自带 guard timer——
  // 局部 8s + api() 8s 双 timer 竞态，且都不 abort 底层 fetch。
  // 行为上单/双 timer 结果相同，故此处用源码结构判据（唯一能区分二者的手段）。
  await run("P1 loadLogs 无局部超时 timer",
    { document: makeDom(), api: async () => payload("fresh"), toast: () => {} },
    async (mod, env) => {
      const src = html.slice(html.indexOf("async function loadLogs()"),
                             html.indexOf("// checkinHasWorkBuddy"));
      const hasTimer = /setTimeout\s*\(/.test(src) || /Promise\.race\s*\(/.test(src);
      return { ok: !hasTimer, detail: "loadLogs 自带 timer=" + hasTimer };
    });

  // V5（P1 后改口径）：api() 抛超时错误（单一超时源已 abort fetch）→ 三表都写诚实错误态。
  await run("V5 api 超时错误三表落诚实错误态",
    { document: makeDom(), api: async () => { throw new Error("服务繁忙，请稍后刷新（请求超时）"); },
      toast: (m, bad) => {} },
    async (mod, env) => {
      await mod.loadLogs();
      const recent = env.document.getElementById("log-recent").innerHTML || "";
      const models = env.document.getElementById("log-models").innerHTML || "";
      const usage = env.document.getElementById("log-usage").innerHTML || "";
      return { ok: /超时|繁忙/.test(recent) && /超时|繁忙|暂无/.test(models) && /超时|繁忙|暂无/.test(usage),
               detail: "recent=" + recent.slice(0, 80) + " models=" + models.slice(0, 80) + " usage=" + usage.slice(0, 80) };
    });

  // V6（P1 后改口径）：有缓存时 api() 抛超时 → 保留缓存行（不清空），仍 toast 提示。
  let toasted6 = false;
  await run("V6 api 超时保留缓存不清空",
    { document: makeDom(), api: async () => { throw new Error("请求超时"); },
      toast: () => { toasted6 = true; }, _logsCache: payload("cached") },
    async (mod, env) => {
      await mod.loadLogs();
      const el = env.document.getElementById("log-recent");
      const kept = /codearts/.test(el.innerHTML || "");
      return { ok: kept && toasted6, detail: "kept=" + kept + " toast=" + toasted6 };
    });

  const ok = cases.every(c => c.pass);
  console.log(JSON.stringify({ ok, cases }, null, 2));
  process.exit(ok ? 0 : 1);
})();
