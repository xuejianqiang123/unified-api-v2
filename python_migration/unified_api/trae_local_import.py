"""Trae 本机导入生产装配（Go panel_trae.go:221-262 语义平移）。

两条能力：
- local_import()：traecn.auto_discover 只读解密本机 storage.json → POST 8000 /api/web-auth
  → 成功后 GET /api/checkin/credits/accounts 刷新积分缓存（Go 同款，避免导入后积分假 0）；
- make_accounts_add()：用户手动粘贴 JWT → POST 8000 /api/web-auth。

红线：只读 storage.json、不写客户端、明文 token 不落日志/响应、不碰签到写
（积分刷新只调 8000 既有只读端点，不写签到）。
"""
from __future__ import annotations

import json
from typing import Any, Callable

__all__ = ["build_local_import", "build_accounts_add"]

_Importer = Callable[[], tuple[int, bytes]]
_Adder = Callable[[bytes], tuple[int, bytes]]


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _web_auth(trae_admin: Any, payload: dict[str, Any]) -> tuple[int, bytes]:
    """POST 8000 /api/web-auth；trae_admin 签名 (method,path,body)->(status,body_bytes)。"""
    return trae_admin("POST", "/api/web-auth", _json_bytes(payload))


def build_local_import(trae_admin: Any, *, discover: Any = None) -> _Importer:
    """本机只读解密 → 入池 → 刷新积分缓存。discover 注入便于测试（生产=traecn.auto_discover）。"""
    discover_fn = discover

    def local_import() -> tuple[int, bytes]:
        if discover_fn is None:
            from python_migration.unified_api import traecn
            discover_fn_local = traecn.auto_discover
        else:
            discover_fn_local = discover_fn
        try:
            cred, edition = discover_fn_local()
        except Exception as exc:
            # 不回显凭据、不回显路径细节；只给可读错误码。
            return 400, _json_bytes({"ok": False, "error": {
                "code": "trae_local_auth_failed",
                "message": "未读到本机 Trae 登录态（需先在本机 Trae 客户端登录）"}})
        payload = {
            "token": cred.token,
            "refreshToken": cred.refresh_token,
            "userId": cred.user_id,
            "expiredAt": cred.expired_at,
            "refreshExpiredAt": cred.refresh_expired_at,
            "host": cred.host,
            "label": f"本机 {edition} · {cred.user_id}",
        }
        status, raw = _web_auth(trae_admin, payload)
        out: dict[str, Any]
        try:
            out = json.loads(raw) if isinstance(raw, (bytes, str)) else {}
        except ValueError:
            out = {}
        if not isinstance(out, dict):
            out = {}
        out["edition"] = edition
        if 200 <= status < 300:
            # Go 同款：add_account 会清权益缓存，立刻刷新一次避免积分假 0。
            try:
                st2, _ = trae_admin("GET", "/api/checkin/credits/accounts", b"")
                out["credits_refresh"] = "ok" if 200 <= st2 < 300 else "failed"
            except Exception:
                out["credits_refresh"] = "failed"
        return status, _json_bytes(out)

    return local_import


def build_accounts_add(trae_admin: Any) -> _Adder:
    """用户粘贴 JWT → POST /api/web-auth（token 必填，其余字段原样透传）。"""
    def accounts_add(payload: bytes) -> tuple[int, bytes]:
        try:
            body = json.loads(payload)
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        token = str(body.get("token") or "").strip()
        if not token:
            return 400, _json_bytes({"error": {"code": "bad_request", "message": "token 不能为空"}})
        forward = {k: v for k, v in body.items() if k in
                   ("token", "label", "refreshToken", "refresh_token", "userId", "user_id",
                    "expiredAt", "refreshExpiredAt", "host")}
        return _web_auth(trae_admin, forward)

    return accounts_add
