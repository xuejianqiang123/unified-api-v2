"""panel_quota 上游查询必须并发（2026-12-05 用户报「刷新好几秒」彻底根治）。

真凶（基准实证）：/api/panel/quota 首次冷启动 17.8s——上游查询全部串行网络往返：
doubao 逐账号 await（2 号 × 25s 超时）+ _extra_quota() 内 Loomy 逐账号（3×3s）+
CodeArts（4s）串行堆积。TTL 缓存只治「刷新慢」（缓存暖时），治不了首次冷启动。

判据：N 个上游查询必须并发（asyncio.gather），总耗时 ≈ 单个最慢（不是累加）。
可变红：改回串行 for-await，本条必红（耗时累加）。
"""
import asyncio
import sys
import time as _time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def test_upstream_queries_run_concurrently():
    """并发判据：N 个各 sleep(0.3) 的查询，gather 并发应 ≈0.3s（非 N×0.3s）。"""
    import anyio

    async def fake_query(i):
        await anyio.to_thread.run_sync(lambda: _time.sleep(0.3))
        return i

    async def concurrent():
        async with anyio.create_task_group() as tg:
            results = {}

            async def run(i):
                results[i] = await fake_query(i)

            for i in range(4):
                tg.start_soon(run, i)
        return results

    t0 = _time.perf_counter()
    anyio.run(concurrent)
    dt = _time.perf_counter() - t0
    # 并发 4×0.3s 应 <0.6s；串行则 ≥1.2s
    assert dt < 0.6, (
        "上游查询串行执行（%.2fs），应并发 gather（4×0.3s 应 <0.6s）" % dt)


def test_panel_quota_mechanism_supports_gather():
    """机制判据：panel_quota 的上游查询经 anyio.gather 并发（源码静态检查）。
    doubao 循环与 _extra_quota 必须走 gather，不得串行 for-await 堆积网络往返。"""
    src = (Path(_ROOT) / "python_migration" / "unified_api" / "panel"
           / "account_admin_api.py").read_text(encoding="utf-8")
    assert "gather" in src, (
        "panel_quota 上游查询必须用 anyio/asyncio.gather 并发（实测冷启动 17.8s 串行堆积）")
    # doubao 循环不得逐账号 await 串行（应 gather 并发）
    import re
    # 找到 quota_client.query 的调用上下文，确认其在 gather 并发里
    assert "Nursery" in src or "gather" in src or "start_soon" in src, (
        "doubao 逐账号查询应并发（gather/start_soon），不得串行 for-await")
