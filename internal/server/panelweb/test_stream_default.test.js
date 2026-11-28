// 对话测试台「流式」默认勾选回归测试。
//
// 用户日常工作基本都是流式，测试台却默认非流式，每次发请求都要手动勾一次，
// 且容易误以为网关默认不走流式。这里直接断言 index.html 里该 checkbox 的
// 静态默认状态，以及 sendChat 仍以 checkbox 值为准（不写死）。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');

function streamCheckbox() {
  const m = html.match(/<input\b[^>]*\bid="test-stream"[^>]*>/);
  assert.ok(m, 'index.html 缺少 id=test-stream 的复选框');
  return m[0];
}

test('对话测试台的「流式」复选框默认勾选', () => {
  const tag = streamCheckbox();
  assert.match(tag, /\bchecked\b/, `test-stream 默认未勾选：${tag}`);
});

test('sendChat 仍按勾选框取值，未写死 stream', () => {
  const m = html.match(/function sendChat\(\)\{[\s\S]*?\n\}/);
  assert.ok(m, 'index.html 缺少 sendChat 函数');
  assert.match(m[0], /getElementById\('test-stream'\)\.checked/,
    'sendChat 应从勾选框读取 stream');
  assert.match(html, /body:JSON\.stringify\(\{model:model,messages:chatHistory\.slice\(\),stream:stream\}\)/,
    '请求体里的 stream 应取勾选框变量，而不是写死');
});
