// 从页面真实请求模板构造每次请求：替换一次性字段、写入消息与会话。
// 不下载签名算法——a_bogus 由页面 JS 在 fetch 时自动注入（POC 已验证）。
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const QUERY_TEMPLATE = JSON.parse(fs.readFileSync(path.join(__dirname, 'query-template.json'), 'utf8'));
const BODY_TEMPLATE = JSON.parse(fs.readFileSync(path.join(__dirname, 'body-template.json'), 'utf8'));

function uuid() { return crypto.randomUUID(); }
function localConv() { return 'local_' + crypto.randomBytes(8).toString('hex') + String(Date.now() % 100000).padStart(5, '0'); }
function blockID() { return uuid(); }

// create_time_ms 单调递增：同一毫秒内连续构造也能得到不同时间戳，
// 降低豆包侧 is_replay 判定概率（与 unique_key/block_id 一起构成请求唯一性）。
let lastTime = 0;
function nextTime() {
  const now = Date.now();
  lastTime = now > lastTime ? now : lastTime + 1;
  return lastTime;
}

// buildRequest 返回 { url, body }。
// url 不含 a_bogus：页面内 fetch 时字节 JS 自动注入。
function buildRequest(o) {
  const { text, conversationId = '', modelItemKey, reasoningEffort, botID, workMode } = o;
  if (!text) throw new Error('text 不能为空');

  const q = Object.assign({}, QUERY_TEMPLATE);
  q.web_tab_id = uuid();

  const b = JSON.parse(JSON.stringify(BODY_TEMPLATE));
  const conv = localConv();
  b.client_meta.local_conversation_id = conv;
  b.client_meta.conversation_id = conversationId || '';
  if (botID) b.client_meta.bot_id = botID;

  const blk = b.messages[0].content_block[0];
  blk.block_id = blockID();
  b.messages[0].local_message_id = blk.block_id;
  blk.content.text_block.text = text;

  b.option.create_time_ms = nextTime();
  b.option.unique_key = uuid();
  b.option.need_create_conversation = !conversationId;
  b.option.conversation_init_option = b.option.conversation_init_option || {};
  b.option.conversation_init_option.need_ack_conversation = true;
  if (modelItemKey) b.option.conversation_init_ext.model_item_key = modelItemKey;
  if (reasoningEffort) b.option.conversation_init_ext.reasoning_effort = reasoningEffort;
  if (workMode !== undefined) b.option.agent_mode = workMode ? 1 : 0;

  const qs = Object.entries(q).map(([k, v]) => encodeURIComponent(k) + '=' + encodeURIComponent(v)).join('&');
  return { url: 'https://www.doubao.com/chat/completion?' + qs, body: JSON.stringify(b) };
}

module.exports = { buildRequest, QUERY_TEMPLATE, BODY_TEMPLATE };
