"""面板 async 接口不得阻塞事件循环（2026-12-05 用户报「刷新页面 API 短暂不可用/刷新
好几秒」整改）。

事故机理：/accounts /overview /quota /logs 全是 async def，却同步调
views.aggregate()（读 5 池 JSON + codearts 解密 + workbuddy 目录扫描）、
last5m_summary()（逐行解析 activity.jsonl）、usage.snapshot()（读盘）。
刷新页面时前端并发打这几个接口，同步 I/O 全跑在唯一事件循环里 →
卡住整个进程（含 /v1/chat/completions）→ API 短暂不可访问 + 刷新慢。
Go 版是每请求一线程，无此问题（用户实测对比）。

判据（静态源码检查，不起真实服务）：async 处理器内调用这些同步重 I/O
必须经 anyio.to_thread.run_sync / asyncio.to_thread 包裹（与本仓既有纪律
account_admin_api.py「同步 I/O 放线程，不阻塞事件循环」同款）。
"""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
PANEL = _ROOT / "python_migration" / "unified_api" / "panel"

# 同步重 I/O 调用模式：调用名 → 正则
_HEAVY = {
    "views.aggregate": r"views\.aggregate\s*\(",
    "last5m_summary": r"last5m_summary\s*\(",
    "usage.snapshot": r"usage\.snapshot\s*\(",
    # 2026-12-08 月度卡片：month_view 遍历按日桶 + 加锁取副本，虽非磁盘 I/O 但同样是
    # 处理器内的同步计算；两个端点都已 to_thread，本条把纪律锁进判据防后续直调回退。
    "usage.month_view": r"usage\.month_view\s*\(",
}
# 线程包裹模式（命中其一即视为已放线程）
_THREADED = r"(to_thread|run_in_executor|run_sync)"


def _async_handlers(src: str) -> list[tuple[str, int, str]]:
    """切出每个 async def 处理器的 (name, 起始行号, 函数体)。
    以「    async def」缩进为界，取到下一个同级 def/@router 为止。"""
    lines = src.splitlines()
    out: list[tuple[str, int, str]] = []
    i = 0
    while i < len(lines):
        m = re.match(r"^\s*async def (\w+)", lines[i])
        if m:
            name = m.group(1)
            start = i
            body = [lines[i]]
            j = i + 1
            while j < len(lines):
                # 下一个处理器/路由装饰器/顶层定义 = 函数结束
                if re.match(r"^\s*(async )?def \w+", lines[j]) or \
                   re.match(r"^\s*@router", lines[j]) or \
                   re.match(r"^\s*return router", lines[j]):
                    break
                body.append(lines[j])
                j += 1
            out.append((name, start + 1, "\n".join(body)))
            i = j
            continue
        i += 1
    return out


def _stmt_start(body: str, pos: int) -> int:
    """返回 pos 处调用所属「语句」的起始下标（用于判断整条语句是否被 to_thread 包裹）。

    为什么要按语句而不是按「前 200 字符」判定：2026-12-08 加 usage.month_view 判据时
    发现，原实现的 200 字符上下文窗口会跨行命中**上一行** `usage.snapshot` 的
    `to_thread.run_sync(`，导致变异（把 month_view 改回同步直调）后判据仍绿 = 假绿
    （P010/P011 同型）。改为从调用位置向前回溯到语句头：遇到括号深度为 0 的换行即停，
    但若上一行以 `(` / `,` / `+` / `\\` 结尾则视为续行继续回溯。
    """
    depth = 0
    i = pos - 1
    while i >= 0:
        ch = body[i]
        if ch in ")]}":
            depth += 1
        elif ch in "([{":
            if depth > 0:
                depth -= 1
            # depth == 0：这是包裹本调用的开括号，保持 0 继续往前找语句头
        elif ch == "\n" and depth == 0:
            prev_start = body.rfind("\n", 0, i) + 1
            prev = body[prev_start:i].rstrip()
            if prev.endswith(("(", ",", "+", "\\")):
                i -= 1
                continue  # 续行：本行只是上一条语句的延续
            return i + 1
        i -= 1
    return 0


def _calls_on_event_loop(body: str) -> list[str]:
    """返回处理器体内「未被线程包裹」的重 I/O 调用名列表。"""
    hits = []
    for label, pat in _HEAVY.items():
        for m in re.finditer(pat, body):
            line_start = body.rfind("\n", 0, m.start()) + 1
            line_end = body.find("\n", m.end())
            line = body[line_start:line_end if line_end != -1 else len(body)]
            if re.search(_THREADED, line):
                continue  # 同行已放线程
            # 多行包裹：to_thread.run_sync(\n  heavy(...) —— 只看本语句前缀，
            # 绝不跨到上一条语句（否则上一条的 to_thread 会把本条也误判成已包裹）。
            stmt = body[_stmt_start(body, m.start()):m.start()]
            if re.search(_THREADED, stmt):
                continue
            hits.append(label)
    return hits


def test_no_async_handler_blocks_event_loop():
    """核心判据：任何 async 处理器内，同步重 I/O 必须放线程。"""
    offenders = []
    for fname in ("batch4_api.py", "router.py", "account_admin_api.py",
                  "pool_obs_api.py", "runtime_api.py"):
        src = (PANEL / fname).read_text(encoding="utf-8")
        for name, lineno, body in _async_handlers(src):
            for call in _calls_on_event_loop(body):
                offenders.append("%s:%d %s() 直调 %s" % (fname, lineno, name, call))
    assert not offenders, (
        "async 处理器内同步 I/O 阻塞事件循环（必须 anyio.to_thread.run_sync）:\n  "
        + "\n  ".join(offenders))


def test_thread_wrapper_discipline_documented():
    """放线程范式必须在仓内已有先例（纪律可追溯，不是我发明的）。"""
    src = (PANEL / "account_admin_api.py").read_text(encoding="utf-8")
    assert "to_thread" in src and "不阻塞事件循环" in src, (
        "account_admin_api.py 既有『同步 I/O 放线程，不阻塞事件循环』纪律必须保留")


# ---------------------------------------------------------------- 行为判据（可变红） ----------------------------------------------------------------
def _overview_app(tmp_path):
    """最小 overview 装配（沿用 test_batch4_api._client 范式），返回 ASGI app。"""
    from fastapi import FastAPI
    from python_migration.unified_api import prod_config, usage_stats
    from python_migration.unified_api.panel.batch4_api import build_batch4_router
    (tmp_path / "data").mkdir(exist_ok=True)
    cfg = prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="K",
                                 aliases={"a1": {"model": "m"}})
    usage = usage_stats.UsageStats(tmp_path / "data" / "usage.json")
    app = FastAPI()
    app.include_router(build_batch4_router(base=tmp_path, cfg=cfg, usage=usage))
    return app
# ---------------------------------------------------------------- 行为判据（可变红，ticker 探针） ----------------------------------------------------------------
def _overview_router(tmp_path):
    from fastapi import FastAPI
    from python_migration.unified_api import prod_config, usage_stats
    from python_migration.unified_api.panel.batch4_api import build_batch4_router
    (tmp_path / "data").mkdir(exist_ok=True)
    cfg = prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="K",
                                 aliases={"a1": {"model": "m"}})
    usage = usage_stats.UsageStats(tmp_path / "data" / "usage.json")
    return build_batch4_router(base=tmp_path, cfg=cfg, usage=usage)


def test_overview_slow_io_does_not_block_event_loop(tmp_path, monkeypatch):
    """行为判据（ticker 探针，直接打 handler，不走 HTTP 层）：overview 的重 I/O
    若在事件循环里同步跑，handler 执行期间后台 ticker 会停摆；放线程后 ticker
    持续推进。可变红：把 to_thread 改回直调，本条必红。
    （前两版用 TestClient / httpx.ASGITransport 均假绿——HTTP 层并发未还原真实
    事件循环阻塞，故改为直接 await handler + ticker 计数。）"""
    import anyio
    from python_migration.unified_api.panel import runtime_api

    def slow(path, **kw):
        import time as _t
        _t.sleep(0.4)  # 模拟逐行解析 activity.jsonl 的耗时
        return {"requests": 0, "ok": 0, "by_provider": {}}

    monkeypatch.setattr(runtime_api, "last5m_summary", slow)
    router = _overview_router(tmp_path)
    overview = next(h for h in router.routes
                    if getattr(h, "path", "") == "/api/panel/overview").endpoint

    class _Req:
        query_params = {}

    async def scenario():
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await anyio.sleep(0.005)

        async with anyio.create_task_group() as tg:
            tg.start_soon(ticker)
            await anyio.sleep(0.02)      # 让 ticker 先跑起来
            base = ticks
            await overview(_Req())       # 执行 handler（阻塞点在此）
            got = ticks - base           # handler 执行期间 ticker 推进了几格
            stop = True
        return got

    got = anyio.run(scenario)
    # 事件循环若被同步 I/O 阻塞（0.4s），ticker 期间推进 ≈ 0 格；
    # 放线程后 handler await 让出循环，ticker 应推进多格（>3）。
    assert got > 3, (
        "事件循环被 overview 的同步 I/O 阻塞：handler 执行期间 ticker 仅推进 %d 格"
        "（应放线程，ticker 持续推进）" % got)
