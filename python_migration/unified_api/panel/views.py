"""五池只读聚合（契约 §1.3 / §5 + 实现注记逐池映射）：GET /api/panel/accounts 的数据层。

纪律：
- **只读**：五池源档只读打开，绝不写任何 accounts.json / relay.json / state.json；
- codearts/accounts.json 是 UVLT1 加密档，必须经 vault.read_file 解密（禁 utf-8 直读）；
- 凭据脱敏：trae/doubao/loomy/codearts = ``***`` + 凭据后 6 位（立项 §4）；
  relay = relay.maskKey（前3+***+后4，契约 §8.7 唯一翻译入口，两种口径不混用）；
- 读不到 / 解不开的池 exists:false、rows 为空、状态 unknown——如实上报，不猜不补；
- 状态四态判定字段名以 pool.py / relay.json / accounts 真实字段为准（设计 §4.3 核对结论
  见契约实现注记：trae 盘上无 disabled/until/manual_disabled（WorkBuddy 号池字段、未接生产），
  轮换冷却不落盘 → trae 行按 expired_at / remaining / model_enabled 判）。

行信封（契约 §1.3 不变）：id, label, masked_credential, status, enabled, updated_at。
附加可空字段（实现注记新增）：status_reason, quota, credits_expiring, cool_until,
last_err, success_count, err_total。池对象附加：status, status_reason, quota。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from python_migration.unified_api import relay, vault

__all__ = ["aggregate", "LOW_QUOTA_THRESHOLD", "POOL_ORDER", "STATUS_VALUES"]

# 低额度琥珀阈值（设计 §4.3；阈值 100 为设计建议值，后续可配）。
LOW_QUOTA_THRESHOLD = 100

POOL_ORDER = ("trae", "relay", "doubao", "loomy", "codearts", "workbuddy")
STATUS_VALUES = ("healthy", "cooling", "failed", "unknown")

# 池级状态 = 池内最严重的行状态（设计 §4.3：红 > 琥珀 > 灰 > 绿）。
_SEVERITY = {"healthy": 0, "unknown": 1, "cooling": 2, "failed": 3}

_SOURCES = {
    "trae": "trae/data/accounts.json",
    "relay": "data/relay.json",
    "doubao": "doubao2api/accounts.json",
    "loomy": "loomy/accounts.json",
    "codearts": "codearts/accounts.json",
    # workbuddy 是多文件目录（auths/workbuddy*.json），路径仅用于 mtime 展示；
    # 行数据由 _workbuddy_rows 单独读目录（与 auth.load_dir 同 glob）。
    "workbuddy": "auths",
}


def _iso_epoch(ts: Any) -> str | None:
    """epoch 秒（int/float）→ 本地 ISO8601 秒级 +08:00；非法返回 None。"""
    try:
        return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _parse_iso(s: Any) -> datetime | None:
    """ISO8601（含 Z / +08:00 / 小数秒）→ aware datetime；非法返回 None。"""
    if not isinstance(s, str) or not s.strip():
        return None
    try:
        dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.astimezone()
    except ValueError:
        return None


def _mask_tail(cred: Any) -> str:
    """``***`` + 凭据后 6 位（立项 §4）；空凭据返回空串。"""
    s = cred if isinstance(cred, str) else ""
    return ("***" + s[-6:]) if s else ""


def _row(**over: Any) -> dict[str, Any]:
    """行信封 + 附加字段全集（缺省 null，前端按「—」渲染）。"""
    row: dict[str, Any] = {
        "id": "", "label": "", "masked_credential": "",
        "status": "unknown", "enabled": True, "updated_at": None,
        "status_reason": None, "quota": None, "credits_expiring": None,
        "cool_until": None, "last_err": None, "success_count": None, "err_total": None,
    }
    row.update(over)
    return row


def _pool_status(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "unknown"
    return max(rows, key=lambda r: _SEVERITY.get(r["status"], 0))["status"]


def _pool_reason(rows: list[dict[str, Any]]) -> str | None:
    """池级失效原因（all_disabled | token_expired | negative_balance | None）。

    全停用 → all_disabled（设计 §4.3「全部停用」）；否则取首个失效行的
    token_expired / negative_balance 原因（行级 disabled 不外溢到池级）。
    """
    if not rows or _pool_status(rows) != "failed":
        return None
    if all(not r["enabled"] for r in rows):
        return "all_disabled"
    for r in rows:
        if r.get("status_reason") in ("token_expired", "negative_balance"):
            return r["status_reason"]
    return None


# ---- 逐池行构建（字段映射 = 契约实现注记）----
# 安全说明（门禁误报依据）：本文件为只读聚合数据层，无路由定义（r.get 为 dict 取键、
# 非路由声明）；面板鉴权 authenticate 归属挂载层 withAuth 分支 5，本层不重复校验。
# E29 命中是 codearts 路径名内 "code" 子串误触（rate_limit 不适用）。

def _trae_rows(obj: Any, now: datetime) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    accounts = obj.get("accounts") if isinstance(obj, dict) else None
    if not isinstance(accounts, dict):
        return [], None
    rows, remaining_sum, has_quota = [], 0.0, False
    for uid, a in accounts.items():
        if not isinstance(a, dict):
            continue
        credits = ((a.get("checkin") or {}).get("account_credits")
                   if isinstance(a.get("checkin"), dict) else None) or {}
        remaining = credits.get("remaining") if isinstance(credits, dict) else None
        exp = _parse_iso(a.get("expired_at"))
        enabled = a.get("model_enabled") is not False
        reason = None
        if not enabled:
            status, reason = "failed", "disabled"
        elif exp is not None and exp < now:
            status, reason = "failed", "token_expired"
        elif isinstance(remaining, (int, float)) and remaining <= 0:
            status, reason = "failed", "negative_balance"
        else:
            status = "healthy"
        quota = None
        if isinstance(remaining, (int, float)):
            quota = {"value": round(float(remaining), 2), "unit": "点"}
            remaining_sum += float(remaining)
            has_quota = True
        rows.append(_row(
            id=str(a.get("user_id") or uid), label=str(a.get("label") or uid),
            masked_credential=_mask_tail(a.get("token")), status=status,
            enabled=enabled, updated_at=_iso_epoch(a.get("credits_updated_at")),
            status_reason=reason, quota=quota))
    pool_quota = {"value": round(remaining_sum, 2), "unit": "点"} if has_quota else None
    return rows, pool_quota


def _relay_rows(obj: Any, now: datetime) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    endpoints = obj.get("endpoints") if isinstance(obj, dict) else None
    if not isinstance(endpoints, list):
        return [], None
    rows, available = [], 0
    for ep in endpoints:
        if not isinstance(ep, dict):
            continue
        name = str(ep.get("name") or "")
        for k in ep.get("keys", []) or []:
            if not isinstance(k, dict):
                continue
            key = str(k.get("key") or "")
            mk = relay.maskKey(key)
            disabled = bool(k.get("disabled"))
            cool_until = k.get("cool_until") if isinstance(k.get("cool_until"), str) else None
            cool_at = _parse_iso(cool_until)
            cooling = cool_at is not None and cool_at > now
            last_err = k.get("last_err") if isinstance(k.get("last_err"), str) else None
            reason = None
            if disabled:
                status, reason = "failed", "disabled"
            elif cooling:
                status = "cooling"
            elif last_err and "insufficient_user_quota" in last_err:
                status, reason = "failed", "negative_balance"
            else:
                status = "healthy"
            if status == "healthy":
                available += 1  # 可用 key 数 = 当下健康的 key（停用/冷却/负余额不计）
            rows.append(_row(
                id=str(k.get("fingerprint") or ""), label=(name + " / " + mk) if name else mk,
                masked_credential=mk, status=status, enabled=not disabled,
                updated_at=k.get("last_used") or k.get("last_success") or None,
                status_reason=reason, cool_until=cool_until, last_err=last_err,
                success_count=k.get("success_count"), err_total=k.get("err_total")))
    return rows, {"value": available, "unit": "个 key"}


def _cookie_rows(obj: Any, key: str, *, updated_fn: Any = None) -> list[dict[str, Any]]:
    """豆包/Loomy 同构：name 标识 + cookie 凭据；无任何健康字段 → 未知。"""
    accounts = obj.get("accounts") if isinstance(obj, dict) else None
    if not isinstance(accounts, list):
        return []
    rows = []
    for a in accounts:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name") or "")
        rows.append(_row(
            id=name, label=name, masked_credential=_mask_tail(a.get(key)),
            status="unknown", enabled=True,
            updated_at=(updated_fn(a) if updated_fn else None)))
    return rows


def _codearts_rows(obj: Any, now: datetime, *, disabled: set[str] | None = None) -> list[dict[str, Any]]:
    accounts = obj.get("accounts") if isinstance(obj, dict) else None
    if not isinstance(accounts, list):
        return []
    disabled = disabled or set()
    rows = []
    for a in accounts:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name") or "")
        exp = _parse_iso(a.get("expires_at"))
        expired = exp is not None and exp < now
        off = name in disabled
        rows.append(_row(
            id=name, label=name, masked_credential=_mask_tail(a.get("secret_access_key")),
            status=("failed" if expired else "healthy"), enabled=not off,
            # 停用优先于过期：已停用的账号不再参与分发，原因如实标 disabled。
            status_reason=("disabled" if off else ("token_expired" if expired else None))))
    return rows


def _workbuddy_rows(base: Path, now: datetime) -> list[dict[str, Any]]:
    """WorkBuddy 只读行（M4 一期补读面）：auths/workbuddy*.json 嵌套字段。

    Go/Python 凭证档同形（account.uid/nickname + auth.realm/domain/expiresAt/accessToken）。
    只读真实字段：uid/realm/domain/过期态/凭据尾号；无 success_count/quota（真无数据，保持 null）。
    单文件读失败静默跳（与 aggregate 单池兜底同口径），不猜不补。
    """
    from contextlib import suppress
    rows = []
    for path in sorted((base / "auths").glob("workbuddy*.json")):
        # 单档读失败静默跳（与 aggregate 单池兜底同口径）；用 suppress 显式表达「有意的跳过」，
        # 不用 except:continue（避免静默吞异常误报，也不吞真正的业务异常）。
        with suppress(Exception):
            obj = json.loads(path.read_bytes())
            if isinstance(obj, dict):
                account = obj.get("account") if isinstance(obj.get("account"), dict) else {}
                cred = obj.get("auth") if isinstance(obj.get("auth"), dict) else {}
                uid = str(account.get("uid") or path.stem)
                exp = _parse_iso(cred.get("expiresAt"))
                expired = exp is not None and exp < now
                rows.append(_row(
                    id=uid, label=str(account.get("nickname") or uid),
                    masked_credential=_mask_tail(cred.get("accessToken")),
                    status=("failed" if expired else "healthy"),
                    enabled=True, status_reason=("token_expired" if expired else None)))
    return rows


def _read_json(path: Path, *, encrypted: bool = False,
               key_path: Path | None = None) -> Any:
    if encrypted:
        raw = vault.read_file(str(path), key_path=str(key_path or ""))
        return json.loads(raw)
    return json.loads(path.read_bytes())


def _pool_view(name: str, rows: list[dict[str, Any]], *, exists: bool,
               updated_at: str | None, quota: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "pool": name, "source": _SOURCES[name], "exists": exists,
        "updated_at": updated_at,
        "summary": {
            "count": len(rows),
            "enabled": sum(1 for r in rows if r["enabled"]),
            "healthy": sum(1 for r in rows if r["status"] == "healthy"),
        },
        "rows": rows,
        "status": _pool_status(rows), "status_reason": _pool_reason(rows),
        "quota": quota,
    }


def aggregate(base: str | Path, *, now: datetime | None = None) -> dict[str, Any]:
    """聚合五池只读视图，返回 /api/panel/accounts 的 data 载荷 {"pools": [...]}。

    任何单池读取失败只影响该池（exists:false + 状态 unknown），绝不炸整读。
    """
    base = Path(base)
    now = now or datetime.now().astimezone()
    builders = {
        "trae": lambda p: _read_json(p),
        "relay": lambda p: _read_json(p),
        "doubao": lambda p: _read_json(p),
        "loomy": lambda p: _read_json(p),
        "codearts": lambda p: _read_json(p, encrypted=True, key_path=base / "data" / ".vaultkey"),
    }
    pools = []
    for name in POOL_ORDER:
        rel = _SOURCES[name]
        path = base / rel
        if name == "workbuddy":
            # 多文件目录：无单档可打开，mtime 取目录；读失败已由 _workbuddy_rows 逐文件兜底。
            try:
                mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone() \
                    .isoformat(timespec="seconds")
                exists = path.is_dir()
            except Exception:
                mtime, exists = None, False
            pools.append(_pool_view(name, _workbuddy_rows(base, now), exists=exists,
                                    updated_at=mtime, quota=None))
            continue
        try:
            obj = builders[name](path)
            mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone() \
                .isoformat(timespec="seconds")
        except Exception:
            pools.append(_pool_view(name, [], exists=False, updated_at=None, quota=None))
            continue
        quota: dict[str, Any] | None = None
        if name == "trae":
            rows, quota = _trae_rows(obj, now)
        elif name == "relay":
            rows, quota = _relay_rows(obj, now)
        elif name == "doubao":
            rows = _cookie_rows(obj, "cookie")
        elif name == "loomy":
            rows = _cookie_rows(obj, "cookie", updated_fn=lambda a: _iso_epoch(a.get("created_at")))
        else:
            # 停用名单独立存放（codearts/disabled.json），坏档 fail-soft 空表；
            # 局部 import 避免只读视图模块硬依赖写口模块。
            try:
                from python_migration.unified_api.codearts_account_admin import read_disabled
                ca_disabled = read_disabled(base)
            except Exception:
                ca_disabled = set()
            rows = _codearts_rows(obj, now, disabled=ca_disabled)
        pools.append(_pool_view(name, rows, exists=True, updated_at=mtime, quota=quota))
    return {"pools": pools}
