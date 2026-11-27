// Validation-First：账号级 msToken 存储读写与回退，不触碰真实凭据文件。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { loadMsToken } = require('./checkin-ms-store');

function tmpFile(content) {
  const f = path.join(os.tmpdir(), 'ms-' + Math.random().toString(36).slice(2) + '.json');
  fs.writeFileSync(f, content);
  return f;
}

test('loadMsToken 按账号取值', () => {
  const f = tmpFile(JSON.stringify({ 'web-a': 'TOKEN_A', 'web-b': 'TOKEN_B' }));
  assert.equal(loadMsToken('web-a', f), 'TOKEN_A');
  assert.equal(loadMsToken('web-b', f), 'TOKEN_B');
  fs.unlinkSync(f);
});

test('loadMsToken 值 trim；账号不存在返回空串', () => {
  const f = tmpFile(JSON.stringify({ 'web-a': '  TOKEN_A  ' }));
  assert.equal(loadMsToken('web-a', f), 'TOKEN_A');
  assert.equal(loadMsToken('web-z', f), '');
  fs.unlinkSync(f);
});

test('loadMsToken 文件不存在 / 非法 JSON / 空账号一律回退空串', () => {
  assert.equal(loadMsToken('web-a', path.join(os.tmpdir(), 'no-such-ms.json')), '');
  const bad = tmpFile('{not json');
  assert.equal(loadMsToken('web-a', bad), '');
  fs.unlinkSync(bad);
  const good = tmpFile('{"web-a":"X"}');
  assert.equal(loadMsToken('', good), '');
  fs.unlinkSync(good);
});
