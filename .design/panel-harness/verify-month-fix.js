// 验证「本月 Token ≥ 今日 Token」修复（2026-12-08）。只读：不写生产数据。
// 用法: node verify-month-fix.js <panelAuthUser> <panelAuthPass>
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
  // 凭证从仓内 config.json 读取，绝不打印（面板口令不落文档、不进日志）。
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

  // 登录：用 Node 侧 HTTP 拿 cookie，再显式注入浏览器（比页面内 fetch 可靠——
  // 页面内 fetch 的 Set-Cookie 不会自动进入该 target 的 cookie jar，后续导航仍 302）。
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
  await new Promise((r) => setTimeout(r, 4000));

  const probe = `(()=>{
    const cards=[...document.querySelectorAll('#ov-cards > .card')];
    const mc=document.querySelector('.card-month');
    const num=t=>{const m=(t||'').replace(/[^0-9.]/g,'');if(!m)return null;
      const v=parseFloat(m);return /[KMB]/.test(t)?v*Math.pow(1000,('KMB'.indexOf(t.replace(/[0-9.]/g,'').trim()[0])+1)):v;};
    const todayCard=cards.find(c=>(c.querySelector('.k')||{}).textContent==='今日 Token');
    const todayTxt=todayCard?todayCard.querySelector('.v').textContent.trim():null;
    const monthTxt=mc?(mc.querySelector('.v')||{}).textContent.trim():null;
    const bars=[...document.querySelectorAll('.mb-bar')];
    return {
      build: (document.querySelector('.pill')||{}).textContent||'',
      cardCount: cards.length,
      skelLeft: document.querySelectorAll('#ov-cards .skel').length,
      todayTxt, monthTxt,
      monthCardClass: mc?mc.className:null,
      gridColumn: mc?getComputedStyle(mc).gridColumn:null,
      bars: bars.length,
      lastBarH: bars.length?bars[bars.length-1].style.height:null,
      lastBarBg: bars.length?getComputedStyle(bars[bars.length-1]).backgroundColor:null,
      axis: (document.querySelector('.mb-axis')||{}).textContent||'',
      note: (mc&&mc.querySelector('.card-note')||{}).textContent||'',
      delta: (mc&&mc.querySelector('.mb-delta')||{}).textContent||'',
      overflowX: document.documentElement.scrollWidth > window.innerWidth,
      icoInline: (()=>{const m=mc&&mc.querySelector('.mb-main');
        if(!m)return null;const a=m.children[0],b=m.children[1];
        return a&&b?Math.abs(a.getBoundingClientRect().top-b.getBoundingClientRect().top)<6:null;})(),
      jsErr: window.__errs||0
    };
  })()`;

  const r = await s("Runtime.evaluate", {
    expression: probe, returnByValue: true, awaitPromise: true,
  });
  console.log(JSON.stringify(r.result.value, null, 2));

  // 截图
  const shot = await s("Page.captureScreenshot", { format: "png" });
  fs.writeFileSync(path.join(OUT, "fix-month-1440.png"),
    Buffer.from(shot.data, "base64"));

  await send("Target.closeTarget", { targetId });
  ws.close();
}

main().catch((e) => { console.error("FAILED:", e.message); process.exit(1); });
