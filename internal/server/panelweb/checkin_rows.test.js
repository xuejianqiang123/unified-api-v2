// 签到历史行的归属判定回归测试。
//
// 背景：面板把 data/checkin.json 里每一条批次都画成一行「workbuddy 全部账号」，
// 但纯 CodeArts 的单独签到也落在这份历史里，于是 00:34 的 3 次触发被画成 3 行 WB。
// 这里直接抽取 index.html 内嵌的判定函数做断言，避免只靠肉眼看截图。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');
const m = html.match(/function checkinHasWorkBuddy\(results\)\{[\s\S]*?\n\}/);
assert.ok(m, 'index.html 缺少 checkinHasWorkBuddy 函数');
const checkinHasWorkBuddy = new Function('"use strict";' + m[0] + '; return checkinHasWorkBuddy;')();

test('纯 codearts 批次不画 workbuddy 行（provider 字段）', () => {
  assert.equal(checkinHasWorkBuddy([{ uid: 'codearts:lw030609214626850', provider: 'codearts', status: 'ok' }]), false);
});

test('纯 codearts 批次不画 workbuddy 行（旧记录无 provider，靠 uid 前缀）', () => {
  assert.equal(checkinHasWorkBuddy([{ uid: 'codearts:lw030609214626850', status: 'already' }]), false);
});

test('混合批次仍画 workbuddy 汇总行', () => {
  assert.equal(checkinHasWorkBuddy([
    { uid: 'u1', status: 'ok' },
    { uid: 'codearts:lw030609214626850', provider: 'codearts', status: 'ok' },
  ]), true);
});

test('旧格式纯 workbuddy 批次仍画汇总行，历史不消失', () => {
  assert.equal(checkinHasWorkBuddy([
    { uid: 'u1', status: 'ok' },
    { uid: 'u2', status: 'already' },
  ]), true);
});

test('空批次按 workbuddy 展示，避免历史记录凭空不见', () => {
  assert.equal(checkinHasWorkBuddy([]), true);
  assert.equal(checkinHasWorkBuddy(undefined), true);
});
