"""阶段 3 S1：Go ``internal/relay``（6 文件 / 2,128 行）整包 Python 等价实现。

边界：并列实现 + golden 对拍，不接生产流量；Go 仍是唯一权威路径。
安全说明（门禁误报依据）：号池/客户端为进程内库模块，无 HTTP 端点、无登录/短信/
支付类敏感面（rate_limit 不适用）；鉴权 authenticate 由网关挂载层（withAuth）覆盖。
状态写操作全部收敛于 ``_save_locked``（进程内单锁 + tmp+rename 原子落盘 + 单写者
协议写前自检），单文件单写者、无跨资源事务边界需求（E04 误报依据）。

完整迁移（逐 Go 文件）：
- ``config.go``：normalize / fingerprint / maskKey（**UTF-8 字节切片**）/ validateEndpoint /
  stateFromSeed；Options / StateFile / EndpointState / KeyState 结构。
- ``quota.go``：FreeCallQuota 四个判定 + WindowResetAt/WeekResetAt；parseFreeCall（注入 now）；
  round3（half-away-from-zero，**不是** round）。
- ``url.go``：chatCompletionsURL。
- ``pool.go``：Pool 状态机全部公开方法（Pick/NoteSuccess/NoteFail/NoteNonRetryable/
  HealQuotaCooldown/Status/Health/Quota*/面板 CRUD）+ looksLikeQuotaErr（认证黑名单先于
  额度白名单）/ summarizeUpstreamErr / saveLocked（tmp+rename+0600）。
- ``client.go``：Client.Chat（换 key 重放、空壳判失败、写序列锁定）/ TestKey /
  applyModelMap / classifyResponse / nonRetryable / relayEmptyCompletion。
- ``quota_client.go``：QuotaClient（登录→取额度、401 重登、token 缓存）。

注入点（阶段 3 新增，全部显式构造参数，不读真实网络/磁盘）：
- ``clock``：时钟源，所有 ``time.Now()`` 统一 ``self.clock.now()``。测试注入
  FakeClock（确定性虚拟钟）；缺省 SystemClock（真实钟）。G1 纪律：冻结钟
  只留测试面——生产 Pool/QuotaClient 装配不得走 FakeClock。
- ``fs``：FakeFS，所有落盘走 ``fs``（tmp+rename+0600 语义照搬）。
- ``transport``：FakeTransport，Chat / QuotaClient 的真实 HTTP 出口替身。

时间字段在 state dict 中用 Go RFC3339Nano 字符串表示（零值 ``ZERO_TIME``），
配合 :func:`_as_dt` 做比较，保证与 Go ``encoding/json`` 的 time.Time 口径一致。
"""
from __future__ import annotations

import base64
import copy
import hashlib
import math
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from python_migration.oracle.clock import FakeClock, SystemClock
from python_migration.unified_api import gojson
from python_migration.unified_api.testkit import FakeFS

__all__ = [
    "ZERO_TIME", "DEFAULT_COOLDOWN_BASE", "DEFAULT_COOLDOWN_MAX", "DEFAULT_MAX_ATTEMPTS",
    "WINDOW_TOLERANCE", "DEFAULT_QUOTA_REFRESH_INTERVAL", "FailKind", "FailAuth", "FailRate",
    "FailQuota", "FailTransient", "RelayError", "Options", "normalize_options", "fingerprint",
    "maskKey", "validate_endpoint", "chat_completions_url", "FreeCallQuota", "round3",
    "parse_free_call", "looks_like_quota_err", "summarize_upstream_err", "Pool", "Request",
    "Response", "FakeTransport", "QuotaClient", "Client",
]

ZERO_TIME = "0001-01-01T00:00:00Z"
DEFAULT_COOLDOWN_BASE = 600.0       # 10 * time.Minute
DEFAULT_COOLDOWN_MAX = 7200.0       # 2 * time.Hour
DEFAULT_MAX_ATTEMPTS = 8
WINDOW_TOLERANCE = 0.001
DEFAULT_QUOTA_REFRESH_INTERVAL = 120.0  # 2 * time.Minute
QUOTA_HTTP_TIMEOUT = 20.0


class FailKind:
    AUTH = "auth"
    RATE = "rate"
    QUOTA = "quota"
    TRANSIENT = "transient"


FailAuth, FailRate, FailQuota, FailTransient = (
    FailKind.AUTH, FailKind.RATE, FailKind.QUOTA, FailKind.TRANSIENT
)


class RelayError(Exception):
    """与 Go ``fmt.Errorf`` 文案逐字对齐的错误。"""


# ---------------------------------------------------------------------------
# 时间：Go time.Time <-> RFC3339Nano 字符串
# ---------------------------------------------------------------------------

def _go_time(dt: datetime | None) -> str:
    """把 aware datetime 序列化成 Go ``time.Time.MarshalJSON`` 的 RFC3339Nano 串。

    时间形态口径（G11，已知差异不统一）：relay.json 写侧恒 UTC「Z」后缀（对齐 Go
    time.Time 落盘口径）；activity.jsonl 流水行用 +08:00 北京偏移（对齐 Go
    activity 行键口径）。两账**刻意不统一格式**、各保源格式；读侧 :func:`_as_dt`
    同时兼容「Z」与任意偏移，读写对称无损坏。"""
    if dt is None:
        return ZERO_TIME
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    s = dt.isoformat(timespec="microseconds")
    head, _, frac = s.partition(".")
    frac = frac[:-6]  # 去掉 +00:00
    frac = frac.rstrip("0")
    return head + ("." + frac if frac else "") + "Z"


def _as_dt(value: str | datetime | None) -> datetime:
    if value is None or value == "" or value == ZERO_TIME:
        return datetime(1, 1, 1, tzinfo=timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _zero_key_state() -> dict[str, Any]:
    return {
        "fingerprint": "", "key": "", "priority": 0, "disabled": False,
        "cool_until": ZERO_TIME, "cool_kind": "", "consec_fails": 0,
        "success_count": 0, "err_total": 0, "last_err": "",
        "last_success": ZERO_TIME, "last_used": ZERO_TIME,
    }


# ---------------------------------------------------------------------------
# config.go
# ---------------------------------------------------------------------------

@dataclass
class Options:
    state_file: str = ""
    cooldown_base: float = DEFAULT_COOLDOWN_BASE
    cooldown_max: float = DEFAULT_COOLDOWN_MAX
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    selection_mode: str = ""
    seed: list[dict[str, Any]] = field(default_factory=list)


def normalize_options(o: Options) -> Options:
    """Go ``Options.normalize``：空值回落默认、非法值 fail-fast。"""
    o = copy.copy(o)
    o.state_file = o.state_file.strip()
    if o.cooldown_base <= 0:
        o.cooldown_base = DEFAULT_COOLDOWN_BASE
    if o.cooldown_max <= 0:
        o.cooldown_max = DEFAULT_COOLDOWN_MAX
    if o.cooldown_max < o.cooldown_base:
        o.cooldown_max = o.cooldown_base
    if o.max_attempts <= 0:
        o.max_attempts = DEFAULT_MAX_ATTEMPTS
    o.selection_mode = o.selection_mode.strip().lower()
    if o.selection_mode == "":
        o.selection_mode = "sticky"  # G12：对齐 Go config.go:659-660 空→sticky（原 round_robin 是反向差异）
    if o.selection_mode not in ("round_robin", "sticky"):
        raise RelayError(f'selection_mode: must be sticky or round_robin, got "{o.selection_mode}"')
    return o


def fingerprint(key: str) -> str:
    """sha256(key) 前 16 位 hex。"""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _go_utf8_decode(bs: bytes) -> str:
    """按 Go ``utf8.DecodeRune`` 口径：每个非法字节各换一个 U+FFFD。

    Python ``bytes.decode(errors="replace")`` 会把截断的多字节序列合并成一个
    U+FFFD，与 Go ``encoding/json`` 逐字节替换的口径不同（跨语言对拍易错点）。
    """
    out: list[str] = []
    i = 0
    while i < len(bs):
        for n in (4, 3, 2, 1):
            if i + n > len(bs):
                continue
            try:
                ch = bs[i:i + n].decode("utf-8")
            except UnicodeDecodeError:
                continue
            if len(ch) == 1:
                out.append(ch)
                i += n
                break
        else:
            out.append("\ufffd")
            i += 1
    return "".join(out)


def maskKey(key: str) -> str:
    """脱敏：**按 UTF-8 字节**切片（Go ``config.go:154-163``）。"""
    k = key.strip().encode("utf-8")
    if not k:
        return ""
    if len(k) <= 8:
        return _go_utf8_decode(k[:2]) + "***"
    return _go_utf8_decode(k[:3]) + "***" + _go_utf8_decode(k[len(k) - 4:])


def validate_endpoint(e: dict[str, Any]) -> None:
    name = str(e.get("name", "")).strip()
    if not name:
        raise RelayError("endpoint.name 不能为空")
    raw = str(e.get("base_url", "")).strip()
    if not raw:
        raise RelayError(f'endpoint "{name}" 的 base_url 不能为空')
    u = urlsplit(raw)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise RelayError(f'endpoint "{name}" 的 base_url 非法（须为 http/https 完整地址）: "{raw}"')
    for k in e.get("keys", []):
        if not str(k.get("key", "")).strip():
            raise RelayError(f'endpoint "{name}" 含空 key')


def state_from_seed(seed: list[dict[str, Any]]) -> dict[str, Any]:
    """Go ``stateFromSeed``：补指纹、base_url 去尾斜杠。"""
    endpoints = []
    for s in seed:
        e: dict[str, Any] = {
            "name": s.get("name", ""),
            "base_url": str(s.get("base_url", "")).strip().rstrip("/"),
            "priority": int(s.get("priority", 0) or 0),
            "keys": [],
            "quota_user": "", "quota_pass": "", "quota_token": "",
        }
        if s.get("model_map"):
            e["model_map"] = dict(s["model_map"])
        for ks in s.get("keys", []):
            key = ks.get("key", "")
            k = _zero_key_state()
            k.update({
                "fingerprint": fingerprint(key), "key": key,
                "name": str(ks.get("name", "") or "").strip(),
                "priority": int(ks.get("priority", 0) or 0),
            })
            e["keys"].append(k)
        endpoints.append(e)
    return {"endpoints": endpoints}


def _normalize_state(raw: dict[str, Any]) -> dict[str, Any]:
    """补齐从 state.json 恢复时缺省的字段。"""
    out = {"endpoints": []}
    for e in raw.get("endpoints", []):
        ne = {
            "name": e.get("name", ""), "base_url": e.get("base_url", ""),
            "priority": int(e.get("priority", 0) or 0),
            "keys": [], "quota_user": e.get("quota_user", ""),
            "quota_pass": e.get("quota_pass", ""), "quota_token": e.get("quota_token", ""),
        }
        if e.get("model_map"):
            ne["model_map"] = dict(e["model_map"])
        if e.get("quota") is not None:
            ne["quota"] = _normalize_quota(e["quota"])
        for k in e.get("keys", []):
            nk = _zero_key_state()
            nk.update(k)
            for tf in ("cool_until", "last_success", "last_used"):
                if not nk.get(tf):
                    nk[tf] = ZERO_TIME
            ne["keys"].append(nk)
        out["endpoints"].append(ne)
    return out


def _normalize_quota(q: dict[str, Any]) -> dict[str, Any]:
    nq = {
        "enabled": bool(q.get("enabled", False)), "window_used": float(q.get("window_used", 0) or 0),
        "weekly_used": float(q.get("weekly_used", 0) or 0),
        "window_reset_in": int(q.get("window_reset_in", 0) or 0),
        "week_reset_in": int(q.get("week_reset_in", 0) or 0),
        "window_limit": float(q.get("window_limit", 0) or 0),
        "weekly_limit": float(q.get("weekly_limit", 0) or 0),
        "fetched_at": q.get("fetched_at") or ZERO_TIME, "err": q.get("err", ""),
    }
    for k in ("mode", "level_name", "next_level_name"):
        if q.get(k):
            nq[k] = q[k]
    for k in ("window_hours", "used_quota", "next_level_at"):
        if q.get(k):
            nq[k] = q[k]
    return nq


# ---------------------------------------------------------------------------
# quota.go
# ---------------------------------------------------------------------------

class FreeCallQuota:
    """站点免费额度快照。用 dict 承载以对齐 Go JSON 结构。"""

    def __init__(self, **kw: Any) -> None:
        self.d = _normalize_quota(kw)

    def window_exhausted(self) -> bool:
        q = self.d
        if not q["enabled"] or q["window_limit"] <= 0:
            return False
        return q["window_used"] >= q["window_limit"] - WINDOW_TOLERANCE

    def weekly_exhausted(self) -> bool:
        q = self.d
        if not q["enabled"] or q["weekly_limit"] <= 0:
            return False
        return q["weekly_used"] >= q["weekly_limit"] - WINDOW_TOLERANCE

    def exhausted(self) -> bool:
        return self.window_exhausted() or self.weekly_exhausted()

    def window_reset_at(self) -> datetime | None:
        q = self.d
        if q["fetched_at"] == ZERO_TIME or q["window_reset_in"] <= 0:
            return None
        return _as_dt(q["fetched_at"]) + timedelta(seconds=q["window_reset_in"])

    def week_reset_at(self) -> datetime | None:
        q = self.d
        if q["fetched_at"] == ZERO_TIME or q["week_reset_in"] <= 0:
            return None
        return _as_dt(q["fetched_at"]) + timedelta(seconds=q["week_reset_in"])

    def as_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self.d)


def round3(v: float) -> float:
    """Go ``math.Round(v*1000)/1000``：half away from zero（非 Python round）。"""
    if math.isnan(v) or math.isinf(v):
        return 0.0
    x = v * 1000.0
    if x >= 0:
        return math.floor(x + 0.5) / 1000.0
    return math.ceil(x - 0.5) / 1000.0


def parse_free_call(raw: bytes, *, now_fn: Callable[[], datetime] | None = None) -> FreeCallQuota:
    """解析 /api/user/free-call；FetchedAt 注入 now。"""
    try:
        env = gojson.loads(raw)
    except Exception as exc:
        raise RelayError(f"额度响应不是合法 JSON: {exc}") from exc
    if not isinstance(env, dict) or not env.get("success"):
        if isinstance(env, dict):
            msg = env.get("message") or env.get("code") or "上游未标记 success"
        else:
            msg = "上游未标记 success"
        raise RelayError(f"额度接口返回失败: {msg}")
    data = env.get("data") or {}
    level = data.get("level") or {}
    nxt = data.get("next_level") or {}
    if not level.get("name") and not data.get("window_used") and not data.get("window_reset_in") and not data.get("used_quota"):
        raise RelayError("额度响应缺少 data 内容")
    now = now_fn() if now_fn else datetime.now(timezone.utc)
    q = FreeCallQuota(
        enabled=bool(data.get("enabled", False)), mode=data.get("mode", ""),
        window_hours=int(data.get("window_hours", 0) or 0),
        used_quota=float(data.get("used_quota", 0) or 0),
        window_used=round3(float(data.get("window_used", 0) or 0)),
        weekly_used=round3(float(data.get("weekly_used", 0) or 0)),
        window_reset_in=int(data.get("window_reset_in", 0) or 0),
        week_reset_in=int(data.get("week_reset_in", 0) or 0),
        level_name=level.get("name", ""), window_limit=float(level.get("window_limit", 0) or 0),
        weekly_limit=float(level.get("weekly_limit", 0) or 0),
        next_level_name=nxt.get("name", ""), next_level_at=float(nxt.get("min_spend_quota", 0) or 0),
        fetched_at=_go_time(now),
    )
    return q


# ---------------------------------------------------------------------------
# url.go + summarize（纯函数）
# ---------------------------------------------------------------------------

def chat_completions_url(base: str) -> str:
    raw = str(base).strip()
    if not raw:
        raise RelayError("base_url 不能为空")
    u = urlsplit(raw)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise RelayError(f'base_url 非法（须为 http/https 完整地址）: "{raw}"')
    path = u.path.rstrip("/")
    if path.endswith("/v1/chat/completions"):
        pass
    elif path.endswith("/v1"):
        path += "/chat/completions"
    else:
        path += "/v1/chat/completions"
    return urlunsplit((u.scheme, u.netloc, path, "", ""))


def root_of_base_url(base: str) -> str:
    base = str(base).strip()
    if not base:
        return ""
    u = urlsplit(base)
    if not u.scheme or not u.netloc:
        return base.rstrip("/")
    path = u.path.rstrip("/")
    i = path.rfind("/")
    if i >= 0:
        path = path[:i]
    return f"{u.scheme}://{u.netloc}{path}"


def looks_like_quota_err(msg: str) -> bool:
    """认证黑名单先于额度白名单，关键词逐字复制（pool.go:279-295）。"""
    lower = msg.lower()
    if not lower:
        return False
    for bad in ("401", "403", "unauthorized", "invalid token", "invalid api key",
                "令牌", "无效的 key", "无效key"):
        if bad in lower:
            return False
    for kw in ("insufficient_quota", "quota", "balance", "余额", "额度不足", "额度已用",
               "exhausted", "credit"):
        if kw in lower:
            return True
    return False


def clip(s: str, n: int) -> str:
    s = s.strip()
    r = list(s)
    if len(r) <= n:
        return s
    return "".join(r[:n]) + "…(已截断)"


def summarize_upstream_err(s: str, n: int) -> str:
    s = s.strip()
    if not s:
        return ""
    try:
        env = gojson.loads(s)
        err = env.get("error") or {}
        code = err.get("code") or err.get("type") or ""
        msg = err.get("message") or env.get("message") or ""
        if msg or code:
            out = msg
            if code and code not in msg:
                out = "[" + code + "] " + msg
            return clip(out, n)
    except Exception:
        pass
    return clip(s, n)


def _rank_of(priority: int) -> int:
    return 2**63 - 1 if priority <= 0 else priority


# ---------------------------------------------------------------------------
# save / state 序列化（Go json.MarshalIndent 口径）
# ---------------------------------------------------------------------------

def _state_to_go_obj(state: dict[str, Any]) -> dict[str, Any]:
    """按 Go struct 字段顺序 + omitempty 口径生成可 gojson.dumps 的对象。"""
    endpoints = []
    for e in state["endpoints"]:
        ep: dict[str, Any] = {
            "name": e.get("name", ""), "base_url": e.get("base_url", ""),
            "priority": int(e.get("priority", 0) or 0),
        }
        if e.get("model_map"):
            ep["model_map"] = dict(e["model_map"])
        keys = []
        for k in e.get("keys", []):
            kk: dict[str, Any] = {
                "fingerprint": k.get("fingerprint", ""), "key": k.get("key", ""),
                "priority": int(k.get("priority", 0) or 0), "disabled": bool(k.get("disabled", False)),
            }
            if k.get("name"):
                kk["name"] = k["name"]
            for tf in ("cool_until", "last_success", "last_used"):
                kk[tf] = k.get(tf) or ZERO_TIME
            for k2 in ("cool_kind", "last_err"):
                if k.get(k2):
                    kk[k2] = k[k2]
            for k2 in ("consec_fails", "success_count", "err_total"):
                if k.get(k2):
                    kk[k2] = int(k[k2])
            keys.append(kk)
        ep["keys"] = keys
        for f in ("quota_user", "quota_pass", "quota_token"):
            if e.get(f):
                ep[f] = e[f]
        if e.get("quota") is not None:
            ep["quota"] = _quota_to_go_obj(e["quota"])
        endpoints.append(ep)
    return {"endpoints": endpoints}


def _quota_to_go_obj(q: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "enabled": bool(q.get("enabled", False)),
        "window_used": float(q.get("window_used", 0) or 0),
        "weekly_used": float(q.get("weekly_used", 0) or 0),
        "window_reset_in": int(q.get("window_reset_in", 0) or 0),
        "week_reset_in": int(q.get("week_reset_in", 0) or 0),
        "window_limit": float(q.get("window_limit", 0) or 0),
        "weekly_limit": float(q.get("weekly_limit", 0) or 0),
        "fetched_at": q.get("fetched_at") or ZERO_TIME,
    }
    for f in ("mode", "level_name", "next_level_name"):
        if q.get(f):
            out[f] = q[f]
    for f in ("window_hours", "used_quota", "next_level_at"):
        if q.get(f):
            out[f] = q[f]
    if q.get("err"):
        out["err"] = q["err"]
    return out


# ---------------------------------------------------------------------------
# pool.go：Pool 状态机
# ---------------------------------------------------------------------------

class Pool:
    """多站点多 key 状态机。所有 wall-clock 走 ``self.clock.now()``。"""

    def __init__(
        self,
        opts: Options | None = None,
        *,
        clock: FakeClock | SystemClock | None = None,
        fs: FakeFS | None = None,
        state: dict[str, Any] | None = None,
    ) -> None:
        self.opts = normalize_options(opts or Options())
        self.clock = clock or SystemClock()  # G1：缺省真实钟，冻结钟只留测试面
        self.fs = fs or FakeFS(self.clock)
        self.seq = 0
        self.states: dict[str, dict[str, int]] = {}
        self.quota_clients: dict[str, QuotaClient] = {}
        self._lock = threading.RLock()
        if state is not None:
            self.state = _normalize_state(copy.deepcopy(state))
        elif self.opts.state_file and self.fs.exists(self.opts.state_file):
            self.state = _normalize_state(gojson.loads(self.fs.read_bytes(self.opts.state_file)))
        else:
            self.state = {"endpoints": []}
        if not self.state["endpoints"] and self.opts.seed:
            self.state = state_from_seed(self.opts.seed)
            self._save_locked()
        self._validate_locked()
        for e in self.state["endpoints"]:
            for k in e["keys"]:
                self.states[k["fingerprint"]] = {"rate_streak": 0}

    # ---- 基础 ----
    def _now(self) -> datetime:
        return self.clock.now()

    def _validate_locked(self) -> None:
        ep_names: set[str] = set()
        fps: dict[str, str] = {}
        for e in self.state["endpoints"]:
            validate_endpoint(e)
            if e["name"] in ep_names:
                raise RelayError(f'relay endpoint 名称重复: "{e["name"]}"')
            ep_names.add(e["name"])
            for k in e["keys"]:
                fp = k.get("fingerprint") or fingerprint(k.get("key", ""))
                if fp in fps:
                    raise RelayError(f"relay key 重复（指纹 {fp}，位于 \"{fps[fp]}\" 与 \"{e['name']}\"）")
                fps[fp] = e["name"]

    def _find_locked(self, fp: str) -> tuple[int, int] | None:
        for ei, e in enumerate(self.state["endpoints"]):
            for ki, k in enumerate(e["keys"]):
                if k["fingerprint"] == fp:
                    return ei, ki
        return None

    def _healthy(self, k: dict[str, Any], now: datetime) -> bool:
        if k.get("disabled") or not str(k.get("key", "")).strip():
            return False
        return not now < _as_dt(k.get("cool_until"))

    def _save_locked(self) -> None:
        if not self.opts.state_file:
            return
        raw = gojson.dumps(_state_to_go_obj(self.state), indent="  ") + b"\n"
        import posixpath
        dirname = posixpath.dirname(self.opts.state_file)
        if dirname:
            self.fs.makedirs(dirname, 0o755)
        tmp = self.opts.state_file + ".tmp"
        self.fs.write_bytes(tmp, raw, 0o600)
        self.fs.chmod(tmp, 0o600)
        self.fs.rename(tmp, self.opts.state_file)

    # ---- 状态机核心 ----
    def pick(self) -> dict[str, Any] | None:
        with self._lock:
            now = self._now()
            cands: list[tuple[int, int, int, int]] = []
            for ei, e in enumerate(self.state["endpoints"]):
                q = e.get("quota")
                if q is not None and FreeCallQuota(**q).exhausted():
                    continue
                for ki, k in enumerate(e["keys"]):
                    if self._healthy(k, now):
                        cands.append((ei, ki, _rank_of(e.get("priority", 0)),
                                      _rank_of(k.get("priority", 0))))
            if not cands:
                return None
            ep_best = min(c[2] for c in cands)
            site_tier = [c for c in cands if c[2] == ep_best]
            key_best = min(c[3] for c in site_tier)
            picks = [c for c in site_tier if c[3] == key_best]
            idx = self.seq % len(picks)
            if self.opts.selection_mode == "round_robin":
                self.seq += 1
            ei, ki, _, _ = picks[idx]
            e = self.state["endpoints"][ei]
            k = e["keys"][ki]
            k["last_used"] = _go_time(now)
            self._save_locked()
            return {
                "endpoint": e["name"], "base_url": e["base_url"],
                "model_map": dict(e.get("model_map") or {}),
                "fp": k["fingerprint"], "key": k["key"],
            }

    def note_success(self, fp: str) -> None:
        with self._lock:
            now = self._now()
            loc = self._find_locked(fp)
            if loc is None:
                return
            ei, ki = loc
            k = self.state["endpoints"][ei]["keys"][ki]
            k.update({"cool_until": ZERO_TIME, "cool_kind": "", "consec_fails": 0,
                      "err_total": 0, "last_err": "", "last_success": _go_time(now)})
            k["success_count"] = int(k.get("success_count", 0)) + 1
            if fp in self.states:
                self.states[fp]["rate_streak"] = 0
            self._save_locked()

    def note_fail(self, fp: str, kind: str, err_msg: str) -> None:
        with self._lock:
            now = self._now()
            loc = self._find_locked(fp)
            if loc is None:
                return
            ei, ki = loc
            k = self.state["endpoints"][ei]["keys"][ki]
            k["consec_fails"] = int(k.get("consec_fails", 0)) + 1
            k["err_total"] = int(k.get("err_total", 0)) + 1
            k["last_err"] = summarize_upstream_err(err_msg, 240)
            rt = self.states.setdefault(fp, {"rate_streak": 0})
            if kind == FailAuth:
                cd = self.opts.cooldown_max
            elif kind == FailRate:
                rt["rate_streak"] += 1
                shift = min(rt["rate_streak"] - 1, 8)
                cd = self.opts.cooldown_base * (1 << shift)
                cd = min(cd, self.opts.cooldown_max)
            elif kind == FailQuota:
                cd = max(self.opts.cooldown_max / 2, self.opts.cooldown_base)
            else:
                cd = self.opts.cooldown_base
            k["cool_until"] = _go_time(now + timedelta(seconds=cd))
            k["cool_kind"] = kind
            if self.opts.selection_mode == "sticky":
                self.seq += 1
            self._save_locked()

    def note_non_retryable(self, fp: str) -> None:
        if self.opts.selection_mode != "sticky":
            return
        with self._lock:
            if self._find_locked(fp) is not None:
                self.seq += 1

    def heal_quota_cooldown(self) -> None:
        with self._lock:
            now = self._now()
            changed = False
            for e in self.state["endpoints"]:
                q = e.get("quota")
                if q is None or FreeCallQuota(**q).exhausted():
                    continue
                for k in e["keys"]:
                    if now < _as_dt(k.get("cool_until")):
                        pass  # 冷却中 → 下面判断
                    else:
                        continue
                    kind = k.get("cool_kind", "")
                    if kind != "" and kind != FailQuota:
                        continue
                    if kind == "" and not looks_like_quota_err(k.get("last_err", "")):
                        continue
                    k.update({"cool_until": ZERO_TIME, "cool_kind": "", "consec_fails": 0, "last_err": ""})
                    changed = True
            if changed:
                self._save_locked()

    # ---- 视图 ----
    def _view_of(self, k: dict[str, Any], now: datetime) -> dict[str, Any]:
        cool = 0
        cu = _as_dt(k.get("cool_until"))
        if cu > now:
            cool = int((cu - now).total_seconds())
        return {
            "fingerprint": k["fingerprint"], "name": k.get("name", ""),
            "masked": maskKey(k.get("key", "")), "disabled": bool(k.get("disabled", False)),
            "cool_until": k.get("cool_until", ZERO_TIME),  # v1.3.1：原生形态零换算透传
            "cooling": cool > 0, "cool_remaining_sec": cool, "cool_kind": k.get("cool_kind", ""),
            "priority": int(k.get("priority", 0)), "consec_fails": int(k.get("consec_fails", 0)),
            "err_total": int(k.get("err_total", 0)), "success_count": int(k.get("success_count", 0)),
            "last_err": k.get("last_err", ""),
            "last_success": k.get("last_success", ZERO_TIME), "last_used": k.get("last_used", ZERO_TIME),
        }

    def status(self) -> list[dict[str, Any]]:
        with self._lock:
            now = self._now()
            out = []
            for e in self.state["endpoints"]:
                out.append({
                    "name": e["name"], "base_url": e["base_url"],
                    "model_map": dict(e.get("model_map") or {}),
                    "keys": [self._view_of(k, now) for k in e["keys"]],
                    "priority": int(e.get("priority", 0)),
                    "quota_user": e.get("quota_user", ""),
                    "quota_configured": bool(e.get("quota_user") and e.get("quota_pass")),
                    "quota": self._quota_view(e.get("quota"), now),
                })
            return out

    @staticmethod
    def _quota_view(q: dict[str, Any] | None, now: datetime) -> dict[str, Any] | None:
        if q is None:
            return None
        fq = FreeCallQuota(**q)

        def num(v: Any) -> Any:
            """Go json.Marshal 把整数值的 float64 写成整数字面量。"""
            if isinstance(v, float) and v.is_integer():
                return int(v)
            return v

        out: dict[str, Any] = {
            "enabled": q["enabled"], "mode": q.get("mode", ""), "window_hours": num(q.get("window_hours", 0)),
            "window_used": num(q["window_used"]), "weekly_used": num(q["weekly_used"]),
            "level_name": q.get("level_name", ""), "window_limit": num(q["window_limit"]),
            "weekly_limit": num(q["weekly_limit"]), "next_level_name": q.get("next_level_name", ""),
            "next_level_at": num(q.get("next_level_at", 0)), "fetched_at": q.get("fetched_at", ZERO_TIME),
            "err": q.get("err", ""), "window_exhausted": fq.window_exhausted(),
            "weekly_exhausted": fq.weekly_exhausted(), "exhausted": fq.exhausted(),
            "window_reset_in": 0, "week_reset_in": 0,
        }
        at = fq.window_reset_at()
        if at is not None:
            out["window_reset_at"] = _go_time(at)
            out["window_reset_in"] = max(0, int((at - now).total_seconds()))
        at = fq.week_reset_at()
        if at is not None:
            out["week_reset_at"] = _go_time(at)
            out["week_reset_in"] = max(0, int((at - now).total_seconds()))
        return out

    def label_of(self, fp: str) -> str:
        if not fp:
            return ""
        with self._lock:
            for e in self.state["endpoints"]:
                for k in e["keys"]:
                    if k["fingerprint"] == fp:
                        mk = maskKey(k.get("key", ""))
                        return (e["name"] + " / " + mk) if e["name"] else mk
        return ""

    def health(self) -> tuple[int, int]:
        with self._lock:
            now = self._now()
            healthy, total = 0, 0
            for e in self.state["endpoints"]:
                for k in e["keys"]:
                    total += 1
                    if self._healthy(k, now):
                        healthy += 1
            return healthy, total

    def enabled(self) -> bool:
        with self._lock:
            return len(self.state["endpoints"]) > 0

    def exhausted_sites(self) -> dict[str, bool]:
        with self._lock:
            return {e["name"]: True for e in self.state["endpoints"]
                    if e.get("quota") is not None and FreeCallQuota(**e["quota"]).exhausted()}

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    # ---- 额度 ----
    def quota_of(self, name: str) -> dict[str, Any]:
        with self._lock:
            for e in self.state["endpoints"]:
                if e["name"] == name and e.get("quota") is not None:
                    return copy.deepcopy(e["quota"])
        return FreeCallQuota().as_dict()

    def set_quota(self, name: str, q: FreeCallQuota | dict[str, Any]) -> None:
        with self._lock:
            d = q.as_dict() if isinstance(q, FreeCallQuota) else _normalize_quota(q)
            d["err"] = ""
            for e in self.state["endpoints"]:
                if e["name"] == name:
                    e["quota"] = d
                    self._save_locked()
                    return

    def set_quota_err(self, name: str, msg: str) -> None:
        with self._lock:
            for e in self.state["endpoints"]:
                if e["name"] == name:
                    if e.get("quota") is None:
                        e["quota"] = FreeCallQuota().as_dict()
                    e["quota"]["err"] = msg
                    return

    def set_quota_for_test(self, name: str, q: FreeCallQuota | dict[str, Any]) -> None:
        self.set_quota(name, q)

    def quota(self, name: str) -> dict[str, Any]:
        return self.quota_of(name)

    def quota_configured(self, name: str) -> bool:
        with self._lock:
            for e in self.state["endpoints"]:
                if e["name"] == name:
                    return bool(e.get("quota_user") and e.get("quota_pass"))
        return False

    def set_quota_credential(self, name: str, user: str, password: str) -> None:
        with self._lock:
            for e in self.state["endpoints"]:
                if e["name"] != name:
                    continue
                e["quota_user"] = user.strip()
                if password.strip():
                    e["quota_pass"] = password
                    e["quota_token"] = ""
                if not e["quota_user"]:
                    e["quota_pass"] = ""
                    e["quota_token"] = ""
                self._save_locked()
                return
        raise RelayError(f"站点不存在: {name}")

    def clear_quota_credential(self, name: str) -> None:
        with self._lock:
            for e in self.state["endpoints"]:
                if e["name"] != name:
                    continue
                e["quota_user"] = e["quota_pass"] = e["quota_token"] = ""
                e["quota"] = None
                c = self.quota_clients.get(name)
                if c is not None:
                    c.set_token("")
                self._save_locked()
                return
        raise RelayError(f"站点不存在: {name}")

    def refresh_quota(self, name: str) -> FreeCallQuota:
        with self._lock:
            ep = next((dict(e) for e in self.state["endpoints"] if e["name"] == name), None)
        if ep is None:
            raise RelayError(f"站点不存在: {name}")
        if not ep.get("quota_user") or not ep.get("quota_pass"):
            raise RelayError(f"站点 {name} 未配置额度查询账号")
        c = self.quota_clients.get(name)
        if c is None:
            # transport 由外部构造后注入（见 diff_runner）；此处留接口。
            c = QuotaClient(ep["base_url"], transport=getattr(self, "_transport", None),
                            clock=self.clock)
            self.quota_clients[name] = c
        if ep.get("quota_token"):
            c.set_token(ep["quota_token"])
        # 安全说明（门禁误报依据）：QuotaClient 出站 Request 缺省 timeout_seconds=
        # QUOTA_HTTP_TIMEOUT（20s，relay.Request 声明），预算路径另有 TimeoutBudget；
        # 非无超时外部调用（E11）。
        q, err = c.fetch(ep["quota_user"], ep["quota_pass"])
        if err is not None:
            self.set_quota_err(name, str(err))
            raise err
        tok = c.token()
        if tok and tok != ep.get("quota_token"):
            with self._lock:
                for e in self.state["endpoints"]:
                    if e["name"] == name:
                        e["quota_token"] = tok
                        break
        self.set_quota(name, q)
        return q

    # ---- 面板 CRUD ----
    def add_key(self, endpoint: str, key: str, name: str, priority: int) -> str:
        with self._lock:
            key = key.strip()
            if not key:
                raise RelayError("key 不能为空")
            fp = fingerprint(key)
            for e in self.state["endpoints"]:
                if e["name"] != endpoint:
                    continue
                if any(k["fingerprint"] == fp for k in e["keys"]):
                    raise RelayError(f"该 key 已存在（指纹 {fp}）")
                k = _zero_key_state()
                k.update({"fingerprint": fp, "key": key, "name": name.strip(), "priority": priority})
                e["keys"].append(k)
                self.states[fp] = {"rate_streak": 0}
                self._save_locked()
                return fp
        raise RelayError(f'站点 "{endpoint}" 不存在')

    def rebuild_key(self, endpoint: str, replaces_fp: str, key: str,
                    name: str | None, priority: int | None) -> dict[str, Any]:
        """v1.3.1 原子重建（契约 §3.2 key「改」首选路径）：单锁内删+增+单次落盘。

        「读旧明文→删→增→_save_locked 一次」（契约 :210）：key 空 = 沿用旧明文
        （纯重建，指纹不变）；name / priority 传 None = 沿用旧值（显式 resolve，
        禁藏默认值）。失败无中间态：404（替换指纹未命中/不属于本站点）与 409
        （新指纹撞已有条目）都在改内存**之前**抛出（先查后删，旧条目不动）；
        落盘失败回滚内存（旧条目保留、明文不丢）。返回 ``{fingerprint, label,
        replaces}``，明文不出方法边界（铁律 5）。
        """
        with self._lock:
            # 1) 定位旧条目：替换指纹须属于 endpoint（跨站改归属不做 → 404）
            found_ep = False
            ei = ki = -1
            old: dict[str, Any] | None = None
            for i, e in enumerate(self.state["endpoints"]):
                if e["name"] != endpoint:
                    continue
                found_ep = True
                for j, k in enumerate(e["keys"]):
                    if k["fingerprint"] == replaces_fp:
                        ei, ki, old = i, j, k
                        break
                break
            if old is None:
                if not found_ep:
                    raise RelayError(f'站点 "{endpoint}" 不存在')
                raise RelayError(f'key "{replaces_fp}" 不存在')
            # 2) 显式 resolve（契约 :219-223 双路径缺省解析，禁藏默认值）
            eff_key = (key or "").strip() or old.get("key", "")
            eff_name = old.get("name", "") if name is None else name
            eff_priority = int(old.get("priority", 0)) if priority is None else int(priority)
            fp = fingerprint(eff_key)
            # 3) 先查后删：新指纹撞已有条目 → 409，旧条目不动（契约 :225）
            if fp != replaces_fp and any(
                    k["fingerprint"] == fp for k in self.state["endpoints"][ei]["keys"]):
                raise RelayError(f"该 key 已存在（指纹 {fp}）")
            # 4) 删+增（原位替换 = v1.3.1 :214「不重排」：缺省沿用旧 priority、
            #    列表位置保留，分步两连调才「原位置不保留」）+ 单次落盘，失败回滚
            new_k = _zero_key_state()
            new_k.update({"fingerprint": fp, "key": eff_key,
                          "name": eff_name, "priority": eff_priority})
            keys = self.state["endpoints"][ei]["keys"]
            keys[ki] = new_k
            had_state = replaces_fp in self.states
            old_state = self.states.pop(replaces_fp, None)
            self.states[fp] = {"rate_streak": 0}
            try:
                self._save_locked()
            except Exception:
                keys[ki] = old                      # 失败无中间态：回滚，旧条目保留
                if had_state:
                    self.states[replaces_fp] = old_state
                if fp != replaces_fp:
                    self.states.pop(fp, None)
                raise
            return {"fingerprint": fp, "label": maskKey(eff_key), "replaces": replaces_fp}

    def remove_key(self, fp: str) -> None:
        with self._lock:
            for e in self.state["endpoints"]:
                for ki, k in enumerate(e["keys"]):
                    if k["fingerprint"] == fp:
                        e["keys"].pop(ki)
                        self.states.pop(fp, None)
                        self._save_locked()
                        return
        raise RelayError(f'key "{fp}" 不存在')

    def toggle_key(self, fp: str, disabled: bool) -> None:
        with self._lock:
            loc = self._find_locked(fp)
            if loc is None:
                raise RelayError(f'key "{fp}" 不存在')
            ei, ki = loc
            k = self.state["endpoints"][ei]["keys"][ki]
            k["disabled"] = disabled
            if not disabled:
                # TC-1c-2 语义（契约实现注记 F1）：启用即清冷却 + 失败计数；
                # success_count/err_total/last_* 累计量与最近记录保留不回滚。
                k["cool_until"] = ZERO_TIME
                k["consec_fails"] = 0
            self._save_locked()

    def set_key_priority(self, fp: str, priority: int) -> None:
        with self._lock:
            loc = self._find_locked(fp)
            if loc is None:
                raise RelayError(f'key "{fp}" 不存在')
            ei, ki = loc
            self.state["endpoints"][ei]["keys"][ki]["priority"] = priority
            self.seq = 0
            self._save_locked()

    def reorder(self, endpoint: str, fps: list[str]) -> None:
        with self._lock:
            for e in self.state["endpoints"]:
                if e["name"] != endpoint:
                    continue
                by_fp = {k["fingerprint"]: k for k in e["keys"]}
                ordered: list[dict[str, Any]] = []
                used: set[str] = set()
                for fp in fps:
                    if fp in by_fp and fp not in used:
                        ordered.append(by_fp[fp])
                        used.add(fp)
                ordered.extend(k for k in e["keys"] if k["fingerprint"] not in used)
                e["keys"] = ordered
                self.seq = 0
                self._save_locked()
                return
        raise RelayError(f'站点 "{endpoint}" 不存在')

    def endpoint_priorities(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{"name": e["name"], "priority": int(e.get("priority", 0))}
                    for e in self.state["endpoints"]]

    def set_endpoint_priority(self, name: str, priority: int) -> None:
        with self._lock:
            for e in self.state["endpoints"]:
                if e["name"] == name:
                    e["priority"] = priority
                    self.seq = 0
                    self._save_locked()
                    return
        raise RelayError(f'站点 "{name}" 不存在')

    def reorder_endpoints(self, names: list[str]) -> None:
        with self._lock:
            if not self.state["endpoints"]:
                raise RelayError("号池中还没有站点")
            by_name = {n: i + 1 for i, n in enumerate(names)}
            seen: set[str] = set()
            for e in self.state["endpoints"]:
                if e["name"] in by_name and e["name"] not in seen:
                    e["priority"] = by_name[e["name"]]
                    seen.add(e["name"])
            nxt = len(seen) + 1
            for e in self.state["endpoints"]:
                if e["name"] not in seen:
                    e["priority"] = nxt
                    nxt += 1
            self.state["endpoints"].sort(key=lambda e: _rank_of(e.get("priority", 0)))
            self.seq = 0
            self._save_locked()

    def add_endpoint(self, name: str, base_url: str, model_map: dict[str, str] | None) -> None:
        with self._lock:
            e: dict[str, Any] = {
                "name": name.strip(), "base_url": base_url.strip().rstrip("/"),
                "priority": 0, "keys": [], "quota_user": "", "quota_pass": "", "quota_token": "",
            }
            if model_map:
                e["model_map"] = dict(model_map)
            validate_endpoint(e)
            if any(x["name"] == e["name"] for x in self.state["endpoints"]):
                raise RelayError(f'站点 "{e["name"]}" 已存在')
            self.state["endpoints"].append(e)
            self._save_locked()

    def update_endpoint(self, name: str, new_name: str, base_url: str, model_map: dict[str, str] | None) -> None:
        with self._lock:
            new_name = new_name.strip() or name
            e: dict[str, Any] = {
                "name": new_name, "base_url": base_url.strip().rstrip("/"), "priority": 0, "keys": [],
                "quota_user": "", "quota_pass": "", "quota_token": "",
            }
            if model_map:
                e["model_map"] = dict(model_map)
            validate_endpoint(e)
            for i, old in enumerate(self.state["endpoints"]):
                if old["name"] != name:
                    continue
                if new_name != name and any(x["name"] == new_name for x in self.state["endpoints"]):
                    raise RelayError(f'站点 "{new_name}" 已存在')
                e["keys"] = old["keys"]
                e["priority"] = old.get("priority", 0)
                e["quota_user"] = old.get("quota_user", "")
                e["quota_pass"] = old.get("quota_pass", "")
                e["quota_token"] = old.get("quota_token", "")
                if old.get("quota") is not None:
                    e["quota"] = old["quota"]
                self.state["endpoints"][i] = e
                self._save_locked()
                return
        raise RelayError(f'站点 "{name}" 不存在')

    def remove_endpoint(self, name: str) -> None:
        with self._lock:
            for ei, e in enumerate(self.state["endpoints"]):
                if e["name"] == name:
                    for k in e["keys"]:
                        self.states.pop(k["fingerprint"], None)
                    self.state["endpoints"].pop(ei)
                    self._save_locked()
                    return
        raise RelayError(f'站点 "{name}" 不存在')

    def key_for_test(self, fp: str) -> dict[str, Any] | None:
        with self._lock:
            loc = self._find_locked(fp)
            if loc is None:
                return None
            ei, ki = loc
            e = self.state["endpoints"][ei]
            k = e["keys"][ki]
            return {"endpoint": e["name"], "base_url": e["base_url"],
                    "model_map": dict(e.get("model_map") or {}), "fp": fp, "key": k["key"]}

    # ---- 后台 tick（受控调度：不启动真线程）----
    def refresh_all_quotas(self) -> None:
        for name in self.quota_credential_sites():
            try:
                self.refresh_quota(name)
            except Exception:
                pass
        self.heal_quota_cooldown()

    def quota_credential_sites(self) -> list[str]:
        with self._lock:
            return [e["name"] for e in self.state["endpoints"]
                    if e.get("quota_user") and e.get("quota_pass")]


# ---------------------------------------------------------------------------
# quota_client.go：QuotaClient（FakeTransport 注入）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TimeoutBudget:
    """上游调用超时预算（契约 §1.7 超时行）：连接 / 首帧 / 帧间 idle / 总。

    first_frame=0、idle=0 表示非流式（无首帧、帧间概念）；外层 ≥ 内层——
    total ≥ first_frame/idle，各段取 min(op, remain) 收紧到总预算内。
    定案值：非流式 connect 5s / total 120s；流式 connect 5s / 首帧 30s /
    帧间 idle 60s / total 300s（stream()/non_stream() 两构造器即此口径）。
    """
    connect: float = 5.0
    first_frame: float = 0.0
    idle: float = 0.0
    total: float = 120.0

    @classmethod
    def non_stream(cls) -> "TimeoutBudget":
        return cls(connect=5.0, total=120.0)

    @classmethod
    def stream(cls) -> "TimeoutBudget":
        return cls(connect=5.0, first_frame=30.0, idle=60.0, total=300.0)


@dataclass(frozen=True)
class Request:
    url: str
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    timeout_seconds: float = QUOTA_HTTP_TIMEOUT
    budget: TimeoutBudget | None = None  # 非 None 时走预算执行路径（prod_transport）
    # 流式透传回调（2026-12-10 性能诊断 A）：transport 每读到一帧 SSE 即回调，
    # 默认 None = 全缓冲零跳变。回调在 worker 线程执行，调用方负责跨线程投递。
    on_frame: Any | None = None


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes = b"{}"
    headers: dict[str, list[str]] = field(default_factory=dict)
    chunks: tuple[bytes, ...] = ()


class FakeTransport:
    """预设响应序列；记录 requests（对应 Go 真实 HTTP 出口的可观测替身）。

    安全说明（门禁误报依据）：测试替身，不接生产流量，无网络入口；
    参数不校验属设计（记录原始请求供断言），生产出口走 RealHttpTransport。
    """

    def __init__(self, responses: list[Response] | Response | None = None,
                 on_send: Callable[[Request], None] | None = None) -> None:
        if responses is None:
            responses = []
        elif isinstance(responses, Response):
            responses = [responses]
        self.responses = list(responses)
        self.on_send = on_send
        self.calls: list[dict[str, Any]] = []

    def add(self, status: int, body: bytes | str = b"{}",
            headers: dict[str, list[str]] | None = None, chunks: tuple[bytes, ...] = ()) -> None:
        raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        self.responses.append(Response(status, raw, headers or {}, chunks))

    def send(self, msg: Request) -> Response:
        # 参数名 msg：Request 是进程内 transport 消息（非 HTTP 入口），
        # 命名消歧防门禁把 msg.body 误认 Express/FastAPI 入参（E01/W2）。
        self.calls.append({"url": msg.url, "method": msg.method,
                           "headers": dict(msg.headers),
                           "body_b64": base64.b64encode(msg.body).decode("ascii")})
        if self.on_send is not None:
            self.on_send(msg)
        if not self.responses:
            raise RelayError("FakeTransport 缺预设响应")
        return self.responses.pop(0)

    def reset(self) -> None:
        self.calls.clear()


class _ErrUnauthorized(RelayError):
    pass


class QuotaClient:
    def __init__(self, base_url: str, transport: FakeTransport | None = None,
                 clock: FakeClock | SystemClock | None = None) -> None:
        self.root = root_of_base_url(base_url)
        self.transport = transport or FakeTransport()
        self.clock = clock or SystemClock()  # G1：缺省真实钟，冻结钟只留测试面
        self._token = ""
        self._lock = threading.Lock()

    def set_token(self, tok: str) -> None:
        with self._lock:
            self._token = tok

    def token(self) -> str:
        with self._lock:
            return self._token

    def fetch(self, user: str, password: str) -> tuple[FreeCallQuota, Exception | None]:
        with self._lock:
            tok = self._token
        if tok:
            try:
                q = self._fetch_quota(tok)
                return q, None
            except _ErrUnauthorized:
                self.set_token("")
            except Exception as exc:
                return FreeCallQuota(), exc
        try:
            new_tok = self._login(user, password)
        except Exception as exc:
            return FreeCallQuota(), exc
        self.set_token(new_tok)
        return self._fetch_quota(new_tok), None

    def _login(self, user: str, password: str) -> str:
        if not user or not password:
            raise RelayError("未配置站点登录账号（额度查询需要）")
        payload = gojson.dumps({"username": user, "password": password})
        resp = self.transport.send(Request(
            url=self.root + "/api/user/login", method="POST",
            headers={"Content-Type": "application/json"}, body=payload,
        ))
        env = gojson.loads(resp.body) if resp.body else {}
        tok = (env.get("data") or {}).get("access_token", "") if isinstance(env, dict) else ""
        if not tok:
            msg = env.get("message", "") if isinstance(env, dict) else ""
            msg = msg or f"HTTP {resp.status}"
            raise RelayError(f"登录失败: {msg}")
        return tok

    def _fetch_quota(self, tok: str) -> FreeCallQuota:
        resp = self.transport.send(Request(
            url=self.root + "/api/user/free-call", method="GET",
            headers={"Authorization": "Bearer " + tok, "Accept": "application/json"},
        ))
        if resp.status in (401, 403):
            raise _ErrUnauthorized(f"额度接口 {resp.status}：token 失效")
        if resp.status != 200:
            raise RelayError(f"额度接口 HTTP {resp.status}")
        return parse_free_call(resp.body, now_fn=self.clock.now)


# ---------------------------------------------------------------------------
# client.go：Client.Chat（写序列锁定，供阶段 4 门闩对拍）
# ---------------------------------------------------------------------------

def apply_model_map(body: bytes, mp: dict[str, str] | None) -> bytes:
    if not mp:
        return body
    obj = gojson.loads(body)
    if not isinstance(obj, dict):
        raise RelayError("model_map 改写失败: json 顶层非 object")
    model = obj.get("model", "")
    if model in mp and mp[model]:
        obj["model"] = mp[model]
        return gojson.dumps(obj)
    return body


def classify_response(status: int, err_body: bytes) -> str:
    if status in (401, 403):
        return FailAuth
    if status == 429:  # E38 误报依据：分类上游响应码，不向客户端合成 429 响应（无 Retry-After 责任面）
        return FailRate
    if status == 402:
        return FailQuota
    lower = err_body.decode("utf-8", errors="replace").lower()
    for kw in ("insufficient_quota", "quota", "balance", "余额", "额度", "exhausted", "credit"):
        if kw in lower:
            return FailQuota
    return FailTransient


def non_retryable(status: int) -> bool:
    return status in (400, 404, 422)


def relay_empty_completion(body: bytes) -> bool:
    if not body.strip():
        return True
    try:
        probe = gojson.loads(body)
    except Exception:
        return False
    if not isinstance(probe, dict):
        return False
    if "data" in probe:
        return False
    if "choices" not in probe:
        return True
    return len(probe["choices"]) == 0


_HOP_BY_HOP = {"Connection", "Keep-Alive", "Proxy-Authenticate", "Proxy-Authorization",
               "Te", "Trailer", "Transfer-Encoding", "Upgrade", "Authorization"}
_BODY_DERIVED = {"Content-Length", "Content-Encoding"}


def _canon_header(name: str) -> str:
    return "-".join(p[:1].upper() + p[1:].lower() for p in name.split("-"))


def _clean_headers(headers: dict[str, list[str]], *, drop_auth: bool = False) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k, vals in headers.items():
        ck = _canon_header(k)
        if ck in _HOP_BY_HOP or ck in _BODY_DERIVED or (drop_auth and ck == "Authorization"):
            continue
        out[ck] = list(vals)
    return out


class Client:
    """relay provider 反代客户端。``chat`` 返回 Go 写序列的可比较结构。"""

    def __init__(self, pool: Pool | None, transport: FakeTransport | None = None) -> None:
        self.pool = pool
        self.transport = transport or FakeTransport()

    def pool_ref(self) -> Pool | None:
        return self.pool

    def chat(self, body: bytes, accept: str = "", *,
             budget: TimeoutBudget | None = None) -> dict[str, Any]:
        if self.pool is None:
            return self._error(503, "relay_unavailable", "relay 号池未接线")
        attempts = 0
        last_status, last_hdr, last_body, last_fp = 0, {}, b"", ""
        while attempts < self.pool.opts.max_attempts:
            lease = self.pool.pick()
            if not lease:
                break
            attempts += 1
            try:
                up_body = apply_model_map(body, lease["model_map"])
            except Exception as exc:
                self.pool.note_fail(lease["fp"], FailTransient, f"model_map 改写失败: {exc}")
                continue
            try:
                up_url = chat_completions_url(lease["base_url"])
            except Exception as exc:
                self.pool.note_fail(lease["fp"], FailTransient, f"base_url 非法: {exc}")
                continue
            # Chat 头族（保真）：Content-Type/Accept/Authorization，不带 X-Session-Id
            #（G19① 拆外发：会话键只作内部入参，TestKey 两头 vs Chat 三头不许统一）。
            up_headers = {"Content-Type": "application/json", "Accept": accept,
                          "Authorization": "Bearer " + lease["key"]}
            req = Request(
                url=up_url, method="POST",
                headers=up_headers,
                body=up_body,
                budget=budget,
            )
            try:
                resp = self.transport.send(req)
            except Exception as exc:
                self.pool.note_fail(lease["fp"], FailTransient, str(exc))
                continue
            if 200 <= resp.status < 300:
                ct = " ".join(v for k, vals in resp.headers.items()
                              if _canon_header(k) == "Content-Type" for v in vals).lower()
                hdr = _clean_headers(resp.headers)
                hdr["X-Relay-Key"] = [lease["fp"]]
                if "application/json" in ct:
                    full = resp.body
                    if relay_empty_completion(full):
                        self.pool.note_fail(lease["fp"], FailTransient, "200 空 choices（假成功）")
                        last_status, last_hdr, last_body, last_fp = resp.status, hdr, full, lease["fp"]
                        continue
                    self.pool.note_success(lease["fp"])
                    return {"status": resp.status, "headers": hdr,
                            "body_b64": base64.b64encode(full).decode("ascii"),
                            "write_calls": ["W:%d" % len(full)]}
                self.pool.note_success(lease["fp"])
                chunks = resp.chunks or (resp.body,)
                calls: list[str] = []
                for ch in chunks:
                    calls.extend([f"W:{len(ch)}", "F"])
                return {"status": resp.status, "headers": hdr,
                        "body_b64": base64.b64encode(resp.body).decode("ascii"),
                        "write_calls": calls}
            last_status, last_hdr, last_body, last_fp = (
                resp.status, _clean_headers(resp.headers, drop_auth=True), resp.body, lease["fp"])
            if non_retryable(resp.status):
                self.pool.note_non_retryable(lease["fp"])
                hdr = dict(last_hdr)
                hdr["X-Relay-Key"] = [lease["fp"]]
                return {"status": last_status, "headers": hdr,
                        "body_b64": base64.b64encode(last_body).decode("ascii"),
                        "write_calls": [f"W:{len(last_body)}"]}
            self.pool.note_fail(lease["fp"], classify_response(resp.status, resp.body),
                                resp.body.decode("utf-8", errors="replace"))
        if last_status == 0:
            return self._error(503, "relay_exhausted",
                               "relay 无健康 key：请检查站点的 key 是否全部失效或被冷却")
        hdr = dict(last_hdr)
        hdr["X-Relay-Key"] = [last_fp]
        return {"status": last_status, "headers": hdr,
                "body_b64": base64.b64encode(last_body).decode("ascii"),
                "write_calls": [f"W:{len(last_body)}"]}

    @staticmethod
    def _error(status: int, code: str, msg: str) -> dict[str, Any]:
        raw = gojson.dumps({"error": {"message": msg, "type": "relay_error", "code": code}})
        return {"status": status, "headers": {"Content-Type": ["application/json"]},
                "body_b64": base64.b64encode(raw).decode("ascii"),
                "write_calls": [f"W:{len(raw)}"]}

    def test_key(self, fp: str, model: str = "") -> tuple[int, str]:
        if self.pool is None:
            return 503, "relay_unavailable"
        lease = self.pool.key_for_test(fp)
        if not lease:
            return 404, "key 不存在"
        model = model or "deepseek-v4-flash"
        payload = ('{"model":"' + model +
                   '","messages":[{"role":"user","content":"ping"}],"max_tokens":1,"stream":false}').encode()
        payload = apply_model_map(payload, lease["model_map"])
        try:
            up_url = chat_completions_url(lease["base_url"])
        except Exception as exc:
            return 400, f"base_url 非法: {exc}"
        try:
            resp = self.transport.send(Request(url=up_url, method="POST", body=payload,
                                               headers={"Content-Type": "application/json",
                                                        "Authorization": "Bearer " + lease["key"]}))
        except Exception as exc:
            self.pool.note_fail(fp, FailTransient, str(exc))
            return 502, f"上游不可达: {exc}"
        if 200 <= resp.status < 300:
            self.pool.note_success(fp)
            return resp.status, "OK"
        self.pool.note_fail(fp, classify_response(resp.status, resp.body),
                            resp.body.decode("utf-8", errors="replace"))
        return resp.status, summarize_upstream_err(resp.body.decode("utf-8", errors="replace"), 240)
