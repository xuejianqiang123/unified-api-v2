// sidecar 页面缓存失效回收判据（2026-12-10）
// 事故：长跑 9 天后缓存 page 被 Edge 回收，pageFor 只比 cookie 就复用 →
// page.evaluate 抛 "Target page, context or browser has been closed" →
// doubao 100% 502/empty。本文件锁「失效 page 必须重建」契约。
const test = require('node:test');
const assert = require('node:assert/strict');
const { Engine } = require('./engine');

const COOKIE = 'sessionid=abc';

function fakeEngine(pageClosed, browserConnected = true) {
  const e = new Engine();
  const created = [];
  e.browser = {
    isConnected: () => browserConnected,
    newContext: async () => {
      const context = {
        addCookies: async () => {},
        newPage: async () => {
          const p = {
            closed: pageClosed,
            isClosed() { return this.closed; },
            goto: async () => {},
            waitForTimeout: async () => {},
          };
          created.push(p);
          return p;
        },
        close: async () => {},
      };
      return context;
    },
  };
  e.hideTimer = null; // 不启动真实任务栏巡检子进程
  return { e, created };
}

test('V1 缓存 page 已关闭 → 重建新 page', async () => {
  const { e, created } = fakeEngine(false);
  const first = await e.pageFor('acct', COOKIE);
  assert.equal(created.length, 1);
  first.page.closed = true; // 模拟被 Edge 回收
  const second = await e.pageFor('acct', COOKIE);
  assert.equal(created.length, 2, '失效 page 必须重建，不得复用');
  assert.equal(second.page.isClosed(), false);
});

test('V2 缓存 page 存活 → 复用（零重建）', async () => {
  const { e, created } = fakeEngine(false);
  await e.pageFor('acct', COOKIE);
  await e.pageFor('acct', COOKIE);
  assert.equal(created.length, 1, '存活 page 应复用，避免无谓重建');
});

test('V3 browser 断开 → 视为失效并重建', async () => {
  const { e, created } = fakeEngine(false);
  const slot = await e.pageFor('acct', COOKIE);
  e.browser.isConnected = () => false;
  await e.pageFor('acct', COOKIE);
  assert.equal(created.length, 2, 'browser 断开后缓存 page 不可复用');
});

test('V4 cookie 变化 → 重建（既有语义不破坏）', async () => {
  const { e, created } = fakeEngine(false);
  await e.pageFor('acct', COOKIE);
  await e.pageFor('acct', 'sessionid=xyz');
  assert.equal(created.length, 2);
});
