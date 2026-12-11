'use strict';
// 2026-12-11 sidecar 响应错位一轮判据：帧缓冲必须在同步阶段清空。
// 事故：__sseFrames 只在 fetch().then()（响应头到达后）清空，轮询首帧读到上一轮
// 残留 frames → onFrame 误发上一轮回复 → 两轮对话答非所问（错位一轮）。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const SRC = fs.readFileSync(path.join(__dirname, 'engine.js'), 'utf8');

test('fetchChat 同步阶段清空帧缓冲（错位一轮根治）', () => {
  const evalStart = SRC.indexOf('await page.evaluate(({ url, body }) => {');
  const fetchCall = SRC.indexOf('fetch(url, {', evalStart);
  assert.ok(evalStart > 0 && fetchCall > evalStart, '定位同步 evaluate 块');
  const syncBlock = SRC.slice(evalStart, fetchCall);
  assert.match(syncBlock, /window\.__sseFrames\s*=\s*\[\]/,
    '同步阶段必须清空 __sseFrames（请求发起前干净）');
});

test('fetch().then() 内不得重复清空帧缓冲', () => {
  const fetchCall = SRC.indexOf('fetch(url, {');
  const thenStart = SRC.indexOf('}).then(async resp => {', fetchCall);
  assert.ok(thenStart > fetchCall, '定位 then 回调');
  // then 回调到轮询开始之间，不应再出现 __sseFrames = []
  const thenBlock = SRC.slice(thenStart, SRC.indexOf('// 轮询把新帧推给调用方', thenStart));
  assert.doesNotMatch(thenBlock, /__sseFrames\s*=\s*\[\]/,
    'then 内重置会丢弃已 push 的帧');
});

test('轮询从 sent=0 开始且逐帧转发', () => {
  assert.match(SRC, /let sent = 0;/, '轮询计数从 0');
  assert.match(SRC, /for \(; sent < st\.frames\.length; sent\+\+\) onFrame\(st\.frames\[sent\]\)/,
    '逐帧转发保持');
});
