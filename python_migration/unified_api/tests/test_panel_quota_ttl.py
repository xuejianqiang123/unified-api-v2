"""panel_quota 额度读面必须有 TTL 缓存（2026-12-05 用户报「刷新好几秒才出结果」整改）。

真凶（基准实证）：本地 I/O 仅 1-12ms（views.aggregate 1ms / last5m_summary 12ms），
不是「几秒」主因。真正来源是 /api/panel/quota 每次都打上游网络查询（Loomy 逐账号
points-summary + CodeArts statistics/plugin + doubao sidecar），且前端刷新调两次
（api('/quota') + refreshOverviewQuota）→ 上游查询翻倍、串行网络往返堆积几秒。

判据：panel_quota 必须有 TTL 缓存——同窗口内重复调用直接回缓存，不重复打上游
（extra_quota_fn / quota_client 只调一次）；过期后才重新查。
"""
import sys
import time as _time
from pathlib import Path

from fastapi import FastAPI
from starlette.testclient import TestClient

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api.panel.account_admin_api import (  # noqa: E402
    build_account_admin_router,
)


class CountingQuota:
    """计数的上游查询器：记录被调用次数。"""

    def __init__(self):
        self.calls = 0

    def query(self, acc):
        self.calls += 1
        return {"remaining": 100, "total": 200, "used": 100}


def _client(tmp_path, *, extra=None, quota_client=None, ttl=None):
    (tmp_path / "data").mkdir(exist_ok=True)
    app = FastAPI()
    kw = dict(account_source=None, base=tmp_path,
              quota_client=quota_client, extra_quota_fn=extra)
    if ttl is not None:
        kw["quota_ttl_sec"] = ttl
    app.include_router(build_account_admin_router(**kw))
    return TestClient(app, base_url="http://t")


def test_quota_ttl_cache_prevents_repeat_upstream(tmp_path):
    """TTL 窗口内两次 /quota 只打一次上游（extra_quota_fn 计数==1）。"""
    q = CountingQuota()

    def extra():
        q.calls += 1
        return {"loomy": [{"name": "a", "remaining": 1}]}

    c = _client(tmp_path, extra=extra, ttl=60.0)
    c.get("/api/panel/quota")
    c.get("/api/panel/quota")  # 同窗口第二次
    assert q.calls == 1, (
        "TTL 窗口内重复 /quota 又打上游 %d 次（应缓存，只打 1 次）" % q.calls)


def test_quota_ttl_expiry_refetches(tmp_path):
    """过期后必须重新查上游（缓存不是永不过期的死缓存）。"""
    q = CountingQuota()

    def extra():
        q.calls += 1
        return {"loomy": [{"name": "a", "remaining": 1}]}

    c = _client(tmp_path, extra=extra, ttl=0.15)
    c.get("/api/panel/quota")
    _time.sleep(0.25)  # 越过 TTL
    c.get("/api/panel/quota")
    assert q.calls == 2, (
        "TTL 过期后应重新查上游（期望 2 次，实得 %d 次）" % q.calls)


def test_quota_doubao_client_also_cached(tmp_path):
    """doubao quota_client 同样受 TTL 缓存（不止 extra_quota_fn）。"""
    q = CountingQuota()
    c = _client(tmp_path, quota_client=q, ttl=60.0)
    # doubao 账号源不存在 → candidates 空 → 不调 client；构造一个假账号源验证缓存
    import json
    d = tmp_path / "doubao2api"
    d.mkdir(exist_ok=True)
    (d / "accounts.json").write_text(json.dumps({"accounts": [{"name": "d1"}]}))
    c.get("/api/panel/quota")
    c.get("/api/panel/quota")
    assert q.calls == 1, (
        "doubao quota_client 在 TTL 窗口内重复调用 %d 次（应缓存，只打 1 次）" % q.calls)
