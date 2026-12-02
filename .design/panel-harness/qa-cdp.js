// QA 段2 CDP 驱动（测试侧工具，不改实现）
// 用法: node qa-cdp.js <scenario.json>
// scenario.json = { steps: [...] }
//   {op:"tab", url, width, height, reducedMotion?}  开新标签并设定视口
//   {op:"wait", ms}
//   {op:"eval", expr, tag?}                          Runtime.evaluate(await), 输出 JSON
//   {op:"shot", path, fullPage?}                     Page.captureScreenshot → 文件
//   {op:"key", keys:[...]}                           Input.dispatchKeyEvent (keyName)
//   {op:"mouse", type:"move"|"click"|"down"|"up", x, y, button?}
//   {op:"close"}                                     关闭当前标签
// CDP 端点: http://127.0.0.1:9333 （QA 专用 Edge headless 实例，独立 profile）
const fs = require("fs");
const path = require("path");

const CDP_HTTP = "http://127.0.0.1:9333";
const OUT = __dirname;

const KEYMAP = {
  TAB: { key: "Tab", code: "Tab", vk: 9 },
  ESC: { key: "Escape", code: "Escape", vk: 27 },
  ENTER: { key: "Enter", code: "Enter", vk: 13 },
  SPACE: { key: " ", code: "Space", vk: 32 },
  HOME: { key: "Home", code: "Home", vk: 36 },
  END: { key: "End", code: "End", vk: 35 },
  ARROWDOWN: { key: "ArrowDown", code: "ArrowDown", vk: 40 },
  ARROWUP: { key: "ArrowUp", code: "ArrowUp", vk: 38 },
};

class CDP {
  constructor(ws) {
    this.ws = ws;
    this.id = 0;
    this.pending = new Map();
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(JSON.stringify(msg.error)));
        else resolve(msg.result);
      }
    };
  }
  send(method, params = {}, sessionId) {
    const id = ++this.id;
    const payload = { id, method, params };
    if (sessionId) payload.sessionId = sessionId;
    this.ws.send(JSON.stringify(payload));
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error("CDP timeout: " + method));
        }
      }, 30000);
    });
  }
}

async function connect() {
  const ver = await (await fetch(CDP_HTTP + "/json/version")).json();
  const ws = new WebSocket(ver.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  return new CDP(ws);
}

async function main() {
  const scenario = JSON.parse(fs.readFileSync(process.argv[2], "utf-8"));
  const cdp = await connect();
  let sessionId = null;
  const log = (o) => console.log(JSON.stringify(o));

  for (const [i, step] of scenario.steps.entries()) {
    const tag = step.tag || step.op + "#" + i;
    try {
      if (step.op === "attach") {
        const t = await cdp.send("Target.getTargets", {});
        const cur = t.targetInfos.find((x) => x.url.includes(step.urlContains) && x.type === "page");
        if (!cur) { log({ tag, ok: false, error: "no target matching " + step.urlContains }); }
        else {
          const att = await cdp.send("Target.attachToTarget", { targetId: cur.targetId, flatten: true });
          sessionId = att.sessionId;
          await cdp.send("Page.enable", {}, sessionId);
          await cdp.send("Runtime.enable", {}, sessionId);
          log({ tag, ok: true, attached: cur.url });
        }
      } else if (step.op === "tab") {
        const { targetId } = await cdp.send("Target.createTarget", { url: "about:blank" });
        const att =         await cdp.send("Target.attachToTarget", { targetId, flatten: true });
        sessionId = att.sessionId;
        await cdp.send("Page.enable", {}, sessionId);
        await cdp.send("Runtime.enable", {}, sessionId);
        await cdp.send("Network.enable", {}, sessionId);
        // 焦点模拟：headless 下页面未激活会让 element.focus() 静默失效，
        // 打开焦点模拟 + 前台化，保证 focus/blur 事件链与真实浏览器一致
        try { await cdp.send("Emulation.setFocusEmulationEnabled", { enabled: true }, sessionId); } catch (e) {}
        try { await cdp.send("Page.bringToFront", {}, sessionId); } catch (e) {}
        await cdp.send("Emulation.setDeviceMetricsOverride",
          { width: step.width, height: step.height, deviceScaleFactor: 1, mobile: step.width < 600 }, sessionId);
        await cdp.send("Emulation.setEmulatedMedia", {
          features: [{ name: "prefers-reduced-motion", value: step.reducedMotion ? "reduce" : "no-preference" }],
        }, sessionId);
        const loaded = new Promise((res) => {
          const orig = cdp.ws.onmessage;
          cdp.ws.onmessage = (ev) => {
            const m = JSON.parse(ev.data);
            if (m.method === "Page.loadEventFired" && m.sessionId === sessionId) res();
            orig.call(cdp.ws, ev);
          };
        });
        await cdp.send("Page.navigate", { url: step.url }, sessionId);
        await Promise.race([loaded, new Promise((r) => setTimeout(r, 8000))]);
        log({ tag, ok: true, url: step.url, w: step.width, h: step.height });
      } else if (step.op === "wait") {
        await new Promise((r) => setTimeout(r, step.ms));
        log({ tag, ok: true, waited: step.ms });
      } else if (step.op === "setCookie") {
        const val = fs.readFileSync(step.valueFile, "utf-8").trim();
        await cdp.send("Network.setCookie", {
          name: step.name, value: val, url: step.url,
          httpOnly: true, sameSite: "Strict", path: "/",
        }, sessionId);
        log({ tag, ok: true, cookieSet: step.name, valueLen: val.length });
      } else if (step.op === "type") {
        await cdp.send("Input.insertText", { text: step.text }, sessionId);
        log({ tag, ok: true, typedLen: step.text.length });
      } else if (step.op === "network") {
        // 网络节流（骨架屏取证）: latency ms, downloadThroughput bytes/s
        await cdp.send("Network.emulateNetworkConditions", {
          offline: false, latency: step.latency || 0,
          downloadThroughput: step.download || -1, uploadThroughput: step.upload || -1,
        }, sessionId);
        log({ tag, ok: true, latency: step.latency, download: step.download });
      } else if (step.op === "eval") {
        const expr = step.exprFile
          ? fs.readFileSync(path.isAbsolute(step.exprFile) ? step.exprFile : path.join(OUT, step.exprFile), "utf-8")
          : step.expr;
        const r = await cdp.send("Runtime.evaluate", {
          expression: expr, returnByValue: true, awaitPromise: true,
        }, sessionId);
        if (r.exceptionDetails) log({ tag, ok: false, error: r.exceptionDetails.text + " " + (r.exceptionDetails.exception || {}).description });
        else log({ tag, ok: true, result: r.result.value });
      } else if (step.op === "shot") {
        const p = path.isAbsolute(step.path) ? step.path : path.join(OUT, step.path);
        let params = { format: "png" };
        if (step.fullPage) {
          const lm = await cdp.send("Page.getLayoutMetrics", {}, sessionId);
          const cs = lm.cssContentSize || lm.contentSize;
          params.captureBeyondViewport = true;
          params.clip = { x: 0, y: 0, width: Math.ceil(cs.width), height: Math.ceil(cs.height), scale: 1 };
        }
        const shot = await cdp.send("Page.captureScreenshot", params, sessionId);
        fs.writeFileSync(p, Buffer.from(shot.data, "base64"));
        log({ tag, ok: true, path: p });
      } else if (step.op === "key") {
        for (const k of step.keys) {
          const def = KEYMAP[k.toUpperCase()] || { key: k, code: k, vk: 0 };
          await cdp.send("Input.dispatchKeyEvent", { type: "keyDown", key: def.key, code: def.code, windowsVirtualKeyCode: def.vk }, sessionId);
          await cdp.send("Input.dispatchKeyEvent", { type: "keyUp", key: def.key, code: def.code, windowsVirtualKeyCode: def.vk }, sessionId);
        }
        log({ tag, ok: true, keys: step.keys });
      } else if (step.op === "hover" || step.op === "clickSel" || step.op === "rect") {
        const r = await cdp.send("Runtime.evaluate", {
          expression: `(() => { const el = document.querySelector(${JSON.stringify(step.selector)}); if (!el) return null; const r = el.getBoundingClientRect(); return { x: r.x + r.width / 2, y: r.y + r.height / 2, w: r.width, h: r.height, top: r.top, bottom: r.bottom, left: r.left, right: r.right }; })()`,
          returnByValue: true,
        }, sessionId);
        const rect = r.result.value;
        if (!rect) { log({ tag, ok: false, error: "selector not found " + step.selector }); }
        else if (step.op === "rect") log({ tag, ok: true, rect });
        else {
          const x = rect.x + (step.dx || 0), y = rect.y + (step.dy || 0);
          await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x, y, button: "none", clickCount: 0 }, sessionId);
          if (step.op === "clickSel") {
            await cdp.send("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", clickCount: 1 }, sessionId);
            await cdp.send("Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", clickCount: 1 }, sessionId);
          }
          log({ tag, ok: true, at: { x: Math.round(x), y: Math.round(y) }, rect });
        }
      } else if (step.op === "mouse") {
        const base = { x: step.x, y: step.y, button: step.button || "left", clickCount: 1 };
        if (step.type === "move") await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", ...base }, sessionId);
        else if (step.type === "click") {
          await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", ...base }, sessionId);
          await cdp.send("Input.dispatchMouseEvent", { type: "mousePressed", ...base }, sessionId);
          await cdp.send("Input.dispatchMouseEvent", { type: "mouseReleased", ...base }, sessionId);
        } else if (step.type === "down") await cdp.send("Input.dispatchMouseEvent", { type: "mousePressed", ...base }, sessionId);
        else if (step.type === "up") await cdp.send("Input.dispatchMouseEvent", { type: "mouseReleased", ...base }, sessionId);
        log({ tag, ok: true, mouse: step.type, x: step.x, y: step.y });
      } else if (step.op === "close") {
        const t = await cdp.send("Target.getTargets", {});
        const cur = t.targetInfos.find((x) => x.targetId);
        log({ tag, ok: true, closed: "skipped" });
      } else {
        log({ tag, ok: false, error: "unknown op " + step.op });
      }
    } catch (e) {
      log({ tag, ok: false, error: String(e) });
    }
  }
  process.exit(0);
}

main().catch((e) => { console.error(e); process.exit(1); });
