// 中转站 key 启停按钮回归测试。
//
// 现象：面板点「停用」后 toast 显示「已启用」，key 仍保持健康、照常参与选号。
// 根因有两处叠加：
//   1) 按钮 onclick 传的是 JS number 1/0，处理函数却用严格比较 ==='1' || ===true，
//      number 1 两项都不成立 → 发给后端的 disabled 实际是 false（启用）。
//   2) 成功 toast 文案与参数语义相反：want=true（停用）却显示「已启用」。
// 这里抽取 index.html 内嵌函数并注入依赖，直接断言发出去的请求体与提示文案。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');
const m = html.match(/function toggleRelayKey\(fp,disabled,btn\)\{[\s\S]*?\n\}/);
assert.ok(m, 'index.html 缺少 toggleRelayKey 函数');

function harness() {
  const calls = [];
  const toasts = [];
  let reloads = 0;
  const fn = new Function('post', 'toast', 'loadRelay',
    '"use strict";' + m[0] + '; return toggleRelayKey;'
  )(
    (url, body) => { calls.push({ url, body }); return Promise.resolve({ ok: true }); },
    (msg, isErr) => { toasts.push({ msg, isErr }); },
    () => { reloads++; }
  );
  return { fn, calls, toasts, get reloads() { return reloads; } };
}

async function invoke(arg) {
  const h = harness();
  h.fn('fp-test', arg, null);
  await new Promise((resolve) => setImmediate(resolve)); // 等 .then 回调落定
  return h;
}

test('按钮 onclick 传 number 0/1（调用形态必须被处理函数覆盖）', () => {
  assert.ok(html.includes('toggleRelayKey('), '找不到 toggleRelayKey 按钮调用');
  assert.ok(html.includes('(k.disabled?0:1)'), 'onclick 仍应传 number 0/1，而不是字符串');
});

test('传 number 1（点停用）：请求 disabled=true，提示「已停用」', async () => {
  const h = await invoke(1);
  assert.deepEqual(h.calls[0], {
    url: '/relay/key/toggle',
    body: { fingerprint: 'fp-test', disabled: true },
  });
  assert.equal(h.toasts[0] && h.toasts[0].msg, '已停用');
  assert.equal(h.toasts[0] && h.toasts[0].isErr, undefined);
  assert.equal(h.reloads, 1);
});

test('传 number 0（点启用）：请求 disabled=false，提示「已启用」', async () => {
  const h = await invoke(0);
  assert.deepEqual(h.calls[0], {
    url: '/relay/key/toggle',
    body: { fingerprint: 'fp-test', disabled: false },
  });
  assert.equal(h.toasts[0] && h.toasts[0].msg, '已启用');
});

test('兼容字符串形态 "1"（历史链接/手工调用）', async () => {
  const h = await invoke('1');
  assert.equal(h.calls[0].body.disabled, true);
  assert.equal(h.toasts[0] && h.toasts[0].msg, '已停用');
});

test('后端返回失败时不报成功文案、不刷新', async () => {
  const calls = [];
  const toasts = [];
  let reloads = 0;
  const fn = new Function('post', 'toast', 'loadRelay',
    '"use strict";' + m[0] + '; return toggleRelayKey;'
  )(
    () => Promise.resolve({ ok: false, err: 'key 不存在' }),
    (msg, isErr) => { toasts.push({ msg, isErr }); },
    () => { reloads++; }
  );
  fn('fp-test', 1, null);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(toasts[0] && toasts[0].msg, 'key 不存在');
  assert.equal(toasts[0] && toasts[0].isErr, true);
  assert.equal(reloads, 0);
});
