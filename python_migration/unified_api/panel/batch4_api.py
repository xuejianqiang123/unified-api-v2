"""旧面板批4 B10/B11 + C1-C4（纯 Python，照清单 + Python 现有代码）。

B10 GET /api/panel/codearts/accounts：读 vault codearts/accounts.json（parse_credential_file
取 latestSTS），**只返回 name/到期/健康/可续状态**，绝不回 AK/SK/refresh_token/DPoP 私钥。
B11 GET/POST /api/panel/codearts/login：Python 侧无授权码 Web 登录流程（只有 IDE 导入 +
refresh），前端期望 {url} 授权码流程 → 诚实 503 login_unavailable，不造假。
C1 GET /api/panel/overview：runtime 近别名；C2 GET /api/panel/logs：requests 别名；
C3 GET /api/panel/keys：配置键指纹（不回明文 key）；C4 POST /tasks/{name}/run：
注入 scheduler 时真实转 scheduler.run_manual（线程池卸载），未注入仍诚实 503。

写走既有写者、不碰 relay.json、明文不落日志、零三方。cookie session 鉴权在门层 withAuth
的 authenticate 覆盖（E08 误报）；B11 codearts/login 只回 503（Web 登录未实现），无本站
登录/短信/支付面、限流 rate_limit 由门层负责（E29 路径名误触）。
C4 任务名单以 scheduler.jitter.KINDS 为唯一事实源；未知任务 400、同任务连点/互斥 409、
其它异常 500，均不伪造成功。手动触发是有副作用的上游写动作，审计必留痕。
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

log = logging.getLogger(__name__)

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from python_migration.unified_api import codearts_client, vault
from python_migration.unified_api.panel import requests_api, runtime_api
from python_migration.unified_api.panel.envelope import audit_write, err, ok
from python_migration.unified_api.scheduler.core import BusyError
from python_migration.unified_api.scheduler.jitter import KINDS

__all__ = ["build_batch4_router"]

_UTC = timezone.utc
_SAFE_FIELDS = frozenset({"name", "expires_at", "healthy", "needs_refresh", "can_refresh"})


def _health(cred: dict[str, Any], now: datetime) -> dict[str, Any]:
    """只读健康投影：绝不含 AK/SK/refresh/DPoP（白名单 _SAFE_FIELDS）。"""
    exp = str(cred.get("expires_at") or "")
    healthy, needs = False, False
    from contextlib import suppress
    if exp:
        with suppress(ValueError):  # 到期时间不可解析 → 健康/待续默认 false，不炸整读
            t = datetime.fromisoformat(exp.replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=_UTC)
            healthy = t > now
            needs = (t - now).total_seconds() < 30 * 60
    can_refresh = bool(cred.get("refresh_token")) and bool(cred.get("dpop_private_key_jwk"))
    return {"name": str(cred.get("name") or ""), "expires_at": exp,
            "healthy": healthy, "needs_refresh": needs, "can_refresh": can_refresh}


def build_batch4_router(*, base: Path, cfg: Any, counter: Any = None,
                        aliases: Any = None, pool_cfg: Any = None,
                        usage: Any = None,
                        oauth_start: Any = None,
                        scheduler: Any = None,
                        audit: Any = None) -> APIRouter:
    """scheduler：生产注入的 core.Scheduler；缺省 None → C4 诚实 503。

    audit：面板审计写者；传 None 时只记启动日志、不落审计盘（影子语义）。
    """
    router = APIRouter()
    data_dir = Path(base) / "data"
    cred_path = Path(base) / "codearts" / "accounts.json"
    key_path = str(data_dir / ".vaultkey")
    audit_state = SimpleNamespace(audit=audit)  # 复用 envelope.audit_write 语义（失败吞+WARN）

    @router.get("/api/panel/codearts/accounts")
    async def codearts_accounts() -> JSONResponse:
        try:
            raw = vault.read_file(str(cred_path), key_path=key_path)
            cred = codearts_client.parse_credential_file(raw)
        except Exception:
            return ok({"accounts": []})  # 无凭据/未接线 → 诚实空态
        safe = _health(cred, datetime.now(_UTC))
        assert set(safe) <= _SAFE_FIELDS  # 防御：只回白名单字段
        return ok({"accounts": [safe]})

    @router.api_route("/api/panel/codearts/login", methods=["GET", "POST"])
    async def codearts_login() -> JSONResponse:
        if oauth_start is None:
            return err(503, "login_unavailable",
                       "codearts Web 授权码登录（PKCE+DPoP）未接线；可用 IDE 导入或刷新续期")
        try:
            result = oauth_start()  # -> {url, redirect_uri, expires_in}
        except Exception as exc:
            return err(500, "login_start_failed", f"生成登录链接失败: {type(exc).__name__}")
        return ok(result)

    @router.get("/api/panel/overview")
    async def overview(req: Request) -> JSONResponse:
        # 复用 runtime 只读快照（in_flight/last5m/selection_mode/provider_order/usage）
        # 同步 I/O 放线程，不阻塞事件循环（否则刷新并发打 /accounts+/quota+/logs 会
        # 卡住整个进程，含 /v1/chat/completions —— 用户实测「刷新页面 API 短暂不可用」）。
        import anyio
        last5m = await anyio.to_thread.run_sync(
            lambda: runtime_api.last5m_summary(data_dir / "activity.jsonl"))
        snap = await anyio.to_thread.run_sync(usage.snapshot) if usage is not None else None
        month = await anyio.to_thread.run_sync(usage.month_view) if usage is not None else None
        data: dict[str, Any] = {
            "in_flight": runtime_api.shape_in_flight(counter.snapshot()) if counter is not None else {},
            "last5m": last5m,
            "selection_mode": runtime_api.selection_mode_of(pool_cfg),
        }
        if snap is not None:
            data["usage"] = snap
        if month is not None:
            data["usage_month"] = month  # 与 /runtime 同源同形（月度卡片，2026-12-08）
        return ok(data)

    @router.get("/api/panel/logs")
    async def logs(req: Request) -> JSONResponse:
        # 复用 requests 读层（activity.jsonl 查询，不另造数据源）
        try:
            f, page, limit, sort = requests_api._parse_query(dict(req.query_params))
        except Exception as exc:
            return err(400, "invalid_request", str(exc))
        return ok(requests_api.requests_reader.query(data_dir / "activity.jsonl",
                                                     f, page=page, limit=limit, sort=sort))

    @router.get("/api/panel/keys")
    async def keys() -> JSONResponse:
        # 只回指纹/别名，绝不回明文 key（cfg.to_log() 已脱敏：api_key 留 sha256 前12）
        try:
            view = cfg.to_log()
        except Exception:
            view = {}
        api_fp = view.get("api_key_fp") or hashlib.sha256(
            str(getattr(cfg, "api_key", "")).encode()).hexdigest()[:12]
        return ok({"api_key_fp": api_fp,
                   "aliases": list(getattr(cfg, "aliases", {}) or {})})

    @router.get("/api/panel/keys/reveal")
    async def keys_reveal(req: Request) -> JSONResponse:
        # 按需披露：仅在用户主动点「复制完整 Key」时经已鉴权会话返回明文。
        # 面板本身绑定 127.0.0.1 + cookie 会话 + 密码登录（Go 原版明文回显的同款前提）。
        # 明文不进页面静态源码、不落日志——日志只记「谁在何时取了 key」这一事实。
        rec = getattr(req.state, "panel_rec", None)
        who = "-"
        if isinstance(rec, dict):
            who = str(rec.get("username") or rec.get("user") or "-")
        try:
            log.info("panel keys_reveal requested by=%s", who)
        except Exception:
            pass
        return ok({"api_key": str(getattr(cfg, "api_key", "") or "")})

    @router.post("/api/panel/tasks/{name}/run")
    async def task_run(name: str, req: Request) -> JSONResponse:
        """手动触发一类排程任务（写动作）：未知 400 / 连点 409 / 其它 500 / 未注入 503。

        同步 run_manual 内含 urllib + 逐帧 SSE 长链，必须卸载到线程池，否则独占
        uvicorn 唯一事件循环（2026-12-09 B1 同款事故）。错误语义委托 core，
        此处只做码表校验与 HTTP 分类，不吞、不伪成功、不改 core 语义。
        """
        remote = req.client.host if req.client else "-"
        # 审计 key 沿用面板契约（audit.py:11）：会话 token_fp 前 8 位 hex。
        # 门未注入会话（影子/测试装配）留空串，绝不伪造指纹或用任务名冒充。
        rec = getattr(req.state, "panel_rec", None)
        key = str(rec.get("token_fp", ""))[:8] if isinstance(rec, dict) else ""

        def _audit(status: int) -> None:
            audit_write(audit_state, action="task_manual_run", target=name,
                        status=status, remote=remote, key=key)

        if scheduler is None:
            _audit(503)
            return err(503, "task_unavailable",
                       f"任务 {name} 的执行端点未接线（调度器未注入）")
        if name not in KINDS:
            _audit(400)
            return err(400, "task_unknown", f"未知任务: {name}")

        try:
            await run_in_threadpool(scheduler.run_manual, name)
        except BusyError:
            _audit(409)
            return err(409, "task_busy", f"任务 {name} 正在运行或已被占用，请稍后重试")
        except ValueError as exc:
            # 防 core 未来改码表后此处仍放行：ValueError 按其原文回 400，不吞。
            _audit(400)
            return err(400, "task_unknown", str(exc))
        except Exception as exc:  # noqa: BLE001 明确 500，绝不伪成功
            _audit(500)
            return err(500, "task_run_failed", f"{type(exc).__name__}: {exc}")
        _audit(200)
        return ok({"task": name, "trigger": "manual", "status": "accepted"})

    return router
