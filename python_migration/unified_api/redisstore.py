"""对应 Go `internal/redisstore` 的 A 岛并列实现（阶段 2 G3d）。

边界声明（写死，不得越界）：

- **只迁** `Store` 协议、`Noop` 六种空实现、`normalize_url` / `bind_key` 纯函数与常量。
- **不迁** 真 Upstash 网络实现（`redis.Client` / TLS / SCAN 分批）、`New` 的 `Ping`
  降级路径、`goWrite` / `Close` 的 sem/done/wg 调度语义——这些依赖 goroutine 与
  真实 Redis 连接池，阶段 2 不做确定性对拍（见 docs/_draft_stage2_data_pkgs.md §3）。
- 并列实现 + 对拍证明；不接生产流量，Go 仍是唯一权威路径。

逐字对应 Go `redisstore.go`：

- `bind_prefix = "wb2api:bind:"`，`state_key = "wb2api:state"`，`read_timeout = 3s`；
- `key_ttl = 7 * 24h`（Redis 侧兜底 TTL，毫秒/秒换算见常量）；
- `normalize_url`：len>=8 且前缀 `rediss:/` 或 `redis:/` 原样返回；否则剥第一个
  `://` 前缀取 host，拼 `rediss://default:<token>@<host>:6379`。
  **注意**：Go 不剥 host 之后的路径（测试 `TestNormalizeURLStripsTrailingPath`
  实际并未带路径），端口恒为 6379。
- `Noop.load_binds()` 返回 `None`（Go nil map），`load_state()` 返回 `(None, False)`。
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

__all__ = [
    "Store", "Noop", "normalize_url", "bind_key",
    "BIND_PREFIX", "STATE_KEY", "READ_TIMEOUT_SECONDS", "KEY_TTL_SECONDS",
    "WRITE_CONCURRENCY_LIMIT",
]

BIND_PREFIX = "wb2api:bind:"
STATE_KEY = "wb2api:state"
READ_TIMEOUT_SECONDS = 3.0
KEY_TTL_SECONDS = 7 * 24 * 3600
WRITE_CONCURRENCY_LIMIT = 8


@runtime_checkable
class Store(Protocol):
    """对应 Go `redisstore.Store`，6 方法；上下文由实现内部构造。"""

    def set_bind(self, key: str, uid: str, ttl: float) -> None:
        """异步镜像粘性绑定（key→uid），ttl 单位秒；不接真网络。"""
        ...

    def del_bind(self, key: str) -> None:
        """异步删除粘性绑定。"""
        ...

    def load_binds(self) -> dict[str, str] | None:
        """启动同步全量读；Go Noop 返回 nil map。"""
        ...

    def save_state(self, data: bytes) -> None:
        """异步写池状态 JSON 快照。"""
        ...

    def load_state(self) -> tuple[bytes | None, bool]:
        """启动同步读；未命中返回 (None, False)。"""
        ...

    def close(self) -> None:
        """关停并排空已提交写；Noop 为空操作。"""
        ...


class Noop:
    """纯内存降级：全空实现（生产默认路径）。"""

    def set_bind(self, key: str, uid: str, ttl: float) -> None:
        pass

    def del_bind(self, key: str) -> None:
        pass

    def load_binds(self) -> None:
        return None

    def save_state(self, data: bytes) -> None:
        pass

    def load_state(self) -> tuple[None, bool]:
        return None, False

    def close(self) -> None:
        return None


def normalize_url(url: str, token: str) -> str:
    """对应 Go `normalizeURL(url, token)`（redisstore.go:93-102）。"""
    if len(url) >= 8 and (url[:8] == "rediss:/" or url[:7] == "redis:/"):
        return url
    host = url
    i = host.find("://")
    if i >= 0:
        host = host[i + 3:]
    return "rediss://default:" + token + "@" + host + ":6379"


def bind_key(key: str) -> str:
    """对应 Go `bindKey`（redisstore.go:195）。"""
    return BIND_PREFIX + key
