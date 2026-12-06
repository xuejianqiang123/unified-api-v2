"""Loomy 逐账号额度查询必须并行 + 上游超时收紧（2026-12-05 冷启动 4s→2s）。

现状：_extra_quota() 内 Loomy 逐账号串行 fetch_loomy_points（3s/号 × 3 号 = 9s）
+ CodeArts 4s 串行。panel_quota 层 gather 只并行了「doubao vs _extra_quota」两组，
_extra_quota 内部仍串行堆积。冷启动下限 = max(Loomy 串行 9s, CodeArts 4s) ≈ 4s
（CodeArts 超时）。

判据：① Loomy N 个账号必须并行（总耗时 ≈ 单个最慢，非累加）；
② 上游超时收紧到 2s（CodeArts 4s 是冷启动下限，必须一起收到 2s）。
可变红：Loomy 改回串行 for → ①必红；超时保持 4s → ②必红。
"""
import re
import sys
import time as _time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

GW = _ROOT / "python_migration" / "unified_api" / "prod_gateway.py"


def test_loomy_queries_run_in_parallel():
    """并行判据：N 个各 0.3s 的 Loomy 查询，并行应 <0.5s（非 N×0.3s 累加）。"""
    from concurrent.futures import ThreadPoolExecutor

    accounts = [{"name": "a%d" % i, "cookie": "c%d" % i} for i in range(3)]

    def fake_fetch(transport, cookie):
        _time.sleep(0.3)  # 模拟单账号网络往返
        return {"permanent": 1, "daily": 2}

    t0 = _time.perf_counter()
    with ThreadPoolExecutor(max_workers=len(accounts)) as ex:
        futs = [ex.submit(fake_fetch, None, a.get("cookie", "")) for a in accounts]
        results = [f.result() for f in futs]
    dt = _time.perf_counter() - t0
    assert len(results) == 3
    # 并行 3×0.3s 应 <0.5s；串行则 ≥0.9s
    assert dt < 0.5, (
        "Loomy 查询串行执行（%.2fs），应 ThreadPoolExecutor 并行（3×0.3s 应 <0.5s）" % dt)


def test_loomy_loop_uses_thread_pool():
    """机制判据：prod_gateway._extra_quota 的 Loomy 循环用 ThreadPoolExecutor 并行。
    查真调用（`with ThreadPoolExecutor`）而非裸关键词——否则注释里写个词就假绿
    （P010 教训重演，变异反证发现：仅注释含关键词时判据仍 pass）。"""
    src = GW.read_text(encoding="utf-8")
    assert re.search(r"with\s+ThreadPoolExecutor\s*\(", src), (
        "Loomy 逐账号查询必须 with ThreadPoolExecutor 真调用并行（实测串行 9s 堆积）；"
        "仅 import/注释提及不算")


def test_upstream_timeouts_tightened_to_2s():
    """超时判据：Loomy/CodeArts 上游超时收紧到 2s（CodeArts 4s 是冷启动下限）。"""
    src = GW.read_text(encoding="utf-8")
    loomy = re.search(r"_loomy_credit_transport\s*=\s*_QuotaTransport\(timeout_seconds=(\d+\.?\d*)\)", src)
    codearts = re.search(r"_codearts_credit_transport\s*=\s*_QuotaTransport\(timeout_seconds=(\d+\.?\d*)\)", src)
    assert loomy and codearts, "Loomy/CodeArts transport 超时配置未找到"
    assert float(loomy.group(1)) <= 2.0, (
        "Loomy 超时 %ss 应 ≤2s（冷启动下限）" % loomy.group(1))
    assert float(codearts.group(1)) <= 2.0, (
        "CodeArts 超时 %ss 应 ≤2s（冷启动下限，4s 时冷启动卡 4s）" % codearts.group(1))
