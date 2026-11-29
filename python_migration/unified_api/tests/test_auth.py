"""S5 门禁：AUTH-01..12 全绿（含 == 边界、逃生门不污染 backfill、nil 语义）。"""

import fnmatch
import json
import os
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from python_migration.unified_api import auth  # noqa: E402

_GOLDEN = Path(__file__).resolve().parents[1] / "golden" / "auth.json"


def _golden_cases():
    with _GOLDEN.open(encoding="utf-8") as fh:
        return json.load(fh)["cases"]


def _auth_obj(groups):
    return auth.Auth(groups=groups) if groups is not None else None


def _snapshot(a):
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


def _raw_bytes(raw):
    return json.dumps(raw, ensure_ascii=False).encode("utf-8")


def _invoke(case):
    fn = case["input"]["fn"]
    results = []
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
            kind = call["file_path_kind"]
            epoch = call["mtime_epoch"]
            path = "" if kind == "empty" else ("auths/missing.json" if kind == "missing" else "auths/workbuddy-a.json")

            def fake_stat(p):
                return (None, False) if kind == "missing" else (epoch, True)

            v, ok = auth.cred_written_at(path, fake_stat)
            results.append({"mtime_iso": v, "ok": ok})
        else:
            raise AssertionError(f"未知 fn: {fn}")
    return {"results": results}


def test_golden_count():
    assert len(_golden_cases()) == 12


@pytest.mark.parametrize("case", _golden_cases(), ids=lambda c: c["case_id"])
def test_auth_golden(case):
    got = _invoke(case)
    want = case["expected"]
    assert got == want, (
        f"{case['case_id']} ({case['source_go_test']['test']}): got {got!r} want {want!r}"
    )


def test_escape_hatch_does_not_pollute_backfill():
    a = auth.parse(_raw_bytes({"accessToken": "at", "realm": "", "domain": "www.workbuddy.ai"}))
    assert auth.realm(a, global_enabled=False) == "cn"
    changed, r = auth.backfill_realm(a)
    assert (changed, r, a.realm) == (True, "global", "global")


def test_needs_refresh_equality_is_true():
    assert auth.needs_refresh(1753603600, 3600, 1753600000) is True
    assert auth.needs_refresh(1753603600, 0, 1753600000) is False


def test_groups_value_is_copy():
    a = auth.Auth(groups=["internal"])
    v = auth.groups_value(a)
    v[0] = "MUTATED"
    assert a.groups == ["internal"]


def test_c_class_present_and_injectable():
    """阶段 2 G3e：C4 从「不存在」改为「存在且注入生效」。"""
    for name in ("lock", "unlock", "save_atomic"):
        assert hasattr(auth.Auth, name), f"C 类 Auth.{name} 阶段 2 应存在"
    assert hasattr(auth, "load_dir"), "C 类 load_dir 阶段 2 应存在"
    from python_migration.unified_api.testkit import FakeFS, LogSink

    fs, log = FakeFS(dirs=["auths"]), LogSink()
    a = auth.Auth(access_token="tok", file_path="auths/workbuddy-a.json", fs=fs, log=log)
    a.lock()
    a.unlock()
    a.save_atomic()
    assert fs.read_bytes("auths/workbuddy-a.json").startswith(b"{\n  \"account\"")
