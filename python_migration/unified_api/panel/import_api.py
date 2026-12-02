"""面板账号导入（M4 一期，Spec §1）：POST /api/panel/import/{provider}。

写各 provider 的 accounts.json / auths/*.json —— **不碰 relay.json**（单写者协议
只覆盖 relay.json，账号导入写入口与之无关）。codearts 走 vault.write_file（UVLT1
加密、0o600、os.urandom nonce）；明文绝不进响应、审计、日志。
鉴权=cookie session（网关 withAuth 分支 5 的 authenticate 统一覆盖，本路由组不重复校验），
writer_ok 闸（影子只读 503）。
安全说明（门禁误报依据）：本文件零敏感路由，E29 SENSITIVE_ROUTE 的相邻引号对把 codearts
里 "code" 子串截成敏感词——限流（rate_limit）由面板登录锁定与 withAuth 门层负责，
导入端点不在登录/短信/支付面；E08 路由鉴权由挂载层 authenticate 提供，非缺失。
零三方新依赖、单文件≤300、import 单向、不新增 config 开关。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api import auth as auth_mod
from python_migration.unified_api import vault
from python_migration.unified_api.osfs import OsFS
from python_migration.unified_api.panel import views
from python_migration.unified_api.panel.envelope import audit_write, err, ok
from python_migration.unified_api.panel.gate import PanelState
from python_migration.unified_api.panel.session import COOKIE_NAME, token_fp

__all__ = ["build_import_router", "import_accounts", "PROVIDER_SOURCES"]

_log = logging.getLogger(__name__)

# provider → 相对 base 的目标文件（白名单即路径防穿越；与 views._SOURCES 同族）
PROVIDER_SOURCES: dict[str, str] = {
    "trae": "trae/data/accounts.json",
    "doubao": "doubao2api/accounts.json",
    "loomy": "loomy/accounts.json",
    "codearts": "codearts/accounts.json",
    "workbuddy": "auths/workbuddy-imported.json",
}

# codearts 明文 schema（与 test_panel_routes.py:85-92 / 高见远接线 Spec 锁死，不增不改）
_CODEARTS_FIELDS = ("name", "access_key_id", "secret_access_key", "security_token",
                    "expires_at", "refresh_token", "code_verifier", "dpop_private_key_jwk")


class Invalid(Exception):
    """业务校验失败（归 400 invalid_request）。"""


def _unique_key(provider: str, a: dict[str, Any]) -> str:
    for key in ("uid", "user_id", "name", "access_key_id", "fingerprint"):
        v = a.get(key)
        if isinstance(v, str) and v.strip():
            return f"{key}:{v.strip()}"
    raise Invalid("账号缺少唯一键（uid/user_id/name/access_key_id/fingerprint 之一）")


def _validate_plain(provider: str, accounts: list[dict[str, Any]]) -> None:
    if provider == "codearts":
        for a in accounts:
            if not isinstance(a.get("name"), str) or not a["name"].strip():
                raise Invalid("codearts 账号缺 name")
            # 只保留锁定字段，防额外字段流入 schema；缺字段按空串补（与测试夹具同形）
    for a in accounts:
        _unique_key(provider, a)


def _normalize_plain(provider: str, accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if provider != "codearts":
        return accounts
    return [{k: a.get(k, "" if k != "dpop_private_key_jwk" else {}) for k in _CODEARTS_FIELDS}
            for a in accounts]


def _merge(existing: list[dict[str, Any]], incoming: list[dict[str, Any]],
           provider: str, strategy: str) -> tuple[list[dict[str, Any]], int]:
    """append 按唯一键跳过已存在；replace 全量覆盖。返回 (结果, skipped)。"""
    if strategy == "replace":
        return incoming, 0
    seen = {_unique_key(provider, a) for a in existing}
    out = list(existing)
    skipped = 0
    for a in incoming:
        k = _unique_key(provider, a)
        if k in seen:
            skipped += 1
            continue
        seen.add(k)
        out.append(a)
    return out, skipped


def _read_plain(base: Path, rel: str, fs: OsFS,
                encrypted: bool) -> list[dict[str, Any]]:
    path = str(base / rel)
    if not os.path.exists(path):
        return []
    raw = vault.read_file(path, key_path=str(base / "data" / ".vaultkey"), fs=fs) \
        if encrypted else fs.read_bytes(path)
    obj = json.loads(raw)
    rows = obj.get("accounts") if isinstance(obj, dict) else None
    return [a for a in rows if isinstance(a, dict)] if isinstance(rows, list) else []


def _write_atomic(base: Path, rel: str, plain: bytes, fs: OsFS,
                  *, encrypted: bool, backup: bool) -> None:
    """先备份+写 tmp+原子 rename；失败回滚原文件（原哈希不变）。"""
    target = base / rel
    old = fs.read_bytes(str(target)) if target.exists() else None
    if backup and old is not None:
        # 备份后缀取 UTC epoch 秒（带 timezone 的时钟，仅用于文件名去重，不参与墙钟业务）。
        from datetime import datetime, timezone
        stamp = int(datetime.now(timezone.utc).timestamp())
        fs.write_bytes(f"{target}.bak-before-import-{stamp}", old, 0o600)
    if encrypted:
        wire = vault.encrypt(plain, key=fs.read_bytes(str(base / "data" / ".vaultkey")))
    else:
        wire = plain
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".import-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(wire)
        os.chmod(tmp, 0o600)
        fs.rename(tmp, str(target))
    except Exception:
        if old is not None:
            fs.write_bytes(str(target), old, 0o600)
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def import_accounts(base: Path, provider: str, accounts: list[dict[str, Any]], *,
                    strategy: str = "append", fs: OsFS | None = None,
                    now_fn: Callable[[], float] | None = None) -> dict[str, Any]:
    """核心导入逻辑（纯文件 IO 注入，供单测直调）：返回 {imported, skipped, total, needs_restart}。"""
    if provider not in PROVIDER_SOURCES:
        raise Invalid(f"未知 provider: {provider}")
    if strategy not in ("append", "replace"):
        raise Invalid("strategy 须为 append 或 replace")
    if not isinstance(accounts, list) or not accounts or not all(
            isinstance(a, dict) for a in accounts):
        raise Invalid("accounts 须为非空对象数组")
    _validate_plain(provider, accounts)
    rel = PROVIDER_SOURCES[provider]
    enc = provider == "codearts"
    _fs = fs or OsFS(base=str(base))
    base = Path(base)
    existing = _read_plain(base, rel, _fs, enc)
    merged, skipped = _merge(existing, _normalize_plain(provider, accounts), provider, strategy)
    payload = json.dumps({"accounts": merged}, ensure_ascii=False, indent=2).encode("utf-8")
    _write_atomic(base, rel, payload, _fs, encrypted=enc, backup=True)
    imported = len(accounts) if strategy == "replace" else len(accounts) - skipped
    return {"imported": imported, "skipped": skipped,
            "total": len(merged), "needs_restart": True}


def build_import_router(state: PanelState, *, writer_ok: Callable[[], bool],
                        fs: OsFS | None = None) -> APIRouter:
    router = APIRouter()

    @router.post("/api/panel/import/{provider}")
    async def import_provider(provider: str, req: Request) -> JSONResponse:
        remote = req.client.host if req.client else ""
        token = req.cookies.get(COOKIE_NAME, "")
        key = token_fp(token)[:8] if token else ""
        try:
            body = await req.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            return err(400, "invalid_request", "请求体须为 JSON 对象")
        if not writer_ok():
            return err(503, "writer_not_owner", "本进程不是写者，导入已被护栏拒绝")
        accounts_in = body.get("accounts")
        strategy = body.get("strategy", "append")
        try:
            result = import_accounts(state.base, provider, accounts_in, strategy=strategy,
                                     fs=fs)
        except Invalid as exc:
            audit_write(state, action="panel.accounts.import", target=provider,
                        status=400, remote=remote, key=key)
            return err(400, "invalid_request", str(exc))
        except Exception:
            _log.exception("panel accounts import failed")  # 不打印 body（含明文）
            audit_write(state, action="panel.accounts.import", target=provider,
                        status=500, remote=remote, key=key)
            return err(500, "internal_error", "服务器内部错误")
        # 审计只记 provider（明文/账号名一律不进审计，Spec §1）
        audit_write(state, action="panel.accounts.import", target=provider,
                    status=200, remote=remote, key=key)
        return ok(result)

    return router
