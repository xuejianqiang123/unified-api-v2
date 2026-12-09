// 实时使用「账号」列渲染执行判据（2026-12-09）。
//
// 背景：codearts dispatch 未带 account → 流水省略该键 → 前端 renderRecent 显「—」。
// 静态检查会假绿（字段存在不代表渲染对）。本脚本从生产 index.html 抽出**真实
// renderRecent 函数**，喂入真实形态的 /requests 行，断言账号列渲染结果。
//
// 用法: node account_column_render_check.js <index.html 路径>
// 输出: JSON {ok, cases:[{name,pass,detail}]}；exit 1 表示有失败项。
const fs = require("fs");
const htmlPath = process.argv[2];
if (!htmlPath) { console.error("usage: node account_column_render_check.js <index.html>"); process.exit(2); }
const html = fs.readFileSync(htmlPath, "utf8");

// 抽 renderRecent 真函数（到 format 前的下一个函数定义）
const START = "function renderRecent(el,rows,limit){";
const s = html.indexOf(START);
if (s < 0) throw new Error("未找到 renderRecent");
let depth = 0, e = -1;
for (let i = s + START.length - 1; i < html.length; i++) {
  const ch = html[i];
  if (ch === "{") depth++;
  else if (ch === "}") { depth--; if (depth === 0) { e = i + 1; break; } }
}
if (e < 0) throw new Error("renderRecent 括号未闭合");
const fnSrc = html.slice(s, e);

// 最小依赖替身——只覆盖账号列断言所需；其余保持真实形状
const esc = v => String(v == null ? "" : v).replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
const tag = v => `<span class="tag">${v}</span>`;
const modelCell = r => String(r.model || "");
const stBadge = v => `<span>${v}</span>`;
const fmtTime = v => String(v || "");
const fmtDur = v => String(v ?? "") + "s";
const fmtTok = v => String(v ?? "");
const emptyRow = n => `<tr><td colspan="${n}"></td></tr>`;
const renderRecent = new Function("esc", "tag", "modelCell", "stBadge", "fmtTime", "fmtDur", "fmtTok", "emptyRow",
  fnSrc + "; return renderRecent;")(esc, tag, modelCell, stBadge, fmtTime, fmtDur, fmtTok, emptyRow);

const cases = [];
function check(name, cond, detail) { cases.push({name, pass: !!cond, detail}); }

// 行形态对齐 /requests 契约：account 存在 / 缺失 / trae 兜底
const el = { innerHTML: "" };
renderRecent(el, [
  { at: "2026-12-09T19:19:41.120137+08:00", provider: "codearts", model: "deepseek-v4.1-flash-1017",
    account: "codearts", status: 200, ms: 1200, chars: 513, stream: false },
  { at: "2026-12-09T19:10:35.996000+08:00", provider: "codearts", model: "deepseek-v4.1-flash-1017",
    status: 200, ms: 3400, chars: 9467, stream: true },
  { at: "2026-12-09T19:10:35.995759+08:00", provider: "trae", model: "deepseek-v4.1-flash",
    status: 502, ms: 3400, chars: 0, stream: false, superseded: true }
], 10);
const htmlOut = el.innerHTML;
const col = (htmlOut.match(/<td>([^<]*)<\/td>/g) || []);
check("codearts 行显示账号名", htmlOut.includes("<td>codearts</td>"), "account 字段非空 → 渲染账号名");
check("旧行无 account 仍显 —", htmlOut.includes("<td>—</td>"), "历史行无字段 → 诚实占位");
check("trae 兜底文案保留", htmlOut.includes("（trae 内部轮询）"), "trae 无 account → 内部轮询说明");
check("不误报 provider 名为账号", (htmlOut.match(/<td>codearts<\/td>/g) || []).length === 1,
  "只有一行显示 codearts，非把 provider 当账号");

const ok = cases.every(c => c.pass);
console.log(JSON.stringify({ok, cases}, null, 2));
process.exit(ok ? 0 : 1);
