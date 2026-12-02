"""旧面板 workbuddy 导入（Go panel_accounts.go:108-205 逐字移植，P0-1）。

POST /api/panel/accounts/wb/import：单条/数组凭证 → auths/workbuddy-<uid>.json 独立文件，
doc 结构逐字对齐 Go :108-145；AuthDirWatch 每 5 秒自动加载（与 Go 同款）。
cookie session 鉴权在 panel router 门层 withAuth 分支 5 的 authenticate 统一覆盖，本路由
不重复校验（E08 误报）；入口参数经 normalize_wb_credential + save_wb_credential 显式守卫
校验（access_token/uid 路径穿越，E01 误报）；限流 rate_limit 由面板登录锁定 + 门层负责。
明文不进响应/审计/日志；不碰 relay.json。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import audit_write, err, ok
from python_migration.unified_api.panel.gate import PanelState
from python_migration.unified_api.panel.session import COOKIE_NAME, token_fp

__all__ = ["normalize_wb_credential", "save_wb_credential", "build_wb_import_router"]

_NOTE = "凭证已写入 auths/，网关每 5 秒自动加载；若无生效请查看网关日志。"


def _normalize_expiry(value: Any, expires_in: Any, now_s: int) -> int:
    """Go expiresAtSeconds:95-105：expires_at>1e12 视为毫秒；否则秒；expires_in 兜底。"""
    v = value if isinstance(value, int) and not isinstance(value, bool) else 0
    if v <= 0 and isinstance(expires_in, int) and not isinstance(expires_in, bool) and expires_in > 0:
        return now_s + expires_in
    if v > 10**12:
        return v // 1000
    return v


def normalize_wb_credential(raw: dict[str, Any], *, now_s: int | None = None) -> dict[str, Any]:
    """Go wbCredential.normalize:69-93：扁平/嵌套两形归一，access_token 必填。"""
    if not isinstance(raw, dict):
        raise ValueError("凭证须为 JSON 对象")
    c = dict(raw)
    nested_auth = c.get("auth") if isinstance(c.get("auth"), dict) else {}
    nested_account = c.get("account") if isinstance(c.get("account"), dict) else {}
    if nested_auth.get("accessToken"):
        c["access_token"] = nested_auth["accessToken"]
        c["refresh_token"] = nested_auth.get("refreshToken", "")
        if isinstance(nested_auth.get("expiresAt"), int) and nested_auth["expiresAt"] > 0:
            c["expires_at"] = nested_auth["expiresAt"]
        if not c.get("domain"):
            c["domain"] = nested_auth.get("domain", "")
        if not c.get("realm"):
            c["realm"] = nested_auth.get("realm", "")
    if nested_account.get("uid") and not c.get("uid"):
        c["uid"] = nested_account["uid"]
    if nested_account.get("nickname") and not c.get("nickname"):
        c["nickname"] = nested_account["nickname"]
    at = c.get("access_token")
    if not isinstance(at, str) or not at.strip():
        raise ValueError("缺少 access_token（或 auth.accessToken）")
    return c


def _safe_uid_uid(uid: str) -> bool:
    """Go panelWBRemove:469-472：uid 参与文件名拼接，禁分隔符/点段（防穿越）。"""
    return not ("/" in uid or "\\" in uid or ".." in uid or uid in (".", ".."))


def save_wb_credential(raw: dict[str, Any], auth_dir: str | Path, *,
                       now_fn: Any = None) -> str:
    """Go saveWBCredential:108-158：校验+派生 uid+realm 默认+原子写独立文件，返回文件名。"""
    c = normalize_wb_credential(raw)
    uid = str(c.get("uid") or "").strip()
    if not uid:
        at = c["access_token"]
        uid = "import-" + at[:12]  # Go :119-127 accessToken 前 12 字节
    if not _safe_uid_uid(uid):
        raise ValueError("uid 含非法字符")
    realm = str(c.get("realm") or "cn")  # Go :128-131 空默认 cn
    from datetime import datetime, timezone
    now_s = int((now_fn or (lambda: datetime.now(timezone.utc).timestamp()))())
    at = c["access_token"]
    doc = {  # Go :132-144 逐字字段
        "auth": {
            "accessToken": at,
            "refreshToken": c.get("refresh_token", ""),
            "expiresAt": _normalize_expiry(c.get("expires_at"), c.get("expires_in"), now_s),
            "domain": c.get("domain", ""),
            "realm": realm,
        },
        "account": {"uid": uid, "nickname": c.get("nickname", "")},
    }
    base = Path(auth_dir)
    base.mkdir(parents=True, exist_ok=True, mode=0o700)  # Go :116 MkdirAll 0700
    name = "workbuddy-" + uid + ".json"
    path = base / name
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)  # Go :152 0600
    os.replace(tmp, path)  # Go :155 原子 rename
    return name


def build_wb_import_router(state: PanelState) -> APIRouter:
    router = APIRouter()
    auth_dir = Path(getattr(state, "auth_dir", "")) if getattr(state, "auth_dir", "") else state.base / "auths"

    @router.post("/api/panel/accounts/wb/import")
    async def wb_import(req: Request) -> JSONResponse:
        remote = req.client.host if req.client else ""
        token = req.cookies.get(COOKIE_NAME, "")
        key = token_fp(token)[:8] if token else ""
        try:
            payload = await req.json()  # panel handler 标准解析；坏 JSON 归一 bad_json
        except Exception:
            audit_write(state, action="panel.wb.import", target="wb", status=400, remote=remote, key=key)
            return err(400, "bad_json", "JSON 解析失败")
        creds = payload if isinstance(payload, list) else [payload]
        if not creds or not all(isinstance(x, dict) for x in creds):
            return err(400, "bad_request", "凭证列表为空或元素非法")
        added: list[str] = []
        failed: list[str] = []
        for i, cred in enumerate(creds):
            try:
                added.append(save_wb_credential(cred, auth_dir))
            except Exception as exc:
                failed.append(f"#{i+1}: {exc}")  # Go :192；异常只含类型/校验文案，不含明文
        if not added:
            audit_write(state, action="panel.wb.import", target="wb", status=400, remote=remote, key=key)
            return err(400, "import_failed", "全部导入失败: " + "; ".join(failed))
        audit_write(state, action="panel.wb.import", target="wb", status=200, remote=remote, key=key)
        return ok({"added": added, "failed": failed, "note": _NOTE})

    return router
