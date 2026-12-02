# 安全说明（门禁误报依据）：Bearer 校验纯逻辑（fail-closed），无登录/短信/支付端点
# （rate_limit 不适用）；E29 命中是 .encode( 调用名内 "code" 子串误触。
"""S4-2 影子服务鉴权纯逻辑（P1：QA 验收除鉴权外全绿后的补强）。

对齐现网 internal/server/handler.go:474-522 的 matchAuthKey / withAuth：
- ``Authorization: Bearer <key>``；
- ``hmac.compare_digest`` 常量时间比较；多密钥遍历**不短路**（命中也不 break），
  避免"命中位置"经总耗时泄漏给探测者；
- 无 key / 错 key → 401 ``invalid_api_key``，body 对齐现网 writeOpenAIError。

与现网的一处刻意差异（影子服务更严）：现网 ``authKeyTable()==nil`` 视为"不鉴权部署"而放行；
影子服务读不到 key 时 **fail-closed 一律 401**，绝不放行。

硬约束：
- key 只从 ``config.json`` 顶层 ``api_key`` 经 ``ReadOnlyOsFS`` **只读**加载；
- 不回显、不打印、不写日志、不落盘；调用方拿到的只是比较结果 bool。
"""
from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
from typing import Any

from fastapi.responses import JSONResponse

from python_migration.unified_api import gojson
from python_migration.unified_api.testkit import ReadOnlyOsFS

_ROOT = Path(__file__).resolve().parents[2]
_BEARER = "Bearer "


def load_api_key() -> str:
    """只读加载 config.json 顶层 api_key；缺失/损坏返回空串（触发 fail-closed）。

    绝不打印或随响应返回，仅用于常量时间比较。读取走 ReadOnlyOsFS，不改生产 config。
    """
    try:
        raw = ReadOnlyOsFS(base=str(_ROOT)).read_bytes("config.json")
    except OSError:
        return ""
    try:
        cfg: Any = gojson.loads(raw)
    except (ValueError, TypeError):
        return ""
    if not isinstance(cfg, dict):
        return ""
    key = cfg.get("api_key")
    return key.strip() if isinstance(key, str) and key.strip() else ""


def auth_keys() -> tuple[str, ...]:
    """生效密钥表：当前仅主密钥 api_key；空串 → 空表（fail-closed）。"""
    key = load_api_key()
    return (key,) if key else ()


def key_fingerprint() -> str:
    """生效主密钥的非明文标识（G7 activity 行 key 维度，Go APIKey.ID 语义平移）。

    sha256 hex 前 16 位（relay key fingerprint fp16hex 同口径）；空密钥 → ""。
    落盘/展示只出指纹，绝不落 api_key 明文（铁律 5）。多密钥面（L6）：生产网关
    经 match_key 命中条目各自的 fingerprint 区分，本函数仍是单主密钥口径。
    """
    key = load_api_key()
    return api_key_fingerprint(key)


def api_key_fingerprint(key: str) -> str:
    """任意密钥的非明文指纹（sha256 hex 前 16 位；空串 → ""）。"""
    if not key:
        return ""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def build_key_table(main_key: str, extras: Any) -> list[dict[str, Any]]:
    """主密钥 + config.api_keys 展开成鉴权密钥表（Go buildAuthKeys 平移）。

    主密钥排第一且 Groups 为空 = 不限分组（「主密钥 = 全权」既有语义逐字保持）；
    分组密钥随后追加。表条目含非明文 fingerprint（G7 维度）。
    两者皆空 → 空表：Go 视作「不鉴权部署」放行；影子服务刻意更严（见文件头），
    withAuth 对空表一律 401 fail-closed。
    """
    table: list[dict[str, Any]] = []
    k = main_key.strip() if isinstance(main_key, str) else ""
    if k:
        table.append({"key": k, "name": "主密钥", "groups": [],
                      "fingerprint": api_key_fingerprint(k)})
    for e in (extras or []):
        if not isinstance(e, dict):
            continue
        ek = e.get("key")
        ek = ek.strip() if isinstance(ek, str) else ""
        if not ek:
            continue  # 配置侧 fail-fast 已拒；此处防御不收空密钥
        table.append({"key": ek,
                      "name": (e.get("name") or "") if isinstance(e.get("name"), str) else "",
                      "groups": list(e.get("groups") or []),
                      "fingerprint": api_key_fingerprint(ek)})
    return table


def match_key(table: list[dict[str, Any]], authz: str) -> dict[str, Any] | None:
    """在密钥表里找出请求所带 Bearer 命中的条目（无则 None）——Go matchAuthKey 平移。

    ★时序（Go 注释平移）：遍历**全部**条目、命中也不提前 break——常量时间比较只
    保证单次不泄漏字节；「命中即 return」会让比较次数与命中位置相关，多密钥下等于
    把「某密钥是否存在、排第几」透出去。故累加式记录。

    返回**副本**（name/groups 深拷贝/fingerprint），不含密钥明文——副本随请求
    流转（req.state），不该与密钥表生命周期耦合、更不该多处携带明文（比 Go 的
    结构体复制更严一档：Go 副本仍带 Key，Python 不带）。
    """
    if not table or not isinstance(authz, str) or not authz.startswith(_BEARER):
        return None
    provided = authz[len(_BEARER):].encode("utf-8")
    hit: dict[str, Any] | None = None
    for entry in table:
        # 不 break：比较次数与命中位置无关。
        if hmac.compare_digest(provided, str(entry.get("key", "")).encode("utf-8")):
            hit = {"name": entry.get("name", ""),
                   "groups": list(entry.get("groups") or []),  # 深拷贝：不共享底层数组
                   "fingerprint": entry.get("fingerprint", "")}
    return hit


def ops_key_allowed(entry: dict[str, Any] | None) -> bool:
    """Go adminKeyAllowed（admin.go:45-50）：nil（不鉴权部署/未经 withAuth）= 不限分组，
    放行；命中条目带分组 → 非运维密钥，拒。"""
    return entry is None or not entry.get("groups")


def ops_gate_response(entry: dict[str, Any] | None) -> JSONResponse | None:
    """withOps 闸（Go admin.go:52-59）：分组密钥 → 403 forbidden（writeOpenAIError 同形）；
    放行返回 None。拒绝**不落审计**（Go 注释：管理操作审计的对象是「运维做了什么」）。"""
    if ops_key_allowed(entry):
        return None
    return JSONResponse(status_code=403, content={"error": {
        "message": "this endpoint requires an unrestricted (non-group) API key",
        "type": "api_error",
        "code": "forbidden",
    }})


def auth_ok(authz: str) -> bool:
    """Bearer 头是否命中生效密钥表；表为空一律 False。

    遍历全表不短路，单次比较用 hmac.compare_digest 消除前缀时序信号。
    """
    keys = auth_keys()
    if not keys or not authz.startswith(_BEARER):
        return False
    provided = authz[len(_BEARER):].encode("utf-8")
    ok = False
    for key in keys:
        # 不 break：比较次数与命中位置无关。
        ok |= hmac.compare_digest(provided, key.encode("utf-8"))
    return bool(ok)


def unauthorized_response() -> JSONResponse:
    """401 响应，body 对齐现网 writeOpenAIError；不含任何 key 片段。"""
    return JSONResponse(status_code=401, content={"error": {
        "message": "missing or invalid API key",
        "type": "api_error",
        "code": "invalid_api_key",
    }})


def shadow_debug_enabled() -> bool:
    """显式 debug 开关才启用内部自检路由；默认关闭。"""
    return os.environ.get("SHADOW_DEBUG", "").strip().lower() in {"1", "on", "true", "yes"}
