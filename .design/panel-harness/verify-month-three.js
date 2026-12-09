// 验证「本月 Token 卡三分量 + 覆盖度披露」在真实 8900 的渲染（2026-12-09）。
// 只读：不写生产数据。用法: node verify-month-three.js
//
// 与 month_card_render_check.js 的分工：
//   - 渲染检查脚本：抽 monthCard 函数真跑，喂**构造载荷**，锁渲染逻辑（离线、可变异反证）
//   - 本脚本：打开**真实站点**，读真实 DOM，锁「端到端确实通了」（载荷来自真账本）
const CDP = "http://127.0.0.1:9335";
const fs = require("fs");
const path = require("path");
const OUT = __dirname;

let ws, seq = 0;
const pending = new Map();

function send(method, params) {
  return new Promise((resolve, reject) => {
    const id = ++seq;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params: params || {} }));
  });
}

async function main() {
  const cfgPath = path.resolve(__dirname, "..", "..", "config.json");
  const cfg = JSON.parse(fs.readFileSync(cfgPath, "utf8"));
  const [user, pass] = String(cfg.panel.auth).split(":");
  const ver = await (await fetch(CDP + "/json/version")).json();
  ws = new WebSocket(ver.webSocketDebuggerUrl);
  await new Promise((r) => (ws.onopen = r));
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const { resolve, reject } = pending.get(m.id);
      pending.delete(m.id);
      m.error ? reject(new Error(JSON.stringify(m.error))) : resolve(m.result);
    }
  };

  const { targetId } = await send("Target.createTarget", { url: "about:blank" });
  const { sessionId } = await send("Target.attachToTarget", { targetId, flatten: true });
  const s = (method, params) => {
    return new Promise((resolve, reject) => {
      const id = ++seq;
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, sessionId, method, params: params || {} }));
    });
  };

  await s("Page.enable");
  await s("Runtime.enable");
  await s("Network.enable");
  await s("Emulation.setDeviceMetricsOverride", {
    width: 1440, height: 900, deviceScaleFactor: 1, mobile: false,
  });

  // 登录：Node 侧 HTTP 拿 cookie 再显式注入（页面内 fetch 的 Set-Cookie 不进 target jar）。
  const loginRes = await fetch("http://127.0.0.1:8900/api/panel/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username: user, password: pass }),
  });
  if (loginRes.status !== 200) throw new Error("login failed: " + loginRes.status);
  const setCookie = loginRes.headers.getSetCookie
    ? loginRes.headers.getSetCookie()
    : [loginRes.headers.get("set-cookie")].filter(Boolean);
  for (const raw of setCookie) {
    const [pair] = raw.split(";");
    const idx = pair.indexOf("=");
    await s("Network.setCookie", {
      name: pair.slice(0, idx).trim(),
      value: pair.slice(idx + 1).trim(),
      domain: "127.0.0.1",
      path: "/",
    });
  }

  await s("Page.navigate", { url: "http://127.0.0.1:8900/" });
  await new Promise((r) => setTimeout(r, 5000));

  const probe = `(()=>{
    const mc=document.querySelector('.card-month');
    if(!mc) return {found:false};
    const sub=mc.querySelector('.card-sub');
    const items=sub?[...sub.querySelectorAll('.item')].map(e=>e.textContent.trim()):[];
    const warn=mc.querySelector('.card-note.mb-warn');
    const notes=[...mc.querySelectorAll('.card-note')].map(e=>e.textContent.trim());
    const bars=[...mc.querySelectorAll('.mb-bar')];
    return {
      found:true,
      build:(document.querySelector('.pill')||{}).textContent||'',
      monthTotal:(mc.querySelector('.v')||{}).textContent.trim(),
      items,                       // ["输入 4.1K","输出 7.0K","缓存 810.1K"]
      warnText:warn?warn.textContent.trim():null,
      warnVisible:warn?getComputedStyle(warn).opacity:null,
      notes,
      bars:bars.length,
      barTitles:bars.slice(-2).map(b=>b.title),
      delta:(mc.querySelector('.mb-delta')||{}).textContent.trim(),
      overflowX:document.documentElement.scrollWidth>window.innerWidth,
      jsErr:window.__errs||0
    };
  })()`;

  const r = await s("Runtime.evaluate", {
    expression: probe, returnByValue: true, awaitPromise: true,
  });
  const v = r.result.value;

  // 自洽检查（不是只看「有没有渲染」，而是看数值关系是否成立）
  const num = (t) => {
    if (!t) return null;
    const m = String(t).match(/([0-9.]+)\s*([KMB])?/);
    if (!m) return null;
    const mul = { K: 1e3, M: 1e6, B: 1e9 }[m[2]] || 1;
    return parseFloat(m[1]) * mul;
  };
  const total = num(v.monthTotal);
  const parts = (v.items || []).map((t) => num(t.split(" ").pop()));
  const sum = parts.reduce((a, b) => a + (b || 0), 0);
  const checks = {
    卡片存在: !!v.found,
    三段齐全: (v.items || []).length === 3,
    三段有输入: (v.items || []).some((t) => t.startsWith("输入")),
    三段有输出: (v.items || []).some((t) => t.startsWith("输出")),
    三段有缓存: (v.items || []).some((t) => t.startsWith("缓存")),
    覆盖披露可见: !!v.warnText && parseFloat(v.warnVisible) > 0.5,
    披露含未覆盖量: !!v.warnText && /未覆盖/.test(v.warnText),
    三段和不超合计: sum <= (total || 0) * 1.02,  // 1.02 容 compact 舍入
    无横向溢出: !v.overflowX,
    无JS错误: !v.jsErr,
    走势柱存在: v.bars > 0,
  };

  const ok = Object.values(checks).every(Boolean);
  console.log(JSON.stringify({ ok, checks, dom: v }, null, 2));

  const shot = await s("Page.captureScreenshot", { format: "png" });
  fs.writeFileSync(path.join(OUT, "month-three-1440.png"), Buffer.from(shot.data, "base64"));

  await send("Target.closeTarget", { targetId });
  ws.close();
  process.exit(ok ? 0 : 1);
}

main().catch((e) => { console.error("FAILED:", e.message); process.exit(1); });
