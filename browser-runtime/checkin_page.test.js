// 签到必须在活动页发起：实测 /chat/ 页 fetch 不注入 msToken，
// /pc/agent-explore 页 fetch 由字节 JS 自动注入动态 msToken（与成功抓包一致）。
process.env.BROWSER_HIDE_TASKBAR = '0';

const test = require('node:test');
const assert = require('node:assert/strict');
const { Engine, CHECKIN_PAGE_URL, CHAT_PAGE_URL } = require('./engine');

function fakeEngine() {
  const gotos = [];
  const page = {
    goto: async (u) => { gotos.push(u); },
    waitForTimeout: async () => {},
    evaluate: async () => ({ status: 200, text: '{"code":0,"data":{}}' }),
  };
  const context = { addCookies: async () => {}, newPage: async () => page, close: async () => {} };
  const engine = new Engine();
  engine.browser = { newContext: async () => context, close: async () => {} };
  return { engine, gotos };
}

test('签到 fetch 走活动页，页面内 JS 才能注入 msToken', async () => {
  const { engine, gotos } = fakeEngine();
  await engine.fetchCheckin('acct', 'msToken=x', 'https://www.doubao.com/alice/ug/campaign/landing/checkin?x=1', '{}');
  assert.equal(gotos.length, 1);
  assert.equal(gotos[0], CHECKIN_PAGE_URL);
  assert.match(CHECKIN_PAGE_URL, /agent-explore/, '活动页常量必须指向活动中心');
});

test('chat/quota 仍使用 chat 页，活动页只给签到用', async () => {
  const { engine, gotos } = fakeEngine();
  await engine.fetchQuota('acct', 'msToken=x', 'https://www.doubao.com/api/quota');
  assert.equal(gotos.length, 1);
  assert.equal(gotos[0], CHAT_PAGE_URL);
});

test('同一账号的签到页与 chat 页必须隔离，不共用 context', async () => {
  const { engine, gotos } = fakeEngine();
  await engine.fetchQuota('acct', 'msToken=x', 'https://www.doubao.com/api/quota');
  await engine.fetchCheckin('acct', 'msToken=x', 'https://www.doubao.com/alice/ug/campaign/landing/checkin?x=1', '{}');
  assert.deepEqual(gotos, [CHAT_PAGE_URL, CHECKIN_PAGE_URL]);
  assert.equal(engine.pages.size, 2);
});
