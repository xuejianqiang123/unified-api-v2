// 中转站优先级 UI 回归测试（Validation-First）。
//
// 用户反馈（截图）：「中转站没有优先级控制」——站点卡片是一个个独立 panel，
// 既不能拖动排序，也不显示站点级优先级；key 表格的「优先级」列只是纯文本，
// 页面上没有任何地方能改它（只有「添加 key」弹窗能填一次）。
//
// 判据：
//  1. 站点卡片可拖拽，拖完调 /relay/endpoint/reorder；
//  2. 站点卡片显示自己的优先级，并说明「数字小先试」；
//  3. key 表格的优先级是可编辑控件，改完调 /relay/key/priority；
//  4. 没有任何站点/key 时也不报错（空号池边界）。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');

// 按大括号配对提取一个函数体。
// 不能用「找下一个 \nfunction 」：函数之间有空行，且函数体内可能含内嵌的
// `function` 文本，两种写法都会截错。这里做一个够用的词法扫描：跳过字符串、
// 模板串、行/块注释，以及**正则字面量**——`esc` 里就有 /[&<>"']/，
// 不识别正则会把字符类里的引号当成字符串开头，一路吃到函数外。
function grab(name) {
  const start = html.indexOf('function ' + name + '(');
  assert.ok(start >= 0, 'index.html 缺少 ' + name);
  let i = html.indexOf('{', start);
  assert.ok(i > 0, name + ' 缺少函数体');
  let depth = 0, inStr = null, inCmt = null;
  const regexPrev = /[([{,;:=!&|?+\-*%<>~^]/;
  for (; i < html.length; i++) {
    const c = html[i], prev = html[i - 1];
    if (inCmt === 'line') { if (c === '\n') inCmt = null; continue; }
    if (inCmt === 'block') { if (prev === '*' && c === '/') { inCmt = null; } continue; }
    if (inStr) { if (c === '\\') { i++; continue; } if (c === inStr) inStr = null; continue; }
    if (c === '/' && html[i + 1] === '/') { inCmt = 'line'; continue; }
    if (c === '/' && html[i + 1] === '*') { inCmt = 'block'; i++; continue; }
    if (c === '"' || c === "'" || c === '`') { inStr = c; continue; }
    if (c === '/' && regexPrev.test(prev || '')) {
      // 正则字面量：吃到未转义的 /，期间跳过 [...] 字符类
      let j = i + 1, inClass = false;
      for (; j < html.length; j++) {
        const d = html[j];
        if (d === '\\') { j++; continue; }
        if (d === '[') { inClass = true; continue; }
        if (d === ']') { inClass = false; continue; }
        if (d === '/' && !inClass) break;
        if (d === '\n') break; // 兜底：不是正则，别越界
      }
      i = j;
      continue;
    }
    if (c === '{') depth++;
    else if (c === '}') { depth--; if (depth === 0) return html.slice(start, i + 1); }
  }
  throw new Error('未能配对 ' + name + ' 的大括号');
}

test('站点卡片可拖拽，且拖拽处理会调站点重排端点', () => {
  const body = grab('renderRelayEndpoints');
  assert.match(body, /draggable="true"/, '站点卡片缺少 draggable');
  assert.match(body, /onRelayEpDrop|onRelayEpDragStart/, '站点卡片缺少拖拽事件绑定');
  assert.match(html, /\/relay\/endpoint\/reorder/, '缺少站点重排端点调用');
  const drop = grab('onRelayEpDrop');
  assert.match(drop, /endpoint\/reorder/, '拖拽落点未调用重排端点');
  assert.match(drop, /names/, '重排请求体应带 names');
});

test('站点卡片显示站点级优先级，并给出语义说明', () => {
  const body = grab('renderRelayEndpoints');
  assert.match(body, /ep\.priority|priority/, '站点卡片没有显示优先级');
  assert.match(html, /数字小.*先|越小越优先|先试/, '缺少「数字小先试」的说明文案');
});

test('key 优先级是可编辑控件，改完调 /relay/key/priority', () => {
  const body = grab('renderRelayEndpoints');
  assert.match(body, /setRelayKeyPriority/, 'key 优先级列缺少编辑入口');
  const fn = grab('setRelayKeyPriority');
  assert.match(fn, /key\/priority/, '未调用 key 优先级端点');
  assert.match(fn, /fingerprint/, '请求体应带指纹');
  assert.match(fn, /priority/, '请求体应带 priority');
});

test('空号池不报错', () => {
  const sandbox = new Function(
    '"use strict";'
    + grab('esc')
    + grab('badge')
    + grab('fmtQuota')
    + grab('fmtReset')
    + grab('fmtTime')
    + grab('tag')
    + grab('prioBadge')
    + grab('relayEndpointIndex')
    + grab('renderRelayQuota')
    + grab('renderRelayEndpoints')
    + '; return { renderRelayEndpoints };'
  )();
  let out;
  assert.doesNotThrow(() => { out = sandbox.renderRelayEndpoints([]); });
  assert.match(out, /还没有站点/, '空号池应给出引导文案');
});

test('有站点时渲染不抛错，且优先级数字出现在 HTML 里', () => {
  const sandbox = new Function(
    '"use strict";'
    + grab('esc')
    + grab('badge')
    + grab('fmtQuota')
    + grab('fmtReset')
    + grab('fmtTime')
    + grab('tag')
    + grab('prioBadge')
    + grab('relayEndpointIndex')
    + grab('renderRelayQuota')
    + grab('renderRelayEndpoints')
    + '; return { renderRelayEndpoints };'
  )();
  const eps = [
    { name: 'A', base_url: 'https://a/v1', priority: 1, quota_configured: false, keys: [] },
    { name: 'B', base_url: 'https://b/v1', priority: 2, quota_configured: false, keys: [] },
  ];
  let out;
  assert.doesNotThrow(() => { out = sandbox.renderRelayEndpoints(eps); }, '渲染站点卡片抛错');
  assert.match(out, /data-ep-prio="1"|>1</, '优先级 1 未渲染');
  assert.match(out, /data-ep-prio="2"|>2</, '优先级 2 未渲染');
});

test('key 行的优先级输入框带原值与指纹，供改优先级使用', () => {
  const sandbox = new Function(
    '"use strict";'
    + grab('esc')
    + grab('badge')
    + grab('fmtQuota')
    + grab('fmtReset')
    + grab('fmtTime')
    + grab('tag')
    + grab('prioBadge')
    + grab('relayEndpointIndex')
    + grab('renderRelayQuota')
    + grab('renderRelayEndpoints')
    + '; return { renderRelayEndpoints };'
  )();
  const out = sandbox.renderRelayEndpoints([{
    name: 'A', base_url: 'https://a/v1', priority: 1, quota_configured: false,
    keys: [{ fingerprint: 'fp-abc', masked: 'sk-***x', priority: 3, disabled: false, cooling: false, success_count: 1, err_total: 0 }],
  }]);
  assert.match(out, /setRelayKeyPriority/, 'key 行缺少改优先级入口');
  assert.match(out, /fp-abc/, 'key 行缺少指纹');
  assert.match(out, /value="3"/, '优先级输入框未带原值');
});