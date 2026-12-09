// 共享 api() 读超时执行判据（2026-12-09，方案 C）。
//
// 背景：日志页 fetch 无超时 → 后端假死时永久「加载中…」；上轮只在 loadLogs
// 局部加 8s race。方案 C 要求把超时收敛到共享 api()（post 写操作豁免），
// 避免逐页复制、判据分散。
//
// 静态字符串检查是假绿：本脚本从生产 index.html 抽出**真实 api()/post() 源码**
// 执行，注入永挂起/正常/401/失败的 fetch，断言：正常解包、401 登录、失败抛错、
// 读超时有限时间抛「服务繁忙」、post 不启用读超时。
//
// 用法: node api_timeout_check.js <index.html 路径>
// 输出: JSON {ok, cases:[{name,pass,detail}]}；exit 1 表示有失败项。

const fs = require("fs");
const htmlPath = process.argv[2];
if (!htmlPath) { console.error("usage: node api_timeout_check.js <index.html>"); process.exit(2); }
const html = fs.readFileSync(htmlPath, "utf8");

function slice(startPattern, endMark, label) {
  // 宽松锚点：签名会随实现变化（如 api 增加 timeoutMs 第三参），
  // 只匹配函数名前缀 + 到下一个函数声明，避免硬编码完整签名造成假红。
  const re = new RegExp(startPattern);
  const m = re.exec(html);
  const s = m ? m.index : -1;
  const e = html.indexOf(endMark, s);
  if (s < 0 || e < 0 || e <= s) throw new Error("未找到 " + label + " 源码块");
  return html.slice(s, e);
}
const apiSrc = slice("async function api\\(", "function post(", "api()");
const postSrc = slice("function post\\(", "async function doLogout", "post()");

function makeApi(fetchImpl, showLoginImpl, AbortControllerImpl) {
  return new Function("env", `
    const fetch = env.fetch;
    const showLogin = env.showLogin;
    const AbortController = env.AbortController;
    ${apiSrc}
    ${postSrc}
    return { api, post };
  `)({ fetch: fetchImpl, showLogin: showLoginImpl,
       AbortController: AbortControllerImpl || globalThis.AbortController });
}

function res(status, body) {
  return { status, ok: status >= 200 && status < 300,
           json: async () => body };
}

const cases = [];
async function run(name, fn, ms) {
  let pass = false, detail = "";
  try {
    const got = await Promise.race([
      fn(),
      new Promise((_, rej) => setTimeout(() => rej(new Error("判据自身超时 5s：api 无读超时兜底")), 5000)),
    ]);
    pass = Boolean(got.ok); detail = got.detail;
  } catch (e) { detail = "throw: " + e.message; }
  cases.push({ name, pass, detail });
}

(async () => {
  // V1：正常信封解包（保真：统一超时不得破坏成功路径）。
  await run("V1 正常解包保留 ok 位", async () => {
    const { api } = makeApi(async () => res(200, { ok: true, data: { items: [1, 2], total: 2 } }), () => {});
    const d = await api("/requests", {});
    return { ok: d.ok === true && d.items.length === 2 && d.total === 2, detail: JSON.stringify(d) };
  });

  // V2：401 拉起嵌入式登录并抛 unauthorized（保真）。
  let loginShown = false;
  await run("V2 401 拉登录并抛错", async () => {
    const { api } = makeApi(async () => res(401, {}), () => { loginShown = true; });
    let msg = "";
    try { await api("/accounts", {}); } catch (e) { msg = e.message; }
    return { ok: loginShown && msg === "unauthorized", detail: "shown=" + loginShown + " msg=" + msg };
  });

  // V3：非 2xx 抛 HTTP 错误（保真）。
  await run("V3 非 2xx 抛错", async () => {
    const { api } = makeApi(async () => res(503, { error: { message: "服务繁忙" } }), () => {});
    let msg = "";
    try { await api("/quota", {}); } catch (e) { msg = e.message; }
    return { ok: /服务繁忙|503/.test(msg), detail: msg };
  });

  // V4【红判据】：fetch 永挂起 → 必须在传入的短超时内抛「服务繁忙/超时」。
  // 当前 api(path, opts) 只有两参且不 race → 第三参被忽略 → 挂起 → 判据级护栏判红。
  await run("V4 读超时有限时间抛服务繁忙", async () => {
    const { api } = makeApi(() => new Promise(() => {}), () => {});
    const t0 = Date.now();
    let msg = "";
    try { await api("/requests", {}, 80); } catch (e) { msg = e.message; }
    const dt = Date.now() - t0;
    return { ok: /服务繁忙|超时|timeout/i.test(msg) && dt < 2000,
             detail: "msg=" + msg + " dt=" + dt + "ms" };
  });

  // V5【红判据】：post() 写操作必须豁免读超时（不能把已提交的写误判失败）。
  // 用 spy 替换 api：post 调用 api 时第三参（超时）必须为 undefined。
  await run("V5 post 不启用读超时", async () => {
    const calls = [];
    const spyApi = (...args) => { calls.push(args); return "spied"; };
    const factory = new Function("env", `
      const api = env.api;
      ${postSrc}
      return { post };
    `);
    const { post } = factory({ api: spyApi });
    post("/logout", { a: 1 });
    const third = calls[0] && calls[0][2];
    return { ok: calls.length === 1 && third === undefined,
             detail: "args=" + JSON.stringify(calls.map(a => a.length)) + " third=" + third };
  });

  // V6【红判据】：超时错误必须可被上层 catch（不是静默成功、不是伪造数据）。
  await run("V6 超时不伪造成功数据", async () => {
    const { api } = makeApi(() => new Promise(() => {}), () => {});
    let value = "unset";
    try { value = await api("/accounts", {}, 80); } catch (e) { value = "threw"; }
    return { ok: value === "threw", detail: "value=" + JSON.stringify(value) };
  });

  // S7【红判据】：超时必须 abort 底层 fetch（否则挂起请求泄漏）。用真实 api()
  // 注入带 signal 的 fetch + 可控 AbortController，断言超时后 signal.aborted。
  await run("S7 超时 abort 底层 fetch", async () => {
    let captured = null;
    class FakeAC {
      constructor() { this.signal = { aborted: false }; captured = this.signal; }
      abort() { this.signal.aborted = true; }
    }
    const { api } = makeApi((url, opts) => new Promise(() => {}), () => {}, FakeAC);
    let msg = "";
    try { await api("/requests", {}, 80); } catch (e) { msg = e.message; }
    return { ok: /服务繁忙|超时/.test(msg) && !!captured && captured.aborted === true,
             detail: "aborted=" + (captured && captured.aborted) + " msg=" + msg };
  });

  // T3【判据缺陷修复 V5b】：用真 api() + POST 永挂起 fetch + 短超时，证明
  // method 判断在 api 内部生效（删掉判断 → POST 也被 80ms 超时 → 红）。
  await run("T3 api 内部 method=POST 豁免超时", async () => {
    const { api } = makeApi(() => new Promise(() => {}), () => {});
    let msg = "resolved";
    const guard = new Promise(r => setTimeout(() => r("still-pending"), 260));
    const call = api("/write", { method: "POST" }, 80)
      .then(() => "resolved", e => e.message);
    const got = await Promise.race([call, guard]);
    return { ok: got === "still-pending",
             detail: "POST 在 80ms 内" + (got === "still-pending" ? "未被超时（豁免生效）" : ("被超时：" + got)) };
  });

  // T5（低危，2026-12-09 评审）：http_healthy 的注入桩语义一致性由 Python 判据覆盖，
  // 此处不重复；前端 harness 只管 api/post 语义。

  const ok = cases.every(c => c.pass);
  console.log(JSON.stringify({ ok, cases }, null, 2));
  process.exit(ok ? 0 : 1);
})();
