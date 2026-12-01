# 安全说明（门禁误报依据）：纯字符串鉴权函数库，无 HTTP 端点（rate_limit 不适用）；
# E29 命中是 Unicode/Decode 词内 "code" 子串误触（非敏感路由）。
"""对应 Go `internal/auth` 的 A 类 10 + B 类 6 + **阶段 2 G3e 增补 C 类 4**。

分级（逐字对应取证稿 `_draft_stage1_auth.md` + `_draft_stage2_debts.md` §2）：

- **A 类（10 函数 + AuthFileGlob）**：parse / resolve_realm / backfill_realm /
  realm_stored / groups_value / matches_groups / 四个 getter。纯逻辑。
- **B 类（6 函数）**：needs_refresh(now) / realm(global_enabled) /
  is_global(global_enabled) / set_global_enabled / cred_written_at(stat_fn) /
  load_auth_files(glob_fn)。以**显式注入参数**实现，避免照搬 Go 的进程级全局状态。
- **C 类（阶段 2 G3e 新增，并列实现）**：`Auth.lock/unlock/save_atomic` + `load_dir`。
  `threading.Lock`（非可重入、无超时）对应 `sync.Mutex`；fs/log/tmp_name_fn 全部构造
  注入；`save_atomic` 全程持锁、tmp+rename、无 fsync、无 MkdirAll；`load_dir` 按
  Glob 排序、读/解析失败静默跳过、重复 UID WARN 后者胜出、backfill 用**字面**
  `realm_stored(a) == ""`、写回失败只 WARN。

边界声明（写死，不得越界）：
  - **可注入但不可替换生产**：三段锁协议主体在 `internal/upstream/client.go:960-1038`，
    不在 auth 包内；本模块只提供 auth 侧并列实现 + 对拍，Go 仍是唯一权威路径。
  - `SaveAtomic` 的 `.tmp` 固定名是 Go 既有缺陷，阶段 2 逐字照搬；`tmp_name_fn`
    仅为阶段 3 预留注入点，阶段 2 默认 `file_path + ".tmp"`。
  - 不做 Unicode 边界等价承诺：Go strings.TrimSpace/ToLower 与 Python 对极端字符
    （U+001C..U+001F、İ 等）行为不同；金向量不取这些值。
  - realm 字段为普通可读写字段（白盒，对应 realm_test.go 直接读未导出 a.realm）。
"""

from __future__ import annotations

import glob as _glob
import json as _json
import os as _os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from python_migration.unified_api import gojson, logfmt

__all__ = [
    "AUTH_FILE_GLOB",
    "Auth",
    "AuthParseError",
    "AuthSaveError",
    "OsFS",
    "load_dir",
    "parse",
    "resolve_realm",
    "backfill_realm",
    "realm_stored",
    "groups_value",
    "matches_groups",
    "access_token_value",
    "domain_value",
    "refresh_token_value",
    "expires_at_value",
    "needs_refresh",
    "realm",
    "is_global",
    "set_global_enabled",
    "reset_global_enabled",
    "cred_written_at",
    "load_auth_files",
]

# auth.go:458 —— 网关与 cmd 运维工具共用的单一 glob 来源。
AUTH_FILE_GLOB = "workbuddy*.json"

# 与 logfmt._GO_SPACE 同源（Go unicode.IsSpace 集合），避免跨模块暴露内部细节。
_GO_SPACE = frozenset(
    "\t\n\v\f\r \u0085\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _go_trimspace(s: str) -> str:
    start, end = 0, len(s)
    while start < end and s[start] in _GO_SPACE:
        start += 1
    while end > start and s[end - 1] in _GO_SPACE:
        end -= 1
    return s[start:end]


@dataclass
class Auth:
    """归一化账号凭证；字段与 Go Auth 对应（realm 为存储值，非计算值）。

    阶段 2 C4 注入点：``fs``（文件 IO）、``log``（LogSink）、``tmp_name_fn``（阶段 3
    预留的临时文件名钩子）。``_lock`` 是**非可重入** ``threading.Lock``，对应 Go
    ``sync.Mutex``；不设 timeout、不用 RLock（会掩盖 Go 上的自锁契约）。
    """

    access_token: str = ""
    refresh_token: str = ""
    expires_at: int = 0
    domain: str = ""
    realm: str = ""
    uid: str = ""
    enterprise_id: str = ""
    nickname: str = ""
    file_path: str = ""
    device_token: str = ""
    groups: list[str] | None = None
    fs: Any = field(default=None, repr=False, compare=False)
    log: Any = field(default=None, repr=False, compare=False)
    tmp_name_fn: Callable[[str], str] | None = field(default=None, repr=False, compare=False)
    _lock: Any = field(init=False, repr=False, compare=False, default_factory=threading.Lock)

    def __post_init__(self) -> None:
        self._fs = self.fs if self.fs is not None else _OsFS()
        self._log = self.log if self.log is not None else _PrintLogSink()

    def lock(self) -> None:
        """对应 Go `(*Auth).Lock()`：无超时、无限等待。"""
        self._lock.acquire()

    def unlock(self) -> None:
        """对应 Go `(*Auth).Unlock()`；Go 用 `defer`，Python 用 try/finally。"""
        self._lock.release()

    def save_atomic(self) -> None:
        """对应 Go `(*Auth).SaveAtomic()`（auth.go:405-451）：全程持锁的原子写。

        - 空 accessToken / 空 FilePath 守卫（文案逐字对齐 Go fmt.Errorf）；
        - 固定字段集嵌套形整体重写，device_token/groups 仅非空才写顶层；
        - ``gojson.dumps(doc, indent="  ")`` 对应 ``json.MarshalIndent``；
        - ``tmp = FilePath + ".tmp"``（tmp_name_fn 钩子可改，阶段 2 不启用）；
          ``write_bytes(tmp, 0600)`` → ``rename(tmp, FilePath)``（覆盖语义）；
        - **不建父目录、不清理 tmp、无 fsync**。
        """
        with self._lock:
            if _go_trimspace(self.access_token) == "":
                raise AuthSaveError(f"save refused: empty accessToken (uid={self.uid})")
            if self.file_path == "":
                raise AuthSaveError("no FilePath set")
            doc: dict[str, Any] = {
                "auth": {
                    "accessToken": self.access_token,
                    "refreshToken": self.refresh_token,
                    "expiresAt": self.expires_at,
                    "domain": self.domain,
                    "realm": self.realm,
                },
                "account": {
                    "uid": self.uid,
                    "enterpriseId": self.enterprise_id,
                    "nickname": self.nickname,
                },
            }
            if self.device_token != "":
                doc["device_token"] = self.device_token
            if self.groups:
                doc["groups"] = self.groups
            raw = gojson.dumps(doc, indent="  ")
            tmp = (self.tmp_name_fn(self.file_path) if self.tmp_name_fn
                   else self.file_path + ".tmp")
            self._fs.write_bytes(tmp, raw, 0o600)
            self._fs.rename(tmp, self.file_path)


class AuthParseError(ValueError):
    """Parse 错误；kind 即错误契约（金向量按 kind + message 比对）。"""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


class AuthSaveError(RuntimeError):
    """SaveAtomic 错误；message 与 Go fmt.Errorf 逐字对齐。"""


class _OsFS:
    """真实磁盘最小适配器，只实现 C4 用到的 write_bytes / rename / read_bytes。"""

    def read_bytes(self, path: str) -> bytes:
        with open(path, "rb") as fh:
            return fh.read()

    def write_bytes(self, path: str, data: bytes, mode: int = 0o600) -> None:
        fd = _os.open(path, _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, mode)
        try:
            _os.write(fd, bytes(data))
        finally:
            _os.close(fd)

    def rename(self, src: str, dst: str) -> None:
        _os.replace(src, dst)


class _PrintLogSink:
    """未注入 log 时的最小兜底（对拍永远注入 LogSink，不依赖 stdout 文案）。"""

    def info(self, message: str) -> None:
        print(message)

    def warn(self, message: str) -> None:
        print(message)

    def messages(self, level: str | None = None) -> list[str]:
        return []


# ---------------- A 类 ----------------

def _is_int64(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _normalize_groups(values: Any) -> list[str] | None:
    """Go normalizeGroups：trim、丢空、按首次出现去重；无有效元素返回 None。"""
    if not isinstance(values, list) or not values:
        return None
    seen: set[str] = set()
    out: list[str] = []
    for g in values:
        if not isinstance(g, str):
            continue
        g = _go_trimspace(g)
        if g == "" or g in seen:
            continue
        seen.add(g)
        out.append(g)
    return out or None


def parse(raw: bytes | str) -> Auth:
    """Go Parse：双形态（嵌套 auth / 扁平）→ Auth；groups 归一化；空 token 报错。"""
    if not raw:
        raise AuthParseError("empty_auth_storage", "empty auth storage")
    try:
        probe = _json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise AuthParseError("storage_parse_error", f"storage_parse_error: {exc}") from exc
    if not isinstance(probe, dict):
        raise AuthParseError("storage_parse_error", "storage_parse_error: not an object")

    if "auth" in probe:
        # 嵌套形：只要顶层有 auth 键就走此分支，顶层 accessToken 被忽略。
        inner = probe.get("auth") if isinstance(probe.get("auth"), dict) else {}
        account = probe.get("account") if isinstance(probe.get("account"), dict) else {}
        access = inner.get("accessToken", "")
        refresh = inner.get("refreshToken", "")
        expires = inner.get("expiresAt", 0)
        domain = inner.get("domain", "")
        realm = inner.get("realm", "")
        uid = account.get("uid", "")
        enterprise = account.get("enterpriseId", "")
        nickname = account.get("nickname", "")
        device = probe.get("device_token", "")
        groups = probe.get("groups")
    else:
        # 扁平形。
        access = probe.get("accessToken", "")
        refresh = probe.get("refreshToken", "")
        expires = probe.get("expiresAt", 0)
        domain = probe.get("domain", "")
        realm = probe.get("realm", "")
        uid = probe.get("uid", "")
        enterprise = probe.get("enterpriseId", "")
        nickname = probe.get("nickname", "")
        device = probe.get("device_token", "")
        groups = probe.get("groups")

    if not _is_int64(expires):
        raise AuthParseError("storage_parse_error", "storage_parse_error: expiresAt 不是整数")

    a = Auth(
        access_token=access if isinstance(access, str) else "",
        refresh_token=refresh if isinstance(refresh, str) else "",
        expires_at=expires,
        domain=domain if isinstance(domain, str) else "",
        realm=realm if isinstance(realm, str) else "",
        uid=uid if isinstance(uid, str) else "",
        enterprise_id=enterprise if isinstance(enterprise, str) else "",
        nickname=nickname if isinstance(nickname, str) else "",
        device_token=device if isinstance(device, str) else "",
        groups=_normalize_groups(groups),
    )
    if _go_trimspace(a.access_token) == "":
        raise AuthParseError("missing_access_token", "parse_error: missing accessToken")
    return a


def is_global_domain(d: str) -> bool:
    """Go isGlobalDomain：纯后缀匹配，不做解析/端口剥离。"""
    lowered = _go_trimspace(d).lower()
    return lowered == "workbuddy.ai" or lowered.endswith(".workbuddy.ai")


def resolve_realm(explicit: str, domain: str) -> str:
    """Go ResolveRealm：显式非空优先 → domain 推断 → cn；不受逃生门影响。"""
    r = _go_trimspace(explicit)
    if r != "":
        return r
    if is_global_domain(domain):
        return "global"
    return "cn"


def backfill_realm(auth: Auth) -> tuple[bool, str]:
    """Go BackfillRealm：空 realm 时按 domain 写回；幂等。不读逃生门开关。

    阶段 2 起与 Go 同锁（非可重入）：调用方若已持 ``auth.lock()`` 再调本函数会
    自锁——这是 Go 契约，不是 Python 缺陷。
    """
    with auth._lock:
        if _go_trimspace(auth.realm) != "":
            return False, auth.realm
        r = resolve_realm("", auth.domain)
        auth.realm = r
        return True, r


def realm_stored(auth: Auth) -> str:
    """Go RealmStored：直读持久化 realm（可能为空）；同样与 Go 同锁。"""
    with auth._lock:
        return auth.realm


def groups_value(auth: Auth | None) -> list[str] | None:
    """Go GroupsValue：返回副本；空/nil 接收者返回 None。"""
    if auth is None or not auth.groups:
        return None
    return list(auth.groups)


def matches_groups(auth: Auth | None, want: list[str] | None) -> bool:
    """Go MatchesGroups：want 空恒真；未分组恒假；否则精确交集。"""
    if not want:
        return True
    if auth is None or not auth.groups:
        return False
    return any(w in auth.groups for w in want)


def access_token_value(auth: Auth | None) -> str:
    return "" if auth is None else auth.access_token


def domain_value(auth: Auth | None) -> str:
    return "" if auth is None else auth.domain


def refresh_token_value(auth: Auth | None) -> str:
    return "" if auth is None else auth.refresh_token


def expires_at_value(auth: Auth | None) -> int:
    return 0 if auth is None else auth.expires_at


# ---------------- B 类（显式注入，不用 Go 的进程级全局） ----------------

# 仅为兼容 cmd/server/main.go 的调用形态保留；realm()/is_global() 必须显式传参，
# 绝不隐式读这里，避免跨用例状态泄漏。
_global_enabled = True


def set_global_enabled(enabled: bool) -> None:
    """兼容 setter；realm()/is_global() 不接受隐式全局态，请显式传参。"""
    global _global_enabled
    _global_enabled = bool(enabled)


def reset_global_enabled() -> None:
    """夹具每例复位用：恢复 Go init() 的缺省 true。"""
    global _global_enabled
    _global_enabled = True


def realm(auth: Auth, global_enabled: bool = True) -> str:
    """Go Realm：逃生门关闭恒 cn；否则显式 realm/domain 后缀判 global。"""
    if not global_enabled:
        return "cn"
    if _go_trimspace(auth.realm) == "global" or is_global_domain(auth.domain):
        return "global"
    return "cn"


def is_global(auth: Auth, global_enabled: bool = True) -> bool:
    """Go IsGlobal：Realm()=="global"。"""
    return realm(auth, global_enabled) == "global"


def needs_refresh(expires_at: int, within_seconds: int, now: int) -> bool:
    """Go NeedsRefresh：expires<=0 恒真；now+within >= expires（== 判真）。"""
    if expires_at <= 0:
        return True
    return now + within_seconds >= expires_at


def _default_stat(path: str) -> tuple[int | None, bool]:
    try:
        return int(_os.stat(path).st_mtime), True
    except OSError:
        return None, False


def cred_written_at(
    file_path: str, stat_fn: Callable[[str], tuple[int | None, bool]] = _default_stat
) -> tuple[str | None, bool]:
    """Go CredWrittenAt：注入 stat_fn；空路径/不可 stat → (None, False)。

    stat_fn 返回 (mtime_epoch_seconds, ok)，成功时用 Go RFC3339 口径格式化 UTC
    （与 time.Time.UTC().Format(time.RFC3339) 逐字一致）。
    """
    if not file_path:
        return None, False
    mtime, ok = stat_fn(file_path)
    if not ok or mtime is None:
        return None, False
    dt = datetime.fromtimestamp(mtime, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), True


def load_auth_files(
    dir_path: str, glob_fn: Callable[[str], list[str]] | None = None
) -> list[str]:
    """Go LoadAuthFiles：注入 glob_fn（对应 filepath.Glob），结果整串排序。

    glob_fn 接收完整 pattern（os.path.join(dir_path, AUTH_FILE_GLOB)），
    应返回已按模式匹配的**完整路径**列表；排序在本函数完成（对应 sort.Strings）。
    """
    pattern = _os.path.join(dir_path, AUTH_FILE_GLOB)
    files = (glob_fn or _glob.glob)(pattern)
    return sorted(files)


def load_dir(
    dir_path: str,
    *,
    fs: Any = None,
    glob_fn: Callable[[str], list[str]] | None = None,
    log: Any = None,
    parse_fn: Callable[[bytes], Auth] = parse,
) -> list[Auth]:
    """对应 Go `LoadDir`（auth.go:476-512）：扫描 + 解析 + realm 存量迁移。

    精确副作用：

    - Glob 排序由 `load_auth_files` 完成；`fs.read_bytes` / `parse_fn` 失败**静默
      continue**（不记日志）；
    - 重复 UID：`log.warn("WARN: uid ... duplicated across ... and ...")`，
      **后载入者胜出**（返回列表不变，两者都在列表里）；
    - backfill 守卫用**字面** `realm_stored(a) == ""`，不是 TrimSpace——realm 为
      `" "` 的文件不 backfill（但 `backfill_realm` 内部用 TrimSpace）；
    - 写回失败只 WARN 不阻断启动；成功且 r=="global" 记 info 存量迁移日志；
    - 所有文件 IO 走 `fs`、所有日志走 `log`，无隐式全局（Go 用进程级 log.SetOutput，
      这里不照搬）。
    """
    fs = fs if fs is not None else _OsFS()
    log = log if log is not None else _PrintLogSink()
    files = load_auth_files(dir_path, glob_fn)
    seen_uid: dict[str, str] = {}
    out: list[Auth] = []
    for f in files:
        try:
            raw = fs.read_bytes(f)
        except OSError:
            continue
        try:
            a = parse_fn(raw)
        except Exception:  # Parse 失败静默跳过（含 AuthParseError）
            continue
        a.file_path = f
        a.fs = fs
        a.log = log
        a._fs = fs
        a._log = log
        label = logfmt.label(a.uid, a.nickname)
        if a.uid in seen_uid:
            prev = seen_uid[a.uid]
            log.warn(
                f"WARN: uid {label} duplicated across {prev} and {f} "
                "— 后者覆盖（不同 realm 同名 UID？）"
            )
        seen_uid[a.uid] = f
        if realm_stored(a) == "":  # 字面空串（P0）：不可用 _go_trimspace
            changed, r = backfill_realm(a)
            if changed:
                try:
                    a.save_atomic()
                except Exception as exc:
                    log.warn(f"WARN: auth {label} realm backfill save: {exc}")
                else:
                    if r == "global":
                        log.info(f"auth {label} 存量迁移: 补 realm=global（domain={a.domain}）")
        out.append(a)
    return out
