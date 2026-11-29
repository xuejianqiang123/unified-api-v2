"""G3e auth C4 单测：非可重入锁、tmp_name_fn 钩子、无 fsync、load_dir 注入。"""
from __future__ import annotations

import threading

from python_migration.unified_api import auth
from python_migration.unified_api.testkit import FakeFS, GoPathError, LogSink


def _a(fs: FakeFS, log: LogSink, **kw) -> auth.Auth:
    a = auth.Auth(fs=fs, log=log, **kw)
    a._fs, a._log = fs, log
    return a


def test_lock_is_non_reentrant_threading_lock():
    a = _a(FakeFS(dirs=["auths"]), LogSink(), access_token="tok", file_path="auths/a.json")
    assert isinstance(a._lock, type(threading.Lock()))
    assert not isinstance(a._lock, type(threading.RLock()))
    a.lock()
    a.unlock()


def test_save_atomic_writes_indent_json_and_consumes_tmp():
    fs, log = FakeFS(dirs=["auths"]), LogSink()
    a = _a(fs, log, access_token="at", refresh_token="rt", expires_at=7,
           domain="workbuddy.ai", realm="global", uid="u1", nickname="中文",
           groups=["internal"], device_token="dev", file_path="auths/a.json")
    a.save_atomic()
    raw = fs.read_bytes("auths/a.json")
    assert raw.startswith(b'{\n  "account"')
    assert b'\n  "auth": {' in raw
    assert b'"device_token": "dev"' in raw and b'"groups": [' in raw
    assert not fs.exists("auths/a.json.tmp")
    ops = [c["op"] for c in fs.calls]
    assert "write_bytes" in ops and "rename" in ops and "makedirs" not in ops
    assert not any("fsync" in op for op in ops)
    wr = [c for c in fs.calls if c["op"] == "write_bytes"][-1]
    assert wr["args"]["mode"] == 0o600


def test_save_atomic_guards_and_tmp_name_fn():
    fs, log = FakeFS(dirs=["auths"]), LogSink()
    try:
        _a(fs, log, access_token="", uid="u1", file_path="auths/a.json").save_atomic()
    except auth.AuthSaveError as exc:
        assert str(exc) == "save refused: empty accessToken (uid=u1)"
    else:
        raise AssertionError("空 token 应拒绝")
    try:
        _a(fs, log, access_token="tok", file_path="").save_atomic()
    except auth.AuthSaveError as exc:
        assert str(exc) == "no FilePath set"
    else:
        raise AssertionError("空 FilePath 应拒绝")

    a = _a(fs, log, access_token="tok", file_path="auths/a.json",
           tmp_name_fn=lambda p: p + ".custom")
    a.save_atomic()
    assert fs.exists("auths/a.json") and not fs.exists("auths/a.json.custom")
    assert [c for c in fs.calls if c["op"] == "rename"][-1]["args"]["dst"] == "auths/a.json"


def test_save_atomic_does_not_makedirs():
    fs, log = FakeFS(), LogSink()
    a = _a(fs, log, access_token="tok", file_path="auths/missing/a.json")
    try:
        a.save_atomic()
    except GoPathError:
        pass
    else:
        raise AssertionError("缺父目录应报错")
    assert not any(c["op"] == "makedirs" for c in fs.calls)


def test_load_dir_literal_empty_realms_and_injection():
    files = {
        "auths/workbuddy-a.json": ('{"auth":{"accessToken":"at","expiresAt":1,'
                                   '"domain":"workbuddy.ai"},"account":{"uid":"u1"}}'),
        "auths/workbuddy-b.json": ('{"auth":{"accessToken":"at","expiresAt":1,'
                                   '"domain":"workbuddy.ai","realm":" "},'
                                   '"account":{"uid":"u2"}}'),
    }
    fs, log = FakeFS(files=files), LogSink()
    out = auth.load_dir("auths", fs=fs, glob_fn=lambda p: fs.glob(p), log=log)
    assert [a.uid for a in out] == ["u1", "u2"]
    assert [auth.realm_stored(a) for a in out] == ["global", " "]
    assert log.messages("info") == ["auth u1 存量迁移: 补 realm=global（domain=workbuddy.ai）"]


def test_load_dir_silent_skip_on_bad_json_and_read_error():
    files = {
        "auths/workbuddy-bad.json": "{broken",
        "auths/workbuddy-ok.json": ('{"auth":{"accessToken":"at","expiresAt":1,'
                                    '"realm":"cn"},"account":{"uid":"ok"}}'),
    }
    fs, log = FakeFS(files=files, dirs=["auths/workbuddy-dir.json"]), LogSink()
    out = auth.load_dir("auths", fs=fs, glob_fn=lambda p: fs.glob(p), log=log)
    assert [a.uid for a in out] == ["ok"]
    assert log.calls == []
