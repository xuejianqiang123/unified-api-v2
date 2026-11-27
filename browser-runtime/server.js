// BrowserOnly sidecar：本地 HTTP 服务，接收 Go 网转发来的 chat 请求，
// 在系统 Edge 页面内 fetch，把豆包原始 SSE 帧流式回传。
//
// POST /chat  body: {account, cookie, text, conversation_id, model_item_key,
//                    reasoning_effort, bot_id, work_mode}
// response:   text/event-stream，每帧为 "data: <SSE帧>\n\n"，结束时 "data: [DONE]\n\n"
// GET  /healthz -> {"ok":true,"pages":N}
const http = require('http');
const { Engine } = require('./engine');
const { buildRequest } = require('./build-request');
const { buildQuotaURL, parseQuotaResponse } = require('./quota-lib');
const { buildCheckinURL, buildCheckinBody, parseCheckinResponse } = require('./checkin-lib');
const { loadMsToken } = require('./checkin-ms-store');

const PORT = Number(process.env.BROWSER_RUNTIME_PORT || 8909);
const engine = new Engine({ maxPages: Number(process.env.BROWSER_POOL_SIZE || 4) });

function readJSON(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on('data', c => {
      size += c.length;
      if (size > 4 << 20) { reject(new Error('body too large')); req.destroy(); return; }
      chunks.push(c);
    });
    req.on('end', () => {
      try { resolve(JSON.parse(Buffer.concat(chunks).toString('utf8'))); }
      catch (e) { reject(e); }
    });
    req.on('error', reject);
  });
}

async function handleChat(req, res) {
  let body;
  try { body = await readJSON(req); }
  catch (e) { res.writeHead(400); res.end(JSON.stringify({ error: String(e) })); return; }
  if (!body.cookie || !body.text) {
    res.writeHead(400); res.end(JSON.stringify({ error: 'cookie 与 text 必填' })); return;
  }

  const built = buildRequest({
    text: body.text,
    conversationId: body.conversation_id || '',
    modelItemKey: body.model_item_key,
    reasoningEffort: body.reasoning_effort,
    botID: body.bot_id,
    workMode: body.work_mode,
  });

  res.writeHead(200, {
    'Content-Type': 'text/event-stream; charset=utf-8',
    'Cache-Control': 'no-cache',
    'Connection': 'keep-alive',
    'X-Accel-Buffering': 'no',
  });

  const key = String(body.account || 'default');
  const send = frame => { res.write('data: ' + frame.replace(/\n/g, '\\n') + '\n\n'); };
  try {
    const out = await engine.fetchChat(key, body.cookie, built.url, built.body, send);
    if (out.error) send('event: sidecar_error\ndata: ' + JSON.stringify({ error: out.error }));
    res.write('data: [DONE]\n\n');
  } catch (e) {
    send('event: sidecar_error\ndata: ' + JSON.stringify({ error: String(e && e.message || e) }));
    res.write('data: [DONE]\n\n');
  } finally {
    res.end();
  }
}

// handleQuota 在页面内 fetch 豆包配额接口，返回统一 JSON：
//   { account, total, used, remaining, groups, error }
// 业务错误码（如 710012001 登录过期）如实透传，不伪造 0 额度。
// Go 侧 parseQuota 按同一口径汇总 window_limits。
async function handleQuota(req, res) {
  let body;
  try { body = await readJSON(req); }
  catch (e) { res.writeHead(400); res.end(JSON.stringify({ error: String(e) })); return; }
  if (!body.cookie) {
    res.writeHead(400); res.end(JSON.stringify({ error: 'cookie 必填' })); return;
  }

  const key = String(body.account || 'default');
  try {
    const url = buildQuotaURL(body.device_id || '');
    const out = await engine.fetchQuota(key, body.cookie, url);
    if (out.error) {
      res.writeHead(502, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ account: key, error: '页面 fetch 失败: ' + out.error }));
      return;
    }
    const parsed = parseQuotaResponse(out.status, out.text);
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({
      account: key,
      status: out.status,
      data: parsed.data,
      error: parsed.error,
    }));
  } catch (e) {
    res.writeHead(502, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ account: key, error: String(e && e.message || e) }));
  }
}

// handleCheckin 在页面内 fetch 签到接口，返回统一 JSON：
//   { account, status, data, error }
// 与 quota 同口径：业务错误码如实透传（如 710010702），不伪造成功。
// Go 侧 doCheckin 按同一口径判定 checked_in / 写后回读。
async function handleCheckin(req, res) {
  let body;
  try { body = await readJSON(req); }
  catch (e) { res.writeHead(400); res.end(JSON.stringify({ error: String(e) })); return; }
  if (!body.cookie) {
    res.writeHead(400); res.end(JSON.stringify({ error: 'cookie 必填' })); return;
  }

  const key = String(body.account || 'default');
  try {
    // 账号级成功抓包 msToken（data/checkin-msToken.json，gitignore）；缺失则留空，
    // 由页面 JS 按运行时注入（活动页会补动态 msToken），保持回退路径可用。
    const msToken = loadMsToken(key);
    const url = buildCheckinURL(body.device_id || '', msToken);
    const payload = buildCheckinBody(body.scene || '');
    const out = await engine.fetchCheckin(key, body.cookie, url, payload);
    if (out.error) {
      res.writeHead(502, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ account: key, error: '页面 fetch 失败: ' + out.error }));
      return;
    }
    const parsed = parseCheckinResponse(out.status, out.text);
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({
      account: key,
      status: out.status,
      data: parsed.data,
      error: parsed.error,
    }));
  } catch (e) {
    res.writeHead(502, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ account: key, error: String(e && e.message || e) }));
  }
}

const server = http.createServer(async (req, res) => {
  try {
    if (req.url === '/healthz') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, pages: engine.pages.size }));
      return;
    }
    if (req.url === '/chat' && req.method === 'POST') { await handleChat(req, res); return; }
    if (req.url === '/quota' && req.method === 'POST') { await handleQuota(req, res); return; }
    if (req.url === '/checkin' && req.method === 'POST') { await handleCheckin(req, res); return; }
    res.writeHead(404); res.end('not found');
  } catch (e) {
    if (!res.headersSent) { res.writeHead(500); res.end(String(e)); }
  }
});

server.listen(PORT, '127.0.0.1', () => {
  console.log(`browser-runtime listening on 127.0.0.1:${PORT}`);
});

async function shutdown() {
  server.close();
  await engine.stop();
  process.exit(0);
}
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);
