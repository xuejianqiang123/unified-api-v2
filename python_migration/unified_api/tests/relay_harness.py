"""relay 管理端点测试共享夹具（test_relay_routes / test_relay_writer 共用）。

fixture 全部落 FakeFS 或临时目录，不碰仓库 data/；写者判定经 WB2A_RELAY_WRITER
env 显式注入（缺省 fail-closed 归 go，测试显式声明 python/go）。
种子 key 的 fingerprint 一律真实 sha256 前 16 位（判据 1a 口径）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from starlette.testclient import TestClient

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import relay
from python_migration.unified_api.osfs import OsFS
from python_migration.unified_api.panel.audit import AuditLog
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.panel.session import token_fp
from python_migration.unified_api.prod_config import ProdConfig
from python_migration.unified_api.prod_gateway import build_prod_app
from python_migration.unified_api.testkit import FakeFS, ReadOnlyOsFS

PW = "pw-good-123"
BASE_URL = "http://127.0.0.1:8900"
K1 = "sk-AAAABBBBCCCCDDDD"
K2 = "sk-EEEEFFFFGGGGHHHH"
K3 = "sk-IIIIJJJJKKKKLLLL"


def seed_doc() -> dict:
    return {"endpoints": [
        {"name": "epA", "base_url": "https://a.example.com/v1", "model_map": {}, "priority": 1,
         "keys": [
             {"fingerprint": relay.fingerprint(K1), "key": K1, "priority": 0, "disabled": False},
             {"fingerprint": relay.fingerprint(K2), "key": K2, "priority": 0, "disabled": True}]},
        {"name": "epB", "base_url": "https://b.example.com/v1", "priority": 2,
         "keys": [
             {"fingerprint": relay.fingerprint(K3), "key": K3, "priority": 0, "disabled": False,
              "cool_until": "2099-01-01T00:00:00+08:00", "cool_kind": "transient",
              "consec_fails": 2, "success_count": 5, "err_total": 1, "last_err": "timeout",
              "last_success": "2026-11-29T10:00:00+08:00",
              "last_used": "2026-11-29T11:00:00+08:00"}]}]}


@dataclass
class Harness:
    app: object
    c: TestClient
    pool: relay.Pool
    fs: object
    ft: relay.FakeTransport
    audit_path: Path
    state_file: str
    token: str

    def login_client(self) -> TestClient:
        """独立 TestClient + 共享会话 cookie（并发测试用）。"""
        c = TestClient(self.app, base_url=BASE_URL)
        c.cookies.set("wb2api_panel", self.token)
        return c

    def doc(self) -> dict:
        return json.loads(self.fs.read_bytes(self.state_file))

    def keys_of(self, ep: str) -> list[dict]:
        return next(e["keys"] for e in self.doc()["endpoints"] if e["name"] == ep)

    def audit_lines(self, *, relay_only: bool = False) -> list[dict]:
        if not self.audit_path.exists():
            return []
        out = [json.loads(x) for x in
               self.audit_path.read_text(encoding="utf-8").splitlines() if x.strip()]
        return [x for x in out if x["action"].startswith("relay.")] if relay_only else out

    def audit_key(self) -> str:
        return token_fp(self.token)[:8]

    def restart_pool(self) -> relay.Pool:
        """重启模拟（判据 2）：新 Pool 从盘重载 = prod_server 启动构造路径同构。

        进程级真重启（杀进程重起）属 QA 验收层（TEST-STRATEGY §7）；单测层以
        「新实例从 state_file 重载」覆盖持久化边界（加载/归一/运行态保持）。
        """
        pool = relay.Pool(relay.Options(state_file=self.state_file),
                          clock=FakeClock(), fs=self.fs)
        pool._transport = self.ft
        return pool


def build(tmp_path: Path, monkeypatch, *, writer: str = "python",
          real: bool = False, state_file: str = "data/relay.json",
          transport: relay.FakeTransport | None = None) -> Harness:
    monkeypatch.setenv("WB2A_RELAY_WRITER", writer)
    doc = seed_doc()
    if real:
        (tmp_path / "data").mkdir(parents=True)
        (tmp_path / "data" / "relay.json").write_text(json.dumps(doc), encoding="utf-8")
        fs = OsFS(base=str(tmp_path))
    else:
        fs = FakeFS(files={state_file: json.dumps(doc)})
    pool = relay.Pool(relay.Options(state_file=state_file), clock=FakeClock(), fs=fs)
    ft = transport if transport is not None else relay.FakeTransport()
    pool._transport = ft  # QuotaClient 注入点（prod_gateway 同口径）
    client = relay.Client(pool, transport=ft)
    cfg = ProdConfig(listen="127.0.0.1:8900", api_key="test-api-key",
                     panel={"enabled": True, "auth": "admin:" + PW})
    audit_path = tmp_path / "admin_audit.log"
    state = build_panel_state(cfg, audit=AuditLog(audit_path), base=tmp_path)
    app = build_prod_app(cfg, client, ReadOnlyOsFS(base=None), panel_state=state)
    c = TestClient(app, base_url=BASE_URL)
    r = c.post("/api/panel/login", json={"username": "admin", "password": PW})
    assert r.status_code == 200
    return Harness(app=app, c=c, pool=pool, fs=fs, ft=ft, audit_path=audit_path,
                   state_file=state_file, token=c.cookies.get("wb2api_panel", ""))
