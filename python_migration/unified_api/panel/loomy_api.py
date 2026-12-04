"""旧面板批5 A13：loomy 管理（网关自管部分真做 + 本机只读 cookie 导入，纯 Python）。

Python 侧 loomy 只有 G19 二档会话键派生（无 provider client、DISPATCH_WIRED.loomy=False），
但 loomy/accounts.json 是**网关自管**的记录文件（views.py:41 已将其纳入只读池视图）——
账号列表（GET accounts）、记录删除（POST remove）与本机只读导入（POST import-local）用
现有文件能力真实现；login 启动官方登录脚本并给诚实指引（不重导 Cookie、不伪造登录）。

本机导入链（照 _backup/legacy-go-20261129/internal/server/panel_loomy.go:174-229 功能对照）：
  专用 Edge profile %LOCALAPPDATA%/unified-api-v2/loomy-profile → browser_cookie 只读提取
  xunfei.cn 域的 loomy_web_session → 写回 loomy/accounts.json 的 local 账号（其余保留）。

安全：账号列表只回 name/脱敏尾，**绝不回 cookie 明文**；删除/导入走 .trash 备份 + 原子写
（同 workbuddy 三步删除纪律）、name 防穿越、进程内互斥锁串行化；只读 profile（sqlite mode=ro），
不重导 Cookie、不逆向签名、不碰 relay.json。cookie session 鉴权在门层 withAuth（E08 误报）；
本层无本站登录/短信/支付面，rate_limit 由门层负责（E29 误触）。
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api import browser_cookie
from python_migration.unified_api.panel.envelope import err, ok

__all__ = ["build_loomy_router"]

_UTC = timezone.utc
_LOOMY_COOKIE = "loomy_web_session"
_LOOMY_HOST_SUFFIX = "xunfei.cn"
_file_lock = threading.Lock()  # 进程内串行化 accounts.json 读-改-写（Go loomyFileMu 同款）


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


def _write_accounts(path: Path, accounts: list[dict[str, Any]]) -> None:
    """单写者：.trash 备份原文件 + tmp 原子替换（0600），不直写、不落明文日志。"""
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


def build_loomy_router(
    *, base: Path,
    cookie_reader: Callable[[str, str, str], dict[str, str]] | None = None,
    script_launcher: Callable[[str], None] | None = None,
) -> APIRouter:
    """cookie_reader/script_launcher 是测试注入缝，生产默认用 browser_cookie / PowerShell。"""
    router = APIRouter()
    path = Path(base) / "loomy" / "accounts.json"
    read_cookies = cookie_reader or browser_cookie.read_chromium_cookie

    def launch_script(script: str) -> None:
        if script_launcher is not None:
            script_launcher(script)
            return
        subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script])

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
        with _file_lock:
            accounts = _read_accounts(path)
            keep = [a for a in accounts if str(a.get("name") or "") != name]
            if len(keep) == len(accounts):
                return err(404, "not_found", "账号不存在")
            _write_accounts(path, keep)
        return ok({"removed": name, "total": len(keep)})

    @router.post("/api/panel/loomy/import-local")
    async def loomy_import_local() -> JSONResponse:
        directory = browser_cookie.chromium_user_data_dir("loomy")
        if not directory or not Path(directory).is_dir():
            return err(400, "loomy_profile_missing",
                       "未找到登录 profile。请先运行 scripts\\cli\\loomy-login.ps1 登录并关闭窗口")
        try:
            values = read_cookies(directory, "Default", _LOOMY_HOST_SUFFIX)
        except browser_cookie.CookieError as exc:
            return err(400, "loomy_profile_unreadable", str(exc))
        except Exception as exc:
            return err(400, "loomy_profile_unreadable", f"读取本机 cookie 失败: {type(exc).__name__}")
        sess = str(values.get(_LOOMY_COOKIE) or "")
        if not sess:
            return err(400, "loomy_not_logged_in",
                       "profile 里没有 loomy_web_session：请确认已在登录窗口完成登录（不是只打开页面），"
                       "关闭窗口后重试")
        cookie = f"{_LOOMY_COOKIE}={sess}"
        now = int(datetime.now(_UTC).timestamp())
        with _file_lock:
            accounts = _read_accounts(path)
            replaced = False
            for a in accounts:
                if str(a.get("name") or "") == "local":
                    a.update({"cookie": cookie, "note": "本机 Edge 导入", "created_at": now})
                    replaced = True
                    break
            if not replaced:
                accounts.append({"name": "local", "cookie": cookie,
                                 "note": "本机 Edge 导入", "created_at": now})
            try:
                _write_accounts(path, accounts)
            except Exception as exc:
                return err(500, "loomy_save_failed", f"保存账号失败: {type(exc).__name__}")
            total = len(accounts)
        return ok({"name": "local", "added": not replaced,
                   "cookie_len": len(cookie), "total": total,
                   "other_cookies": max(0, len(values) - 1)})

    @router.post("/api/panel/loomy/login")
    async def loomy_login() -> JSONResponse:
        """启动官方登录脚本（真打开专用 Edge 窗口），不重导 Cookie、不伪造登录态。"""
        script = str(Path(base).parent / "scripts" / "cli" / "loomy-login.ps1")
        # base 通常是 <workspace>/data；向上两级找仓库根的 scripts/cli（兼容测试 tmp_path）
        candidate = Path(script)
        if not candidate.is_file():
            alt = Path.cwd() / "scripts" / "cli" / "loomy-login.ps1"
            if alt.is_file():
                candidate = alt
        if not candidate.is_file():
            return err(400, "loomy_login_missing",
                       "未找到 scripts\\cli\\loomy-login.ps1，请手动运行后在面板点「导入本机 Loomy」")
        try:
            launch_script(str(candidate))
        except Exception as exc:
            return err(500, "loomy_login_failed", f"打开登录窗口失败: {type(exc).__name__}")
        return ok({"ok": True,
                   "hint": "登录窗口已打开：用手机号 + 验证码登录，然后关闭整个窗口，再点「导入本机 Loomy」"})

    return router
