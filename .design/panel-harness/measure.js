// QA 段2 浏览器实测量载荷（供 qa-cdp.js eval exprFile 用）
// 产出 visual_metrics_check.py --dom 所需字段 + VM10/18/30 + 触控目标 + 溢出
(() => {
  const de = document.scrollingElement;
  const vw = document.documentElement.clientWidth;
  const vh = window.innerHeight;
  const pageH = de.scrollHeight;

  // ── VM16 左右边距：主内容容器（h1 的最近块级容器）左右余量 ──
  const h1 = document.querySelector("h1");
  let container = h1;
  while (container && container !== document.body) {
    const r = container.getBoundingClientRect();
    if (r.width > vw * 0.5) break;
    container = container.parentElement;
  }
  const cr = (container || document.body).getBoundingClientRect();
  const margins = { left: Math.round(cr.left), right: Math.round(vw - cr.right) };

  // ── VM10 标题行数 + VM18 首屏焦点 ──
  const h1Rect = h1 ? h1.getBoundingClientRect() : null;
  const h1Lines = h1 ? h1.getClientRects().length : -1;
  const h1Font = h1 ? parseFloat(getComputedStyle(h1).fontSize) : 0;
  const firstScreenImgs = [...document.querySelectorAll("img,svg,canvas")].filter((e) => {
    const r = e.getBoundingClientRect();
    return r.top < vh && r.bottom > 0 && r.width > 40 && r.height > 40;
  }).length;

  // ── VM30 手机端侧栏：aside/nav/.sidebar 宽度 ──
  const aside = document.querySelector("aside, nav.sidebar, .sidebar, [class*=sidebar]");
  let sidebarW = 0;
  if (aside) {
    const s = getComputedStyle(aside);
    if (s.display !== "none" && s.visibility !== "hidden") {
      sidebarW = Math.round(aside.getBoundingClientRect().width);
    }
  }

  // ── VM19 逐屏填充度（点阵采样：内容元素=自有底色/文本/图，不含 body 底）──
  let emptyScreens = 0;
  const fillRatios = [];
  const NS = Math.ceil(pageH / vh);
  for (let s = 0; s < NS; s++) {
    let filled = 0, total = 0;
    window.scrollTo(0, s * vh); // elementFromPoint 用视口坐标：逐屏滚动再采样
    for (let gy = 0; gy < 24; gy++) {
      for (let gx = 0; gx < 32; gx++) {
        const x = Math.min(vw - 1, Math.round((gx + 0.5) * vw / 32));
        const y = Math.round((gy + 0.5) * vh / 24);
        if (s * vh + y >= pageH) continue;
        total++;
        let el = document.elementFromPoint(x, y);
        if (!el) continue;
        let node = el, isFilled = false;
        while (node && node !== document.body && node !== document.documentElement) {
          const cs = getComputedStyle(node);
          const bg = cs.backgroundColor;
          const hasBg = bg && bg !== "rgba(0, 0, 0, 0)" && bg !== "transparent";
          const hasText = node.childElementCount === 0 && (node.textContent || "").trim().length > 0;
          const isMedia = /^(IMG|SVG|CANVAS|VIDEO)$/.test(node.tagName);
          if (hasBg || hasText || isMedia) { isFilled = true; break; }
          node = node.parentElement;
        }
        if (isFilled) filled++;
      }
    }
    const ratio = total ? filled / total : 0;
    fillRatios.push(Math.round(ratio * 1000) / 1000);
    if (ratio < 0.2) emptyScreens++;
  }

  // ── VM20 单侧挤压：小节内容盒相对小节盒的单侧空档 ≥42% ──
  let lopsided = 0;
  const sections = [...document.querySelectorAll("section, .card, .pool-row, fieldset, table tr")]
    .filter((e) => e.getBoundingClientRect().height > 60);
  for (const sec of sections) {
    const sr = sec.getBoundingClientRect();
    if (sr.width < 200) continue;
    let minL = Infinity, maxR = -Infinity;
    for (const child of sec.querySelectorAll("*")) {
      const r = child.getBoundingClientRect();
      if (r.width === 0 || r.height === 0) continue;
      const cs = getComputedStyle(child);
      if (cs.visibility === "hidden" || cs.display === "none") continue;
      minL = Math.min(minL, r.left);
      maxR = Math.max(maxR, r.right);
    }
    if (minL === Infinity) continue;
    const leftGap = minL - sr.left, rightGap = sr.right - maxR;
    if (leftGap > sr.width * 0.42 || rightGap > sr.width * 0.42) lopsided++;
  }

  // ── VM34 无标题小节：≥30 词 且 ≥200px 高 且无标题元素 ──
  let untitledSections = 0;
  for (const sec of sections) {
    const r = sec.getBoundingClientRect();
    if (r.height < 200) continue;
    const text = (sec.innerText || "").trim();
    const cjk = (text.match(/[\u4e00-\u9fff]/g) || []).length;
    const words = (text.replace(/[\u4e00-\u9fff]/g, " ").match(/[A-Za-z0-9]+/g) || []).length + Math.floor(cjk / 2);
    if (words < 30) continue;
    const hasTitle = sec.querySelector("h1,h2,h3,h4,h5,h6,[class*=title],[class*=header],b,strong,th");
    if (!hasTitle) untitledSections++;
  }

  // ── VM23 声明动效元素数 + 当前在跑动画数 ──
  let motionElements = 0;
  for (const el of document.querySelectorAll("*")) {
    const cs = getComputedStyle(el);
    const dur = (t) => (t || "").split(",").some((v) => parseFloat(v) > 0);
    if ((cs.animationName && cs.animationName !== "none") || dur(cs.transitionDuration)) motionElements++;
  }
  const runningAnims = (document.getAnimations ? document.getAnimations().length : -1);

  // ── 触控目标（可交互元素可视盒高度/宽度）──
  const smallTargets = [];
  for (const el of document.querySelectorAll("button, a, input, select, [role=button], [data-toggle]")) {
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    if (r.height < 44 || r.width < 44) {
      smallTargets.push({ tag: el.tagName, cls: String(el.className).slice(0, 30), w: Math.round(r.width), h: Math.round(r.height), text: (el.textContent || "").trim().slice(0, 12) });
    }
  }

  // ── 溢出 + 横向滚动 ──
  const overflow = de.scrollWidth > vw ? { scrollW: de.scrollWidth, clientW: vw } : null;

  // ── 字号最小值（可见文本节点）──
  let minFont = 999, minFontSample = "";
  for (const el of document.querySelectorAll("p,span,td,th,li,div,a,button,label,small")) {
    if (el.childElementCount > 0) continue;
    const t = (el.textContent || "").trim();
    if (!t) continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    const fs = parseFloat(getComputedStyle(el).fontSize);
    if (fs < minFont) { minFont = fs; minFontSample = t.slice(0, 16); }
  }

  window.scrollTo(0, 0);
  return {
    vw, vh, pageH, margins, h1Lines, h1Font,
    h1FontRatio: Math.round((h1Font / vw) * 1000) / 1000,
    h1Top: h1Rect ? Math.round(h1Rect.top) : null,
    firstScreenImgs, sidebarW,
    emptyScreens, fillRatios, lopsided, untitledSections,
    motionElements, runningAnims,
    smallTargetsCount: smallTargets.length,
    smallTargets: smallTargets.slice(0, 12),
    overflow, minFont, minFontSample,
  };
})()
