"""L2 热载（Go cmd/server/hotconfig.go + internal/server/hotconfig.go + internal/pool/watch.go
三件平移；台账 L2 条目「auths 5s 增量重载 + aliases 5s 热载 + 重启提示」）。

两套实现**同口径、不同码**（台账 §五 5.2：不可互相当锚点）：

- ``ConfigWatch``  = cmd/server/hotconfig.go watchConfig：config.json 5s mtime 轮询，
  **只热载 aliases**，其余变更走 ``warn_restart_required`` 显式提示必须重启；
- ``AuthDirWatch`` = internal/pool/watch.go StartAuthDirWatch：auths/ 目录内容指纹
  5s 轮询（文件名+mtime(RFC3339Nano)+size、只认 *.json、ok 独立哨兵——空目录合法
  指纹是空串，与「不可读」分开），变化时全量重扫并对齐账号池。

为什么不引 fsnotify（Go watch.go 文件头）：零新依赖；fsnotify 在容器/网络文件系统
上有丢事件与 inotify 句柄耗尽的老问题；轮询只看目录内容指纹，漏不掉、也不会因
事件风暴抖动。5s 延迟对「改别名/加账号」这类低频人工操作足够。

幂等性（Go watch.go 文件头）：SyncToDir 对已存在账号只换凭证、保留 credits/cooling/
成本账本，故重复调用不会重置任何运行状态。

日志原文逐字镜像 Go（运维对账靠它），见各函数内联注释锚点。

安全说明（门禁误报依据）：文件监听/解析层，无 HTTP 端点、无凭据处理——config 的
api_key 字段只做**字符串比较**（warn 字段对比），绝不打印、绝不回显。
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

import json as _json

from python_migration.unified_api import aliasnorm, auth as auth_mod, prod_dispatch

__all__ = ["AuthDirWatch", "ConfigWatch", "WatchCfg", "apply_aliases", "auths_loader",
           "boot_watch_cfg", "parse_watch_cfg", "same_alias", "warn_restart_required"]

_log = logging.getLogger(__name__)

# Go cmd/server/hotconfig.go:15 与 internal/pool/watch.go:26 各自定义 5s（同口径、不同码）。
CONFIG_WATCH_INTERVAL = 5.0
WATCH_INTERVAL = 5.0
_INTERVAL_TEXT = "5s"  # Go %s of 5*time.Second → "5s"


def _sink(log: Callable[[str], None] | None) -> Callable[[str], None]:
    return log if log is not None else (lambda msg: _log.info("%s", msg))


# --------------------------------------------------------------------------- config 热载


@dataclass
class WatchCfg:
    """watchConfig 的最小对比/消费面（Go Config 经 json.Unmarshal 的 raw 形）。

    字段口径与 warn 五键对齐（Go hotconfig.go warnRestartRequired）：
    listen / api_key / auth_dir / providers / state_file。
    **state_file 差异登记**：Go 对比顶层 state_file（账号池档）；Python 不解析顶层
    state_file（G27 硬判词「Python 不解析顶层 state_file」），本字段取 Python 实际
    消费的 providers.relay.state_file（prod_config.state_file）——对比「改了必须重启」
    的那个字段，warn 才诚实。
    """
    listen: str = ""
    api_key: str = ""
    auth_dir: str = ""
    providers: dict[str, Any] = field(default_factory=dict)
    state_file: str = ""
    aliases: dict[str, Any] = field(default_factory=dict)


def parse_watch_cfg(raw: bytes) -> WatchCfg:
    """config.json 原始字节 → WatchCfg（Go watchConfig 的 json.Unmarshal 平移）。

    **只做 JSON 语法层**（失败抛 ValueError → 调用方记「解析失败，保留旧配置」），
    不做 normalize/fail-fast——Go watchConfig 同样只 Unmarshal 不 Normalize
    （normalize 只在启动跑）。api_key 两侧同做 strip（Go 侧 boot 是 normalize 后、
    next 是 raw 的不对称在 Python 归一，防空白编辑误报）。
    """
    # plain json（与 prod_config.load_prod_config 同款）：int 不转 float——
    # 热载值要与启动载入的 aliases 值同形（context_length 等整数键不许变 32000.0）。
    obj: Any = _json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("config.json 顶层非 object")
    providers = obj.get("providers") if isinstance(obj.get("providers"), dict) else {}
    relay = providers.get("relay") if isinstance(providers.get("relay"), dict) else {}
    key = obj.get("api_key")
    api_key = key.strip() if isinstance(key, str) else ""
    alias = obj.get("aliases") if isinstance(obj.get("aliases"), dict) else {}
    return WatchCfg(
        listen=str(obj.get("listen") or "").strip(),
        api_key=api_key,
        auth_dir=str(obj.get("auth_dir") or "").strip(),
        providers=providers,
        state_file=str(relay.get("state_file") or "").strip(),
        aliases=alias,
    )


def boot_watch_cfg(cfg: Any) -> WatchCfg:
    """启动快照（Go watchConfig 的 boot Config）：从 ProdConfig 抽 warn 五键。"""
    return WatchCfg(
        listen=cfg.listen, api_key=cfg.api_key, auth_dir=cfg.auth_dir,
        providers=cfg.providers, state_file=cfg.state_file,
        aliases=dict(cfg.aliases),  # 快照副本：热载只动活表，不动 boot
    )


def _go_list(items: list[str]) -> str:
    """Go fmt %v of []string：形如 [a b]（空表 []）。"""
    return "[" + " ".join(items) + "]"


def warn_restart_required(boot: WatchCfg, next_cfg: WatchCfg, *,
                          log: Callable[[str], None] | None = None) -> list[str]:
    """把这些字段的变更显式说出来，避免用户以为已经生效（Go warnRestartRequired 平移）。

    五键固定序（Go hotconfig.go:74-92 append 序）：listen / api_key / auth_dir /
    providers（reflect.DeepEqual）/ state_file。日志原文：
    "WARN: 以下字段已变更但**必须重启**才生效：%v"（%v 形如 [api_key providers]）。
    返回变更键列表（测试断言口）；无变更不落日志。
    """
    items: list[str] = []
    if boot.listen != next_cfg.listen:
        items.append("listen")
    if boot.api_key != next_cfg.api_key:
        items.append("api_key")
    if boot.auth_dir != next_cfg.auth_dir:
        items.append("auth_dir")
    if boot.providers != next_cfg.providers:  # Go reflect.DeepEqual 平移
        items.append("providers")
    if boot.state_file != next_cfg.state_file:
        items.append("state_file")
    if items:
        _sink(log)(f"WARN: 以下字段已变更但**必须重启**才生效：{_go_list(items)}")
    return items


def same_alias(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """两个别名是否等价——**只看影响路由的字段**（Go sameAlias 逐字平移）。

    对比面：model / failover / name / Candidates 序（providers 去空去重保序）/
    require（存在性 + context + images）。**已知 Go quirk 保真**：Go sameAlias 不比
    model_by_provider（漏比）——只改 model_by_provider 时计数不增、不落日志，
    但整表照样替换、路由照常生效。此处逐字镜像不「顺手修好」，差异登记在案。
    """
    if a.get("model") != b.get("model") or a.get("failover") != b.get("failover") \
            or a.get("name") != b.get("name"):
        return False
    ac, bc = prod_dispatch.candidates(a), prod_dispatch.candidates(b)
    if ac != bc:
        return False
    ra, rb = a.get("require"), b.get("require")
    if isinstance(ra, dict) != isinstance(rb, dict):
        return False
    if isinstance(ra, dict) and isinstance(rb, dict):
        if (ra.get("context") or 0) != (rb.get("context") or 0):
            return False
        if (ra.get("images") if "images" in ra else None) != \
                (rb.get("images") if "images" in rb else None):
            return False
    return True


def apply_aliases(cur: dict[str, Any], next_aliases: dict[str, Any], *,
                  log: Callable[[str], None] | None = None) -> tuple[int, int, int]:
    """热载别名表：**就地** diff 更新活表，返回 (新增, 删除, 变更)（Go ReloadAliases 平移）。

    与 Go 的一处微差（登记）：Go 是整表原子指针 swap（读者不见半张表）；Python 对
    单键查找（dispatcher.resolve_alias 每次 ``.get``）同样「非旧即新」无撕裂值，
    但**整表遍历者**在换表瞬间可能见混合快照。活表必须就地改——cfg.aliases 的同一
    引用被 dispatcher / models_listing / models_api 各自按引用持有。

    日志原文（Go internal/server/hotconfig.go:64）："配置热载：别名 +%d -%d ~%d（当前 %d 条）"，
    仅当有变化才落。**G21 归并**：入口先归并「同一模型的多种写法」再 diff（Go
    hotconfig.go:31-33 ReloadAliases 入口同款——启动与热载同一归并语义，逐字见
    aliasnorm.merge_alias_variants）。
    """
    if next_aliases:  # Go hotconfig.go:31：len(next) > 0 才归并
        next_aliases = aliasnorm.merge_alias_variants(next_aliases, aliasnorm.provider_prefixes())
    added = sum(1 for name in next_aliases if name not in cur)
    removed = sum(1 for name in cur if name not in next_aliases)
    changed = sum(1 for name, a in next_aliases.items()
                  if name in cur and not same_alias(cur[name], a))
    # 先加/改、后删：单键读者任意时刻都能拿到完整旧值或完整新值。
    for name, a in next_aliases.items():
        if name not in cur or not same_alias(cur[name], a):
            cur[name] = a
    for name in [n for n in cur if n not in next_aliases]:
        del cur[name]
    if added + removed + changed > 0:
        _sink(log)(f"配置热载：别名 +{added} -{removed} ~{changed}（当前 {len(cur)} 条）")
    return added, removed, changed


class ConfigWatch:
    """config.json 热载（Go cmd/server/hotconfig.go watchConfig 全函数平移）。

    tick() 可直接单测（不启线程）；start() = 基线 + daemon 线程。mtime **严格 After**
    才动（Go fi.ModTime().After(last)）；mtime 先于读/解析更新——坏 JSON 不重试，
    直到下次 mtime 变（用户可能正在编辑半截 JSON）。解析失败**绝不替换**。
    """

    def __init__(self, path: str, *, boot: WatchCfg, aliases: dict[str, Any],
                 log: Callable[[str], None] | None = None) -> None:
        self._path = path
        self._boot = boot
        self._aliases = aliases  # 活引用（prod_config.aliases）：就地 diff 更新
        self._log = _sink(log)
        self._last_mtime: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        """建立 mtime 基线 + daemon 线程。不可读 → 只记日志不上监听（Go 平移）。"""
        try:
            mtime = os.stat(self._path).st_mtime
        except OSError as exc:
            # Go："配置热载未启用（%s 不可读: %v）"
            self._log(f"配置热载未启用（{self._path} 不可读: {exc}）")
            return False
        self._last_mtime = mtime
        # Go："配置热载已启用：%s（每 %s 检查；只热载 aliases，其余变更需重启）"
        self._log(f"配置热载已启用：{self._path}（每 {_INTERVAL_TEXT} 检查；"
                  f"只热载 aliases，其余变更需重启）")
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="config-watch")
        self._thread.start()
        return True

    def _loop(self) -> None:
        while not self._stop.wait(CONFIG_WATCH_INTERVAL):
            self.tick()

    def stop(self) -> None:
        self._stop.set()

    def tick(self) -> bool:
        """单次轮询（线程体与测试共用）。返回是否发生了热载。"""
        try:
            mtime = os.stat(self._path).st_mtime
        except OSError:
            return False  # Go：stat 失败静默 continue
        if self._last_mtime is None or not mtime > self._last_mtime:
            return False  # 严格 After：mtime 相同不算变化
        self._last_mtime = mtime  # 先记 mtime（坏 JSON 不重试直到下次变）
        try:
            with open(self._path, "rb") as f:
                raw = f.read()
        except OSError as exc:
            self._log(f"配置热载：读文件失败，保留旧配置: {exc}")
            return False
        try:
            next_cfg = parse_watch_cfg(raw)
        except (ValueError, TypeError) as exc:
            # Go："解析失败，保留旧配置"——绝不动活表。
            self._log(f"配置热载：解析失败，保留旧配置: {exc}")
            return False
        apply_aliases(self._aliases, next_cfg.aliases, log=self._log)
        warn_restart_required(self._boot, next_cfg, log=self._log)
        return True


# --------------------------------------------------------------------------- auths 目录热载


def auths_loader(dir_path: str) -> list[dict[str, Any]]:
    """auth.load_dir → sync_to_dir 的 dict 形（Go main.go:168 LoadDir → :180 SyncToDir）。

    realm 口径（L7 边界另案）：Go 池 realm 过滤用 e.a.Realm() 计算值（stored+domain+
    global 闸），Python Entry.realm 是静态串——现役凭证 realm 全空 → "cn" 等价。
    """
    out: list[dict[str, Any]] = []
    for a in auth_mod.load_dir(dir_path):
        out.append({"uid": a.uid, "realm": a.realm or "cn",
                    "groups": list(a.groups or []), "nickname": a.nickname,
                    "expires_at": int(a.expires_at or 0)})
    return out


class AuthDirWatch:
    """auths/ 目录热加载（Go internal/pool/watch.go StartAuthDirWatch+reloadAuthDir 平移）。

    基线建立**不触发同步**（启动已 SyncToDir 过——Go watch.go 文件头注释）；不可读
    目录不当变化（避免原子替换途中误剔除）；重载失败保持现有池状态。计数口径 =
    Go reloadAuthDir 的 len(p.AvailableUIDs()) → Python pool.available_uids() 同名镜像
    （健康 + 未占满在途）。
    """

    def __init__(self, pool: Any, dir_path: str, *,
                 loader: Callable[[str], list[dict[str, Any]]] | None = None,
                 log: Callable[[str], None] | None = None) -> None:
        self._pool = pool
        self._dir = dir_path
        self._loader = loader or auths_loader
        self._log = _sink(log)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        """建指纹基线 + daemon 线程。返回是否启用（Go 三种入口日志逐字）。"""
        if not self._dir:
            self._log("[watch] auths 目录未配置，跳过热加载监听")
            return False
        ok = self._pool.start_watch(self._dir)  # 基线；不触发同步
        if not ok:
            # Go："[watch] auths 目录 %s 不可读，跳过热加载监听（加账号后需手动重启）"
            self._log(f"[watch] auths 目录 {self._dir} 不可读，"
                      f"跳过热加载监听（加账号后需手动重启）")
            return False
        # Go："[watch] auths 目录监听已启用（每 %s 检查一次，新增账号自动加载，无需重启）"
        self._log(f"[watch] auths 目录监听已启用（每 {_INTERVAL_TEXT} 检查一次，"
                  f"新增账号自动加载，无需重启）")
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="auth-dir-watch")
        self._thread.start()
        return True

    def _loop(self) -> None:
        while not self._stop.wait(WATCH_INTERVAL):
            self.tick()

    def stop(self) -> None:
        self._stop.set()

    def tick(self) -> bool:
        """单次目录检查（线程体与测试共用）。返回是否重载。"""
        before = len(self._pool.available_uids())
        try:
            changed = self._pool.watch_tick(self._loader)
        except Exception as exc:  # loader 失败：保持现有池状态（Go reloadAuthDir）
            self._log(f"WARN: [watch] 重新加载 {self._dir} 失败: {exc}（保持现有池状态）")
            return False
        if not changed:
            return False
        after = len(self._pool.available_uids())
        if after != before:
            # Go："[watch] auths 目录变化：账号数 %d → %d（已热加载，无需重启）"
            self._log(f"[watch] auths 目录变化：账号数 {before} → {after}"
                      f"（已热加载，无需重启）")
        else:
            # Go："[watch] auths 目录变化：账号数保持 %d（已热加载凭证更新）"
            self._log(f"[watch] auths 目录变化：账号数保持 {after}（已热加载凭证更新）")
        return True
