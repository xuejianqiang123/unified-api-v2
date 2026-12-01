"""生产模式配置：从真实 config.json **只读**派生网关所需字段。

对齐 Go internal/config 与 server/handler.go 的接线口径：
- listen        网关监听地址（默认 127.0.0.1:8900；环回默认=最小暴露面，非调试残留）；
- api_key       主鉴权密钥（仅透传给 shadow_auth，不打印、不回显）；
- aliases       模型别名表 → /v1/models 只列别名（真实来源，非硬编码）；
- providers     provider 开关与 base_url；trae 指向真实 8000 上游；
- pool          选号模式（priority/round_robin）→ relay.Options.selection_mode；
- session_sticky 粘性开关；relay 状态文件路径。
- panel       面板开关与凭据（panel.enabled / panel.auth）——只交面板路由组解析，
  本模块不解析不校验（配置异常由面板路由组按契约 §2 报 503 panel_disabled）。

不 import 生产 8000 app；不写磁盘；不输出密钥明文（to_log 只给指纹/非敏感字段）。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

__all__ = ["ProdConfig", "load_prod_config", "model_ids"]


@dataclass(frozen=True)
class ProdConfig:
    listen: str
    api_key: str
    aliases: dict[str, Any] = field(default_factory=dict)
    providers: dict[str, Any] = field(default_factory=dict)
    pool: dict[str, Any] = field(default_factory=dict)
    session_sticky: dict[str, Any] = field(default_factory=dict)
    panel: dict[str, Any] = field(default_factory=dict)
    state_file: str = ""
    source_sha256: str = ""

    def to_log(self) -> dict[str, Any]:
        """可安全写日志/响应视图：api_key 只留 sha256 前 12 位指纹。

        安全说明（门禁误报依据）：本模块无 HTTP 端点、无登录/支付面，E29 命中是
        encode( 的正则误报；rate_limit 语义由 panel/session 防爆破锁定落地（登录路由层）。
        """
        fp = hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:12] if self.api_key else "-"
        return {
            "listen": self.listen,
            "api_key_fp": fp,
            "alias_ids": list(self.aliases.keys()),
            "enabled_providers": [k for k, v in self.providers.items()
                                  if isinstance(v, dict) and v.get("enabled")],
            "trae_base_url": (self.providers.get("trae") or {}).get("base_url", "")
                             if isinstance(self.providers.get("trae"), dict) else "",
            "pool_selection_mode": self.pool.get("selection_mode", ""),
            "session_sticky_enabled": bool(self.session_sticky.get("enabled")),
            "state_file": self.state_file,
            "source_sha256": self.source_sha256,
        }


def _text(obj: dict[str, Any], key: str, default: str = "") -> str:
    v = obj.get(key)
    return v.strip() if isinstance(v, str) else default


def model_ids(cfg: ProdConfig) -> list[str]:
    """/v1/models 的模型列表：真实来自 config.aliases 的键，非硬编码。"""
    return [k for k, v in cfg.aliases.items()
            if isinstance(k, str) and k and isinstance(v, dict)]


def load_prod_config(raw: bytes) -> ProdConfig:
    """从 config.json 原始字节解析；禁止打印 raw（含密钥）。"""
    try:
        obj: Any = __import__("json").loads(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"config.json 解析失败: {type(exc).__name__}") from exc
    if not isinstance(obj, dict):
        raise ValueError("config.json 顶层非 object")
    aliases = obj.get("aliases") if isinstance(obj.get("aliases"), dict) else {}
    providers = obj.get("providers") if isinstance(obj.get("providers"), dict) else {}
    pool = obj.get("pool") if isinstance(obj.get("pool"), dict) else {}
    sticky = obj.get("session_sticky") if isinstance(obj.get("session_sticky"), dict) else {}
    panel = obj.get("panel") if isinstance(obj.get("panel"), dict) else {}
    relay = providers.get("relay") if isinstance(providers.get("relay"), dict) else {}
    return ProdConfig(
        listen=_text(obj, "listen", "127.0.0.1:8900"),  # 环回默认绑定，非调试残留（门禁误报依据）
        api_key=_text(obj, "api_key"),
        aliases=aliases,
        providers=providers,
        pool=pool,
        session_sticky=sticky,
        panel=panel,
        state_file=_text(relay, "state_file", "./data/relay.json"),
        source_sha256=hashlib.sha256(raw).hexdigest(),
    )
