// Validation-First: 请求体构造的关键不变量。
const test = require('node:test');
const assert = require('node:assert/strict');
const { buildRequest, QUERY_TEMPLATE, BODY_TEMPLATE } = require('./build-request');

test('query 模板不含 a_bogus（由页面 JS 注入）', () => {
  assert.equal('a_bogus' in QUERY_TEMPLATE, false);
  assert.equal(QUERY_TEMPLATE.aid, '497858');
  assert.equal(QUERY_TEMPLATE.web_platform, 'browser');
});

test('body 模板保留页面真实字段', () => {
  assert.ok(Object.keys(BODY_TEMPLATE.option).length >= 40);
  assert.equal(typeof BODY_TEMPLATE.option.support_lazy_fetch_stream, 'boolean');
});

test('每次构造都更换一次性字段，避免 is_replay', () => {
  const a = buildRequest({ text: '你好', cookie: 'sessionid=x' });
  const b = buildRequest({ text: '你好', cookie: 'sessionid=x' });
  const ja = JSON.parse(a.body), jb = JSON.parse(b.body);
  assert.notEqual(ja.client_meta.local_conversation_id, jb.client_meta.local_conversation_id);
  assert.notEqual(ja.messages[0].local_message_id, jb.messages[0].local_message_id);
  assert.notEqual(ja.option.unique_key, jb.option.unique_key);
  assert.notEqual(ja.option.create_time_ms, jb.option.create_time_ms);
  assert.notEqual(new URL(a.url).searchParams.get('web_tab_id'), new URL(b.url).searchParams.get('web_tab_id'));
});

test('conversation_id 与消息文本正确写入', () => {
  const r = buildRequest({ text: '测试文本', conversationId: '12345', cookie: 'sessionid=x', modelItemKey: 'mk', reasoningEffort: '7' });
  const j = JSON.parse(r.body);
  assert.equal(j.client_meta.conversation_id, '12345');
  assert.equal(j.messages[0].content_block[0].content.text_block.text, '测试文本');
  assert.equal(j.option.need_create_conversation, false);
  assert.equal(j.option.conversation_init_ext.model_item_key, 'mk');
  assert.equal(j.option.conversation_init_ext.reasoning_effort, '7');
});
