"""豆包本机 profile 只读导入（纯 Python）。

功能对照 _backup/legacy-go-20261129/internal/server/panel_doubao_import.go:17-44 与
panel_doubao_login.go:88-152（只读、不照抄实现）：
  专用 Edge profile %LOCALAPPDATA%/unified-api-v2/doubao-profile → browser_cookie 只读提取
  doubao.com 域 cookie → 校验 sessionid + msToken → 拼回 k=v; 串 → 按 uid_tt upsert 到
  doubao2api/accounts.json（网关与 dbserver 共用）。

只读 profile（sqlite mode=ro）；**不重导 Cookie、不逆向签名、不碰签到写（710010702）**；
写 accounts.json 走单写者（进程内锁 + .trash 备份 + 原子写 0600），保留其他账号；不碰 relay.json。
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from python_migration.unified_api import browser_cookie

__all__ = ["import_from_local_profile", "make_doubao_admin", "make_doubao_profile_admin"]

_UTC = timezone.utc
_file_lock = threading.Lock()  # 进程内串行化 accounts.json 读-改-写


def _uid_from_cookie(cookie: str) -> str:
    """Go upsertDoubaoAccount:108-115：从 cookie 里拆 uid_tt 作为稳定账号标识。"""
    for part in cookie.split("; "):
        if part.startswith("uid_tt="):
            return part[len("uid_tt="):]
    return ""


def _write_accounts(path: Path, accounts: list[dict[str, Any]]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_file():
        trash = path.parent / ".trash"
        trash.mkdir(mode=0o700, exist_ok=True)
        backup = trash / (path.name + "." + datetime.now(_UTC).strftime("%Y%m%d%H%M%S%f"))
        backup.write_bytes(path.read_bytes())
        os.chmod(backup, 0o600)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"accounts": accounts}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_accounts(path: Path) -> list[dict[str, Any]]:
    try:
        obj = json.loads(path.read_bytes())
    except Exception:
        return []
    accounts = obj.get("accounts") if isinstance(obj, dict) else None
    return [a for a in accounts if isinstance(a, dict)] if isinstance(accounts, list) else []


def import_from_local_profile(
    *, accounts_path: str | Path = "doubao2api/accounts.json",
    profile_dir: str | None = None,
    cookie_reader: Callable[[str, str, str], dict[str, str]] | None = None,
) -> dict[str, Any]:
    """只读本机 profile → upsert 账号。返回 {imported:[{name,profile}],skipped:[...]}。"""
    directory = profile_dir or browser_cookie.chromium_user_data_dir("doubao")
    read_cookies = cookie_reader or browser_cookie.read_chromium_cookie
    if not directory or not Path(directory).is_dir():
        return {"imported": [], "skipped": [],
                "error": {"code": "doubao_profile_missing",
                          "message": "未找到登录 profile。请先运行 scripts\\cli\\doubao-login.ps1 登录并关闭窗口"}}
    try:
        values = read_cookies(directory, "Default", "doubao.com")
    except browser_cookie.CookieError as exc:
        return {"imported": [], "skipped": [],
                "error": {"code": "doubao_profile_unreadable", "message": str(exc)}}
    except Exception as exc:
        return {"imported": [], "skipped": [],
                "error": {"code": "doubao_profile_unreadable",
                          "message": f"读取本机 cookie 失败: {type(exc).__name__}"}}

    if not values.get("sessionid") or not values.get("msToken"):
        return {"imported": [], "skipped": [],
                "error": {"code": "doubao_profile_incomplete",
                          "message": "profile 里缺 sessionid 或 msToken：请确认已登录（不是只打开页面），关闭窗口再试"}}

    cookie = browser_cookie.join_header(values, None)  # Go joinCookie：全部字段字典序
    web_id = str(values.get("web_id") or "")
    device_id = str(values.get("device_id") or "")
    uid = _uid_from_cookie(cookie)
    name = "web-" + uid[:8] if uid else "web"

    path = Path(accounts_path)
    with _file_lock:
        accounts = _read_accounts(path)
        matched = False
        for acc in accounts:
            old = str(acc.get("cookie") or "")
            if uid and f"uid_tt={uid}" in old:
                acc.update({"cookie": cookie, "web_id": web_id, "device_id": device_id,
                            "note": "本机 profile 导入"})
                matched = True
                break
        if not matched:
            accounts.append({"name": name, "cookie": cookie, "web_id": web_id,
                             "device_id": device_id, "note": "本机 profile 导入"})
        try:
            _write_accounts(path, accounts)
        except Exception as exc:
            return {"imported": [], "skipped": [],
                    "error": {"code": "doubao_save_failed",
                              "message": f"保存账号失败: {type(exc).__name__}"}}
    return {"imported": [{"name": name, "profile": "doubao-profile"}], "skipped": []}


def make_doubao_admin(
    *, accounts_path: str | Path = "doubao2api/accounts.json",
    profile_dir: str | None = None,
    cookie_reader: Callable[[str, str, str], dict[str, str]] | None = None,
) -> Callable[[], tuple[int, bytes]]:
    """产出符合 doubao_admin.DoubaoAdmin 签名 `() -> (status, body_bytes)` 的本地注入函数。"""
    def call() -> tuple[int, bytes]:
        result = import_from_local_profile(accounts_path=accounts_path, profile_dir=profile_dir,
                                           cookie_reader=cookie_reader)
        if "error" in result:
            return 400, json.dumps({"error": result["error"]}, ensure_ascii=False).encode()
        return 200, json.dumps({"imported": result["imported"], "skipped": result["skipped"]},
                               ensure_ascii=False).encode()
    return call


def make_doubao_profile_admin(
    *, accounts_path: str | Path = "doubao2api/accounts.json",
    profile_dir: str | None = None,
    cookie_reader: Callable[[str, str, str], dict[str, str]] | None = None,
) -> Callable[[str, str, bytes], tuple[int, bytes]]:
    """产出符合 doubao_admin_ext.DoubaoAdmin 签名 `(method,path,payload)->(status,body)`。

    接线撮要（2026-12-09 用户授权照 Go 恢复）：
    - import-profile / import-client：都走只读本机 profile（同一条只读链，不重导 Cookie）；
    - accounts/cookie：name+cookie+note 按 uid_tt 去重 upsert（单写者 + .trash 备份）；
    - login / remove：无 provider、无对应能力 → 诚实 503，不伪造成功。

    红线：只读 profile、不重导 Cookie、不逆向签名、不碰签到写。
    """
    def _import_local() -> tuple[int, bytes]:
        result = import_from_local_profile(accounts_path=accounts_path, profile_dir=profile_dir,
                                           cookie_reader=cookie_reader)
        if "error" in result:
            return 400, json.dumps(result["error"], ensure_ascii=False).encode()
        return 200, json.dumps(
            {"ok": True, "has_mstoken": True,
             "imported": result["imported"], "skipped": result["skipped"]},
            ensure_ascii=False).encode()

    def _paste_cookie(payload: bytes) -> tuple[int, bytes]:
        # Go panel_accounts.go:293 panelDBCookie：name/cookie/note 必填校验 + 落盘 upsert。
        # Python doubao provider 每次从 accounts.json 读最新账号（无独立进程内态），
        # 故只需单写者落盘即进程内即时生效，无需 Go 的 /admin/cookie 二次调用。
        try:
            obj = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            obj = {}
        if not isinstance(obj, dict):
            obj = {}
        name = str(obj.get("name") or "").strip()
        cookie = str(obj.get("cookie") or "").strip()
        note = str(obj.get("note") or "").strip()
        if not name or not cookie:
            return 400, json.dumps({"error": {"code": "bad_request",
                                              "message": "name 与 cookie 不能为空"}},
                                   ensure_ascii=False).encode()
        path = Path(accounts_path)
        uid = _uid_from_cookie(cookie)
        with _file_lock:
            accounts = _read_accounts(path)
            matched = False
            for acc in accounts:
                old = str(acc.get("cookie") or "")
                if uid and f"uid_tt={uid}" in old:
                    acc["cookie"] = cookie
                    if note:
                        acc["note"] = note
                    matched = True
                    break
            if not matched:
                acc = {"name": name, "cookie": cookie}
                if note:
                    acc["note"] = note
                accounts.append(acc)
            try:
                _write_accounts(path, accounts)
            except Exception as exc:
                return 502, json.dumps({"error": {"code": "cookie_persist_failed",
                                                  "message": f"写入 accounts.json 失败: {type(exc).__name__}"}},
                                       ensure_ascii=False).encode()
        return 200, json.dumps({"ok": True, "name": name, "persisted": True},
                               ensure_ascii=False).encode()

    def call(method: str, path: str, payload: bytes) -> tuple[int, bytes]:
        p = path.rstrip("/")
        if p.endswith("/import-profile") or p.endswith("/import-client"):
            return _import_local()
        if p.endswith("/accounts/cookie"):
            return _paste_cookie(payload)
        return 503, json.dumps({"error": {"code": "provider_unavailable",
                                          "message": "doubao provider 未启用（该操作未接线）"}},
                               ensure_ascii=False).encode()
    return call
