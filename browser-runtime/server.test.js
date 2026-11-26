// Validation-First: sidecar HTTP 协议契约。
const test = require('node:test');
const assert = require('node:assert/strict');
const { parseCookies, parseFrames } = require('./server-lib');

test('parseCookies 解析完整 Cookie 串', () => {
  const c = parseCookies('sessionid=abc; msToken=xyz; a=1');
  assert.deepEqual(c.map(x => x.name), ['sessionid', 'msToken', 'a']);
  assert.equal(c[0].value, 'abc');
  assert.ok(c.every(x => x.domain === '.doubao.com'));
});

test('parseFrames 按空行切 SSE 帧，忽略心跳', () => {
  const text = 'event: SSE_HEARTBEAT\ndata: {}\n\nevent: STREAM_CHUNK\ndata: {"x":1}\n\n';
  const frames = parseFrames(text);
  assert.equal(frames.length, 2);
  assert.ok(frames[0].includes('SSE_HEARTBEAT'));
});

test('parseFrames 处理跨批次的半帧', () => {
  assert.deepEqual(parseFrames('event: A\ndata: 1\n'), []);
  assert.deepEqual(parseFrames('\n\nevent: B\ndata: 2\n\n'), ['event: B\ndata: 2']);
});
