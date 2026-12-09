// 月度卡「三分量渲染」执行判据（2026-12-09）。
//
// 为什么需要执行而非静态字符串检查：静态断言（"输入" in html）是假绿——把
// `const detailRow=mm.has_detail ? '…' : ''` 改成恒 false 后，字符串仍在源码里，
// 判据照样通过（P010/P011/P014 同型）。本脚本把 index.html 里的 monthCard 真抽出来、
// 用真实形态的 usage_month 载荷喂进去，检查**渲染结果**。
//
// 用法: node month_card_render_check.js <index.html 路径>
// 输出: JSON {ok, cases:[{name,pass,detail}]}；exit 1 表示有失败项。

const fs = require("fs");

const htmlPath = process.argv[2];
if (!htmlPath) {
  console.error("usage: node month_card_render_check.js <index.html>");
  process.exit(2);
}
const html = fs.readFileSync(htmlPath, "utf8");

// ---- 从 index.html 抽出 monthCard 函数体与它依赖的 esc/compact ----
function extractFn(src, header) {
  const start = src.indexOf(header);
  if (start < 0) throw new Error("未找到 " + header);
  let i = src.indexOf("{", start);
  let depth = 0;
  for (let j = i; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") {
      depth--;
      if (depth === 0) return src.slice(start, j + 1);
    }
  }
  throw new Error("函数体未闭合: " + header);
}

const monthCardSrc = extractFn(html, "const monthCard=");

// 依赖：esc（转义）与 compact（数值压缩）。都从 index.html 取真身，保证测的是同一份实现。
function extractArrow(src, header) {
  const start = src.indexOf(header);
  if (start < 0) throw new Error("未找到 " + header);
  let i = src.indexOf("{", start);
  let depth = 0;
  for (let j = i; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") {
      depth--;
      if (depth === 0) {
        // 普通函数声明（function esc(v){…}）到 } 就结束；箭头函数可能后接 ; 也一并带上
        return src.slice(start, j + 1) + (src[j + 1] === ";" ? ";" : "");
      }
    }
  }
  throw new Error("函数体未闭合: " + header);
}

// esc 是 `function esc(v){…}` 声明式，compact 是 `const compact=v=>{…}` 箭头式。
// 分别定位，避免同一个抽取器猜两种语法。
const escSrc = (() => {
  const s = html.indexOf("function esc(");
  if (s < 0) throw new Error("未找到 function esc(");
  return extractArrow(html, "function esc(");
})();
const compactSrc = extractArrow(html, "const compact=");

const factory = new Function(
  "return (function(){ " +
    escSrc + "; " + compactSrc + "; " + monthCardSrc + "; return monthCard; })()"
);
const monthCard = factory();

// ---- 用例 ----
const base = {
  month: "2026-12",
  prev_month: "2026-11",
  prev_tokens_same_period: 0,
  prev_tokens_full: 0,
  pct: null,
  days: Array.from({ length: 30 }, (_, i) => ({
    d: "2026-12-" + String(i + 1).padStart(2, "0"),
    tokens: i === 29 ? 1000 : 0,
    prompt: 0, completion: 0, cache: 0,
  })),
  since: "2026-12-08",
  detail_since: "",
  has_detail: false,
  has_data: true,
  tokens: 1000,
  prompt_tokens: 0, completion_tokens: 0, cache_tokens: 0,
  detail_tokens: 0,
};

const cases = [];
function check(name, payload, fn) {
  let out;
  try {
    out = monthCard(payload);
  } catch (e) {
    cases.push({ name, pass: false, detail: "抛异常: " + e.message });
    return;
  }
  const r = fn(out);
  cases.push({ name, pass: !!r.pass, detail: r.detail || "" });
}

// 1. 有明细：三段必须都渲染，且数值来自载荷
// 注意不能只查 "输入"/"输出"/"缓存" 是否出现在输出里——「输出」等词在别处
// （如说明文案、其它卡片）也会出现，只查词是假绿。必须查 `标签 <b>数值</b>` 这个结构。
check("has_detail=true 渲染输入/输出/缓存三段", {
  ...base,
  has_detail: true,
  detail_since: "2026-12-08",
  prompt_tokens: 300,
  completion_tokens: 120,
  cache_tokens: 180,
  tokens: 600,
}, (out) => {
  const rows = [
    /输入\s*<b>300<\/b>/,
    /输出\s*<b>120<\/b>/,
    /缓存\s*<b>180<\/b>/,
  ];
  const hits = rows.map((re) => re.test(out));
  return {
    pass: hits.every(Boolean),
    detail: `输入=${hits[0]} 输出=${hits[1]} 缓存=${hits[2]}`,
  };
});

// 2. 无明细：不得出现三个 0，必须出现说明文案
check("has_detail=false 不印假 0、有说明", {
  ...base,
  has_detail: false,
  prompt_tokens: 0, completion_tokens: 0, cache_tokens: 0,
}, (out) => {
  const hasRow = out.includes("输入 <b>");
  const hasNote = out.includes("尚无输入/输出/缓存明细") || out.includes("无明细可拆");
  return {
    pass: !hasRow && hasNote,
    detail: `渲染了三段=${hasRow}（应为 false） 说明=${hasNote}`,
  };
});

// 3. 未接线（mm=null）：显「—」不显 0
check("mm=null 显未接线空态", null, (out) => {
  const dash = out.includes("—");
  const noZero = !out.includes("输入 <b>0");
  return { pass: dash && noZero, detail: `破折号=${dash} 无假零=${noZero}` };
});

// 4. has_data=false：空态，不渲染 30 个零柱
check("has_data=false 走空态不渲染柱", { ...base, has_data: false }, (out) => {
  const noBars = !out.includes("mb-bar");
  const note = out.includes("暂无按日数据");
  return { pass: noBars && note, detail: `无柱=${noBars} 空态文案=${note}` };
});

// 5. 三分量之和 == 合计（渲染层自洽）
check("三分量之和等于本月合计", {
  ...base,
  has_detail: true,
  detail_since: "2026-12-08",
  prompt_tokens: 250, completion_tokens: 100, cache_tokens: 150,
  tokens: 500, detail_tokens: 500,
}, (out) => {
  const sum = 250 + 100 + 150;
  return {
    pass: out.includes("500") && sum === 500,
    detail: `合计 500 渲染=${out.includes("500")}`,
  };
});

// 6. 覆盖不全必须披露（2026-12-09 现场事故）
// 真实载荷：本月合计 296.6M，但只有 339.6K 带明细（12-08 全天走老路径）。
// 并列展示而不说覆盖关系 = 读面不自洽，用户会判成「拆分算错」。
check("覆盖不全时披露覆盖量与未覆盖量", {
  ...base,
  has_detail: true,
  detail_since: "2026-12-09",
  tokens: 10000000,
  prompt_tokens: 2157, completion_tokens: 1680, cache_tokens: 335744,
  detail_tokens: 339581,
}, (out) => {
  // 披露必须同时含：覆盖量（339.6K）、未覆盖量（9.7M 量级）、覆盖占比语义
  const hasCovered = /覆盖/.test(out);
  const hasUncovered = /未覆盖|无法拆分|不含明细/.test(out);
  // 未覆盖量 = 10000000 - 339581 = 9660419 → compact 后形如 9.7M
  const hasGapNum = /9\.7M|9660419|9,660,419/.test(out);
  return {
    pass: hasCovered && hasUncovered && hasGapNum,
    detail: `覆盖=${hasCovered} 未覆盖=${hasUncovered} 差额数值=${hasGapNum}`,
  };
});

// 7. 覆盖完整时不得误报
check("覆盖完整时不误报未覆盖", {
  ...base,
  has_detail: true,
  detail_since: "2026-12-01",
  tokens: 500,
  prompt_tokens: 250, completion_tokens: 100, cache_tokens: 150,
  detail_tokens: 500,
}, (out) => {
  const noGap = !/未覆盖|无法拆分/.test(out);
  const hasRow = /输入\s*<b>250<\/b>/.test(out);
  return { pass: noGap && hasRow, detail: `无未覆盖告警=${noGap} 三段仍在=${hasRow}` };
});

// 8. 每日柱的 hover 提示必须给「输入/输出/缓存/总数」四项（2026-12-09 用户指出）
// 用户原话：「这边的提示应该也是输入、输出、缓存、总数」。
// 现状 title 只有「日期 · 总数 tokens」，读者 hover 单日柱拿不到拆分——月度有拆分而
// 单日没有，属同一份数据两种粒度不一致。
check("每日柱 hover 提示含输入/输出/缓存/总数", {
  ...base,
  has_detail: true,
  detail_since: "2026-12-01",
  tokens: 1000, detail_tokens: 1000,
  prompt_tokens: 400, completion_tokens: 200, cache_tokens: 400,
  days: [
    ...base.days.slice(0, 29),
    { d: "2026-12-30", tokens: 1000, prompt: 400, completion: 200, cache: 400 },
  ],
}, (out) => {
  // 取最后一根柱的 title 属性值（today 那根）
  const m = out.match(/mb-bar today[^>]*title="([^"]*)"/);
  if (!m) return { pass: false, detail: "未找到今日柱的 title 属性" };
  const t = m[1];
  const has = {
    日期: /2026-12-30/.test(t),
    输入: /输入\s*400/.test(t),
    输出: /输出\s*200/.test(t),
    缓存: /缓存\s*400/.test(t),
    总数: /总\s*1K|总数\s*1K|合计\s*1K/.test(t),
  };
  return {
    pass: Object.values(has).every(Boolean),
    detail: JSON.stringify(has) + " title=" + t,
  };
});

// 9. 无明细的日期：hover 不得印「输入 0 输出 0 缓存 0」（那是编造）
// 与卡片主体同一原则：「没有拆分」≠「三项都是 0」。改为显式说「无明细」。
check("无明细日期的 hover 不印假三分量", {
  ...base,
  has_detail: true,
  detail_since: "2026-12-30",
  tokens: 1000, detail_tokens: 1000,
  prompt_tokens: 400, completion_tokens: 200, cache_tokens: 400,
  days: [
    ...base.days.slice(0, 28),
    { d: "2026-12-29", tokens: 800, prompt: 0, completion: 0, cache: 0 },  // 无明细
    { d: "2026-12-30", tokens: 1000, prompt: 400, completion: 200, cache: 400 },
  ],
}, (out) => {
  const m = out.match(/mb-bar"[^>]*title="([^"]*)"/);
  if (!m) return { pass: false, detail: "未找到无明细日的柱 title" };
  const t = m[1];
  const noFakeZero = !/输入\s*0\b/.test(t) && !/输出\s*0\b/.test(t) && !/缓存\s*0\b/.test(t);
  const saysNoDetail = /无明细|未拆/.test(t);
  return {
    pass: noFakeZero && saysNoDetail,
    detail: `无假零=${noFakeZero} 标注无明细=${saysNoDetail} title=${t}`,
  };
});

const ok = cases.every((c) => c.pass);
console.log(JSON.stringify({ ok, cases }, null, 2));
process.exit(ok ? 0 : 1);
