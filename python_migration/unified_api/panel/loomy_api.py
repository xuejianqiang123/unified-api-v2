"""旧面板批5 A13：loomy 管理（网关自管部分真做 + 需本机能力的诚实 503，纯 Python）。

Python 侧 loomy 只有 G19 二档会话键派生（无 provider client、DISPATCH_WIRED.loomy=False），
但 loomy/accounts.json 是**网关自管**的记录文件（views.py:41 已将其纳入只读池视图）——
故账号列表（GET accounts）与记录删除（POST remove）用现有文件能力真实现；
import-local（读本机客户端凭证）/ login（Edge profile 登录）Python 侧无法安全复现 →
诚实 503 endpoint_unavailable，不造假。

安全：账号列表只回 name/脱敏尾，**绝不回 cookie 明文**；删除走 .trash 备份 + 原子写
（同 workbuddy 三步删除纪律）、name 防穿越；不碰 relay.json。cookie session 鉴权在门层 withAuth 的 authenticate 覆盖（E08 误报）；
loomy/login 恒 503 未实现，无本站登录/短信/支付面、rate_limit 由门层负责（E29 误触）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import err, ok

__all__ = ["build_loomy_router"]

_UTC = timezone.utc


def _read_accounts(path: Path) -> list[dict[str, Any]]:
    try:
        obj = json.loads(path.read_bytes())
    except Exception:
        return []
    accounts = obj.get("accounts") if isinstance(obj, dict) else None
    return [a for a in accounts if isinstance(a, dict)] if isinstance(accounts, list) else []


def _mask(value: Any) -> str:
    """只回尾部 6 位（与 views._mask_tail 同款），绝不回完整 cookie。"""
    s = str(value or "")
    return ("***" + s[-6:]) if len(s) > 6 else ("***" if s else "")


def build_loomy_router(*, base: Path) -> APIRouter:
    router = APIRouter()
    path = Path(base) / "loomy" / "accounts.json"

    @router.get("/api/panel/loomy/accounts")
    async def loomy_accounts() -> JSONResponse:
        rows = [{"name": str(a.get("name") or ""),
                 "credential": _mask(a.get("cookie")),
                 "updated_at": a.get("created_at")}
                for a in _read_accounts(path)]
        return ok({"total": len(rows), "accounts": rows})

    @router.post("/api/panel/loomy/remove")
    async def loomy_remove(req: Request) -> JSONResponse:
        try:
            body = await req.json()
        except Exception:
            return err(400, "bad_json", "参数错误")
        name = body.get("name") if isinstance(body, dict) else ""
        if not isinstance(name, str) or not name.strip():
            return err(400, "bad_request", "name 不能为空")
        name = name.strip()
        if "/" in name or "\\" in name or ".." in name or name in (".", ".."):
            return err(400, "bad_request", "name 含非法字符")
        accounts = _read_accounts(path)
        keep = [a for a in accounts if str(a.get("name") or "") != name]
        if len(keep) == len(accounts):
            return err(404, "not_found", "账号不存在")
        # 备份原文件到 .trash（含 cookie，不直接丢），再原子写回（0600）
        if path.is_file():
            trash = path.parent / ".trash"
            trash.mkdir(mode=0o700, exist_ok=True)
            backup = trash / (path.name + "." + datetime.now(_UTC).strftime("%Y%m%d%H%M%S"))
            backup.write_bytes(path.read_bytes())
            os.chmod(backup, 0o600)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"accounts": keep}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return ok({"removed": name, "total": len(keep)})

    @router.post("/api/panel/loomy/import-local")
    async def loomy_import_local() -> JSONResponse:
        return err(503, "endpoint_unavailable",
                   "loomy 本机客户端凭证读取需 Edge profile，Python 侧未实现")

    @router.post("/api/panel/loomy/login")
    async def loomy_login() -> JSONResponse:
        return err(503, "endpoint_unavailable",
                   "loomy Edge profile 登录 Python 侧未实现")

    return router
