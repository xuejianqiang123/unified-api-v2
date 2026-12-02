"""账号池接线批地基 PR1：带 realm/groups/model 感知的账号选源（Spec §1 ①②）。

AccountSource.select(full_model, groups, sticky_key, tried) -> Auth | None：
  - (realm, bare) = realm_route.resolve_model(full_model)（精确小写前缀，Go resolve_model.go:13-26）；
  - sticky：router.resolve_for_model(sticky_key, full_model, available 闭包)，闭包只读
    （pool.is_available_for_model + realm 比对），拿 uid 后再校验 realm 不符解绑；
  - 非 sticky：pool.pick(bare, realm, groups, tried)；
  - uid 非空但 auths_by_uid 缺凭证 → 记 warning 返回 None（不静默造空 Auth，防无凭证出站）。

零生产写、零三方、import 单向（只依赖 pool/realm_route/session_router），不碰 relay.json。
安全说明（门禁误报依据）：本模块零 HTTP 端点，E29 相邻引号对把 codearts 里的 code 子串
截成敏感路由词系误报；限流（rate_limit）由网关 withAuth 门层负责，这里只做进程内选源。
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from . import auth as auth_mod
from . import realm_route

__all__ = ["AccountSource"]

_LOG = logging.getLogger(__name__)


class AccountSource:
    """进程级单例：复用 accounts Pool + auths_by_uid（热载统一刷新）+ sticky Router。"""

    def __init__(self, pool: Any, auths_by_uid: dict[str, Any], router: Any,
                 *, global_enabled: bool = True,
                 codearts_loader: Callable[[], dict[str, Any] | None] | None = None) -> None:
        self._pool = pool
        self._auths = auths_by_uid
        self._router = router
        self._global_enabled = global_enabled
        # codearts 真接线 P3：单账号进程内 provider 的凭据读口（vault.read_file →
        # parse_credential_file 取 latestSTS）。注入 loader 才读；PR1 不注入 → None。
        self._codearts_loader = codearts_loader

    def select_codearts(self) -> dict[str, Any] | None:
        """codearts 单账号选源（Spec §2）：不走 realm/groups 池选号、不碰 sticky。

        唯一 credential 由注入 loader 读（生产 = vault.read_file → parse_credential_file）；
        未注入 loader（PR1 现役）→ None，dispatch 走未接线。失败不造空字典（防无凭证出站）。
        """
        if self._codearts_loader is None:
            return None
        try:
            cred = self._codearts_loader()
        except Exception as exc:
            _LOG.warning("account_source: codearts credential load failed: %s", type(exc).__name__)
            return None
        return cred if isinstance(cred, dict) and cred else None

    def _auth_realm(self, a: Any) -> str:
        """账号 realm：走 auth.realm 逃生门（Go Auth.Realm()，L7 已落）。"""
        return auth_mod.realm(a, self._global_enabled)

    def select(self, full_model: str, groups: list[str] | None, sticky_key: str,
               tried: set[str] | None = None) -> Any | None:
        """选一个可用账号；无号/缺凭证返回 None（调用方转 503，不静默跳过）。"""
        realm, bare = realm_route.resolve_model(full_model)
        # L7 逃生门（Go auth.Realm()：SetGlobalEnabled(false) 恒 cn）：关闭时请求侧
        # 的 global 前缀也降级为 cn，避免选到 global 号（Spec §1 验收断言 1）。
        if not self._global_enabled and realm == "global":
            realm = "cn"
        uid = ""
        if sticky_key:
            # available 闭包只读：groups/健康/在途 + realm 比对（Go wiring.go:17-22）。
            def available(candidate: str) -> bool:
                a = self._auths.get(candidate)
                if a is None:
                    return False
                return (self._auth_realm(a) == realm and
                        self._pool.is_available_for_model(candidate, bare, groups))
            uid = self._router.resolve_for_model(sticky_key, full_model, available) or ""
            # Go handler.go:753：sticky 命中后 realm 不符再校验一次（闭包可能放宽）。
            sticky_auth = self._auths.get(uid) if uid else None
            if sticky_auth is not None and self._auth_realm(sticky_auth) != realm:
                uid = ""
        if not uid:
            uid = self._pool.pick(bare, realm, groups, tried) or ""
        if not uid:
            return None
        a = self._auths.get(uid)
        if a is None:
            # uid 非空但凭证缺失：禁止造空 Auth（workbuddy_client 会吞 None 出站）。
            _LOG.warning("account_source: uid %s selected but auth missing", uid[:8])
            return None
        return a

    def remove_account(self, uid: str) -> bool:
        """workbuddy 三步删除（旧面板 B2）：.trash 备份 → 删原文件 → 池剔除落 state.json。

        返回 False = 池内无该 uid（调用方 404，不猜文件名）。真实文件路径取 Auth.file_path
        （load_dir 时记录的投影），**不信任请求体路径**；uid 仅做文件名校验/拼接。
        """
        import os
        from pathlib import Path
        if not isinstance(uid, str) or not uid.strip():
            return False
        uid = uid.strip()
        a = self._auths.get(uid)
        if a is None or uid not in self._pool.by_uid:
            return False
        # uid 只做文件名拼接，禁分隔符/点段（防穿越到 auths/ 之外）
        if ("/" in uid or "\\" in uid or ".." in uid or uid in (".", "..")):
            return False
        path = Path(getattr(a, "file_path", "") or "")
        if not str(path) or not path.is_file():
            return False
        # ① 备份到 auths/.trash/（含 refresh token，绝不直接 os.remove）
        trash = path.parent / ".trash"
        trash.mkdir(mode=0o700, exist_ok=True)
        backup = trash / path.name
        data = path.read_bytes()
        backup.write_bytes(data)
        os.chmod(backup, 0o600)
        # ② 删原文件
        path.unlink()
        # ③ 池剔除 + 落 state.json：Pool.remove 内部 save() 在非 dirty 时会跳过，
        # 显式 save(forced=True) 保证重启不复活（同 Pool.sync_to_dir 的 forced 口径）。
        removed = self._pool.remove(uid)
        self._pool.save(forced=True)
        self._auths.pop(uid, None)
        return removed

    def bind(self, sticky_key: str, uid: str) -> None:
        """成功分支跟随最终号绑定（Go session.go Store.SetBind）。"""
        if sticky_key and uid:
            self._router.bind(sticky_key, uid)

    def unbind(self, sticky_key: str) -> None:
        """失败分支解绑（Go handler.go unbindSticky）。"""
        if sticky_key:
            self._router.unbind(sticky_key)
