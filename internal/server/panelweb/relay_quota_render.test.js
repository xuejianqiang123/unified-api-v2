// 中转站额度区「真正渲染一次」的回归测试（Validation-First）。
//
// 现象（用户截图）：中转站页整块「加载失败：Cannot access 'badge' before initialization」。
// 根因：renderRelayQuota 里写了 `const badge=q.exhausted?badge('已耗尽','bad'):...`，
// 局部 const 与外层 `function badge(text,cls)` 同名，且在同一作用域内先调用再声明 ——
// 命中 const 的暂时性死区（TDZ），ReferenceError。
//
// 为什么之前 4 个额度测试没抓到：它们只对 HTML 做正则匹配，从不真正执行渲染函数。
// 这里改成把真实的内嵌函数拼进一个作用域执行，拿真实返回值断言。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');

// 按大括号配对抽取一个顶层函数。
//
// 不能用「找下一个 \nfunction」：函数之间有空行、函数体内也可能出现
// `function` 文本，两种都会截错。这里做够用的词法扫描，跳过字符串、
// 模板串、注释与**正则字面量**（`esc` 里有 /[&<>"']/，不识别正则会把
// 字符类里的引号当字符串开头，一路吃到函数外）。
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
      let j = i + 1, inClass = false;
      for (; j < html.length; j++) {
        const d = html[j];
        if (d === '\\') { j++; continue; }
        if (d === '[') { inClass = true; continue; }
        if (d === ']') { inClass = false; continue; }
        if (d === '/' && !inClass) break;
        if (d === '\n') break;
      }
      i = j;
      continue;
    }
    if (c === '{') depth++;
    else if (c === '}') { depth--; if (depth === 0) return html.slice(start, i + 1); }
  }
  throw new Error('未能配对 ' + name + ' 的大括号');
}

// 真实渲染环境：把 esc / badge / fmtQuota / fmtReset / relayEndpointIndex / renderRelayQuota
// 放在同一作用域，与浏览器里的内联 script 一致。任何 TDZ / 重名都会在这里直接抛错。
// relayData 用同名的 let 前置声明（真实页面里由 loadRelay 填充）。
const sandbox = new Function(
  '"use strict";let relayData=null;'
  + grab('esc')
  + grab('badge')
  + grab('fmtQuota')
  + grab('fmtReset')
  + grab('relayEndpointIndex')
  + grab('renderRelayQuota')
  + '; return { renderRelayQuota, badge, esc };'
)();

const fullQuota = {
  enabled: true,
  exhausted: true,
  level_name: '白银权益',
  window_hours: 5,
  window_used: 1,
  window_limit: 1,
  window_reset_in: 265,
  weekly_used: 1,
  weekly_limit: 5,
  week_reset_in: 117196,
};

test('额度耗尽的站点能渲染出来（曾因 badge 同名 TDZ 整块加载失败）', () => {
  let out;
  assert.doesNotThrow(() => {
    out = sandbox.renderRelayQuota({ name: '智能网关', quota_configured: true, quota: fullQuota });
  }, 'renderRelayQuota 抛错 —— 额度区会整块「加载失败」');
  assert.match(out, /已耗尽/, '耗尽站点缺少「已耗尽」标记');
  assert.match(out, /白银权益/, '缺少等级名');
  assert.match(out, /近 5 小时/, '缺少窗口维度');
  assert.match(out, /本周/, '缺少本周维度');
});

test('额度充足的站点渲染为「可用」，且不误标耗尽', () => {
  const q = { ...fullQuota, exhausted: false, window_used: 0.3 };
  let out;
  assert.doesNotThrow(() => {
    out = sandbox.renderRelayQuota({ name: '棱镜API', quota_configured: true, quota: q });
  });
  assert.match(out, /可用/, '有余量却未标「可用」');
  assert.ok(!/已耗尽/.test(out), '有余量却误标「已耗尽」');
});

test('未配置额度账号时给出配置入口，而不是空白', () => {
  let out;
  assert.doesNotThrow(() => {
    out = sandbox.renderRelayQuota({ name: 'woken', quota_configured: false, quota: null });
  });
  assert.match(out, /额度账号|未配置/, '缺少未配置提示');
});

test('已配置但尚未取回额度时给出刷新入口', () => {
  let out;
  assert.doesNotThrow(() => {
    out = sandbox.renderRelayQuota({ name: '智能网关', quota_configured: true, quota: null });
  });
  assert.match(out, /刷新额度/, '缺少「刷新额度」入口');
});

test('额度接口失败时展示失败原因，不吞错', () => {
  const q = { ...fullQuota, exhausted: false, err: '登录失败: 密码错误' };
  let out;
  assert.doesNotThrow(() => {
    out = sandbox.renderRelayQuota({ name: '智能网关', quota_configured: true, quota: q });
  });
  assert.match(out, /登录失败: 密码错误/, '未展示取回失败原因');
});

test('重置倒计时的三种粒度都正常（秒/分/小时）', () => {
  const mk = (sec) => sandbox.renderRelayQuota({
    name: 'x', quota_configured: true,
    quota: { ...fullQuota, window_reset_in: sec },
  });
  assert.match(mk(45), /秒后重置/);
  assert.match(mk(300), /5 分后重置/);
  assert.match(mk(7200), /2 小时 0 分后重置/);
  assert.match(mk(0), /已重置/);
});
test('key 的失败原因必须直接可见，不能只藏在 title 里', () => {
  // 现象：woken 的 last_err 明明写着 model_not_found，面板却只渲染一个「·」，
  // 必须 hover 才看得到 —— 用户反馈「看不出哪里错」的直接原因。
  const sandbox2 = new Function(
    '"use strict";let relayData=null;'
    + grab('esc') + grab('badge') + grab('fmtQuota') + grab('fmtReset')
    + grab('fmtTime') + grab('tag') + grab('prioBadge') + grab('relayEndpointIndex')
    + grab('renderRelayQuota') + grab('renderRelayEndpoints')
    + '; return { renderRelayEndpoints };'
  )();
  const out = sandbox2.renderRelayEndpoints([{
    name: 'A', base_url: 'https://a/v1', priority: 1, quota_configured: false,
    keys: [{
      fingerprint: 'fp-x', masked: 'sk-***x', priority: 0, disabled: false,
      cooling: true, cool_remaining_sec: 100, success_count: 0, err_total: 1,
      last_err: '[model_not_found] deepseek-v4.1-flash 不存在',
    }],
  }]);
  // 错误正文必须以文本节点出现（不只是 title 属性）
  const textOnly = out.replace(/<[^>]*>/g, '');
  assert.match(textOnly, /model_not_found/, '错误原因没有作为可见文本出现（只藏进 title）');
  assert.match(textOnly, /deepseek-v4\.1-flash/, '错误正文被丢掉');
});

test('欠费冷却与 key 失效冷却在面板上要能区分', () => {
  const sb = new Function(
    '"use strict";let relayData=null;'
    + grab('esc') + grab('badge') + grab('fmtQuota') + grab('fmtReset')
    + grab('fmtTime') + grab('tag') + grab('prioBadge') + grab('relayEndpointIndex')
    + grab('renderRelayQuota') + grab('renderRelayEndpoints')
    + '; return { renderRelayEndpoints };'
  )();
  const mkKey = (kind) => ({
    fingerprint: 'fp-' + kind, masked: 'sk-***' + kind, priority: 0, disabled: false,
    cooling: true, cool_remaining_sec: 600, cool_kind: kind,
    success_count: 0, err_total: 1, last_err: '',
  });
  const out = sb.renderRelayEndpoints([{
    name: 'A', base_url: 'https://a/v1', priority: 1, quota_configured: false,
    keys: [mkKey('quota'), mkKey('auth')],
  }]);
  const text = out.replace(/<[^>]*>/g, '');
  assert.match(text, /欠费/, '额度类冷却没有明确标成「欠费」，用户不知道该充值');
  assert.ok(!/欠费/.test(text.split(/sk-\*\*\*/)[2] || ''),
    'auth 类冷却被误标成欠费（会引导用户去充值，但实际要换 key）');
});
