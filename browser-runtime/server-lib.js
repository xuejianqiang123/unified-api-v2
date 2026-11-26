// 纯函数：Cookie 解析与 SSE 帧切分（便于单测，不依赖浏览器）。
function parseCookies(cookieStr) {
  return String(cookieStr || '').split(';').map(p => {
    const i = p.indexOf('=');
    return i < 0 ? null : { name: p.slice(0, i).trim(), value: p.slice(i + 1).trim(), domain: '.doubao.com', path: '/' };
  }).filter(Boolean);
}

// parseFrames 只返回被空行终止的完整帧；尾部未终止的半帧不返回，
// 由调用方保留在缓冲里与下一批拼接。避免半帧被当成完整 SSE 事件写出。
function parseFrames(text) {
  const s = String(text || '');
  const frames = [];
  let rest = s;
  for (;;) {
    const i = rest.indexOf('\n\n');
    if (i < 0) break;
    const f = rest.slice(0, i).trim();
    if (f) frames.push(f);
    rest = rest.slice(i + 2);
  }
  return frames;
}

// splitFrames 同时返回完整帧与剩余缓冲（供 engine 跨批次使用）。
function splitFrames(text) {
  const s = String(text || '');
  const frames = [];
  let rest = s;
  for (;;) {
    const i = rest.indexOf('\n\n');
    if (i < 0) break;
    const f = rest.slice(0, i).trim();
    if (f) frames.push(f);
    rest = rest.slice(i + 2);
  }
  return { frames, rest };
}

module.exports = { parseCookies, parseFrames, splitFrames };
