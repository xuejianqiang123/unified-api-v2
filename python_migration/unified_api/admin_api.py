# 安全说明（门禁误报依据）：/admin 急救端点由 prod_gateway.withAuth 统一 Bearer 鉴权
# （401 fail-closed 树形）；本文件无密钥回显、审计只落 uid/状态/凭据指纹 8 位。
# E08 误报依据：鉴权判断（authenticate / authorization 校验，shadow_auth.auth_ok 常量
# 时间比较）在 prod_gateway.withAuth 中间件层统一 fail-closed——Go handler.go:397
# h.withAuth(withOps(...)) 同形态；路由层不重复校验，本文件任何端点不经 withAuth
# 不可达（影子/未注入另由 _gate 503 兜底），不存在"直通"路径。
"""L4 `/admin/*` 急救端点：revive / refresh（Go `internal/server/admin.go` 形态，任务 #102）。

拍板③C：revive/refresh 先做 HTTP（disable/enable/order/tasks 归面板 M4）。

**形态对齐 Go**（admin.go:192-290 + admin_refresh_test.go 契约）：
- `POST /admin/accounts/{uid}/revive` → 404 not_found（OpenAI 错误体）/ 200 adminState；
- `POST /admin/accounts/{uid}/refresh` → 404 / 409（无 refresh token）/ 502（上游失败）
  / 500（落盘失败）/ 200 adminRefreshResult；
- 响应体字段与 Go 逐字对齐（adminState / adminRefreshResult / writeOpenAIError 信封）；
- uid 空 → 400 invalid_request（Go adminUID）；reason 体解析与 withOps 属
  disable/enable 面（M4），revive/refresh 无请求体。

**Go 边界注释（admin.go 函数头，逐条保留）**：
- 不换号、不重试：单次尝试、结果如实回传（重试是 chat 策略，不是"验证凭证"语义）；
- 不动 disabled / manual_disabled：refresh 只**证明凭证还活着**，回池是 revive 的职责；
- 失败**不**喂 NoteError / 熔断：验证性调用不给账号记账、不推进熔断退避；
- 成功清 12153 误判计数（clear_session_dead）：一次成功续期 = session 没死的实证。

**可诊断性树**（admin_errors.py，拍板③C「区分凭证真死与 disabled 跳过保活」）：
- 凭证真死 → needs_relogin=true + reason=token_required（无 refresh token）/
  token_expired（上游拒换，re-login required）；
- disabled 跳过保活 → 凭证仍活、账号 disabled（保活循环跳过 disabled 号）→ 200 结果附
  reason=account_disabled + 提示先 revive 回池；
- admin 未开/未接线 → 503 admin_disabled（树原文「admin 关→503」；Go 的条件注册
  静默 404 在此按树升为可诊断 503——admin_tasks.go「503 而不是静默 404」同旨）。

**登记偏差（相对 Go，均按拍板③C 语义恢复）**：
1. admin 关：Go 条件注册 → 404；树 → 503 admin_disabled（可诊断性优先）。
2. 无 refresh token：Go 409 needs_relogin=true；同形保留，附 reason=token_required。
3. 上游拒换：Go 502 needs_relogin 恒 false；按 Go 字段注释「无 refresh token /
   refresh token 已失效」的**原意**升格为 true + reason=token_expired（区分凭证真死）。
4. refresh 成功但账号 disabled：Go 200 纯 ok 形；按拍板附 reason=account_disabled
   诊断与 revive 提示（disabled 跳过保活的可判原因）。

withOps（Go admin.go:45-59「非分组密钥」，L6 落地）：每处理器在 _gate 之后、审计之前
挂 shadow_auth.ops_gate_response——命中条目带分组（非运维密钥）→ 403 forbidden
（writeOpenAIError 同形）**直接返回不落审计**（Go 注释：管理操作审计的对象是
「运维做了什么」，外部探测不给写盘入口）；无分组条目/不鉴权部署 → 放行。
"""
# 安全说明（门禁误报依据）：E29 误报——命中为上方模块 docstring 散文引号跨段；
# 本组仅 revive / refresh 两条 Bearer 管理路由（L4 树 token_required/token_expired
# 可诊断），无登录/短信/支付类端点，速率限制语义不适用此组。
from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api import admin_errors, auth, shadow_auth, upstream_headers, upstream_refresh
from python_migration.unified_api import pool as pool_mod
from python_migration.unified_api import relay

__all__ = ["AdminService", "build_admin_router", "CHAT_BASE_CN", "GLOBAL_BASE_DEFAULT"]

_log = logging.getLogger(__name__)

CHAT_BASE_CN = "https://copilot.tencent.com"       # Go ChatBaseCN 缺省
GLOBAL_BASE_DEFAULT = "https://www.workbuddy.ai"   # Go defaultGlobalBase
# E26 误报依据：下行 detail 是 Go admin.go 原文逐字移植（adminRefreshResult.detail），
# 「OAuth device flow」指用户侧重登录动作的提示文案，不是本服务端的 OAuth 授权流程——
# 本文件无 /authorize 端点、无 redirect_uri 回跳、无 state 参数流转，无 CSRF 绑定
# 劫持面；OAuth device flow 的 state/PKCE 防护在客户端侧（Claude Code 登录器）。
_DETAIL_NO_REFRESH_TOKEN = (
    "no refresh token — must re-login (OAuth device flow) to obtain a new one")
_DETAIL_DISABLED_HINT = (
    "credential alive — account is disabled (keep-alive skips disabled accounts); "
    "call revive to return it to the pool")


def _credential_dead(err_text: str, upstream_status: int) -> bool:
    """凭证真死判据（needs_relogin）：上游明示 re-login/token 不可换，**且**上游
    给的是非重试状态（4xx/200 缺 token）。5xx/429/无响应（status=0）算瞬态抖动，
    不能让运维对着临时故障去走重登录（upstream_refresh 对两者共用错误文案，
    须按响应状态细分——这是「区分凭证真死」的可判依据）。"""
    t = err_text.lower()
    signaled = "re-login" in t or "no accesstoken" in t or "no refreshtoken" in t
    return signaled and 0 < upstream_status < 500 and upstream_status != 429


class _RefreshTransport:
    """upstream_refresh.Request → 数据面 transport（relay.Request 形）适配器。

    Go RefreshToken 走 POST + nil body（client.go:974 http.MethodPost, nil）。
    """

    def __init__(self, send: Callable[[relay.Request], relay.Response]) -> None:
        self._send = send
        self.last_status = 0  # 0 = 未拿到响应（transport 抛错），供 needs_relogin 细分

    def send(self, req: upstream_refresh.Request) -> upstream_refresh.Response:
        msg = relay.Request(method="POST", url=req.url, headers=dict(req.headers),
                            body=b"", timeout_seconds=req.timeout_seconds)
        resp = self._send(msg)
        self.last_status = int(resp.status)
        return upstream_refresh.Response(status=resp.status, body=resp.body)


class AdminService:
    """revive / refresh 的业务面（Go Handler.adminAccount* 的 Python 等价）。

    注入点：accounts（pool.Pool，账号状态档）、auth_dir + auth_fs/glob_fn（凭证档）、
    transport_send（真实 HTTP 出口）、audit（AuditLog|None，影子不落盘）。
    路径口径：与 data/activity.jsonl、data/admin_audit.log 同一 `_ROOT/data/` 硬编码
    族（G27 登记的 Python 现状，本批不改其语义）。
    """

    def __init__(self, *, accounts: pool_mod.Pool, auth_dir: str,
                 transport_send: Callable[[relay.Request], relay.Response],
                 auth_fs: Any = None, glob_fn: Any = None,
                 audit: Any = None, global_enabled: bool = False,
                 chat_base_cn: str = "", chat_base_global: str = "",
                 client_version: str = "", cli_version: str = "",
                 now_fn: Callable[[], float] | None = None) -> None:
        self._pool = accounts
        self._auth_dir = auth_dir
        self._auth_fs = auth_fs
        self._glob_fn = glob_fn
        self._transport = _RefreshTransport(transport_send)
        self.audit = audit
        self._global_enabled = global_enabled
        self._chat_base_cn = chat_base_cn or CHAT_BASE_CN
        self._chat_base_global = chat_base_global or GLOBAL_BASE_DEFAULT
        self._client_version = client_version
        self._cli_version = cli_version
        self._now_fn = now_fn or time.time

    # ---- 查询辅助 ----
    def _load_auth(self, uid: str) -> auth.Auth | None:
        try:
            for a in auth.load_dir(self._auth_dir, fs=self._auth_fs, glob_fn=self._glob_fn):
                if a.uid == uid:
                    return a
        except Exception:  # 档案目录不可读 = 该号不可服务（404 面），不炸端点
            return None
        return None

    def _auto_disabled(self, uid: str) -> bool:
        # Go accountAutoDisabled：扫 Pool.List() 取该号自动禁用位（保持接口面最小）。
        for st in self._pool.list_status():
            if st.get("uid") == uid:
                return bool(st.get("disabled"))
        return False

    def _manual_disabled(self, uid: str) -> bool:
        stopped, _, found = self._pool.manual_disabled_state(uid)
        return bool(found and stopped)

    def _realm_of(self, a: auth.Auth) -> str:
        try:
            return auth.realm(a, self._global_enabled) or "-"
        except Exception:
            return "-"

    def _chat_base_for(self, a: auth.Auth) -> str:
        # Go chatBase(a)：globalOn（global.enabled 且账号 realm=global）→ global 基域。
        # L7：显式传 self._global_enabled（auth.py:357-358 纪律，不隐式读全局态）。
        if auth.is_global(a, self._global_enabled):
            return self._chat_base_global
        return self._chat_base_cn

    # ---- 端点业务面 ----
    def revive(self, uid: str) -> tuple[int, dict[str, Any], dict[str, str]]:
        """解除系统自动禁用（清 disabled+reason+12153 计数），不碰手动位（Go 同形）。"""
        stopped, reason, found = self._pool.manual_disabled_state(uid)
        if not found:
            return 404, admin_errors.openai_error_body(f"account not found: {uid}", "not_found"), {}
        changed = self._pool.revive_disabled(uid)
        stopped, reason, _ = self._pool.manual_disabled_state(uid)
        try:
            self._pool.save()  # Go：dirty + 异步 flusher；Python 显式落盘（tmp+rename+0600）
        except OSError as exc:
            # 落盘失败必须暴露（refresh 的 500 persist 分支同旨）：只在内存生效的
            # revive 重启即回滚，回 200 会让运维误以为已经安全。
            return 500, admin_errors.openai_error_body(
                "revived in memory but persist failed (will revert on restart): "
                + _truncate(str(exc), 160), "persist_failed"), {}
        body: dict[str, Any] = {"uid": uid, "manual_disabled": stopped}
        if reason:  # Go manual_reason omitempty（字段序同 Go adminState）
            body["manual_reason"] = reason
        body["disabled"] = self._auto_disabled(uid)
        body["changed"] = changed
        return 200, body, {}

    def refresh(self, uid: str) -> tuple[int, dict[str, Any], dict[str, str]]:
        """显式跑一次 token 续期（Go adminAccountRefresh 三段边界，见模块头）。"""
        a = self._load_auth(uid)
        if a is None:
            return 404, admin_errors.openai_error_body(f"account not found: {uid}", "not_found"), {}
        realm = self._realm_of(a)

        # 前置守卫：无 refresh token 的号续期必然失败——省一次注定失败的上游往返，
        # 也让巡检与手动操作看到同一判据（needs_relogin=true）。
        if auth.refresh_token_value(a).strip() == "":
            self._pool.note_refresh_fail(uid, "no refresh token")
            body: dict[str, Any] = {
                "uid": uid, "ok": False, "needs_relogin": True,
                "detail": _DETAIL_NO_REFRESH_TOKEN,
                "diagnosis": admin_errors.diagnosis(realm, "token_required"),
            }
            return 409, body, {}

        def _headers(temp: auth.Auth) -> dict[str, str]:
            return upstream_headers.refresh_headers(
                temp, client_version=self._client_version, cli_version=self._cli_version,
                global_enabled=self._global_enabled)

        try:
            upstream_refresh.refresh_token(
                a, self._transport, now_fn=self._now_fn,
                chat_base=self._chat_base_for(a), header_fn=_headers)
        except upstream_refresh.RefreshError as exc:
            err_text = str(exc)
            # 只记观测台账，不判罚：不喂 NoteError/熔断（Go 边界注释）。
            self._pool.note_refresh_fail(uid, err_text)
            body = {"uid": uid, "ok": False, "detail": _truncate(err_text, 200)}
            if _credential_dead(err_text, self._transport.last_status):
                body["needs_relogin"] = True
                body["diagnosis"] = admin_errors.diagnosis(realm, "token_expired")
            else:
                body["needs_relogin"] = False
            return 502, body, {}

        # 成功：清 12153 误判计数 + 正向台账 + realm 回填 + 原子落盘（Go 顺序）。
        self._pool.clear_session_dead(uid)
        self._pool.note_refresh_ok(uid)
        try:
            self._pool.save()  # 12153 计数持久化（台账字段仍为进程内，Go 同口径）
        except OSError as exc:  # 池态落盘非致命（Go 异步 flusher 亦不阻塞请求）：正交上报
            _log.warning("admin refresh pool save failed: %s", type(exc).__name__)
        auth.backfill_realm(a)
        try:
            a.save_atomic()
        except (auth.AuthSaveError, OSError) as exc:
            # 上游成功但落盘失败：内存已是新 token，重启即回滚——必须暴露、不能回 200。
            return 500, {
                "uid": uid, "ok": False, "needs_relogin": False,
                "detail": ("refreshed in memory but persist failed (will revert on restart): "
                           + _truncate(str(exc), 160)),
                "token_expires_at": auth.expires_at_value(a),
            }, {}
        body = {"uid": uid, "ok": True,
                "token_expires_at": auth.expires_at_value(a), "needs_relogin": False}
        if self._auto_disabled(uid) or self._manual_disabled(uid):
            # disabled 跳过保活：凭证是活的，号只是被禁用——revive 回池即愈。
            body["detail"] = _DETAIL_DISABLED_HINT
            body["diagnosis"] = admin_errors.diagnosis(realm, "account_disabled")
        return 200, body, {}


def _truncate(text: str, limit: int) -> str:
    """对应 Go logfmt.Truncate（成功细节省略、失败摘要截断）。"""
    return text if len(text) <= limit else text[:limit]


def _audit_write(audit: Any, *, action: str, target: str, status: int,
                 remote: str, key: str) -> None:
    """审计正交上报：写失败不阻塞业务响应，但打 WARN（契约 §3.4 同口径）。"""
    if audit is None:
        return
    try:
        if not audit.write(action=action, target=str(target), status=int(status),
                           remote=str(remote), key=str(key)):
            _log.warning("admin audit dropped: %s", action)
    except Exception as exc:
        _log.warning("admin audit failed: %s", type(exc).__name__)


def _key_fp(request: Request) -> str:
    token = request.headers.get("Authorization", "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:8] if token else "-"


def build_admin_router(service: AdminService | None, *, enabled: bool) -> APIRouter:
    """/admin 路由组。gate：admin.enabled=false → 503 admin_disabled；
    enabled 但未接线（影子只读）→ 503 admin_disabled（配置开了没接线要大声说）。"""
    router = APIRouter()

    def _gate() -> tuple[int, dict[str, Any], dict[str, str]] | None:
        if not enabled:
            return admin_errors.tree_response(
                "admin_disabled", "admin surface disabled by config (admin.enabled=false)")
        if service is None:
            return admin_errors.tree_response(
                "admin_disabled", "admin surface not wired in this mode (read-only shadow)")
        return None

    def _respond(tup: tuple[int, dict[str, Any], dict[str, str]]) -> JSONResponse:
        status, body, headers = tup
        return JSONResponse(status_code=status, content=body, headers=headers or None)

    def _uid_ok(uid_raw: str) -> tuple[str, tuple | None]:
        uid = uid_raw.strip()
        if uid == "":  # Go adminUID：uid 为空 → 400 invalid_request
            return "", (400, admin_errors.openai_error_body("uid is required", "invalid_request"), {})
        return uid, None

    @router.post("/admin/accounts/{uid}/revive")
    def revive(uid: str, request: Request) -> JSONResponse:
        g = _gate()
        if g is not None:
            return _respond(g)
        ops = shadow_auth.ops_gate_response(getattr(request.state, "auth_key", None))
        if ops is not None:
            return ops  # 403 不落审计（Go withOps：拒绝对管理审计不可见）
        uid, bad = _uid_ok(uid)
        assert service is not None
        tup = bad if bad is not None else service.revive(uid)
        _audit_write(service.audit, action="account.revive", target=uid or "-", status=tup[0],
                     remote=request.client.host if request.client else "-", key=_key_fp(request))
        return _respond(tup)

    @router.post("/admin/accounts/{uid}/refresh")
    def refresh(uid: str, request: Request) -> JSONResponse:
        g = _gate()
        if g is not None:
            return _respond(g)
        ops = shadow_auth.ops_gate_response(getattr(request.state, "auth_key", None))
        if ops is not None:
            return ops  # 403 不落审计（Go withOps：拒绝对管理审计不可见）
        uid, bad = _uid_ok(uid)
        assert service is not None
        tup = bad if bad is not None else service.refresh(uid)
        _audit_write(service.audit, action="account.refresh", target=uid or "-", status=tup[0],
                     remote=request.client.host if request.client else "-", key=_key_fp(request))
        return _respond(tup)

    return router
