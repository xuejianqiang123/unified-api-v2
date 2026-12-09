"""B1 判据（Validation-First，2026-12-09）：chat 同步链不得独占事件循环。

背景（取证）：22:01–22:04 一条 111s 的 codearts SSE 期间，healthz / 面板全超时。
根因不是 worker 池占满（本机 uvicorn 单进程），而是 chat 路由 `async def` 直接
调用同步 `chat_core.chain_execute()`（内含 urllib 同步 I/O + SSE 流式读取），
全程无 await 让出点 → 唯一事件循环被独占。

判据策略（纯行为，非静态字符串检查）：
- V1/V2：用真实 app + 注入一个"慢同步链"（Event 阻塞），同一事件循环并发发
  healthz 与 chat。卸载前 healthz 被饿死（超时=红）；卸载后应 < 阈值。
- V3/V4：证明同步链在**线程池线程**执行，而非事件循环线程。
- V5/V6：保真——dispatch 参数、SSE 帧、响应头/状态零变形（防止为卸载改语义）。
- V7：容量边界——线程池 limiter 总令牌数可观测（本轮不改，锁当前值 40）。

所有请求走 ASGITransport（同一 asyncio 事件循环），不启真实端口、不改生产。
"""
import asyncio
import concurrent.futures
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import (  # noqa: E402
    chat_core, pool as pool_mod, prod_config, prod_gateway, relay, shadow_auth,
)
from python_migration.unified_api.testkit import FakeFS  # noqa: E402

TEST_KEY = "sk-offload-selftest-7b31c9"
HEALTH_DEADLINE = 0.8  # 慢链阻塞 2s；healthz 必须远早于它返回


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: TEST_KEY)


def _cfg():
    raw = b'{"listen":"127.0.0.1:8900","api_key":"' + TEST_KEY.encode() + b'",' \
          b'"aliases":{"m1":{"providers":["trae"]}},' \
          b'"providers":{"trae":{"enabled":true,"base_url":"http://127.0.0.1:8000"}},' \
          b'"pool":{"selection_mode":"priority"},"session_sticky":{"enabled":false}}'
    return prod_config.load_prod_config(raw)


def _pool():
    clock = FakeClock()
    p = pool_mod.Pool(clock=clock, fs=FakeFS(clock))
    p.add("u1", "cn")
    p.add("u2", "global")
    return p


def _app(transport):
    client = relay.Client(_pool(), transport=transport)
    # healthz 200 需可服务账号池（G2 口径：cn/global 各一），否则 503 会让 V1 假红
    return prod_gateway.build_prod_app(
        _cfg(), client, FakeFS(), trae_transport=transport, account_pool=_pool())


SSE = (
    b'data: {"id":"c1","object":"chat.completion.chunk","model":"m1-real",'
    b'"choices":[{"index":0,"delta":{"content":"A"},"finish_reason":null}]}\n\n',
    b'data: [DONE]\n\n',
)


class SlowChain:
    """替身同步链：进入后阻塞 Event，返回合法 ChainResult 并记录线程信息。"""

    def __init__(self, *, block_sec=2.0, chunks=SSE, body=b'{"ok":1}'):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block_sec = block_sec
        self.chunks = chunks
        self.body = body
        self.thread_name = None
        self.call_args = None
        self.had_running_loop = None

    def __call__(self, dispatcher, client, activity_log, raw, accept, alias, is_stream,
                 **kwargs):
        self.thread_name = threading.current_thread().name
        try:
            asyncio.get_running_loop()
            self.had_running_loop = True
        except RuntimeError:
            self.had_running_loop = False
        self.call_args = {
            "raw": raw, "accept": accept, "alias": alias, "is_stream": is_stream,
            "kwargs": kwargs,
        }
        self.entered.set()
        # 等待 release（卸载前会独占 loop；卸载后在 worker 线程阻塞）
        self.release.wait(timeout=self.block_sec)
        return chat_core.ChainResult(
            kind="success", status=200, headers={"X-Test-Chain": "offload"},
            body=self.body, chunks=self.chunks, record=lambda status: None)


def _concurrent_health_and_chat(app, slow):
    """同一事件循环内并发：chat 进入慢链后，healthz 必须仍可响应。

    关键：事件循环跑在**独立线程**，主线程用 threading.Event 等待慢链进入
    （不能用 asyncio.to_thread——卸载前 loop 被独占时它自己也会被饿死 → 假绿）。
    healthz 探测通过 call_soon_threadsafe 投递到该 loop，主线程按墙钟计时。
    """
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    entered = threading.Event()
    result: dict[str, object] = {}

    async def drive():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            chat_task = asyncio.create_task(ac.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": True,
                      "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer " + TEST_KEY, "X-Session-Id": "s-offload"}))
            entered.set()
            try:
                result["chat"] = await asyncio.wait_for(chat_task, timeout=6.0)
            except Exception as exc:  # noqa: BLE001 判据内如实记录
                result["chat_error"] = repr(exc)

    future = asyncio.run_coroutine_threadsafe(drive(), loop)
    try:
        assert entered.wait(timeout=3.0), "drive 未启动，判据无效"
        # 等慢链真正阻塞（卸载前独占 loop / 卸载后占 worker 线程）
        assert slow.entered.wait(timeout=3.0), "慢同步链未进入，判据无效"
        t0 = time.monotonic()
        health_future = asyncio.run_coroutine_threadsafe(
            _health_probe(app), loop)
        try:
            health = health_future.result(timeout=HEALTH_DEADLINE)
            result["latency"] = time.monotonic() - t0
            result["status"] = health.status_code
        except concurrent.futures.TimeoutError:
            result["latency"] = float("inf")
            result["status"] = None
        slow.release.set()
        future.result(timeout=8.0)
    finally:
        slow.release.set()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=3.0)
        loop.close()
    if "chat_error" in result:
        raise AssertionError("chat 请求失败：%s" % result["chat_error"])
    return result["latency"], result["status"], result["chat"]


async def _health_probe(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        return await ac.get("/healthz")


# ---------------------------------------------------------------- V1/V2 事件循环不被独占 ----------------------------------------------------------------
def test_v1_healthz_responds_during_blocking_chat_chain(monkeypatch):
    """卸载前：healthz 被 2s 慢链饿死 → inf → 红。卸载后：< 0.8s → 绿。"""
    slow = SlowChain()
    monkeypatch.setattr(chat_core, "chain_execute", slow)
    app = _app(relay.FakeTransport())
    latency, status, chat = _concurrent_health_and_chat(app, slow)
    assert status == 200, f"healthz 未返回 200（卸载前会被饿死）status={status}"
    assert latency < HEALTH_DEADLINE, (
        f"healthz 被慢链阻塞 {latency:.2f}s（阈值 {HEALTH_DEADLINE}s）——"
        "chat 同步链仍在事件循环内执行")


def test_v2_chat_still_succeeds_while_healthz_served(monkeypatch):
    """慢链释放后 chat 本身必须 200 且 SSE 帧完整（卸载不得以牺牲 chat 换 healthz）。"""
    slow = SlowChain()
    monkeypatch.setattr(chat_core, "chain_execute", slow)
    app = _app(relay.FakeTransport())
    latency, status, chat = _concurrent_health_and_chat(app, slow)
    assert chat.status_code == 200, f"chat 状态 {chat.status_code}"
    assert "data:" in chat.text and "DONE" in chat.text, "SSE 帧丢失"


# ---------------------------------------------------------------- V3/V4 线程归属 ----------------------------------------------------------------
def test_v3_sync_chain_runs_off_event_loop_thread(monkeypatch):
    """取证：卸载前 chain 在事件循环线程（有 running loop）→ 红。"""
    slow = SlowChain(block_sec=0.0)
    monkeypatch.setattr(chat_core, "chain_execute", slow)
    app = _app(relay.FakeTransport())

    async def one():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": False,
                      "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer " + TEST_KEY})

    asyncio.run(one())
    assert slow.had_running_loop is False, (
        "chain_execute 仍在有 running loop 的事件循环线程执行（thread=%s）"
        % slow.thread_name)


def test_v4_sync_chain_thread_is_worker_not_main(monkeypatch):
    """卸载后线程名应是 AnyIO worker（非 MainThread / asyncio 线程）。"""
    slow = SlowChain(block_sec=0.0)
    monkeypatch.setattr(chat_core, "chain_execute", slow)
    app = _app(relay.FakeTransport())

    async def one():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": False,
                      "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer " + TEST_KEY})

    asyncio.run(one())
    assert slow.thread_name not in ("MainThread", "asyncio"), (
        "chain_execute 跑在事件循环线程 %s，未卸载" % slow.thread_name)
    assert "ThreadPoolExecutor" in slow.thread_name or "AnyIO" in slow.thread_name, (
        "线程名 %s 非预期 worker 线程" % slow.thread_name)


# ---------------------------------------------------------------- V5/V6 语义保真 ----------------------------------------------------------------
def test_v5_dispatch_arguments_unchanged_by_offload(monkeypatch):
    """卸载不得改变 dispatch 入参（raw/accept/alias/is_stream/session_id 等）。"""
    slow = SlowChain(block_sec=0.0)
    monkeypatch.setattr(chat_core, "chain_execute", slow)
    app = _app(relay.FakeTransport())

    async def one():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": True,
                      "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer " + TEST_KEY,
                         "Accept": "text/event-stream", "X-Session-Id": "sid-42"})

    r = asyncio.run(one())
    assert r.status_code == 200
    a = slow.call_args
    assert a is not None and a["alias"] == "m1" and a["is_stream"] is True
    assert a["accept"] == "text/event-stream"
    assert a["kwargs"].get("session_id") == "sid-42"
    assert b'"model"' in a["raw"]


def test_v6_sse_frames_and_headers_preserved(monkeypatch):
    """真实分帧 + 响应头在卸载后逐字节保留（StreamingResponse 迭代仍是同步帧序列）。"""
    slow = SlowChain(block_sec=0.0, chunks=(b"data: frame-one\n\n", b"data: [DONE]\n\n"))
    monkeypatch.setattr(chat_core, "chain_execute", slow)
    app = _app(relay.FakeTransport())

    async def one():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.post(
                "/v1/chat/completions",
                json={"model": "m1", "stream": True,
                      "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": "Bearer " + TEST_KEY})

    r = asyncio.run(one())
    assert r.status_code == 200
    assert r.text == "data: frame-one\n\ndata: [DONE]\n\n", repr(r.text)
    assert r.headers.get("x-test-chain") == "offload"


# ---------------------------------------------------------------- T1 锁 40（修复恒真判据） ----------------------------------------------------------------
def test_v7_thread_pool_token_capacity_is_40():
    """T1 修复：原判据只断言 >0（恒真），与文档「锁当前值 40」不符。

    anyio 4.16.0 默认 40；显式锁值后，任何无意的容量改动都会变红。
    若将来有意调容量，须同步更新本判据与方案文档并说明理由。
    """
    import anyio

    async def probe():
        limiter = anyio.to_thread.current_default_thread_limiter()
        return limiter.total_tokens

    assert asyncio.run(probe()) == 40


# ---------------------------------------------------------------- T3 S3：线程池耗尽时纯 liveness 仍响应 ----------------------------------------------------------------
def test_t8_liveness_survives_threadpool_exhaustion(monkeypatch):
    """S3 根因：/healthz 是同步 def，与 chat 共用 40 令牌线程池；长 SSE 打满后
    连探活都拿不到令牌 → 假死。修复须提供 async def /healthz/live，直接在事件
    循环返回，不经线程池。

    判据：把 limiter 压到 1 令牌，让慢链占满；liveness 仍须 <0.5s 返 200。
    对照 borrowed_tokens>=1 证明确实耗尽（防判据恒绿）。
    """
    import anyio

    slow = SlowChain(block_sec=3.0)
    monkeypatch.setattr(chat_core, "chain_execute", slow)
    app = _app(relay.FakeTransport())
    result: dict[str, object] = {}
    entered = threading.Event()

    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()

    async def drive():
        limiter = anyio.to_thread.current_default_thread_limiter()
        original = limiter.total_tokens
        limiter.total_tokens = 1
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                chat_task = asyncio.create_task(ac.post(
                    "/v1/chat/completions",
                    json={"model": "m1", "stream": True,
                          "messages": [{"role": "user", "content": "hi"}]},
                    headers={"Authorization": "Bearer " + TEST_KEY}))
                for _ in range(150):
                    if slow.entered.is_set():
                        break
                    await asyncio.sleep(0.02)
                entered.set()
                result["borrowed"] = limiter.borrowed_tokens
                t0 = time.monotonic()
                try:
                    r = await asyncio.wait_for(
                        ac.get("/healthz/live"), timeout=0.8)
                    result["live_status"] = r.status_code
                    result["live_latency"] = time.monotonic() - t0
                except asyncio.TimeoutError:
                    result["live_status"] = None
                    result["live_latency"] = float("inf")
                slow.release.set()
                await asyncio.wait_for(chat_task, timeout=3.0)
        finally:
            slow.release.set()
            limiter.total_tokens = original

    future = asyncio.run_coroutine_threadsafe(drive(), loop)
    try:
        assert entered.wait(timeout=3.0), "drive 未启动或慢链未进入，判据无效"
        future.result(timeout=10.0)
    finally:
        slow.release.set()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=3.0)
        loop.close()

    assert result.get("borrowed", 0) >= 1, \
        "对照失效：线程池未被慢链占满，判据无区分力"
    assert result.get("live_status") == 200, \
        "线程池耗尽时 /healthz/live 必须 200，实际=%s" % result.get("live_status")
    assert result["live_latency"] < 0.5, \
        "liveness 被线程池饿死 %.2fs（应走 async 不占令牌）" % result["live_latency"]

