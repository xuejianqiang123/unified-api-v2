"""L4 面板手动触发判据（Validation-First，2026-12-10）。

现状取证：`index.html:2485` 前端按钮已调 `POST /api/panel/tasks/{name}/run`；
`scheduler/core.py:139 run_manual()` 已具备未知任务拒绝 + 同任务连点/互斥三层防重入；
唯一缺口是 `batch4_api.py:146` 恒返 503（无调度器注入）。

判据锁六类契约（全部可失败，非字符串把戏）：
- V1/V2：未注入 → 诚实 503；注入后受理 → 200 + task/trigger 明确回执。
- V3/V4/V5：未知任务 400、连点/互斥 409、其它异常 500 不伪成功。
- V6：同步 run_manual 卸载线程池——慢任务期间轻量端点仍可响应（防 B1 事件循环饿死重演）。
- V7：前端 TASKS 键必须全在 KINDS 内（否则按钮点了必 400）。
- V8/V9：build_prod_app 接受并下传 scheduler；prod_server 把 sch 传入（真接线非假注入）。
- V10：触发写审计留痕（谁/何时/任务/状态），失败也留痕，且不含凭据。

所有请求走裸 FastAPI + TestClient / ASGI，不启真实端口、不触发真实上游写。
"""
from __future__ import annotations

import re
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import prod_config  # noqa: E402
from python_migration.unified_api.panel.batch4_api import build_batch4_router  # noqa: E402
from python_migration.unified_api.scheduler.core import BusyError  # noqa: E402
from python_migration.unified_api.scheduler.jitter import KINDS  # noqa: E402

KIND = "travel"


class FakeScheduler:
    def __init__(self, *, error: BaseException | None = None,
                 entered: threading.Event | None = None,
                 release: threading.Event | None = None):
        self.calls: list[str] = []
        self.error = error
        self.entered = entered
        self.release = release

    def run_manual(self, kind: str) -> None:
        self.calls.append(kind)
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            self.release.wait(timeout=5)
        if self.error is not None:
            raise self.error


class FakeAudit:
    def __init__(self):
        self.rows: list[dict] = []

    def write(self, **kw):
        self.rows.append(kw)
        return True


def _cfg():
    return prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="SECRET-KEY-XYZ")


def _app(tmp_path: Path, *, scheduler=None, audit=None, rec=None) -> FastAPI:
    (tmp_path / "data").mkdir(exist_ok=True)
    app = FastAPI()
    # 模拟 gate 注入的会话记录（rec=None 时门未注入 → 审计 key 应为空串）。
    if rec is not None:
        @app.middleware("http")
        async def _inject_rec(request, call_next):
            request.state.panel_rec = rec
            return await call_next(request)
    app.include_router(build_batch4_router(
        base=tmp_path, cfg=_cfg(), scheduler=scheduler, audit=audit))
    return app


def _client(tmp_path: Path, *, scheduler=None, audit=None, rec=None) -> TestClient:
    return TestClient(_app(tmp_path, scheduler=scheduler, audit=audit, rec=rec),
                      base_url="http://127.0.0.1:8900")


# ---- V1/V2 注入门与受理回执 ----

def test_v1_absent_scheduler_stays_honest_503(tmp_path):
    """无调度器（影子/测试装配）仍诚实 503，不伪造受理。"""
    c = _client(tmp_path)
    r = c.post(f"/api/panel/tasks/{KIND}/run")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "task_unavailable"


def test_v2_injected_scheduler_accepts_manual_run(tmp_path):
    sch = FakeScheduler()
    c = _client(tmp_path, scheduler=sch)
    r = c.post(f"/api/panel/tasks/{KIND}/run")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert d["data"]["task"] == KIND
    assert d["data"]["trigger"] == "manual"
    assert sch.calls == [KIND]


# ---- V3/V4/V5 错误语义：能失败，不伪成功 ----

def test_v3_unknown_kind_400_without_dispatch(tmp_path):
    sch = FakeScheduler()
    c = _client(tmp_path, scheduler=sch)
    r = c.post("/api/panel/tasks/not-a-task/run")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "task_unknown"
    assert sch.calls == []  # 未知任务绝不进 run_manual


def test_v4_busy_is_409_not_500(tmp_path):
    sch = FakeScheduler(error=BusyError(KIND))
    c = _client(tmp_path, scheduler=sch)
    r = c.post(f"/api/panel/tasks/{KIND}/run")
    assert r.status_code == 409
    body = r.json()
    assert body["error"]["code"] == "task_busy"
    assert KIND in body["error"]["message"]
    assert "Traceback" not in r.text


def test_v5_real_handler_error_is_500_not_fake_success(tmp_path):
    """真 Scheduler + 抛错 handler：handler 失败必须 500，不伪成功。

    原判据用 FakeScheduler 直抛 RuntimeError，绕过 core.dispatch 的吞异常分支，
    导致「面板 500 可达」假绿。此处走真链路：handler 抛 → dispatch → run_manual
    → run_in_threadpool → 面板分类，锁死 F1 伪成功缺陷。
    """
    from python_migration.unified_api.scheduler.core import Scheduler

    def _boom(**kw):
        raise RuntimeError("dispatch broke")

    sch = Scheduler(handlers={KIND: _boom})
    c = _client(tmp_path, scheduler=sch)
    r = c.post(f"/api/panel/tasks/{KIND}/run")
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "task_run_failed"
    assert "dispatch broke" in r.json()["error"]["message"]


# ---- V6 事件循环：同步长链必须卸载（B1 教训）----

def test_v6_slow_manual_run_does_not_starve_event_loop(tmp_path):
    """慢 run_manual 占住 worker 线程期间，轻量端点仍须 < 0.8s 返回。"""
    import asyncio
    import concurrent.futures

    entered = threading.Event()
    release = threading.Event()
    sch = FakeScheduler(entered=entered, release=release)
    app = _app(tmp_path, scheduler=sch)

    @app.get("/_probe")
    async def probe():
        return {"ok": True}

    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    result: dict[str, object] = {}

    async def drive():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as ac:
            result["run_response"] = await ac.post(f"/api/panel/tasks/{KIND}/run")

    future = asyncio.run_coroutine_threadsafe(drive(), loop)
    try:
        assert entered.wait(timeout=3.0), "慢任务未进入，判据无效"
        t0 = time.monotonic()
        pf = asyncio.run_coroutine_threadsafe(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                              base_url="http://test").get("/_probe"), loop)
        # 上面的 AsyncClient 未进 async with 的清理路径；用独立协程封装确保关闭。
        pf.cancel()

        async def one_probe():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://test") as ac:
                return await ac.get("/_probe")

        pf = asyncio.run_coroutine_threadsafe(one_probe(), loop)
        try:
            resp = pf.result(timeout=0.8)
            result["latency"] = time.monotonic() - t0
            result["probe_status"] = resp.status_code
        except concurrent.futures.TimeoutError:
            result["latency"] = float("inf")
            result["probe_status"] = None
    finally:
        release.set()
        try:
            future.result(timeout=6.0)
        except Exception:  # noqa: BLE001 清理路径，判据结论由断言给出
            pass
        loop.call_soon_threadsafe(loop.stop)
        t.join(timeout=2.0)

    assert result.get("probe_status") == 200, "慢手写任务饿死了事件循环"
    assert result["latency"] < 0.8
    assert result["run_response"].status_code == 200


# ---- V7 前端契约 ----

def test_v7_panel_task_keys_are_all_known_kinds():
    html = (_ROOT / "python_migration" / "unified_api" / "panel" / "index.html").read_text(
        encoding="utf-8")
    m = re.search(r"const\s+TASKS\s*=\s*\[(.*?)\];", html, re.S)
    assert m, "前端 TASKS 数组未找到"
    # F4：原正则 [a-z]+ 会静默跳过畸形键（如大写/数字/连字符）→ 假绿；
    # 改为匹配任意引号字符串，再要求集合完全相等（前端按钮必须覆盖且仅覆盖 KINDS）。
    keys = re.findall(r"\['([^']+)'\s*,", m.group(1))
    assert keys, "前端 TASKS 为空"
    assert set(keys) == set(KINDS), \
        f"前端 TASKS 与 KINDS 必须完全一致：缺 {set(KINDS)-set(keys)}，多 {set(keys)-set(KINDS)}"


# ---- V8/V9 生产装配真接线 ----

def test_v8_build_prod_app_passes_scheduler_into_batch4(monkeypatch, tmp_path):
    import python_migration.unified_api.prod_gateway as pg
    from python_migration.oracle.clock import FakeClock
    from python_migration.unified_api import pool as pool_mod, relay
    from python_migration.unified_api.testkit import FakeFS

    captured: dict = {}
    real_builder = pg.batch4_api.build_batch4_router

    def spy(**kw):
        captured.update(kw)
        return real_builder(**kw)

    monkeypatch.setattr(pg.batch4_api, "build_batch4_router", spy)
    clock = FakeClock()
    client = relay.Client(pool_mod.Pool(clock=clock, fs=FakeFS(clock)))
    from python_migration.unified_api.panel.gate import build_panel_state

    injected = FakeScheduler()
    audit = FakeAudit()
    panel_state = build_panel_state(_cfg(), audit=audit)
    pg.build_prod_app(_cfg(), client, FakeFS(), scheduler=injected,
                      panel_state=panel_state)
    # F4：原断言「非 None」注入任意对象也绿；必须锁同一个实例 + audit 已下传。
    assert captured.get("scheduler") is injected, \
        "build_prod_app 未把注入的 scheduler 实例原样下传给 batch4"
    assert captured.get("audit") is audit, "build_prod_app 未把审计写者下传给 batch4"


def test_v9_prod_server_passes_sch_to_gateway():
    """只看 build_prod_app(...) 实参表内部，防止跨括号误匹配 app.state.scheduler。"""
    import python_migration.unified_api.prod_server as ps
    src = Path(ps.__file__).read_text(encoding="utf-8")
    start = src.find("build_prod_app(")
    assert start >= 0, "prod_server 未调用 build_prod_app"
    depth, end = 0, None
    for i in range(start + len("build_prod_app(") - 1, len(src)):
        if src[i] == "(":
            depth += 1
        elif src[i] == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    assert end is not None, "build_prod_app 实参表未闭合"
    call = src[start:end]
    assert re.search(r"\bscheduler\s*=\s*sch\b", call), \
        "prod_server 未把 sch 传入 build_prod_app 实参表"


# ---- V10 审计留痕 ----

def test_v10_manual_run_audit_uses_session_fp_not_task_name(tmp_path):
    """审计 key 必须是会话指纹 8 位 hex（audit.py:11 契约），不得写 task:{name}。"""
    audit = FakeAudit()
    sch = FakeScheduler()
    c = _client(tmp_path, scheduler=sch, audit=audit,
                rec={"token_fp": "a1b2c3d4e5f60718293a4b5c6d7e8f90"})
    r = c.post(f"/api/panel/tasks/{KIND}/run")
    assert r.status_code == 200
    assert len(audit.rows) == 1
    row = audit.rows[0]
    assert row["action"] == "task_manual_run"
    assert row["target"] == KIND
    assert row["status"] == 200
    assert row["key"] == "a1b2c3d4", f"审计 key 应为会话指纹前 8 位，实得 {row['key']!r}"
    assert re.fullmatch(r"[0-9a-f]{8}", row["key"]), "审计 key 必须是 8 位 hex"
    assert "SECRET-KEY-XYZ" not in repr(row)
    # 任务名不得作为审计 key（F2 原缺陷）
    assert row["key"] != f"task:{KIND}"


def test_v10b_manual_run_audit_without_session_key_is_empty(tmp_path):
    """门未注入会话时审计 key 为空串，不伪造指纹。"""
    audit = FakeAudit()
    sch = FakeScheduler()
    c = _client(tmp_path, scheduler=sch, audit=audit)  # rec=None
    r = c.post(f"/api/panel/tasks/{KIND}/run")
    assert r.status_code == 200
    assert audit.rows[0]["key"] == ""


def test_v11_failed_manual_run_audited_too(tmp_path):
    audit = FakeAudit()
    sch = FakeScheduler(error=RuntimeError("boom"))
    c = _client(tmp_path, scheduler=sch, audit=audit)
    c.post(f"/api/panel/tasks/{KIND}/run")
    assert len(audit.rows) == 1 and audit.rows[0]["status"] == 500
