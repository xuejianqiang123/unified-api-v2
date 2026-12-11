"""CodeArts 账号删除/停用写口（纯文件 IO，注入式，供面板路由与 dispatch loader 调用）。

三条硬约束（见 docs/plans/CodeArts-账号删除与停用写口计划-20261209.md）：
1. 凭据档 schema 锁死 8 字段（import_api._CODEARTS_FIELDS）→ 停用状态不得写进凭据档；
   独立存 codearts/disabled.json（明文、仅名字、0600、无凭据）。
2. 后台 5m 续期会同名覆盖选中账号 → 删除/停写必须抢 .refresh.lock，避免并发写回。
3. dispatch 每次读最新凭据取 expires 最晚者 → 停用在该 loader 处过滤，不是改凭据档。

纪律：加密档读走 vault.read_file（禁 utf-8 直读）；写走 .trash 备份 + tmp + os.replace
（0600）；明文/密钥绝不进响应、审计、日志；坏档 fail-soft，不猜不补。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api import vault
from python_migration.unified_api.codearts_client import parse_credential_file

__all__ = ["Invalid", "NotFound", "read_disabled", "set_disabled", "remove_account",
           "active_credential", "active_credentials", "build_codearts_admin_router"]

_UTC = timezone.utc
_file_lock = threading.Lock()  # 进程内串行化加密档读-改-写（与 refresh._mu 同级语义）
_DISABLED_REL = Path("codearts") / "disabled.json"
_ACCOUNTS_REL = Path("codearts") / "accounts.json"
_KEY_REL = Path("data") / ".vaultkey"


class Invalid(Exception):
    """参数校验失败（400）。"""


class NotFound(Exception):
    """账号不存在（404）。"""


def _validate_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        raise Invalid("name 不能为空")
    name = name.strip()
    if "/" in name or "\\" in name or ".." in name or name in (".", ".."):
        raise Invalid("name 含非法字符")
    return name


def _paths(base: Path) -> tuple[Path, Path]:
    base = Path(base)
    return base / _ACCOUNTS_REL, base / _KEY_REL


def read_disabled(base: Path) -> set[str]:
    """读停用名单；坏文件/缺文件 fail-soft 空表（不阻塞分发）。"""
    try:
        obj = json.loads((Path(base) / _DISABLED_REL).read_text(encoding="utf-8"))
        names = obj.get("names") if isinstance(obj, dict) else None
        if isinstance(names, list):
            return {n for n in names if isinstance(n, str) and n}
    except Exception:
        pass
    return set()


def _write_disabled(base: Path, names: set[str]) -> None:
    p = Path(base) / _DISABLED_REL
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = json.dumps({"names": sorted(names)}, ensure_ascii=False).encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".disabled-", dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        os.chmod(tmp, 0o600)
        os.replace(tmp, str(p))
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_accounts(base: Path, key_path: Path) -> list[dict[str, Any]]:
    raw = vault.read_file(str(base / _ACCOUNTS_REL), key_path=str(key_path))
    obj = json.loads(raw)
    rows = obj.get("accounts") if isinstance(obj, dict) else None
    return [a for a in rows if isinstance(a, dict)] if isinstance(rows, list) else []


def _write_accounts_encrypted(base: Path, key_path: Path, accounts: list[dict[str, Any]]) -> None:
    """加密原档先入 .trash（0600），再 tmp + 原子替换（UVLT1/0600）。"""
    target = base / _ACCOUNTS_REL
    old = target.read_bytes() if target.exists() else None
    if old is not None:
        trash = target.parent / ".trash"
        trash.mkdir(mode=0o700, exist_ok=True)
        stamp = datetime.now(_UTC).strftime("%Y%m%d%H%M%S%f")
        backup = trash / (target.name + "." + stamp)
        backup.write_bytes(old)
        os.chmod(backup, 0o600)
    plain = json.dumps({"accounts": accounts}, ensure_ascii=False).encode("utf-8")
    wire = vault.encrypt(plain, key=key_path.read_bytes())
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".codearts-admin-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(wire)
        os.chmod(tmp, 0o600)
        os.replace(tmp, str(target))
    except Exception:
        if old is not None:
            target.write_bytes(old)
            os.chmod(str(target), 0o600)
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _cred_key(a: dict[str, Any]) -> str:
    return str(a.get("name") or a.get("access_key_id") or "")


def remove_account(base: Path, name: Any, *, refresh_manager: Any = None) -> dict[str, Any]:
    """按 name 精确删行；同步清停用名单。抢 refresh 文件锁避免与续期交错。"""
    name = _validate_name(name)
    base = Path(base)
    _, key_path = _paths(base)
    release = None
    if refresh_manager is not None:
        release = refresh_manager._acquire_file_lock()
    with _file_lock:
        try:
            accounts = _read_accounts(base, key_path)
            keep = [a for a in accounts if _cred_key(a) != name]
            if len(keep) == len(accounts):
                raise NotFound(f"账号不存在: {name}")
            _write_accounts_encrypted(base, key_path, keep)
            disabled = read_disabled(base)
            if name in disabled:
                disabled.discard(name)
                _write_disabled(base, disabled)
            return {"removed": name, "total": len(keep)}
        finally:
            if release is not None:
                release()


def set_disabled(base: Path, name: Any, disabled: bool, *,
                 refresh_manager: Any = None) -> dict[str, Any]:
    """停用/启用：只改独立名单，不碰凭据档。账号不存在 → 404。"""
    name = _validate_name(name)
    if not isinstance(disabled, bool):
        raise Invalid("disabled 必须是布尔值")
    base = Path(base)
    _, key_path = _paths(base)
    release = None
    if refresh_manager is not None:
        release = refresh_manager._acquire_file_lock()
    with _file_lock:
        try:
            accounts = _read_accounts(base, key_path)
            if not any(_cred_key(a) == name for a in accounts):
                raise NotFound(f"账号不存在: {name}")
            current = read_disabled(base)
            changed = (name in current) != disabled
            if changed:
                if disabled:
                    current.add(name)
                else:
                    current.discard(name)
                _write_disabled(base, current)
            return {"name": name, "disabled": disabled, "found": True, "changed": changed}
        finally:
            if release is not None:
                release()


def active_credentials(base: Path, *, key_path: Path | None = None) -> list[dict[str, Any]]:
    """L1 账号池 loader（2026-12-11 铁律）：过滤停用 + AK/SK/STS 齐备的全部凭据，按
    expires 降序返回——**不做 max 单选**（那是 active_credential 的单账号语义）。

    与 active_credential 共用 _read_accounts/read_disabled/_cred_key 口径，绝不另造选择逻辑；
    坏档 fail-soft 返回 []（dispatch 按未接线跳过，绝不空 Auth 出站）。当前仅 1 个账号时
    返回单项，dispatch L1 退化为原单选路径（零行为变化）；新增第二账号即自动进入 L1 轮转。
    """
    base = Path(base)
    kp = key_path or (base / _KEY_REL)
    try:
        accounts = _read_accounts(base, kp)
    except Exception:
        return []
    disabled = read_disabled(base)
    candidates = [
        a for a in accounts
        if _cred_key(a) not in disabled
        and a.get("access_key_id") and a.get("secret_access_key") and a.get("security_token")
    ]
    return sorted(candidates, key=lambda a: str(a.get("expires_at") or ""), reverse=True)


def active_credential(base: Path, *, key_path: Path | None = None) -> dict[str, Any] | None:
    """dispatch loader 用：过滤停用账号后取 expires 最晚者；无可候选 → None。"""
    base = Path(base)
    kp = key_path or (base / _KEY_REL)
    try:
        accounts = _read_accounts(base, kp)
    except Exception:
        return None
    disabled = read_disabled(base)
    candidates = [a for a in accounts if _cred_key(a) not in disabled]
    if not candidates:
        return None
    # 复用 parse_credential_file 的"取 expires 最晚 + AK/SK/STS 齐备"口径，
    # 但传过滤后的内存对象序列化，不另造选择逻辑（保真）。
    payload = json.dumps({"accounts": candidates}, ensure_ascii=False).encode("utf-8")
    try:
        return parse_credential_file(payload)
    except Exception:
        return None


def build_codearts_admin_router(state: Any, *, writer_ok: Any, base: Path,
                                refresh_manager: Any = None) -> APIRouter:
    """面板 codearts 删除路由（鉴权由挂载层 withAuth 统一覆盖）。"""
    from python_migration.unified_api.panel.envelope import audit_write, err, ok
    from python_migration.unified_api.panel.session import COOKIE_NAME, token_fp

    router = APIRouter()

    def _audit(req: Request, status: int) -> None:
        token = req.cookies.get(COOKIE_NAME, "")
        audit_write(state, action="panel.codearts.remove", target="codearts", status=status,
                    remote=req.client.host if req.client else "", key=token_fp(token)[:8] if token else "")

    @router.post("/api/panel/codearts/remove")
    async def codearts_remove(req: Request) -> JSONResponse:
        try:
            body = await req.json()
        except Exception:
            return err(400, "bad_json", "参数错误")
        name = body.get("name") if isinstance(body, dict) else None
        if not writer_ok():
            return err(503, "writer_not_owner", "本进程不是写者，删除已被护栏拒绝")
        try:
            result = remove_account(base, name, refresh_manager=refresh_manager)
        except Invalid as exc:
            _audit(req, 400)
            return err(400, "invalid_request", str(exc))
        except NotFound as exc:
            _audit(req, 404)
            return err(404, "not_found", str(exc))
        except Exception:
            _audit(req, 500)
            return err(500, "internal_error", "服务器内部错误")
        _audit(req, 200)
        return ok(result)

    return router
