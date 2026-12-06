#!/usr/bin/env python3
"""WB2A 调度补偿（包 A 过渡顶班脚本）—— 补签到 / 保活，外部计划任务触发。

背景（docs/GoPython对账-缺口台账-20261201.md L1，P0）：
Go 调度器（internal/scheduler/ 六类定时任务）随 Go 全面退役（2026-11-29）消失，
Python 网关（8900）只有 schedule 配置没有执行体，签到/保活断档、账号每日衰减。
本脚本是 A'（Python 移植）落地前的最小补偿顶班——不是第二个调度器：
无 jitter / 无重试 / 无任务台账，只求「到点把该打的 HTTP 打了、结果看得见」。

覆盖范围（与 Go 对照见 README「差异清单」）：
  checkin   workbuddy 每日签到（Go taskCheckin 主体）+ 豆包签到（红线守卫版）
  keepalive workbuddy token 续期（Go taskKeepalive）

豆包签到红线（docs/调研/豆包签到反代失败根因.md，必须遵守）：
  1. 写请求只走 BrowserOnly sidecar /checkin（页面内 fetch），不逆向 a_bogus 签名；
  2. 先只读查 checked_in_today，确认未签才打一次；
  3. 写失败即停——当天不再对该账号发第二次写（失败写可能消耗当天签到资格）；
  4. 710010702 未根治，失败如实上报，不重试、不换姿势硬试。

写入边界（硬约束）：
  - 不动生产 8900 网关进程、不写 config.json、不写 data/ 下在用状态文件
    （data/state.json 仅只读取「禁用」标记用于跳过，Go CheckinAll 同语义）；
  - 允许写的只有四处：
      1) auths/*.json      —— keepalive 刷新后的 token 落盘（Go SaveAtomic 同语义；
                             不落盘则刷新轮换后旧 token 失效风险，续期等于白做）
      2) scripts/wb2a_compensation/logs/   —— 运行日志
      3) scripts/wb2a_compensation/state/  —— 「当日已打过写」幂等闸（只记尝试，防重复盲写）
      4) data/checkin.json + data/usage_checkin.jsonl —— 签到流水（与生产调度器共用
         同一写者 scheduler/checkin_history.py；面板签到流水页的数据源，补上顶班期
         「脚本只写自己 logs 不回写」的断档）

依赖：Python 3.8+ 标准库，无第三方包。凭据现读 auths/ 与 doubao2api/accounts.json，
源码与日志不含任何 token / cookie 明文。

退出码：0 = 全部 ok/already/skipped；1 = 至少一个失败；2 = 配置/自检失败（大声失败）。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

# 共享写者（scheduler/checkin_history.py，标准库模块）：签到流水双写者。
# 脚本以顶层脚本方式运行，需把 scheduler 目录注入 sys.path 后按顶层名导入。
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))  # .../unified-api-v2
_SCHED_DIR = os.path.join(_REPO, "python_migration", "unified_api", "scheduler")
if _SCHED_DIR not in sys.path:
    sys.path.insert(0, _SCHED_DIR)
try:
    from checkin_history import CheckinHistoryStore, append_checkin_log  # type: ignore
except ImportError:  # pragma: no cover - 缺写者时不阻断签到动作本身
    CheckinHistoryStore = None  # type: ignore
    append_checkin_log = None  # type: ignore

# ---------------------------------------------------------------------------
# 常量（对齐 Go 冷备 internal/upstream、internal/dbserver/checkin_campaign.go）
# ---------------------------------------------------------------------------

CN_CHAT_BASE = "https://copilot.tencent.com"
CN_BILLING_BASE = "https://www.codebuddy.cn"
GLOBAL_BASE = "https://www.workbuddy.ai"

DAILY_CHECKIN_PATH = "/v2/billing/meter/daily-checkin"        # CN 路径；global 先试无 /v2
GET_USER_RESOURCE_PATH = "/v2/billing/meter/get-user-resource"
REFRESH_PATH = "/v2/plugin/auth/token/refresh"

# 豆包「今天已签到」识别（Go alreadyCheckinRule：msg 含「已签到」或「already」，大小写不敏感）
ALREADY_MARKERS = ("已签到", "already")

DOUBAO_DETAIL_PATH = "/alice/ug/campaign/v3/detail/"
DOUBAO_SCENE = "pc_incentive_task_mvp_v3"   # campaign_group_code（Go cfg.Checkin.Scene 缺省）
DOUBAO_CHECKIN_TIMEOUT = 60                 # sidecar 冷启动要拉浏览器，放宽到 60s（Go 30s + 余量）
DOUBAO_DETAIL_TIMEOUT = 30
REFRESH_TIMEOUT = 30                        # Go refreshIOTimeout = 30s
METER_TIMEOUT = 30

CHECKIN_REFRESH_SKEW = 600                  # Go checkinRefreshSkew：token 临近过期 10 分钟内先补刷新

DEFAULT_CLIENT_VERSION = "5.5.4"            # Go defaultClientVersion
DEFAULT_CLI_VERSION = "2.137.1"             # Go defaultCliVersion

# Go checkinQuery（dbserver/checkin_campaign.go:117）——只读详情用
DOUBAO_QUERY_BASE = {
    "version_code": "20800",
    "language": "zh",
    "device_platform": "web",
    "doubao_device_platform": "web",
    "aid": "497858",
    "real_aid": "497858",
    "pkg_type": "release_version",
    "pc_version": "2.32.6",
    "doubao_pc_version": "5.72.66",
    "samantha_web": "1",
    "web_platform": "desktop",
    "use-olympus-account": "1",
    "web_tab_id": "0",
    "device_id": "",
    "region": "",
    "sys_region": "",
}
DOUBAO_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) DoubaoDesktop/2.32.6 Chrome/147.0.7727.149 Safari/537.36"
)


def _now() -> _dt.datetime:
    return _dt.datetime.now().astimezone()


def _today() -> str:
    # 上游每日重置按 CST 自然日（Go travelDay 同口径；本机即 +8）
    return _now().strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# 运行配置：路径与上游 base，环境变量可覆盖（失败路径演练指向本地假端点）
# ---------------------------------------------------------------------------

class Config:
    def __init__(self) -> None:
        here = os.path.dirname(os.path.abspath(__file__))
        repo = os.path.dirname(os.path.dirname(here))  # scripts/wb2a_compensation/ -> 仓库根

        self.repo_root = repo
        self.auths_dir = os.environ.get("WB2A_COMP_AUTHS_DIR") or os.path.join(repo, "auths")
        self.doubao_accounts = os.environ.get("WB2A_COMP_DOUBAO_ACCOUNTS") or os.path.join(
            repo, "doubao2api", "accounts.json")
        self.state_file = os.environ.get("WB2A_COMP_STATE_FILE") or os.path.join(repo, "data", "state.json")
        self.log_dir = os.environ.get("WB2A_COMP_LOG_DIR") or os.path.join(here, "logs")
        self.state_dir = os.environ.get("WB2A_COMP_STATE_DIR") or os.path.join(here, "state")
        # 签到流水双写者落点（与生产调度器共用 scheduler/checkin_history.py）。
        self.checkin_ledger = os.environ.get("WB2A_COMP_CHECKIN_LEDGER") or os.path.join(
            repo, "data", "checkin.json")
        self.doubao_ledger = os.environ.get("WB2A_COMP_DOUBAO_LEDGER") or os.path.join(
            repo, "data", "usage_checkin.jsonl")

        self.chat_base = os.environ.get("WB2A_COMP_CHAT_BASE") or CN_CHAT_BASE
        self.billing_base = os.environ.get("WB2A_COMP_BILLING_BASE") or CN_BILLING_BASE
        self.doubao_base = os.environ.get("WB2A_COMP_DOUBAO_BASE") or "https://www.doubao.com"
        self.sidecar = os.environ.get("WB2A_COMP_SIDECAR") or "http://127.0.0.1:8909"
        self.doubao_scene = os.environ.get("WB2A_COMP_DOUBAO_SCENE") or DOUBAO_SCENE

        self.client_version = os.environ.get("WB2A_COMP_CLIENT_VERSION") or DEFAULT_CLIENT_VERSION
        self.cli_version = os.environ.get("WB2A_COMP_CLI_VERSION") or DEFAULT_CLI_VERSION
        self.device_token = os.environ.get("WB2A_COMP_DEVICE_TOKEN") or ""
        # 严格模式：workbuddy 签到写也启用「当日只打一次，失败即停」（默认关，照 Go 双窗口语义）
        self.strict_failstop = os.environ.get("WB2A_COMP_STRICT_FAILSTOP", "") == "1"

        self._load_config_overrides(repo)

    def _load_config_overrides(self, repo: str) -> None:
        """只读读取 config.json 的 upstream 覆盖项（UA 指纹保真）；缺失/损坏不致命。"""
        path = os.environ.get("WB2A_COMP_CONFIG") or os.path.join(repo, "config.json")
        try:
            with open(path, "r", encoding="utf-8") as f:
                up = json.load(f).get("upstream") or {}
        except (OSError, ValueError):
            return
        if up.get("client_version"):
            self.client_version = up["client_version"]
        if up.get("cli_version"):
            self.cli_version = up["cli_version"]
        if up.get("device_token"):
            self.device_token = up["device_token"]
        elif up.get("device_token_file"):
            try:
                with open(up["device_token_file"], "r", encoding="utf-8") as f:
                    self.device_token = f.read().strip()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 日志：结构化单行、绝不落 token/cookie 明文（工程门禁 E16）
# ---------------------------------------------------------------------------

class Logger:
    def __init__(self, log_dir: str) -> None:
        os.makedirs(log_dir, exist_ok=True)
        self.path = os.path.join(log_dir, "wb2a-compensate-%s.log" % _today())

    def log(self, level: str, surface: str, account: str, result: str, detail: str = "") -> None:
        line = "%s %-5s surface=%s account=%s result=%s%s" % (
            _now().isoformat(timespec="seconds"), level, surface, account, result,
            (" detail=" + detail) if detail else "")
        print(line, flush=True)
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as e:  # 日志写失败必须出声，但不拖垮任务本身
            print("WARN log-write-failed: %s" % e, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# HTTP 底座：全部带超时（E11），错误归一化为 (status|None, body_text)（E06 不静默）
# ---------------------------------------------------------------------------

def http_post(url: str, headers: dict, body: bytes, timeout: float):
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(1 << 20).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(1 << 20).decode("utf-8", "replace")
        except OSError:
            raw = ""
        return e.code, raw
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, "network-error: %s" % e


def parse_envelope(text: str):
    """上游统一信封 {code,msg,data}；解析失败返回 None（调用方按失败处理）。"""
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    return doc


def is_already(msg: str) -> bool:
    low = (msg or "").lower()
    return any(m.lower() in low for m in ALREADY_MARKERS)


# ---------------------------------------------------------------------------
# workbuddy 请求头（对齐 Go internal/upstream/headers.go）
# ---------------------------------------------------------------------------

def _stable_id(uid: str, purpose: str) -> str:
    # Go deriveAccountStableID：sha256("wb2a:" + purpose + ":" + uid) 取前 18 字节 = 36 hex
    return hashlib.sha256(("wb2a:%s:%s" % (purpose, uid)).encode("utf-8")).hexdigest()[:36]


def _common_headers(cfg: Config, acct: dict) -> dict:
    uid = acct["uid"]
    realm = acct.get("realm") or "cn"
    if realm == "global":
        origin, lang, platform = "https://www.workbuddy.ai", "en-US", "WorkBuddy AI"
    else:
        origin, lang, platform = "https://www.codebuddy.cn", "zh-CN", "WorkBuddy"
    ua = "WorkBuddy/%s %s/%s CLI/%s" % (cfg.client_version, platform, cfg.client_version, cfg.cli_version)
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": origin,
        "Referer": origin + "/",
        "User-Agent": ua,
        "X-CodeBuddy-Request": "1",
        "Accept-Language": lang,
    }
    if uid:
        h["X-Machine-ID"] = _stable_id(uid, "machine")
        h["X-Session-ID"] = _stable_id(uid, "session")
    return h


def refresh_headers(cfg: Config, acct: dict) -> dict:
    # Go RefreshHeaders：CommonHeaders + X-Refresh-Token（唯一允许出现处）+ 渠道标识
    h = _common_headers(cfg, acct)
    h["X-Refresh-Token"] = acct["refresh_token"]
    if acct.get("enterprise_id"):
        h["X-Enterprise-Id"] = acct["enterprise_id"]
    h["X-Auth-Refresh-Source"] = "plugin"
    return h


def billing_headers(cfg: Config, acct: dict) -> dict:
    # Go BillingHeaders（billing 域单独成组，不走 CommonHeaders）
    h = {
        "Authorization": "Bearer " + acct["access_token"],
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-CodeBuddy-Request": "1",
        "Accept-Language": "en-US" if (acct.get("realm") or "cn") == "global" else "zh-CN",
        # billing 白名单类 UA：单段 WorkBuddy/<ver>（Go billingUA 同形）
        "User-Agent": "WorkBuddy/%s" % cfg.client_version,
    }
    if acct["uid"]:
        h["X-User-Id"] = acct["uid"]
    if acct.get("enterprise_id"):
        h["X-Enterprise-Id"] = acct["enterprise_id"]
        h["X-Tenant-Id"] = acct["enterprise_id"]
    if acct.get("domain"):
        h["X-Domain"] = acct["domain"]
    if cfg.device_token:
        h["X-Device-Token"] = cfg.device_token
    return h


# ---------------------------------------------------------------------------
# workbuddy 凭据：读 auths/*.json（结构 {account:{...}, auth:{...}}），刷新后原子回写
# ---------------------------------------------------------------------------

def load_workbuddy_accounts(cfg: Config):
    out = []
    if not os.path.isdir(cfg.auths_dir):
        return out
    for name in sorted(os.listdir(cfg.auths_dir)):
        if not (name.startswith("workbuddy-") and name.endswith(".json")):
            continue
        path = os.path.join(cfg.auths_dir, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError) as e:
            print("WARN auth-file-unreadable %s: %s" % (name, e), file=sys.stderr)
            continue
        a, au = doc.get("account") or {}, doc.get("auth") or {}
        out.append({
            "file": path,
            "name": name,
            "uid": a.get("uid") or "",
            "nickname": a.get("nickname") or "",
            "enterprise_id": a.get("enterpriseId") or "",
            "access_token": au.get("accessToken") or "",
            "refresh_token": au.get("refreshToken") or "",
            "domain": au.get("domain") or "",
            "realm": au.get("realm") or "cn",
            "expires_at": int(au.get("expiresAt") or 0),
            "doc": doc,
        })
    return out


def persist_auth(acct: dict, access: str, refresh: str, domain: str, expires_at: int) -> None:
    """Go SaveAtomic 同语义：只更新 auth 段四个字段，临时文件 + os.replace 原子换名。"""
    doc = acct["doc"]
    au = doc.setdefault("auth", {})
    au["accessToken"] = access
    if refresh:
        au["refreshToken"] = refresh
        acct["refresh_token"] = refresh
    if domain:
        au["domain"] = domain
        acct["domain"] = domain
    if expires_at > 0:
        au["expiresAt"] = expires_at
        acct["expires_at"] = expires_at
    acct["access_token"] = access
    d = os.path.dirname(acct["file"])
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".wb2a-auth-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, acct["file"])
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# ---------------------------------------------------------------------------
# data/state.json 只读：跳过禁用账号（Go CheckinAll「禁用的跳过」同语义；绝不写回）
# ---------------------------------------------------------------------------

def load_disabled_uids(cfg: Config) -> set:
    try:
        with open(cfg.state_file, "r", encoding="utf-8") as f:
            accounts = (json.load(f).get("accounts") or {})
    except (OSError, ValueError):
        return set()
    out = set()
    for uid, st in accounts.items():
        if isinstance(st, dict) and (st.get("disabled") or st.get("manual_disabled")):
            out.add(uid)
    return out


# ---------------------------------------------------------------------------
# 当日「写已打过」幂等闸：豆包严格启用；workbuddy 默认关（Go 双窗口语义），严格模式可开
# 仅落在本脚本自己的 state/ 目录，不碰 data/
# ---------------------------------------------------------------------------

class DayGate:
    def __init__(self, state_dir: str, log: Logger) -> None:
        self.path = os.path.join(state_dir, "write-attempts-%s.json" % _today())
        self.log = log
        self.data = {"doubao": {}, "workbuddy": {}}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            for k in self.data:
                if isinstance(loaded.get(k), dict):
                    self.data[k] = loaded[k]
        except (OSError, ValueError):
            pass

    def attempted(self, surface: str, account: str) -> bool:
        return account in self.data.get(surface, {})

    def mark(self, surface: str, account: str, outcome: str) -> None:
        self.data.setdefault(surface, {})[account] = {
            "at": _now().isoformat(timespec="seconds"), "outcome": outcome}
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path), prefix=".wb2a-gate-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError as e:
            self.log.log("WARN", "gate", account, "state-write-failed", str(e))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


# ---------------------------------------------------------------------------
# workbuddy 保活（Go runKeepalive）：全量刷新 token + 原子落盘
# ---------------------------------------------------------------------------

def do_refresh(cfg: Config, log: Logger, acct: dict):
    """返回 (result, detail)：result ∈ ok/fail。无自动重试（写轮换，零重试红线）。"""
    if not acct["refresh_token"]:
        return "skipped", "no refresh token"
    status, body = http_post(cfg.chat_base + REFRESH_PATH,
                             refresh_headers(cfg, acct), b"", REFRESH_TIMEOUT)
    if status is None:
        return "fail", body[:160]
    env = parse_envelope(body)
    if env is None:
        return "fail", "http %s unparseable body" % status
    if status >= 400 or env.get("code", -1) != 0:
        return "fail", "http %s code=%s msg=%s" % (status, env.get("code"), str(env.get("msg", ""))[:120])
    data = env.get("data") or {}
    access = data.get("accessToken") or ""
    if not access:
        return "fail", "refresh_failed: no accessToken in response"
    expires_in = int(data.get("expiresIn") or 0)
    # Go：expiresIn 缺省/超 10 年按脏值处理，保留旧过期时间（防刷新风暴）
    expires_at = 0
    if 0 < expires_in < 10 * 365 * 24 * 3600:
        expires_at = int(_now().timestamp()) + expires_in
    try:
        persist_auth(acct, access, data.get("refreshToken") or "", data.get("domain") or "", expires_at)
    except OSError as e:
        # token 已刷到手但落盘失败必须暴露（Go「刷新成功但落盘失败：重启会用旧 token」）
        return "fail", "refreshed but save failed: %s" % e
    return "ok", "token rotated, expires_in=%s" % expires_in


def run_keepalive(cfg: Config, log: Logger, args) -> int:
    accounts = load_workbuddy_accounts(cfg)
    if not accounts:
        log.log("ERROR", "keepalive", "-", "config", "no workbuddy accounts in %s" % cfg.auths_dir)
        return 2
    disabled = load_disabled_uids(cfg)
    fails = 0
    for acct in accounts:
        tag = acct["uid"][:8] or acct["name"]
        if acct["uid"] in disabled:
            log.log("INFO", "keepalive", tag, "skipped", "disabled in state.json")
            continue
        if args.dry_run:
            left = acct["expires_at"] - int(_now().timestamp())
            log.log("INFO", "keepalive", tag, "dry-run", "expires_in=%ds (no write)" % left)
            continue
        result, detail = do_refresh(cfg, log, acct)
        log.log("INFO" if result != "fail" else "ERROR", "keepalive", tag, result, detail)
        if result == "fail":
            fails += 1
    log.log("INFO", "keepalive", "-", "done", "total=%d fail=%d" % (len(accounts), fails))
    return 1 if fails else 0


# ---------------------------------------------------------------------------
# workbuddy 签到（Go CheckinAll 主体）：签到 + 余额只读记录
# ---------------------------------------------------------------------------

def meter_path(base_path: str, realm: str):
    # Go billingMeterPaths/checkinMeterPaths：CN 只走 /v2；global 先试无 /v2 再回落
    if realm == "global":
        return [base_path.replace("/v2/", "/", 1), base_path]
    return [base_path]


def workbuddy_checkin_one(cfg: Config, log: Logger, acct: dict) -> dict:
    tag = acct["uid"][:8] or acct["name"]
    realm = acct.get("realm") or "cn"

    # Go CheckinAll：token 临近过期先补刷新（否则 401 白跑）；刷新失败但 token 仍有效则继续
    if acct["expires_at"] and acct["expires_at"] - int(_now().timestamp()) < CHECKIN_REFRESH_SKEW:
        r, d = do_refresh(cfg, log, acct)
        if r == "fail" and acct["expires_at"] - int(_now().timestamp()) < 0:
            log.log("ERROR", "checkin", tag, "fail", "refresh: " + d)
            return {"outcome": "fail", "detail": "refresh: " + d, "credits": None}
        log.log("INFO", "checkin", tag, "pre-refresh-" + r, d)

    result = "fail"
    detail = ""
    for path in meter_path(DAILY_CHECKIN_PATH, realm):
        base = cfg.billing_base
        status, body = http_post(base + path, billing_headers(cfg, acct), b"{}", METER_TIMEOUT)
        if status is None:
            detail = body[:160]
            break
        env = parse_envelope(body)
        if env is None:
            detail = "http %s unparseable body" % status
            break
        if status == 404 and realm == "global":
            continue  # global 路径回落（Go billingMeterJSON 语义）
        if status >= 400 or env.get("code", -1) != 0:
            msg = str(env.get("msg", ""))[:120]
            if is_already(msg):
                result, detail = "already", ""
            else:
                detail = "http %s code=%s msg=%s" % (status, env.get("code"), msg)
            break
        result, detail = "ok", ""
        break

    # 余额只读记录（Go 会回写 state.json 解冻/记账——顶班版不写在用状态文件，见差异清单）
    st, body = http_post(cfg.billing_base + GET_USER_RESOURCE_PATH, billing_headers(cfg, acct),
                         json.dumps({"PageNumber": 1, "PageSize": 100, "ProductCode": "p_tcaca",
                                     "Status": [0, 3],
                                     "PackageEndTimeRangeBegin": _now().strftime("%Y-%m-%d %H:%M:%S"),
                                     "PackageEndTimeRangeEnd": (_now() + _dt.timedelta(days=365 * 101))
                                     .strftime("%Y-%m-%d %H:%M:%S")}).encode("utf-8"), METER_TIMEOUT)
    res_note = "resource-read-failed"
    credits = None
    if st is not None:
        env = parse_envelope(body)
        try:
            accts = ((env or {}).get("data") or {}).get("Response", {}).get("Data", {}).get("Accounts") or []
            remain = sum(int(a.get("CapacityRemain") or 0) for a in accts)
            credits = remain
            res_note = "credits_remain=%d (raw sum, read-only)" % remain
        except (AttributeError, TypeError, ValueError):
            res_note = "resource-parse-failed"

    log.log("INFO" if result != "fail" else "ERROR", "checkin", tag, result,
            (detail + "; " if detail else "") + res_note)
    return {"outcome": result, "detail": detail, "credits": credits}


def run_checkin_workbuddy(cfg: Config, log: Logger, gate: DayGate, args) -> int:
    accounts = load_workbuddy_accounts(cfg)
    disabled = load_disabled_uids(cfg)
    started = _now()
    results = []
    fails = 0
    for acct in accounts:
        tag = acct["uid"][:8] or acct["name"]
        if acct["uid"] in disabled:
            log.log("INFO", "checkin", tag, "skipped", "disabled in state.json")
            results.append(_wb_result_entry(acct, "skipped", "disabled in state.json", None))
            continue
        if args.dry_run:
            log.log("INFO", "checkin", tag, "dry-run", "no write")
            continue
        if cfg.strict_failstop and gate.attempted("workbuddy", tag):
            log.log("INFO", "checkin", tag, "skipped", "strict fail-stop: already attempted today")
            results.append(_wb_result_entry(acct, "skipped", "strict fail-stop: already attempted today", None))
            continue
        r = workbuddy_checkin_one(cfg, log, acct)
        outcome = r["outcome"]
        results.append(_wb_result_entry(acct, outcome, r["detail"], r["credits"]))
        if cfg.strict_failstop and outcome in ("ok", "already", "fail"):
            gate.mark("workbuddy", tag, outcome)
        if outcome == "fail":
            fails += 1

    # 流水回写（共享写者 scheduler/checkin_history.py）：workbuddy 批 → CheckinRecord。
    if results and CheckinHistoryStore is not None:
        report = {
            "total": len(results),
            "ok": sum(1 for r in results if r["status"] == "ok"),
            "already": sum(1 for r in results if r["status"] == "already"),
            "fail": sum(1 for r in results if r["status"] == "fail"),
            "skipped": sum(1 for r in results if r["status"] == "skipped"),
            "results": results,
        }
        try:
            store = CheckinHistoryStore(cfg.checkin_ledger)
            store.load()
            store.append(report, started, _now())
        except Exception as e:  # 流水回写失败不阻断签到动作本身（顶班保动作优先）
            log.log("WARN", "checkin", "-", "ledger-write-failed", str(e))
    return 1 if fails else 0


def _wb_result_entry(acct: dict, status: str, detail: str, credits) -> dict:
    """Go CheckinResult 同构（uid/nickname/realm/status/credits?/detail?）。"""
    entry = {
        "uid": acct.get("uid") or "",
        "nickname": acct.get("nickname") or acct.get("name") or "",
        "realm": acct.get("realm") or "cn",
        "status": status,
    }
    if credits is not None:
        entry["credits"] = credits
    if detail:
        entry["detail"] = detail
    return entry


# ---------------------------------------------------------------------------
# 豆包签到（红线守卫版）：只读 detail -> 未签才打一次 sidecar /checkin -> 写后只读回查
# ---------------------------------------------------------------------------

def doubao_cookie_map(cookie: str) -> dict:
    out = {}
    for part in cookie.split("; "):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v
    return out


def doubao_detail(cfg: Config, cookie: str):
    """只读活动详情（Go campaignDetail 同构）：POST detail，返回 (state|None, err)。"""
    cm = doubao_cookie_map(cookie)
    q = dict(DOUBAO_QUERY_BASE)
    for k in ("msToken", "web_id", "tea_uuid"):
        if cm.get(k):
            q[k] = cm[k]
    if cm.get("s_v_web_id"):
        q["fp"] = cm["s_v_web_id"]
    url = cfg.doubao_base + DOUBAO_DETAIL_PATH + "?" + urllib.parse.urlencode(q)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.doubao.com/pc/agent-explore",
        "Origin": "https://www.doubao.com",
        "User-Agent": DOUBAO_UA,
        "Cookie": cookie,
    }
    body = json.dumps({"campaign_group_code": cfg.doubao_scene}).encode("utf-8")
    status, text = http_post(url, headers, body, DOUBAO_DETAIL_TIMEOUT)
    if status is None:
        return None, text[:160]
    if status >= 400:
        return None, "http %s" % status
    try:
        tasks = (json.loads(text).get("data") or {}).get("tasks") or []
    except (ValueError, AttributeError):
        return None, "unparseable detail body"
    st = {"has_sign": False, "checked_in": False, "continuous": 0, "reward": 0}
    for raw in tasks:
        if not isinstance(raw, dict):
            continue
        if raw.get("campaign_code") == "daily_signin":
            st["has_sign"] = True
            d = raw.get("daily_checkin") or {}
            st["checked_in"] = bool(d.get("checked_in_today"))
            st["continuous"] = int(d.get("continuous_days") or 0)
            st["reward"] = int((d.get("reward") or {}).get("reward_amount") or 0)
    return st, ""


def doubao_sidecar_checkin(cfg: Config, name: str, cookie: str, device_id: str):
    """唯一写路径：sidecar 页面内 fetch。返回 (outcome, detail)，outcome ∈
    ok/already/confirming/fail。调用方保证本账号当日只调用一次。"""
    body = json.dumps({"account": name, "cookie": cookie, "device_id": device_id or "",
                       "scene": cfg.doubao_scene}).encode("utf-8")
    status, text = http_post(cfg.sidecar + "/checkin",
                             {"Content-Type": "application/json"}, body, DOUBAO_CHECKIN_TIMEOUT)
    if status is None:
        return "fail", "sidecar unreachable: " + text[:140]
    try:
        env = json.loads(text)
    except ValueError:
        return "fail", "sidecar http %s unparseable" % status
    err = str(env.get("error") or "")
    if err:
        if "710010702" in err:
            return "fail", "710010702 服务端拒绝（未根治）：不重试，避免消耗当天签到资格"
        return "fail", "sidecar error: " + err[:160]
    if status != 200 and env.get("status") not in (0, 200):
        return "fail", "sidecar http %s" % status
    data = env.get("data")
    if data is None:
        return "fail", "sidecar data empty"
    if data.get("idempotent"):
        return "already", "server idempotent, days=%s" % data.get("continuous_days")
    if not data.get("checked_in"):
        return "confirming", "receipt not confirmed"
    return "ok", "days=%s reward=%s" % (data.get("continuous_days"), data.get("reward_amount"))


def _doubao_ledger_row(cfg: Config, name: str, outcome: str, detail: str,
                       reward=None, days=None) -> None:
    """豆包逐号 → usage_checkin.jsonl（dbserver checkinResult 同构）。

    status 映射 Go 侧枚举：ok/already/no_campaign/error；其余（skipped/fail/
    confirming/confirmed）按语义落 error 或 no_campaign。message 原样沿用日志文案。
    """
    if append_checkin_log is None:
        return
    if outcome in ("ok", "already", "no_campaign"):
        status = outcome
    elif outcome == "confirming":
        status = "error"  # 写已发但未确认——记 error 供面板警示，不伪 ok
    elif outcome == "confirmed":
        status = "ok"
    else:
        status = "error"  # fail / skipped / 其它
    if reward is None:
        m = re.search(r"reward=(\S+)", detail)
        reward = m.group(1) if m else None
    if days is None:
        m = re.search(r"days=(\d+)", detail)
        days = int(m.group(1)) if m else None
    row = {"name": name, "status": status, "message": detail, "ts": int(_now().timestamp())}
    if reward not in (None, ""):
        row["reward"] = str(reward)
    if days not in (None, 0):
        row["days"] = int(days)
    try:
        append_checkin_log(cfg.doubao_ledger, row)
    except Exception as e:  # 流水回写失败不阻断签到动作本身
        log_warn = "WARN ledger-write-failed: %s" % e
        print(log_warn, file=sys.stderr, flush=True)


def run_checkin_doubao(cfg: Config, log: Logger, gate: DayGate, args) -> int:
    try:
        with open(cfg.doubao_accounts, "r", encoding="utf-8") as f:
            accounts = json.load(f).get("accounts") or []
    except (OSError, ValueError) as e:
        log.log("ERROR", "checkin", "-", "config", "doubao accounts unreadable: %s" % e)
        return 2
    fails = 0
    for item in accounts:
        name = item.get("name") or "unnamed"
        cookie = item.get("cookie") or ""
        if not cookie:
            log.log("INFO", "checkin", name, "skipped", "no cookie")
            _doubao_ledger_row(cfg, name, "skipped", "no cookie")
            continue

        # 红线第 1 步：先只读查 checked_in_today（详情读失败 → 不写，绝不盲签）
        st, err = doubao_detail(cfg, cookie)
        if st is None:
            log.log("WARN", "checkin", name, "skipped", "detail read failed, skip write (no blind checkin): " + err)
            _doubao_ledger_row(cfg, name, "skipped", "detail read failed, skip write (no blind checkin): " + err)
            continue
        if not st["has_sign"]:
            log.log("INFO", "checkin", name, "no_campaign", "no daily_signin task in detail")
            _doubao_ledger_row(cfg, name, "no_campaign", "no daily_signin task in detail")
            continue
        if st["checked_in"]:
            log.log("INFO", "checkin", name, "already", "checked_in_today=true (read guard)")
            _doubao_ledger_row(cfg, name, "already", "checked_in_today=true (read guard)",
                               days=st.get("continuous"))
            continue
        if args.dry_run:
            log.log("INFO", "checkin", name, "dry-run", "unchecked, would write once (no write)")
            continue

        # 红线第 3 步：当日写尝试幂等闸——打过一次（无论成败）今天就不再打
        if gate.attempted("doubao", name):
            prev = gate.data["doubao"][name]
            log.log("INFO", "checkin", name, "skipped",
                    "write already attempted today at %s outcome=%s (fail-stop, no blind retry)"
                    % (prev.get("at"), prev.get("outcome")))
            _doubao_ledger_row(cfg, name, "skipped",
                               "write already attempted today at %s outcome=%s (fail-stop, no blind retry)"
                               % (prev.get("at"), prev.get("outcome")))
            continue

        # Go 同款前置：cookie 缺 msToken 时拒写（缺签名上下文，写了必 710010702）
        if not doubao_cookie_map(cookie).get("msToken"):
            log.log("WARN", "checkin", name, "skipped", "cookie missing msToken, refuse write")
            _doubao_ledger_row(cfg, name, "skipped", "cookie missing msToken, refuse write")
            continue

        outcome, detail = doubao_sidecar_checkin(cfg, name, cookie, item.get("device_id") or "")
        gate.mark("doubao", name, outcome)  # 写已发出：无论结果，当日不再打第二次
        log.log("ERROR" if outcome == "fail" else "INFO", "checkin", name, outcome, detail)

        if outcome == "fail":
            _doubao_ledger_row(cfg, name, "fail", detail)
            fails += 1
            continue

        # 写后只读回查（Go「只认官方详情 checked_in_today」），回查失败不再写
        st2, err2 = doubao_detail(cfg, cookie)
        if st2 is None:
            log.log("WARN", "checkin", name, "confirming", "write submitted, read-back failed: " + err2)
            _doubao_ledger_row(cfg, name, "confirming", "write submitted, read-back failed: " + err2)
        elif st2["checked_in"]:
            log.log("INFO", "checkin", name, "confirmed", "checked_in_today=true after write")
            _doubao_ledger_row(cfg, name, "confirmed", "checked_in_today=true after write",
                               days=st2.get("continuous"))
        else:
            log.log("WARN", "checkin", name, "confirming", "write submitted, detail not yet checked_in")
            _doubao_ledger_row(cfg, name, "confirming", "write submitted, detail not yet checked_in")
    return 1 if fails else 0


# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="WB2A 调度补偿顶班：补签到 / 保活")
    ap.add_argument("action", choices=["checkin", "keepalive", "all"])
    ap.add_argument("--only", choices=["workbuddy", "doubao"], help="checkin 只跑指定一侧")
    ap.add_argument("--dry-run", action="store_true", help="只读探测，不发任何写（非验收路径）")
    args = ap.parse_args()

    cfg = Config()
    # 配置错误大声失败（E18）：目录不存在直接退 2，不静默降级
    if not os.path.isdir(cfg.auths_dir):
        print("FATAL auths dir not found: %s" % cfg.auths_dir, file=sys.stderr)
        return 2
    os.makedirs(cfg.state_dir, exist_ok=True)
    log = Logger(cfg.log_dir)
    gate = DayGate(cfg.state_dir, log)
    log.log("INFO", args.action, "-", "run-start",
            "dry_run=%s only=%s strict_failstop=%s" % (args.dry_run, args.only, cfg.strict_failstop))

    rc = 0
    if args.action in ("keepalive", "all"):
        rc = max(rc, run_keepalive(cfg, log, args))
    if args.action in ("checkin", "all"):
        if args.only != "doubao":
            rc = max(rc, run_checkin_workbuddy(cfg, log, gate, args))
        if args.only != "workbuddy":
            rc = max(rc, run_checkin_doubao(cfg, log, gate, args))
    log.log("INFO", args.action, "-", "run-end", "exit=%d" % rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
