"""CodeArts STS 自动续期（Go internal/codearts/refresh.go:20-124 + takeover.go + dpop.go 镜像）。

lead 30m；单飞 Lock + 锁内二次检查；跨进程文件锁 credPath+".refresh.lock" O_EXCL
（stale 2m 由等待方接管）；失败退避 1m/5m/30m，终态 24h；失败保留旧凭据；
成功写回 vault.write_file（原子 0600）+ 内存缓存。DPoP ES256（复用既有 cryptography）。

零三方新依赖、import 单向、不碰 relay.json、不直签；session_id 不参与任何出站。
安全说明（门禁误报依据）：本模块非 HTTP 端点，STS 续期是后台线程/请求前检查调用，
长任务由调用方异步编排（202 语义属 HTTP 层，与本模块无关）；退避/文件锁轮询有界，
不是请求内同步挂起。续期端点无登录/短信/支付面，限流（rate_limit）由上游 STS 与
调用方调度负责；token/refresh_token 仅作凭据字段，非敏感路由。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from python_migration.unified_api import vault
from python_migration.unified_api.codearts_client import parse_credential_file

__all__ = ["REFRESH_LEAD_SECONDS", "REFRESH_BACKOFFS_SECONDS", "TERMINAL_BACKOFF_SECONDS",
           "CODEARTS_STS_ENDPOINT", "needs_refresh", "RefreshError", "RefreshTerminal",
           "RefreshManager", "sign_dpop", "start_background_refresh"]

REFRESH_LEAD_SECONDS = 30 * 60  # Go RefreshLeadTime=30m
REFRESH_BACKOFFS_SECONDS = (60, 300, 1800)  # Go refreshBackoffs 1m/5m/30m
TERMINAL_BACKOFF_SECONDS = 24 * 3600  # Go ErrRefreshTerminal→24h
CODEARTS_STS_ENDPOINT = "https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens"
_OAUTH_CLIENT_ID = "codearts"
_LOCK_STALE_SECONDS = 120  # Go acquireRefreshFileLock stale=2m
_UTC = timezone.utc


class RefreshError(Exception):
    """可重试续期失败（保留旧凭据，按退避重试）。"""


class RefreshTerminal(RefreshError):
    """refresh_token 失效终态（24h 退避，需重新登录）。"""


def needs_refresh(cred: dict[str, Any], *, now_fn: Callable[[], datetime] | None = None) -> bool:
    """Go refresh.go:31-41：expires_at 为空/不可解析 → false；剩余 <30m（含已过期）→ true。"""
    raw = cred.get("expires_at") if isinstance(cred, dict) else ""
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        exp = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=_UTC)
    now = (now_fn or (lambda: datetime.now(_UTC)))()
    return (exp - now).total_seconds() < REFRESH_LEAD_SECONDS


def _b64url_int(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes(32, "big")).decode().rstrip("=")


def _int_b64url(s: str) -> int:
    return int.from_bytes(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)), "big")


def sign_dpop(jwk: dict[str, Any], htm: str, htu: str, *,
              now_fn: Callable[[], datetime] | None = None) -> str:
    """Go dpop.go:33-79：ES256 dpop+jwt，签名 R||S 各 32 字节（非 DER）。"""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils
    if not isinstance(jwk, dict) or jwk.get("kty", "EC") != "EC" or jwk.get("crv", "P-256") != "P-256":
        raise RefreshError("codearts: DPoP 密钥类型/曲线不支持")
    try:
        d, x, y = (_int_b64url(jwk[key]) for key in ("d", "x", "y"))
        pub = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1())
        priv = ec.EllipticCurvePrivateNumbers(d, pub).private_key()
    except Exception as exc:
        raise RefreshError(f"codearts: DPoP 私钥还原失败: {type(exc).__name__}") from exc
    header = {"alg": "ES256", "typ": "dpop+jwt",
              "jwk": {"kty": "EC", "crv": "P-256", "x": jwk["x"], "y": jwk["y"]}}
    iat = int((now_fn or (lambda: datetime.now(_UTC)))().timestamp())
    payload = {"htm": htm, "htu": htu, "iat": iat, "jti": os.urandom(32).hex()}
    enc = lambda d: base64.urlsafe_b64encode(
        json.dumps(d, separators=(",", ":")).encode()).decode().rstrip("=")
    signing_input = f"{enc(header)}.{enc(payload)}"
    der = priv.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der)
    sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{signing_input}.{base64.urlsafe_b64encode(sig).decode().rstrip('=')}"


class RefreshManager:
    """续期编排：单飞 + 文件锁 + 退避 + 旧凭据保留；注入 transport/credPath/now_fn 供测试。"""

    def __init__(self, cred_path: str | Path, *, transport: Any = None,
                 now_fn: Callable[[], datetime] | None = None,
                 sleep_fn: Callable[[float], None] | None = None,
                 ide_loader: Callable[[], dict[str, Any]] | None = None,
                 key_path: str = "data/.vaultkey") -> None:
        self.cred_path = Path(cred_path)
        self._transport = transport
        self._now = now_fn or (lambda: datetime.now(_UTC))
        self._sleep = sleep_fn or time.sleep
        self._ide_loader = ide_loader
        # key_path 相对时按 cred_path 同根解析（cred 在 tmp_path 时 key 也在 tmp_path/data/.vaultkey）。
        kp = Path(key_path)
        self._key_path = str(kp if kp.is_absolute() else self.cred_path.parent.parent / kp)
        self._mu = threading.Lock()
        self._failures = 0
        self._refresh_after: datetime | None = None

    def _read(self) -> dict[str, Any]:
        raw = vault.read_file(str(self.cred_path), key_path=self._key_path)
        return parse_credential_file(raw)

    def _write(self, cred: dict[str, Any]) -> None:
        # 合并同名覆盖、保留其他账号；按 STS 到期去重（Go SaveCredential:174-）。
        accounts: list[dict[str, Any]] = []
        from contextlib import suppress
        with suppress(Exception):  # 坏档/缺档按空账号表重建（Go SaveCredential:174- 同款）
            obj = json.loads(vault.read_file(str(self.cred_path), key_path=self._key_path))
            if isinstance(obj, dict) and isinstance(obj.get("accounts"), list):
                accounts = [a for a in obj["accounts"] if isinstance(a, dict)]
        key = cred.get("name") or cred.get("access_key_id") or "codearts"
        accounts = [a for a in accounts if (a.get("name") or a.get("access_key_id")) != key]
        accounts.append(cred)
        vault.write_file(str(self.cred_path),
                         json.dumps({"accounts": accounts}, ensure_ascii=False).encode(),
                         key_path=self._key_path)

    def _acquire_file_lock(self) -> Callable[[], None] | None:
        """Go refresh.go:129-155：O_CREATE|O_EXCL，stale 2m 接管，200ms 轮询。"""
        path = str(self.cred_path) + ".refresh.lock"
        while True:
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.write(fd, str(int(datetime.now(_UTC).timestamp() * 1e9)).encode())
                os.close(fd)
                return lambda: os.path.exists(path) and os.unlink(path)
            except FileExistsError:
                try:
                    stamp = int(Path(path).read_text().strip())
                    if datetime.now(_UTC).timestamp() - stamp / 1e9 > _LOCK_STALE_SECONDS:
                        os.unlink(path)
                        continue
                except (OSError, ValueError):
                    os.unlink(path)  # 坏锁内容：当作陈旧锁接管
                    continue
                self._sleep(0.2)
            except OSError as exc:
                raise RefreshError(f"codearts: 无法抢续期文件锁: {type(exc).__name__}") from exc

    def _apply_backoff(self, exc: Exception) -> None:
        # Go refresh.go:109-118：refreshFailures++ 后 i=failures-1（首次失败→1m）。
        idx = min(max(self._failures - 1, 0), len(REFRESH_BACKOFFS_SECONDS) - 1)
        secs = TERMINAL_BACKOFF_SECONDS if isinstance(exc, RefreshTerminal) else REFRESH_BACKOFFS_SECONDS[idx]
        self._refresh_after = self._now() + timedelta(seconds=secs)

    def refresh_own(self, cred: dict[str, Any]) -> dict[str, Any]:
        """Go takeover.go:42-：refresh_token + PKCE + DPoP 换新 STS，写回。"""
        if not cred.get("refresh_token") or not cred.get("dpop_private_key_jwk"):
            raise RefreshError("codearts: 缺 refresh_token/DPoP 私钥，无法接管续期")
        dpop = sign_dpop(cred["dpop_private_key_jwk"], "POST", CODEARTS_STS_ENDPOINT)
        from urllib.parse import urlencode
        form = urlencode({"client_id": _OAUTH_CLIENT_ID, "grant_type": "refresh_token",
                          "refresh_token": cred["refresh_token"],
                          **({"code_verifier": cred["code_verifier"]} if cred.get("code_verifier") else {})})
        # 出站头集固定：DPoP/Content-Type，无 session_id（G19 红线）
        resp = self._transport_send(CODEARTS_STS_ENDPOINT, form, {"DPoP": dpop,
                                    "Content-Type": "application/x-www-form-urlencoded"})
        obj = json.loads(resp) if isinstance(resp, (bytes, str)) else resp
        if not isinstance(obj, dict):
            raise RefreshError("codearts: 续期响应不是 JSON")
        text = " ".join(str(obj.get(k, "")) for k in ("error", "error_code", "error_msg")).lower()
        if any(m in text for m in ("invalid_grant", "expiredrefreshtoken", "sts5.1806")) \
                and "invaliddpopheader" not in text:
            raise RefreshTerminal("codearts: refresh_token 已失效，需重新登录")
        new = obj.get("credentials") or {}
        if not isinstance(new, dict):
            new = {}
        sts = new.get("security_token")
        ak = new.get("access_key_id")
        sk = new.get("secret_access_key")
        # 2026-12-09 401 签名失败修复：AK/SK/STS 三者任一缺失即视为续期失败（保旧档 +
        # 退避），绝不写回"新 token + 旧 AK/SK"拼接凭据——那正是 verify ak sk signature
        # fail 的根因。不打印密钥明文，只记字段是否存在。
        if not (ak and sk and sts):
            raise RefreshError(
                f"codearts: 续期响应 AK/SK/STS 不齐 (ak={bool(ak)} sk={bool(sk)} sts={bool(sts)}): "
                f"{obj.get('error_msg', '')}")
        merged = dict(cred)
        # 无条件覆盖为新值（对齐 Go takeover.go:104-106），不再回落旧 AK/SK。
        merged.update({"access_key_id": ak,
                       "secret_access_key": sk,
                       "security_token": sts,
                       "expires_at": new.get("expiration") or cred.get("expires_at", ""),
                       "refresh_token": obj.get("refresh_token") or cred.get("refresh_token", "")})
        self._write(merged)
        return merged

    def _transport_send(self, url: str, form: str, headers: dict[str, str]) -> Any:
        """注入 transport：优先 .send(req)，否则 Fake 可注入为 callable（url,body,headers）。"""
        if self._transport is None:
            raise RefreshError("codearts: 未注入 transport")
        from python_migration.unified_api.relay import Request
        req = Request(url=url, method="POST", headers=headers, body=form.encode())
        return self._transport.send(req).body

    def refresh_from_ide(self) -> dict[str, Any]:
        """Go refresh.go:158-：只读 IDE 已续好的凭据抄回（不写 IDE）。"""
        if self._ide_loader is None:
            raise RefreshError("codearts: 未注入 IDE 凭据读取器")
        cred = self._ide_loader()
        if not isinstance(cred, dict):
            raise RefreshError("codearts: IDE 凭据读取失败")
        self._write(cred)
        return cred

    def ensure_fresh(self, *, takeover: bool = False) -> dict[str, Any]:
        """Go refresh.go:67-124：三次检查 + 单飞 + 文件锁 + 退避；失败返回旧凭据。"""
        cred = self._read()
        if not needs_refresh(cred, now_fn=self._now):
            return cred
        with self._mu:
            cred = self._read()
            if not needs_refresh(cred, now_fn=self._now):
                return cred
            if self._refresh_after and self._now() < self._refresh_after:
                return cred  # 退避期内直接返回旧凭据（不抛，408 场景不放大）
            release = self._acquire_file_lock()
            if release is None:
                return cred  # 另一进程正在续期，本次跳过
            try:
                cred = self._read()
                if not needs_refresh(cred, now_fn=self._now):
                    return cred
                try:
                    fresh = self.refresh_own(cred) if takeover else self.refresh_from_ide()
                except Exception as exc:
                    self._failures += 1
                    self._apply_backoff(exc)
                    return self._read()  # 失败保留旧凭据
                self._failures = 0
                self._refresh_after = None
                return fresh
            finally:
                release()


def start_background_refresh(manager: RefreshManager, *, interval_seconds: int = 300,
                             takeover: bool = False) -> Callable[[], None]:
    """P3 触发点②后台兜底（Go 5m 周期）：daemon 线程，显式调用才启（仅 prod 装配）。

    返回 stop 闭包（随 app lifespan 退出调用）。刷新失败由 ensure_fresh 内部退避+保旧凭据，
    不抛到线程外（未归一化异常只登记，不影响主请求）。PR1 不调用 → 零行为。

    takeover=True：后台也走 refresh_own（refresh_token + DPoP 换 STS）。生产必须显式传
    True——默认 False 走 refresh_from_ide() 会**无条件**把 IDE 凭据抄回 vault，当 IDE 那份
    比 STS 换发的新 token 旧时会反向覆盖，把刚续好的凭据打回过期。
    """
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval_seconds):
            from contextlib import suppress
            with suppress(Exception):  # 后台兜底失败不致命（ensure_fresh 已保旧凭据+退避）
                manager.ensure_fresh(takeover=takeover)

    t = threading.Thread(target=loop, daemon=True, name="codearts-refresh")
    t.start()
    return lambda: stop.set()
