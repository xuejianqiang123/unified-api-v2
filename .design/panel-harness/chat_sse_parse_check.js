// 对话测试台 SSE 解析执行判据（2026-12-09）。
//
// 背景：生产 codearts 返回合法 SSE `data:{...}`（冒号后无空格），而 sendChat 里
// 用 `line.startsWith('data: ')` + `slice(6)` 严格匹配带空格形式，导致所有帧被
// 静默丢弃——上游 200 且有内容，界面却全空。
//
// 静态字符串检查是假绿：把匹配条件改回去，字符串仍可能留在源码里。本脚本从
// index.html 抽出**真实流式解析代码块**，用真实形态的 SSE 帧喂进去，检查渲染结果。
//
// 用法: node chat_sse_parse_check.js <index.html 路径>
// 输出: JSON {ok, cases:[{name,pass,detail}]}；exit 1 表示有失败项。

const fs = require("fs");

const htmlPath = process.argv[2];
if (!htmlPath) {
  console.error("usage: node chat_sse_parse_check.js <index.html>");
  process.exit(2);
}
const html = fs.readFileSync(htmlPath, "utf8");

// ---- 从 sendChat 抽出流式解析块（reader 循环 → fullContent 入历史之前） ----
const START = "const reader=r.body.getReader()";
const END = "if(fullContent)chatHistory.push";
const s = html.indexOf(START);
const e = html.indexOf(END, s);
if (s < 0 || e < 0 || e <= s) throw new Error("未找到 sendChat 流式解析块");
const parserSrc = html.slice(s, e);

// ---- 组装成可执行函数：补上块外定义的 buf/fullContent ----
const factory = new Function(`
  return async function parseStream(r, d, box) {
    let buf='',fullContent='';
    ${parserSrc}
    return {fullContent, d};
  };
`);
const parseStream = factory();

// ---- 最小 DOM/reader 替身（只覆盖解析块实际用到的接口） ----
global.document = {
  createElement(tag) { return { tag, className: "", textContent: "" }; }
};
function makeD() {
  const byClass = {};
  return {
    className: "msg",
    querySelector(sel) { return byClass[sel] || null; },
    appendChild(el) { byClass["." + el.className] = el; }
  };
}
function readerOf(frames) {
  const chunks = frames.map(f => Buffer.from(f, "utf8"));
  let i = 0;
  return {
    read: async () => i < chunks.length
      ? { value: chunks[i++], done: false }
      : { value: undefined, done: true }
  };
}
function responseOf(frames) {
  const rd = readerOf(frames);
  return { body: { getReader: () => rd } };
}

const frame = (delta, space) =>
  (space ? "data: " : "data:") +
  JSON.stringify({ id: "c1", object: "chat.completion.chunk",
                   choices: [{ index: 0, delta }] }) + "\n\n";

const cases = [];
async function check(name, frames, fn) {
  let pass = false, detail = "";
  try {
    const d = makeD(), box = { scrollTop: 0, scrollHeight: 0 };
    const out = await parseStream(responseOf(frames), d, box);
    const got = fn(out);
    pass = Boolean(got.ok);
    detail = got.detail;
  } catch (err) {
    detail = "throw: " + err.message;
  }
  cases.push({ name, pass, detail });
}

(async () => {
  // C1/C2：同一内容，两种合法 SSE 前缀都必须解析出正文。
  await check("C1 content / data: 无空格", [frame({ content: "你好" }, false)],
    o => ({ ok: o.fullContent === "你好", detail: JSON.stringify(o.fullContent) }));
  await check("C2 content / data: 带空格", [frame({ content: "你好" }, true)],
    o => ({ ok: o.fullContent === "你好", detail: JSON.stringify(o.fullContent) }));

  // C3/C4：reasoning 同样两种格式都要显示。
  await check("C3 reasoning / 无空格", [frame({ reasoning_content: "思考中" }, false)],
    o => { const el = o.d.querySelector(".reasoning");
           return { ok: !!el && el.textContent === "思考中", detail: el && el.textContent }; });
  await check("C4 reasoning / 带空格", [frame({ reasoning_content: "思考中" }, true)],
    o => { const el = o.d.querySelector(".reasoning");
           return { ok: !!el && el.textContent === "思考中", detail: el && el.textContent }; });

  // C5：[DONE] 与注释行不得进正文。
  await check("C5 DONE/comment 不入正文",
    ["data:[DONE]\n\n", ": ping\n\n", frame({ content: "A" }, false)],
    o => ({ ok: o.fullContent === "A", detail: JSON.stringify(o.fullContent) }));

  // C6：多帧累积（模拟真实流式逐字输出）。
  await check("C6 多帧累积 / 无空格",
    [frame({ content: "你" }, false), frame({ content: "好" }, false), "data:[DONE]\n\n"],
    o => ({ ok: o.fullContent === "你好", detail: JSON.stringify(o.fullContent) }));

  // C7：畸形 JSON 不抛异常（解析块内 try/catch 保留）。
  await check("C7 畸形帧不抛异常",
    ["data:{bad json\n\n", frame({ content: "OK" }, false)],
    o => ({ ok: o.fullContent === "OK", detail: JSON.stringify(o.fullContent) }));

  const ok = cases.every(c => c.pass);
  console.log(JSON.stringify({ ok, cases }, null, 2));
  process.exit(ok ? 0 : 1);
})();
