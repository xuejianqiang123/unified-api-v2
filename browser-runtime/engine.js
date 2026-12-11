// Edge 运行时：有头隐藏窗口 + 页面池 + 页面内 fetch + SSE 回传。
// 关键约束（POC 验证）：
//   1) headless 会被豆包 shark_admin 风控拒绝，必须 headless:false；
//   2) --window-position=-32000,-32000 让窗口移出屏幕，桌面不可见；
//   3) Cookie 必须先注入再导航，让字节 JS 以登录态初始化；
//   4) 请求串行执行（MAX_INFLIGHT=1），降低风控概率。
const { chromium } = require('playwright-core');

const EDGE_CANDIDATES = [
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
];
const fs = require('fs');
const path = require('path');
const { execFileSync, execFile } = require('child_process');

const HIDE_SCRIPT = path.join(__dirname, 'hide-taskbar.ps1');

// 页面选择决定签名参数是否完整（2026-11-27 CDP 实抓对照）：
// 同一签到请求在 /chat/ 页内 fetch 时，字节 JS 注入 a_bogus 但不注入 msToken；
// 在 /pc/agent-explore 页内 fetch 时两者都注入（msToken 为动态值，与成功抓包一致）。
// 因此签到必须有独立活动页 context，chat/quota 继续用 chat 页。
const CHAT_PAGE_URL = 'https://www.doubao.com/chat/';
const CHECKIN_PAGE_URL = 'https://www.doubao.com/pc/agent-explore?enter_method=fixed_entry';

// 有头 Edge 的窗口仍会产生任务栏按钮（--window-position 只是把窗口移出屏幕）。
// 用 Win32 把窗口改为 WS_EX_TOOLWINDOW 并清掉 WS_EX_APPWINDOW，任务栏按钮即消失；
// 窗口仍保持"可见"，不改页面 visibilityState，页面内 fetch 行为不变。
// 失败时只记数返回 -1，不中断请求链路。
function hideTaskbarArgs(pid, reportChanged) {
  const args = ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', HIDE_SCRIPT, '-TargetPid', String(pid)];
  if (process.env.BROWSER_HIDE_FORCE === '1') args.push('-ForceHide');
  if (reportChanged) args.push('-ReportChanged');
  return args;
}

function hideTaskbar(pid) {
  if (process.env.BROWSER_HIDE_TASKBAR === '0') return 0;
  if (!pid) return 0;
  try {
    const out = execFileSync('powershell.exe', hideTaskbarArgs(pid), {
      encoding: 'utf8', timeout: 10000, windowsHide: true,
    });
    const n = parseInt(String(out).trim(), 10) || 0;
    console.log(`[hide-taskbar] pid=${pid} hidden=${n}`);
    return n;
  } catch (e) {
    console.warn(`[hide-taskbar] pid=${pid} failed: ${e && e.message}`);
    return -1;
  }
}

// 巡检用的异步版本：隐藏操作约 100-200ms，不能阻塞串行请求队列。
// -ReportChanged 让脚本返回「本次实际改动的窗口数」，只在抓到漏网时打印。
function hideTaskbarAsync(pid) {
  if (process.env.BROWSER_HIDE_TASKBAR === '0' || !pid) return;
  execFile('powershell.exe', hideTaskbarArgs(pid, true), {
    encoding: 'utf8', timeout: 10000, windowsHide: true,
  }, (err, stdout) => {
    if (err) { console.warn(`[hide-taskbar:watch] pid=${pid} failed: ${err.message}`); return; }
    const n = parseInt(String(stdout).trim(), 10) || 0;
    if (n > 0) console.log(`[hide-taskbar:watch] pid=${pid} fixed=${n} (漏网窗口已补隐藏)`);
  });
}

function edgePath() {
  for (const p of EDGE_CANDIDATES) if (fs.existsSync(p)) return p;
  throw new Error('未找到系统 Edge：' + EDGE_CANDIDATES.join(' / '));
}

// Playwright 的 Browser 没有 process()（那是 Puppeteer API）。
// 用 WMI 按父进程 PID 找到 Playwright 启动的 Edge 主进程（无 --type= 的那个）。
function findEdgePid() {
  const script =
    '$ProgressPreference="SilentlyContinue"; ' +
    'Get-CimInstance Win32_Process -Filter "name=\'msedge.exe\'" | ' +
    'Where-Object { $_.ParentProcessId -eq ' + process.pid +
    " -and $_.CommandLine -notlike '*--type=*' } | " +
    'Select-Object -First 1 -ExpandProperty ProcessId';
  try {
    const out = execFileSync('powershell.exe', [
      '-NoProfile', '-EncodedCommand', Buffer.from(script, 'utf16le').toString('base64'),
    ], { encoding: 'utf8', timeout: 10000, windowsHide: true });
    return parseInt(String(out).trim(), 10) || 0;
  } catch (e) {
    console.warn(`[hide-taskbar] 查找 Edge 主进程失败: ${e && e.message}`);
    return 0;
  }
}

class Engine {
  constructor(opts = {}) {
    this.maxPages = opts.maxPages || 4;
    this.browser = null;
    this.pages = new Map(); // key -> { context, page, account }
    this.queue = Promise.resolve();
    this.activeUser = null;
  }

  async start() {
    if (this.browser) return;
    this.browser = await chromium.launch({
      executablePath: edgePath(),
      headless: false, // POC 6：headless 被风控
      args: [
        '--no-sandbox',
        '--disable-blink-features=AutomationControlled',
        '--window-position=-32000,-32000', // 移出屏幕，用户不可见
        '--window-size=1280,800',
      ],
    });
    // 启动后窗口可能稍晚创建；连续处理两轮，覆盖首个窗口与延迟创建的窗口。
    this.edgePid = findEdgePid();
    hideTaskbar(this.edgePid);
    setTimeout(() => {
      if (this.browser) hideTaskbar(this.edgePid || findEdgePid());
    }, 1500).unref();
    // 兜底巡检：新 context 的窗口可能在 goto 期间才创建，或样式被 Edge 重置。
    // 每 5s 异步补一次，避免长时间运行后任务栏图标重新出现。
    if (this.hideTimer) clearInterval(this.hideTimer);
    this.hideTimer = setInterval(() => {
      if (this.browser) hideTaskbarAsync(this.edgePid || findEdgePid());
    }, 5000);
    this.hideTimer.unref();
  }

  async stop() {
    if (this.hideTimer) { clearInterval(this.hideTimer); this.hideTimer = null; }
    if (this.browser) { await this.browser.close().catch(() => {}); this.browser = null; }
    this.pages.clear();
  }

  // 获取/创建账号+页面专属 page（BrowserContext 隔离 Cookie）。
  // pageURL 进入缓存键：签到的活动页与 chat 页不能共用 context，
  // 否则页面运行时不同，msToken 注入行为也不同。
  async pageFor(key, cookie, pageURL = CHAT_PAGE_URL) {
    const slotKey = key + '|' + pageURL;
    let slot = this.pages.get(slotKey);
    // 长跑进程的缓存 page 会被浏览器回收（page.evaluate 抛 "Target closed"）。
    // 复用前必须验证 page/browser 仍存活，失效则丢弃重建；仅比 cookie 会把
    // 已关闭的 page 当作有效缓存，导致每次 chat 都 502 empty。
    const alive = slot && !slot.page.isClosed()
      && this.browser && this.browser.isConnected();
    if (alive && slot.cookie === cookie) return slot;
    if (slot) { await slot.context.close().catch(() => {}); this.pages.delete(slotKey); }
    if (this.pages.size >= this.maxPages) {
      const oldest = this.pages.keys().next().value;
      const old = this.pages.get(oldest);
      await old.context.close().catch(() => {});
      this.pages.delete(oldest);
    }
    const context = await this.browser.newContext({ viewport: { width: 1280, height: 800 } });
    // 每个新 context 可能新建顶层窗口，创建后立即去任务栏化。
    hideTaskbar(this.edgePid || findEdgePid());
    const cookies = cookie.split(';').map(p => {
      const i = p.indexOf('=');
      return i < 0 ? null : { name: p.slice(0, i).trim(), value: p.slice(i + 1).trim(), domain: '.doubao.com', path: '/' };
    }).filter(Boolean);
    await context.addCookies(cookies); // 先注入再导航
    const page = await context.newPage();
    await page.goto(pageURL, { waitUntil: 'domcontentloaded', timeout: 60000 });
    // goto 期间可能才真正创建顶层窗口——这里必须再隐藏一次（之前只在 newContext 后隐藏导致漏网）。
    hideTaskbar(this.edgePid || findEdgePid());
    await page.waitForTimeout(3500); // 等字节 JS 完成 fetch hook
    slot = { context, page, cookie, pageURL };
    this.pages.set(slotKey, slot);
    return slot;
  }

  // 串行执行：整条链路（含切换到该账号的 page）一次只允许一个请求。
  serialize(fn) {
    const run = this.queue.then(fn, fn);
    this.queue = run.catch(() => {});
    return run;
  }

  // fetchQuota 在账号专属页面内 fetch 配额接口。
  // 浏览器上下文携带登录态，字节 JS 自动注入签名；返回 { status, text }。
  // 与 fetchChat 共用 serialize 队列：配额查询与聊天串行，避免同账号并发触发风控。
  async fetchQuota(key, cookie, url) {
    return this.serialize(async () => {
      await this.start();
      const slot = await this.pageFor(key, cookie);
      return await slot.page.evaluate(async (u) => {
        try {
          const resp = await fetch(u, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
            body: '{}',
            credentials: 'include',
          });
          const text = await resp.text();
          return { status: resp.status, text };
        } catch (e) {
          return { status: 0, text: '', error: String(e) };
        }
      }, url);
    });
  }

  // fetchCheckin 在账号专属**活动页**内 POST 签到接口。
  // 实测（2026-11-27 CDP 抓包）：chat 页只注入 a_bogus，不注入 msToken；
  // agent-explore 活动页同时注入 a_bogus 与动态 msToken。签到必须用后者。
  // 与 fetchChat / fetchQuota 共用 serialize 队列，避免同账号并发触发风控。
  async fetchCheckin(key, cookie, url, body) {
    return this.serialize(async () => {
      await this.start();
      const slot = await this.pageFor(key, cookie, CHECKIN_PAGE_URL);
      return await slot.page.evaluate(async ({ u, b }) => {
        try {
          const resp = await fetch(u, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'Accept': 'application/json, text/plain, */*',
              'agw-js-conv': 'str',
            },
            body: b,
            credentials: 'include',
          });
          const text = await resp.text();
          return { status: resp.status, text };
        } catch (e) {
          return { status: 0, text: '', error: String(e) };
        }
      }, { u: url, b: body });
    });
  }

  // fetchChat 在页面内执行 fetch，逐帧回调 onFrame(text)。返回 { status, frames }。
  async fetchChat(key, cookie, url, body, onFrame) {
    return this.serialize(async () => {
      await this.start();
      const slot = await this.pageFor(key, cookie);
      const page = slot.page;

      await page.evaluate(({ url, body }) => {
        // 2026-12-11 时序修复：帧缓冲必须在**同步阶段**清空。
        // 旧代码只在 fetch().then()（响应头到达后）清空 __sseFrames，导致轮询首帧
        // 读到上一轮残留 frames → onFrame 误发上一轮回复 → 稳定"错位一轮"。
        window.__sseStatus = 0;
        window.__sseDone = false;
        window.__sseError = '';
        window.__sseFrames = [];   // 同步清空：请求发起前就是干净的
        fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'Accept': 'text/event-stream', 'agw-js-conv': 'str, str' },
          body,
          credentials: 'include',
        }).then(async resp => {
          window.__sseStatus = resp.status;
          const reader = resp.body.getReader(), dec = new TextDecoder();
          let buf = '';
          const push = () => {
            let i;
            while ((i = buf.indexOf('\n\n')) >= 0) {
              const f = buf.slice(0, i); buf = buf.slice(i + 2);
              if (f.trim()) window.__sseFrames.push(f);
            }
          };
          // 帧缓冲已在同步阶段清空，此处不得再重置（否则丢弃已 push 的帧）。
          for (;;) {
            const { done, value } = await reader.read();
            if (done) break;
            buf += dec.decode(value, { stream: true });
            push();
          }
          if (buf.trim()) window.__sseFrames.push(buf);
          window.__sseDone = true;
        }).catch(e => { window.__sseError = String(e); window.__sseDone = true; });
      }, { url, body });

      // 轮询把新帧推给调用方（实时性 ~100ms，足够 SSE 增量观感）。
      let sent = 0;
      const deadline = Date.now() + 180000;
      for (;;) {
        const st = await page.evaluate(() => ({
          done: window.__sseDone, status: window.__sseStatus,
          error: window.__sseError, frames: window.__sseFrames || [],
        }));
        for (; sent < st.frames.length; sent++) onFrame(st.frames[sent]);
        if (st.done || Date.now() > deadline) {
          return { status: st.status, error: st.error, frames: st.frames.length };
        }
        await page.waitForTimeout(100);
      }
    });
  }
}

module.exports = { Engine, edgePath, CHAT_PAGE_URL, CHECKIN_PAGE_URL };
