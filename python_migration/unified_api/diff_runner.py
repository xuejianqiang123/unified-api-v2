"""阶段 1 总对拍 runner：加载 golden → 调 Python 实现 → 逐 case PASS/FAIL。

用法（任意 CWD）：
    python python_migration/unified_api/diff_runner.py

退出码 0 仅当全部 case PASS（P0 语义差=0）。不使用 skip/xfail 制造假绿：
任何 FAIL 都打印 case_id + source_go_test 并以退出码 1 结束。

P0 语义（必须 0 差）：字节截断 / 默认值哨兵 / JSON 精度与 HTML 转义 /
realm 逃生门不污染 backfill / 守卫原 bytes 身份。
"""

from __future__ import annotations

import base64
import fnmatch
import json
import os
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import (  # noqa: E402
    auth, config, dbpool, gojson, logfmt, pool, prompt, redisstore, relay, session_ids,
    taskledger, upstream, upstream_refresh,
)
from python_migration.unified_api.testkit import (  # noqa: E402
    FakeFS, LogSink, SaltProvider,
)

_GOLDEN = _HERE / "golden"

# 每个 P0 类别至少要有 1 条通过的 case 才算证明覆盖。
_P0_CASES = {
    "字节截断/UTF8 rune 边界": {"LOGFMT-T02", "LOGFMT-T03", "LOGFMT-U01"},
    "默认值哨兵(issue #49)": {"SCHED-O01", "SCHED-O02", "SCHED-N04"},
    "JSON 精度/HTML 转义": {"CODEC-02", "CODEC-03", "CODEC-05", "CODEC-06"},
    "realm 逃生门不污染 backfill": {"AUTH-05", "AUTH-10"},
    "守卫原 bytes 身份": {"PROMPT-R06", "PROMPT-R07", "PROMPT-A09", "PROMPT-A11"},
    "dbpool Deterministic 真语义": {"POOL-01", "POOL-02", "POOL-03", "POOL-11"},
    "taskledger 哨兵与 CST": {"LEDGER-02", "LEDGER-03", "LEDGER-04", "LEDGER-05", "LEDGER-10"},
    "session FNV-1a UTF-8 字节溢出": {"SESSION-G19", "SESSION-G20", "SESSION-G21"},
    "session RawMessage 原始字节签名": {"SESSION-G11", "SESSION-G12", "SESSION-G13", "SESSION-G14"},
    "session salt 未注入只做关系断言": {"SESSION-G22", "SESSION-G23", "SESSION-G24"},
    "auth backfill 字面空串": {"AUTH-C4-G11", "AUTH-C4-G12", "AUTH-C4-G13"},
    "auth C4 落盘字节与守卫": {"AUTH-C4-G01", "AUTH-C4-G02", "AUTH-C4-G03", "AUTH-C4-G04"},
    "三段协议 AND 判据": {"UPSTREAM-G08", "UPSTREAM-G09", "UPSTREAM-G10"},
    # 阶段 3 S1 relay P0（RLY 系列）
    "RLY-H06 历史欠费可自愈": {"RLY-H06"},
    "RLY-H07 认证老数据不可误解除": {"RLY-H07-A", "RLY-H07-B", "RLY-H07-C"},
    "RLY-Q04 额度未知不避让": {"RLY-Q04"},
    "RLY-Q07 浮点容差判耗尽": {"RLY-Q07-EXHAUST", "RLY-Q07-REMAIN"},
    "RLY-P03 站内只选最高 priority": {"RLY-P03"},
    "RLY-H01 额度刷新提前解除冷却": {"RLY-H01"},
    "RLY Health 三态": {"RLY-HEALTH-01", "RLY-HEALTH-02", "RLY-HEALTH-03"},
    "RLY maskKey UTF-8 字节切片": {"RLY-MASK-01"},
    # 阶段 3 S2 pool P0（PL 系列）
    "PL-C01 Disable 清冷却域": {"PL-C01"},
    "PL-C02 Disable 保留熔断域": {"PL-C02"},
    "PL-W01 加权定点 int(w*1e6+0.5)": {"PL-W01"},
    "PL-D06 inFlight CAS 幂等": {"PL-D06"},
    "PL-WATCH watch 显式调度热重载": {"PL-WATCH"},
    # 阶段 3 S3 upstream P0（UPS 系列）
    "UPS cache_key 按账号隔离的 UTF-8 字节键": {"UPS-CACHE-01", "UPS-CACHE-02"},
    "UPS payload 强制 stream + 物料归一化": {"UPS-PAYLOAD-01", "UPS-PAYLOAD-02", "UPS-PAYLOAD-03"},
    "UPS hint 11133/11135 先于 Kind 表": {"UPS-HINT-01", "UPS-HINT-02"},
    "UPS Classify 分层从严到宽": {"UPS-CLASS-01", "UPS-CLASS-02"},
    "UPS context/effort 静态表按 realm 分表": {"UPS-CTX-01", "UPS-EFFORT-01", "UPS-EFFORT-02"},
    "UPS ParseRetryAfter/ParseRateReset": {"UPS-RETRY-01", "UPS-RATE-01"},
    "UPS SSE Aggregate 忽略 id/created": {"UPS-SSE-01"},
    "UPS 固定 UTC+8 时区与 CST 自然日": {"UPS-TZ-01", "UPS-TZ-02"},
}


@dataclass
class Result:
    case_id: str
    ok: bool
    detail: str = ""


def _load(name: str) -> dict[str, Any]:
    with (_GOLDEN / f"{name}.json").open(encoding="utf-8") as fh:
        return json.load(fh)


def _fail(case_id: str, got: Any, want: Any) -> Result:
    g, w = repr(got), repr(want)
    if len(g) > 300:
        g = g[:300] + "..."
    if len(w) > 300:
        w = w[:300] + "..."
    return Result(case_id, False, f"got={g} want={w}")


# ---- logfmt ----

def _run_logfmt(case: dict[str, Any]) -> Result:
    fn = getattr(logfmt, case["input"]["fn"])
    got = fn(**case["input"]["args"])
    want = case["expected"]["result"]
    return Result(case["case_id"], got == want) if got == want else _fail(case["case_id"], got, want)


# ---- schedule ----

def _run_schedule(case: dict[str, Any]) -> Result:
    inp = case["input"]
    base = config.default_schedule() if inp["base"] == "default" else config.Schedule()
    s = config.schedule_from_json(inp["overlay"], base)
    try:
        if inp["normalize"]:
            config.normalize(s)
    except ValueError as exc:
        msg = str(exc)
        want = case["expected"]
        if "error" in want and msg == want["error"]:
            if "error_contains" in want and want["error_contains"] not in msg:
                return _fail(case["case_id"], msg, f"包含 {want['error_contains']!r}")
            return Result(case["case_id"], True)
        return _fail(case["case_id"], msg, want.get("error"))
    got = asdict(s)
    want = case["expected"].get("schedule")
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- auth ----

def _auth_obj(groups):
    return auth.Auth(groups=groups) if groups is not None else None


def _snapshot(a: auth.Auth) -> dict[str, Any]:
    return {
        "access_token": auth.access_token_value(a),
        "refresh_token": auth.refresh_token_value(a),
        "expires_at": auth.expires_at_value(a),
        "domain": auth.domain_value(a),
        "realm": auth.realm_stored(a),
        "uid": a.uid,
        "enterprise_id": a.enterprise_id,
        "nickname": a.nickname,
        "file_path": a.file_path,
        "device_token": a.device_token,
        "groups": auth.groups_value(a),
    }


def _raw_bytes(raw: dict[str, Any]) -> bytes:
    return json.dumps(raw, ensure_ascii=False).encode("utf-8")


def _run_auth(case: dict[str, Any]) -> Result:
    fn = case["input"]["fn"]
    results: list[Any] = []
    try:
        for call in case["input"]["calls"]:
            if fn == "parse":
                try:
                    results.append({"ok": True, "auth": _snapshot(auth.parse(_raw_bytes(call["raw"])))})
                except auth.AuthParseError as exc:
                    results.append({"ok": False, "error": exc.message})
            elif fn == "resolve_realm":
                results.append(auth.resolve_realm(call["explicit"], call["domain"]))
            elif fn == "matches_groups":
                results.append(auth.matches_groups(_auth_obj(call["groups"]), call["want"]))
            elif fn == "backfill_realm":
                a = auth.parse(_raw_bytes(call["raw"]))
                auth.set_global_enabled(call.get("global_enabled", True))
                changed, r = auth.backfill_realm(a)
                auth.reset_global_enabled()
                results.append({"changed": changed, "realm": r, "realm_after": a.realm})
            elif fn == "groups_value":
                results.append(auth.groups_value(_auth_obj(call["groups"])))
            elif fn == "getters_nil":
                results.append({
                    "access_token": auth.access_token_value(None),
                    "domain": auth.domain_value(None),
                    "refresh_token": auth.refresh_token_value(None),
                    "expires_at": auth.expires_at_value(None),
                })
            elif fn == "needs_refresh":
                results.append(auth.needs_refresh(call["expires_at"], call["within_seconds"], call["now"]))
            elif fn == "realm":
                a = auth.parse(_raw_bytes(call["raw"]))
                enabled = call["global_enabled"]
                results.append({"realm": auth.realm(a, enabled), "is_global": auth.is_global(a, enabled)})
            elif fn == "load_auth_files":
                names = call["dir_files"]

                def fake_glob(pattern):
                    return [f"auths/{n}" for n in names if fnmatch.fnmatch(n, "workbuddy*.json")]

                results.append([os.path.basename(p) for p in auth.load_auth_files("auths", fake_glob)])
            elif fn == "cred_written_at":
                kind, epoch = call["file_path_kind"], call["mtime_epoch"]
                path = "" if kind == "empty" else (
                    "auths/missing.json" if kind == "missing" else "auths/workbuddy-a.json"
                )

                def fake_stat(p):
                    return (None, False) if kind == "missing" else (epoch, True)

                v, ok = auth.cred_written_at(path, fake_stat)
                results.append({"mtime_iso": v, "ok": ok})
            else:
                return _fail(case["case_id"], f"未知 fn={fn}", case["expected"])
    except Exception as exc:  # 真实的运行时差异必须暴露，不吞异常
        return _fail(case["case_id"], f"运行时异常 {type(exc).__name__}: {exc}", case["expected"])
    got = {"results": results}
    want = case["expected"]
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- prompt（含 codec）----

def _run_prompt(case: dict[str, Any]) -> Result:
    body = base64.b64decode(case["input"]["body_b64"])
    sp = case["input"]["system_prompt"]
    fn = prompt.rewrite if case["input"]["fn"] == "rewrite" else prompt.append
    out = fn(body, sp)
    if case["expected"].get("raw_equals_input") is True:
        ok = out is body and out == body
        return Result(case["case_id"], True) if ok else _fail(case["case_id"], "非原 bytes", "原 bytes 身份+相等")
    want = base64.b64decode(case["expected"]["body_b64"])
    if out != want:
        return _fail(case["case_id"], out[:120], want[:120])
    if gojson.loads(out) != gojson.loads(want):
        return _fail(case["case_id"], "结构不等", "结构相等")
    return Result(case["case_id"], True)


def _run_codec(case: dict[str, Any]) -> Result:
    value_json = case["input"]["value_json"]
    want = base64.b64decode(case["expected"]["body_b64"])
    got = gojson.dumps(gojson.loads(value_json))
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- dbpool（阶段 2 G3a）----

def _run_dbpool(case: dict[str, Any]) -> Result:
    """按 golden 的 op 序列驱动 Python Pool；advance_ms → FakeClock.advance。

    录流期 Go 用 time.Sleep 推进真实时间，对拍期用虚拟时钟推进，
    两侧只比较 Go 运行时产出的稳定字段（不含 cool_left_ms 的 wall-clock 小数）。
    """
    inp = case["input"]
    opts_raw = inp["opts"]

    def sec(key: str) -> float:
        return float(opts_raw.get(key, 0) or 0) / 1000.0

    opts = dbpool.Options(
        rate_limit_cooldown=sec("rate_limit_cooldown_ms"),
        overload_cooldown=sec("overload_cooldown_ms"),
        sticky_ttl=sec("sticky_ttl_ms"),
        large_request_bytes=int(opts_raw.get("large_request_bytes", 0) or 0),
        large_budget=int(opts_raw.get("large_budget", 0) or 0),
        large_window=sec("large_window_ms"),
        deterministic=bool(opts_raw.get("deterministic", False)),
    )
    clock = FakeClock()
    p = dbpool.Pool(opts, clock=clock)
    results: list[Any] = []
    try:
        for op in inp["ops"]:
            kind = op["op"]
            if kind == "add":
                p.Add(dbpool.Key(name=op["name"], key=op.get("key", ""),
                                 priority=int(op.get("priority", 0))))
            elif kind == "remove":
                p.Remove(op["name"])
            elif kind == "set_disabled":
                results.append(p.SetDisabled(op["name"], bool(op["disabled"])))
            elif kind == "len":
                results.append(p.Len())
            elif kind == "key":
                v, ok = p.Key(op["name"])
                results.append({"value": v, "ok": ok})
            elif kind == "pick":
                tried = {n: True for n in op.get("tried", [])}
                h = p.Pick(tried, bool(op.get("large", False)))
                results.append(None if h is None else h.Name())
            elif kind == "note_large":
                p.NoteLarge(op["name"])
            elif kind == "note_success":
                p.NoteSuccess(op["name"])
            elif kind == "note_rate_limit":
                p.NoteRateLimit(op["name"], float(op["retry_after_ms"]) / 1000.0)
            elif kind == "note_overload":
                p.NoteOverload(op["name"])
            elif kind == "note_auth_failure":
                p.NoteAuthFailure(op["name"], op.get("reason", ""))
            elif kind == "resolve_sticky":
                v, ok = p.ResolveSticky(op["conv"])
                results.append({"name": v, "ok": ok})
            elif kind == "bind_sticky":
                p.BindSticky(op["conv"], op["name"])
            elif kind == "unbind_sticky":
                p.UnbindSticky(op["conv"])
            elif kind == "pick_by_sticky":
                h = p.PickBySticky(op["name"], bool(op.get("large", False)))
                results.append(None if h is None else h.Name())
            elif kind == "set_priority_order":
                ok, order = p.SetPriorityOrder(list(op["names"]))
                results.append({"ok": ok, "order": order})
            elif kind == "stats":
                results.append([
                    {"name": s["name"], "priority": s["priority"], "cooling": s["cooling"],
                     "disabled": s["disabled"], "reason": s["reason"], "fails": s["fails"],
                     "in_flight": s["in_flight"]}
                    for s in (st.as_dict() for st in p.Stats())
                ])
            elif kind == "healthy":
                results.append(p.Healthy())
            elif kind == "advance_ms":
                clock.advance(float(op["ms"]) / 1000.0)
            else:
                return _fail(case["case_id"], f"未知 pool op={kind}", case["expected"])
    except Exception as exc:  # 真实运行时差异必须暴露
        return _fail(case["case_id"], f"运行时异常 {type(exc).__name__}: {exc}", case["expected"])
    got = {"results": results}
    want = case["expected"]
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- taskledger（阶段 2 G3b）----

def _ts(s: str):
    return datetime.fromisoformat(s)


def _decision(d: taskledger.Decision) -> dict[str, Any]:
    out: dict[str, Any] = {"used": d.used, "reason": d.reason}
    if d.at is not None:
        out["at"] = taskledger.go_time(d.at)
    return out


def _run_taskledger(case: dict[str, Any]) -> Result:
    inp = case["input"]
    clock = FakeClock()
    path = "ledger.json" if inp["path_mode"] == "temp" else ""
    setup = inp.get("setup_files") or {}
    fs = FakeFS(clock, files={k: v for k, v in setup.items()})
    log = LogSink()
    st = taskledger.Store(path, fs=fs, clock=clock, log=log)
    results: list[Any] = []
    try:
        for op in inp["ops"]:
            kind = op["op"]
            if kind == "plan_retry":
                results.append(_decision(st.PlanRetry(
                    op["kind"], _ts(op["now"]),
                    timedelta(minutes=op.get("delay_min", 0)), int(op.get("max", 0)))))
            elif kind == "armed":
                results.append({k: taskledger.go_time(v)
                                for k, v in st.ArmedRetries(_ts(op["now"])).items()})
            elif kind == "consume":
                results.append(st.ConsumeRetry(op["kind"], _ts(op["now"])))
            elif kind == "record":
                st.Record(taskledger.Run.from_dict(op["run"]))
            elif kind == "runs":
                results.append({k: v.as_dict() for k, v in st.Runs().items()})
            elif kind == "retry_states":
                results.append({k: v.as_dict() for k, v in st.RetryStates().items()})
            elif kind == "marshal_retry_state":
                stt = st.RetryStates()[op["kind"]]
                results.append(json.dumps(stt.as_dict(), separators=(",", ":"),
                                          ensure_ascii=False))
            elif kind == "saved_file":
                doc = gojson.loads(fs.read_bytes(path))
                doc.pop("saved_at", None)  # 易变字段不进 golden
                results.append(doc)
            else:
                return _fail(case["case_id"], f"未知 ledger op={kind}", case["expected"])
    except Exception as exc:
        return _fail(case["case_id"], f"运行时异常 {type(exc).__name__}: {exc}", case["expected"])
    got = {"results": results}
    want = case["expected"]
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- session A 岛（阶段 2 G3c）----

def _run_session(case: dict[str, Any]) -> Result:
    """按 golden 的 fn 调 Python session_ids 并列实现。

    salt 依赖的绝对值不可跨进程 golden：这里注入固定合成盐重放 Go 录下的
    **关系断言**（同 key 稳定 / 异 key 不同 / 空 key 每次新值 / 形态 32 hex）。
    用完立即 reset，避免污染别的 case。
    """
    inp = case["input"]
    fn = inp["fn"]
    try:
        if fn in ("resolve_conversation_id", "extract_key", "turn_key", "sticky_fallback_key"):
            body = base64.b64decode(inp["body_b64"])
            got = getattr(session_ids, fn)(body)
            want = case["expected"]["value"]
        elif fn == "hash_index":
            got = session_ids.hash_index(inp["key"], int(inp["n"]))
            want = case["expected"]["index"]
        elif fn in ("request_id_relations", "turn_request_id_relations"):
            session_ids.set_salt_provider(SaltProvider(b"synthetic-salt-for-golden-relations"))
            try:
                keys = inp["keys"]
                f = (session_ids.request_id_for_key if fn == "request_id_relations"
                     else session_ids.turn_request_id)
                a, b, c, d = f(keys[0]), f(keys[0]), f(keys[1]), f(keys[2])
                got = {"stable": a == b, "distinct_ab": a != c, "distinct_ac": a != d,
                       "len": len(a)}
            finally:
                session_ids.reset_salt_provider()
            want = case["expected"]
        elif fn == "empty_key_relations":
            a, b = session_ids.request_id_for_key(""), session_ids.request_id_for_key("")
            got = {"fresh": a != b, "len": len(a)}
            want = case["expected"]
        else:
            return _fail(case["case_id"], f"未知 fn={fn}", case["expected"])
    except Exception as exc:  # 真实运行时差异必须暴露，不吞
        return _fail(case["case_id"], f"运行时异常 {type(exc).__name__}: {exc}", case["expected"])
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- redisstore A 岛（阶段 2 G3d）----

def _run_redisstore(case: dict[str, Any]) -> Result:
    inp = case["input"]
    op = inp.get("op")
    try:
        if op is None:
            if "url" in inp:
                got = redisstore.normalize_url(inp["url"], inp["token"])
            else:
                got = redisstore.bind_key(inp["key"])
            want = case["expected"]["value"]
        elif op == "writes":
            n = redisstore.Noop()
            n.set_bind("k", "u", 0.0)
            n.del_bind("k")
            n.save_state(b"{}")
            got, want = {"ok": True}, case["expected"]
        elif op == "LoadBinds":
            got, want = {"nil": redisstore.Noop().load_binds() is None}, case["expected"]
        elif op == "LoadState":
            data, found = redisstore.Noop().load_state()
            got, want = {"nil": data is None, "found": found}, case["expected"]
        elif op == "Close":
            got, want = {"ok": redisstore.Noop().close() is None}, case["expected"]
        elif op == "protocol":
            n = redisstore.Noop()
            methods = ("set_bind", "del_bind", "load_binds", "save_state", "load_state", "close")
            ok = isinstance(n, redisstore.Store) and all(callable(getattr(n, m)) for m in methods)
            got, want = {"ok": ok, "methods": len(methods)}, case["expected"]
        else:
            return _fail(case["case_id"], f"未知 op={op}", case["expected"])
    except Exception as exc:
        return _fail(case["case_id"], f"运行时异常 {type(exc).__name__}: {exc}", case["expected"])
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- auth C4（阶段 2 G3e）----

def _normalize_auth_c4_log(msg: str) -> str:
    """与 Go 录流器一致：OS 错误细节统一成 <err> 占位（跨语言不可逐字）。"""
    marker = "realm backfill save: "
    if marker in msg:
        return msg.split(marker, 1)[0] + marker + "<err>"
    return msg


def _run_auth_c4(case: dict[str, Any]) -> Result:
    inp = case["input"]
    try:
        if inp["fn"] == "save_atomic":
            fs = FakeFS(dirs=["auths"])
            log = LogSink()
            flat = inp["auth"]
            path = "" if inp["file_path_mode"]["empty"] else "auths/workbuddy-a.json"
            if flat.get("accessToken", "") == "":
                a = auth.Auth(uid=str(flat.get("uid", "")), file_path=path)
            else:
                a = auth.parse(_raw_bytes(flat))
                a.file_path = path
            a.fs, a.log = fs, log
            a._fs, a._log = fs, log
            err: Any = None
            try:
                a.save_atomic()
            except Exception as exc:  # 与 Go error 文案逐字对齐
                err = str(exc)
            data = (base64.b64encode(fs.read_bytes(path)).decode("ascii")
                    if path and fs.exists(path) else None)
            got = {"error": err, "file_b64": data}
        elif inp["fn"] == "load_dir":
            files = {f"auths/{name}": content for name, content in inp["files"].items()}
            dirs = ["auths"] + list(inp.get("dirs") or [])
            fs = FakeFS(files=files, dirs=dirs)
            log = LogSink()
            auths = auth.load_dir("auths", fs=fs,
                                  glob_fn=lambda pattern: fs.glob(pattern), log=log)
            got = {
                "uids": [a.uid for a in auths],
                "realms": [auth.realm_stored(a) for a in auths],
                "file_b64": {
                    p.rsplit("/", 1)[-1]: base64.b64encode(fs.read_bytes(p)).decode("ascii")
                    for p in fs.glob("auths/*") if not fs.stat(p).is_dir
                },
                "logs": [{"level": c["level"],
                          "message": _normalize_auth_c4_log(c["message"])} for c in log.calls],
            }
        else:
            return _fail(case["case_id"], f"未知 fn={inp.get('fn')}", case["expected"])
    except Exception as exc:
        return _fail(case["case_id"], f"运行时异常 {type(exc).__name__}: {exc}", case["expected"])
    want = case["expected"]
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- upstream 三段协议壳（阶段 2 G3f）----

def _run_upstream(case: dict[str, Any]) -> Result:
    if str(case["case_id"]).startswith("UPS-"):
        return _run_upstream_s3(case)
    inp = case["input"]
    initial = inp["initial"]
    a = auth.Auth(
        access_token=initial["access_token"], refresh_token=initial["refresh_token"],
        expires_at=initial["expires_at"], domain=initial["domain"],
    )
    concurrent = inp.get("concurrent")

    def on_send(_req):
        if not concurrent:
            return
        a.lock()
        try:
            if "accessToken" in concurrent:
                a.access_token = concurrent["accessToken"]
            if "refreshToken" in concurrent:
                a.refresh_token = concurrent["refreshToken"]
        finally:
            a.unlock()

    transport = upstream_refresh.FakeTransport(inp["status"], inp["body"], on_send=on_send)
    err: Any = None
    try:
        upstream_refresh.refresh_token(a, transport, now_fn=lambda: 1753600000.0)
    except upstream_refresh.RefreshError as exc:
        err = str(exc)
    except Exception as exc:
        return _fail(case["case_id"], f"运行时异常 {type(exc).__name__}: {exc}", case["expected"])
    mode = "advanced" if a.expires_at > initial["expires_at"] else "preserved"
    got = {
        "error": err,
        "access_token": a.access_token,
        "refresh_token": a.refresh_token,
        "domain": a.domain,
        "expires_at_mode": mode,
        "io_calls": len(transport.calls),
        "header_refresh_token": (transport.calls[0].headers.get("X-Refresh-Token")
                                 if transport.calls else None),
    }
    want = case["expected"]
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


def _run_upstream_s3(case: dict[str, Any]) -> Result:
    """S3 upstream 纯函数岛逐 case 驱动（body 类 base64 还原真实字节）。"""
    inp = case["input"]
    fn, args = inp["fn"], inp["args"]
    b64d = lambda k: base64.b64decode(args[k])
    try:
        if fn == "cache_key":
            out = upstream.inject_prompt_cache_key(b64d("body"), args["uid"], args["conv"])
            result = base64.b64encode(out).decode("ascii")
        elif fn == "payload":
            out = upstream.prepare_body(b64d("src"), bool(args["sanitize"]))
            result = base64.b64encode(out).decode("ascii")
        elif fn == "payload_efforts":
            out = upstream.prepare_body(b64d("src"), bool(args["sanitize"]),
                                        args.get("efforts"), args.get("defaults"))
            result = base64.b64encode(out).decode("ascii")
        elif fn == "gateway_hint":
            result = upstream.gateway_hint(args["kind"], args["msg"], args.get("ctx"))
        elif fn == "frame_kind":
            result = upstream.frame_kind(args["payload"])
        elif fn == "context_window":
            result = upstream.context_window_listing(args["model"], args["remote"])
        elif fn == "max_output":
            tokens, ok = upstream.max_output_tokens_listing(args["model"], args["remote"])
            result = {"tokens": tokens, "ok": ok}
        elif fn == "effort_listing":
            efforts, default = upstream.effort_listing(
                args["realm"], args["model"], args.get("remote_efforts"), args.get("remote_default", ""))
            result = {"efforts": efforts, "default": default}
        elif fn == "classify":
            result = upstream.classify(args["status"], args["body"])
        elif fn == "retry_after":
            secs, ok = upstream.parse_retry_after(args.get("headers"))
            result = {"secs": secs, "ok": ok}
        elif fn == "rate_reset":
            utc, ok = upstream.parse_rate_reset(args["body"])
            result = {"utc": utc, "ok": ok}
        elif fn == "aggregate":
            try:
                result = upstream.aggregate(b64d("sse"))
            except upstream.EmptyStreamError:
                result = {"error": "empty_stream"}
        elif fn == "tz_loc":
            result = upstream.soft_rate_reset_loc()
        elif fn == "growth_date":
            result = upstream.growth_yesterday_date(args["now"])
        elif fn == "model_flags":
            result = {
                "rate_limit": upstream.is_model_rate_limit(args["body"]),
                "blocked": upstream.is_model_blocked(args["status"], args["body"]),
                "waf": upstream.is_waf_blocked(args["status"], args["body"]),
            }
        elif fn == "heatmap":
            score, ok = upstream.heatmap_day_score(args["cells"], args["date"])
            result = {"score": score, "ok": ok}
        else:
            return _fail(case["case_id"], f"未知 upstream S3 fn={fn}", case["expected"])
    except Exception as exc:
        return _fail(case["case_id"], f"运行时异常 {type(exc).__name__}: {exc}", case["expected"])
    got = {"result": result}
    want = case["expected"]
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- relay 整包（阶段 3 S1）----

def _relay_status_view(status: list[dict]) -> list[dict]:
    """投影到 Go 录流器 relayStatusView 的稳定字段（不含 wall-clock）。"""
    out = []
    for ep in status:
        keys = [{
            "fingerprint": k["fingerprint"], "name": k["name"], "masked": k["masked"],
            "disabled": k["disabled"], "cooling": k["cooling"], "cool_kind": k["cool_kind"],
            "priority": k["priority"], "consec_fails": k["consec_fails"],
            "err_total": k["err_total"], "success_count": k["success_count"],
            "last_err": k["last_err"],
        } for k in ep["keys"]]
        q = ep["quota"]
        qout = None
        if q is not None:
            qout = {
                "enabled": q["enabled"], "window_used": q["window_used"],
                "weekly_used": q["weekly_used"], "window_limit": q["window_limit"],
                "weekly_limit": q["weekly_limit"], "exhausted": q["exhausted"],
                "window_exhausted": q["window_exhausted"],
                "weekly_exhausted": q["weekly_exhausted"], "err": q["err"],
            }
        out.append({
            "name": ep["name"], "priority": ep["priority"],
            "quota_user": ep["quota_user"], "quota_configured": ep["quota_configured"],
            "keys": keys, "quota": qout,
        })
    return out


def _run_relay(case: dict[str, Any]) -> Result:
    inp = case["input"]
    opts_raw = inp["opts"] or {}
    opts = relay.Options(
        state_file="",
        cooldown_base=float(opts_raw.get("cooldown_base_ms", 0) or 0) / 1000.0,
        cooldown_max=float(opts_raw.get("cooldown_max_ms", 0) or 0) / 1000.0,
        max_attempts=int(opts_raw.get("max_attempts", 0) or 0),
        selection_mode=str(opts_raw.get("selection_mode", "") or ""),
        seed=list(inp["seed"] or []),
    )
    clock = FakeClock()
    p = relay.Pool(opts, clock=clock, state=inp.get("state"))
    results: list[Any] = []
    try:
        for op in inp["ops"]:
            kind = op["op"]
            try:
                if kind == "pick":
                    lease = p.pick()
                    results.append({"ok": False} if lease is None else
                                   {"ok": True, "endpoint": lease["endpoint"], "fp": lease["fp"]})
                elif kind == "note_success":
                    p.note_success(op["fp"]); results.append(None)
                elif kind == "note_fail":
                    p.note_fail(op["fp"], op["kind"], op["err"]); results.append(None)
                elif kind == "note_non_retryable":
                    p.note_non_retryable(op["fp"]); results.append(None)
                elif kind == "heal":
                    p.heal_quota_cooldown(); results.append(None)
                elif kind == "set_quota":
                    p.set_quota(op["name"], op["quota"]); results.append(None)
                elif kind == "set_quota_err":
                    p.set_quota_err(op["name"], op["err"]); results.append(None)
                elif kind == "status":
                    results.append(_relay_status_view(p.status()))
                elif kind == "health":
                    results.append(list(p.health()))
                elif kind == "enabled":
                    results.append(p.enabled())
                elif kind == "add_key":
                    results.append({"fp": p.add_key(op["name"], op["key"], "", int(op.get("priority", 0)))})
                elif kind == "remove_key":
                    p.remove_key(op["fp"]); results.append(None)
                elif kind == "toggle":
                    p.toggle_key(op["fp"], bool(op.get("disabled", False))); results.append(None)
                elif kind == "set_key_priority":
                    p.set_key_priority(op["fp"], int(op.get("priority", 0))); results.append(None)
                elif kind == "reorder_keys":
                    p.reorder(op["name"], list(op["fps"])); results.append(None)
                elif kind == "endpoint_priorities":
                    results.append(p.endpoint_priorities())
                elif kind == "set_endpoint_priority":
                    p.set_endpoint_priority(op["name"], int(op.get("priority", 0))); results.append(None)
                elif kind == "reorder_endpoints":
                    p.reorder_endpoints(list(op["names"])); results.append(None)
                else:
                    return _fail(case["case_id"], f"未知 relay op={kind}", case["expected"])
            except relay.RelayError as exc:
                results.append({"error": str(exc)})
    except Exception as exc:  # 真实运行时差异必须暴露
        return _fail(case["case_id"], f"运行时异常 {type(exc).__name__}: {exc}", case["expected"])
    got = {"results": results}
    want = case["expected"]
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- pool 整包（阶段 3 S2，WorkBuddy 号池，≠ dbpool）----

def _pool_status_view(s: dict[str, Any] | None) -> dict[str, Any] | None:
    """投影到 Go 录流器 poolStatusView 的稳定字段（去掉 wall-clock 派生的 cool_remaining_sec）。"""
    if s is None:
        return None
    out = {
        "uid": s["uid"], "realm": s["realm"], "groups": s["groups"] or None,
        "nickname": s["nickname"], "priority": s["priority"], "credits": s["credits"],
        "cooling": s["cooling"], "cool_kind": s["cool_kind"], "reason": s["reason"],
        "soft_streak": s["soft_streak"], "disabled": s["disabled"],
        "disabled_reason": s["disabled_reason"], "manual_disabled": s["manual_disabled"],
        "manual_reason": s["manual_reason"], "success_count": s["success_count"],
        "err_total": s["err_total"], "consecutive_fails": s["consecutive_fails"],
        "in_flight": s["in_flight"], "breaker_fails": s["breaker_fails"],
        "needs_relogin": s["needs_relogin"], "session_dead_fails": s["session_dead_fails"],
        "refresh_fail_streak": s["refresh_fail_streak"],
        "last_refresh_err": s["last_refresh_err"], "token_expired": s["token_expired"],
    }
    if s["rate_limited_models"]:
        # 稳定投影契约：G18 补的台账字段（until/reset_at/last_seen）不进对拍视图
        # ——golden 钉 Go 录流器 poolStatusView 的稳定字段，新增字段只在 /status 面透出。
        out["rate_limited_models"] = [
            {k: v for k, v in r.items() if k not in ("until", "reset_at")}
            for r in s["rate_limited_models"]]
    if s["model_costs"]:
        out["model_costs"] = [
            {k: v for k, v in r.items() if k != "last_seen"}
            for r in s["model_costs"]]
    return out


def _pool_counts_view(h: dict[str, int]) -> dict[str, int]:
    keys = ("total", "healthy", "cooling", "disabled", "in_flight_full", "breaker",
            "degraded", "manual_disabled", "model_cooled", "in_flight")
    return {k: h[k] for k in keys}


def _run_pool(case: dict[str, Any]) -> Result:
    inp = case["input"]
    clock = FakeClock()
    p = pool.Pool(clock=clock, rng=pool.ScriptedRNG())
    results: list[Any] = []

    def sec(ms: Any) -> float:
        return float(ms or 0) / 1000.0

    try:
        for op in inp["ops"]:
            kind = op["op"]
            if kind == "add":
                p.add(op["uid"], op.get("realm", "cn"), op.get("groups"),
                      op.get("nickname", ""), int(op.get("expires_at", 0) or 0))
                results.append(None)
            elif kind == "sync_to_dir":
                p.sync_to_dir([{"uid": a["uid"], "realm": a.get("realm", "cn"),
                                "groups": a.get("groups"), "nickname": a.get("nickname", "")}
                               for a in op.get("auths", [])])
                results.append(None)
            elif kind == "remove":
                results.append(p.remove(op["uid"]))
            elif kind == "set_breaker":
                p.set_breaker(op.get("threshold", 0), sec(op.get("ms", 0)), sec(op.get("ms_max", 0)))
                results.append(None)
            elif kind == "set_soft_rate_max":
                p.set_soft_rate_max(sec(op.get("ms", 0)))
                results.append(None)
            elif kind == "set_credit_exhausted":
                p.set_credit_exhausted(sec(op.get("ms", 0)))
                results.append(None)
            elif kind == "set_degrade":
                p.set_degrade(op.get("threshold", 0), sec(op.get("ms", 0)), sec(op.get("ms_max", 0)))
                results.append(None)
            elif kind == "set_priority_order":
                ok, order = p.set_priority_order(list(op.get("uids") or []))
                results.append({"ok": ok, "order": order})
            elif kind == "set_selection_mode":
                p.set_selection_mode(op["mode"])
                results.append(p.selection_mode())
            elif kind == "set_weights":
                p.set_weights(op["idle_per_hour"], op["idle_max"])
                results.append(None)
            elif kind == "set_max_in_flight":
                p.set_max_in_flight(op["limit"])
                results.append(None)
            elif kind == "set_max_in_flight_global":
                p.set_max_in_flight_global(op["limit"])
                results.append(None)
            elif kind == "set_cost_explore_interval":
                p.set_cost_explore_interval(sec(op.get("ms", 0)))
                results.append(None)
            elif kind == "set_credits":
                p.set_credits(op["uid"], op["credits"])
                results.append(None)
            elif kind == "set_credits_detailed":
                p.set_credits_detailed(op["uid"], op["credits"], op["expiring"])
                results.append(None)
            elif kind == "disable":
                p.disable(op["uid"], op["reason"])
                results.append(None)
            elif kind == "note_session_dead":
                results.append(p.note_session_dead(op["uid"]))
            elif kind == "clear_session_dead":
                p.clear_session_dead(op["uid"])
                results.append(None)
            elif kind == "note_refresh_ok":
                p.note_refresh_ok(op["uid"])
                results.append(None)
            elif kind == "note_refresh_fail":
                p.note_refresh_fail(op["uid"], op.get("reason", ""))
                results.append(None)
            elif kind == "revive_disabled":
                results.append(p.revive_disabled(op["uid"]))
            elif kind == "set_manual_disabled":
                found, changed = p.set_manual_disabled(op["uid"], bool(op.get("disabled", False)),
                                                       op.get("reason", ""))
                results.append({"found": found, "changed": changed})
            elif kind == "reenable_if_credits":
                p.reenable_if_credits(op["uid"], op["credits"])
                results.append(None)
            elif kind == "note_error":
                p.note_error(op["uid"])
                results.append(None)
            elif kind == "note_success":
                p.note_success(op["uid"])
                results.append(None)
            elif kind == "note_failures":
                p.note_failures(op["uid"])
                results.append(None)
            elif kind == "cooldown":
                k = pool.COOL_HARD if op.get("kind") == "hard" else pool.COOL_SOFT
                p.cooldown(op["uid"], k, sec(op.get("ms", 0)), op.get("reason", ""))
                results.append(None)
            elif kind == "cooldown_until_tomorrow_4am":
                p.cooldown_until_tomorrow_4am(op["uid"], op.get("reason", ""))
                results.append(None)
            elif kind == "cooldown_soft_rate":
                reset = clock.now() + timedelta(seconds=sec(op["reset_ms"])) if op.get("reset_ms") else None
                p.cooldown_soft_rate(op["uid"], sec(op.get("ms", 0)), reset, op.get("reason", ""))
                results.append(None)
            elif kind == "cooldown_soft_for_model":
                reset = clock.now() + timedelta(seconds=sec(op["reset_ms"])) if op.get("reset_ms") else None
                p.cooldown_soft_for_model(op["uid"], sec(op.get("ms", 0)), reset,
                                          op.get("model", ""), op.get("reason", ""))
                results.append(None)
            elif kind == "block_model_backoff":
                p.block_model_backoff(op["uid"], op["model"], op.get("reason", ""))
                results.append(None)
            elif kind == "block_model_clear":
                p.block_model_clear(op["uid"], op["model"])
                results.append(None)
            elif kind == "note_model_cost":
                p.note_model_cost(op["uid"], op["model"], op["credit"], op["tokens"])
                results.append(None)
            elif kind == "acquire":
                results.append(p.acquire(op["uid"]))
            elif kind == "release":
                p.release(op["uid"])
                results.append(None)
            elif kind == "set_rng":
                p.rng = pool.ScriptedRNG(list(op.get("seq") or []))
                results.append(None)
            elif kind == "advance":
                clock.advance(sec(op["advance_ms"]))
                results.append(None)
            elif kind == "pick":
                results.append(p.pick(""))
            elif kind == "pick_realm":
                results.append(p.pick(realm=op["realm"]))
            elif kind == "pick_groups":
                results.append(p.pick(groups=op.get("groups")))
            elif kind == "pick_by_uid":
                results.append(p.pick_by_uid_for_model(op["uid"], op.get("model", "")))
            elif kind == "available_uids":
                results.append(p.available_uids())
            elif kind == "available_uids_for_model":
                results.append(p.available_uids(model=op["model"]))
            elif kind == "available_uids_realm":
                results.append(p.available_uids(realm=op["realm"]))
            elif kind == "counts":
                results.append(_pool_counts_view(p.counts("")))
            elif kind == "counts_realm":
                results.append(_pool_counts_view(p.counts(op["realm"])))
            elif kind == "servable":
                results.append(p.servable())
            elif kind == "status":
                results.append(_pool_status_view(p.status(op["uid"])))
            elif kind == "list":
                results.append([_pool_status_view(s) for s in p.list_status()])
            elif kind == "watch_start":
                results.append(None)
            elif kind == "watch_tick":
                auths = [{"uid": n[:-5] if n.endswith(".json") else n}
                         for n in sorted((op.get("files") or {}).keys())]
                p.sync_to_dir(auths)
                results.append(None)
            else:
                return _fail(case["case_id"], f"未知 pool op={kind}", case["expected"])
    except Exception as exc:  # 真实运行时差异必须暴露
        return _fail(case["case_id"], f"运行时异常 {type(exc).__name__}: {exc}", case["expected"])
    got = {"results": results}
    want = case["expected"]
    return Result(case["case_id"], True) if got == want else _fail(case["case_id"], got, want)


# ---- main ----

def run_all() -> tuple[list[Result], dict[str, int]]:
    results: list[Result] = []
    counts: dict[str, int] = {}
    for name, runner in (
        ("logfmt", _run_logfmt),
        ("schedule", _run_schedule),
        ("auth", _run_auth),
        ("dbpool", _run_dbpool),
        ("taskledger", _run_taskledger),
        ("session", _run_session),
        ("redisstore", _run_redisstore),
        ("auth_c4", _run_auth_c4),
        ("upstream", _run_upstream),
        ("relay", _run_relay),
        ("pool", _run_pool),
    ):
        cases = _load(name)["cases"]
        counts[name] = len(cases)
        results.extend(runner(c) for c in cases)
    p = _load("prompt")
    counts["prompt"] = len(p["cases"])
    results.extend(_run_prompt(c) for c in p["cases"])
    counts["codec"] = len(p["codec_cases"])
    results.extend(_run_codec(c) for c in p["codec_cases"])
    return results, counts


def main() -> int:
    results, counts = run_all()
    for r in results:
        print(f"{'PASS' if r.ok else 'FAIL'}  {r.case_id}" + (f"  {r.detail}" if not r.ok else ""))
    failed = [r for r in results if not r.ok]
    total = len(results)
    print("\n--- 汇总 ---")
    print("case 数:", ", ".join(f"{k}={v}" for k, v in counts.items()), f"总计={total}")
    print(f"PASS={total - len(failed)} FAIL={len(failed)} P0差={len(failed)}")

    passed_ids = {r.case_id for r in results if r.ok}
    p0_ok = True
    for label, ids in _P0_CASES.items():
        missing = sorted(ids - passed_ids)
        if missing:
            p0_ok = False
            print(f"P0 未覆盖/失败: {label} -> {missing}")
    print(f"P0 语义覆盖: {'全绿' if p0_ok else '有缺口'}")
    return 0 if not failed and p0_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
