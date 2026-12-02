"""L2 热载端到端测试（真文件 + 真池 + 真 loader，任务 #7 包 F）。

组件级单测归 test_hotreload.py；此处钉住**接线到真实磁盘后仍然成立**的事实：
- auth_dir 取 config（相对 _ROOT 解析，与 G27 硬编码口径零位移）；
- OsFS 指纹契约（read_dir/stat + 绝对路径透传）——缺了它 auths 热载在生产
  会把可读目录误判为「不可读」而静默失效；
- auths 目录增删文件 → 真池同步（剔除结果持久化防复活）；
- config.json 真文件 mtime 变化 → 别名活表热载 + 必须重启字段 warn；
- hotload 默认关：测试装配绝不触 data/state.json。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import (  # noqa: E402
    hotreload, pool as pool_mod, prod_config, prod_server,
)
from python_migration.unified_api.osfs import OsFS  # noqa: E402

AUTH_DOC = {
    "account": {"uid": "u1", "enterpriseId": "ent1", "nickname": "n1"},
    "auth": {"accessToken": "at-1", "refreshToken": "rt-1", "expiresAt": 1_700_000_000,
             "domain": "www.codebuddy.cn", "realm": "cn"},
}


def _cfg(auth_dir="./auths", aliases=None):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-x",
        "auth_dir": auth_dir,
        "aliases": aliases or {"a": {"model": "m"}},
        "providers": {"relay": {"state_file": "./data/relay.json"}},
    }).encode()
    return prod_config.load_prod_config(raw)


# ---------------------------------------------------------------- auth_dir 解析


def test_resolve_auth_dir_relative_to_root():
    """现役 config './auths' → _ROOT/auths（与 G27 硬编码口径同路径，零位移）。"""
    got = prod_server._resolve_auth_dir(_cfg("./auths"))
    assert got == str(_ROOT / "auths")


def test_resolve_auth_dir_absolute_passthrough():
    abs_dir = str(_ROOT / "somewhere" / "auths")
    assert prod_server._resolve_auth_dir(_cfg(abs_dir)) == abs_dir


# ---------------------------------------------------------------- OsFS 指纹契约


def test_osfs_read_dir_stat_contract(tmp_path):
    """pool._dir_fingerprint 依赖 read_dir（条目名）+ stat（mtime/size）。
    缺这两个方法时指纹层抛异常被吞、目录被误判不可读——热载静默失效。"""
    d = tmp_path / "auths"
    d.mkdir()
    f = d / "workbuddy-u1.json"
    f.write_bytes(b"{}")
    fs = OsFS(base=str(tmp_path))
    names = fs.read_dir(str(d))
    assert names == ["workbuddy-u1.json"], "read_dir 返条目名（Go os.ReadDir Name() 面）"
    st = fs.stat(str(f))
    assert st.size == 2 and isinstance(st.mtime, float) and st.is_dir is False


def test_osfs_absolute_path_not_double_joined(tmp_path):
    """绝对路径原样透传：Windows 盘符路径不被 posixpath 认作绝对，join 会拼坏——
    auths 热载指纹收到的就是绝对目录。"""
    d = tmp_path / "auths"
    d.mkdir()
    fs = OsFS(base=str(tmp_path))
    assert fs.read_dir(str(d)) == []  # 绝对目录经 base 不得拼成 base/<abs>
    assert fs.exists(str(d)) is True


# ---------------------------------------------------------------- auths 目录端到端


def _write_auth(dir_path: Path, uid="u1") -> None:
    doc = json.loads(json.dumps(AUTH_DOC))
    doc["account"]["uid"] = uid
    (dir_path / f"workbuddy-{uid}.json").write_text(json.dumps(doc), encoding="utf-8")


def _pool(tmp_path):
    return pool_mod.Pool("data/state.json", clock=FakeClock(),
                         fs=OsFS(base=str(tmp_path)))


def _log_sink():
    lines: list[str] = []
    return lines, (lambda msg: lines.append(msg))


def test_auths_dir_watch_end_to_end_add_and_remove(tmp_path):
    auths = tmp_path / "auths"
    auths.mkdir()
    _write_auth(auths, "u1")
    p = _pool(tmp_path)
    lines, log = _log_sink()
    w = hotreload.AuthDirWatch(p, str(auths), log=log)
    assert w.start() is True, "真目录必须判定可读（OsFS 指纹契约）"
    try:
        # 基线建立不触发同步（启动已 SyncToDir 过）——start 后未 tick 前池为空。
        assert p.by_uid == {}

        _write_auth(auths, "u2")  # 新增账号
        assert w.tick() is True
        assert set(p.by_uid) == {"u1", "u2"}, "新增账号自动加载，无需重启"
        assert any("已热加载" in ln for ln in lines)

        # 剔除：事实源删文件 → 池同步剔除 + 持久化（防已删账号下次启动复活）。
        (auths / "workbuddy-u1.json").unlink()
        assert w.tick() is True
        assert set(p.by_uid) == {"u2"}
        state = tmp_path / "data" / "state.json"
        assert state.exists(), "剔除结果必须持久化（Go SyncToDir saveLocked 无条件）"
        assert "u1" not in state.read_text(encoding="utf-8")
    finally:
        w.stop()


def test_auths_dir_watch_ignores_unchanged_and_non_json(tmp_path):
    auths = tmp_path / "auths"
    auths.mkdir()
    p = _pool(tmp_path)
    w = hotreload.AuthDirWatch(p, str(auths))
    assert w.start() is True
    try:
        assert w.tick() is False, "指纹未变不重载"
        (auths / "notes.txt").write_text("x", encoding="utf-8")
        assert w.tick() is False, "非 .json 不进指纹（Go watch.go 只认 *.json）"
    finally:
        w.stop()


# ---------------------------------------------------------------- config 端到端


def test_config_watch_end_to_end_aliases_and_warn(tmp_path):
    p = tmp_path / "config.json"

    def _doc(alias_name, model, api_key="sk-x"):
        # warn 五键与 boot cfg 逐字段一致（listen/api_key/auth_dir/providers/state_file），
        # 才能断言「只改别名零 warn」。
        return json.dumps({
            "listen": "127.0.0.1:8900", "api_key": api_key, "auth_dir": "./auths",
            "aliases": {alias_name: {"model": model}},
            "providers": {"relay": {"state_file": "./data/relay.json"}},
        }).encode()

    p.write_bytes(_doc("a", "m"))
    cfg = _cfg(aliases={"a": {"model": "m"}})
    lines, log = _log_sink()
    w = hotreload.ConfigWatch(str(p), boot=hotreload.boot_watch_cfg(cfg),
                              aliases=cfg.aliases, log=log)
    assert w.start() is True
    try:
        # 只改别名 → 热载生效（活表就地换），零 warn。
        p.write_bytes(_doc("b", "m2"))
        os.utime(p, (2_000_000_000, 2_000_000_000))
        assert w.tick() is True
        assert set(cfg.aliases) == {"b"}, "别名热载：活表已换（dispatcher 按引用可见）"
        assert any("别名 +1 -1" in ln for ln in lines)
        assert not any("必须重启" in ln for ln in lines)

        # 改 api_key → 别名照常热载 + 必须重启 warn（api_key 是五键之一）。
        lines.clear()
        p.write_bytes(_doc("c", "m3", api_key="sk-new"))
        os.utime(p, (2_000_000_100, 2_000_000_100))
        assert w.tick() is True
        assert set(cfg.aliases) == {"c"}
        assert any("必须重启" in ln and "[api_key]" in ln for ln in lines)
    finally:
        w.stop()


# ---------------------------------------------------------------- 装配面


def test_build_app_hotload_default_off(monkeypatch):
    """hotload 默认关 = 测试装配绝不触 data/state.json（sync_to_dir 剔除分支会写盘）。"""
    calls: list = []
    monkeypatch.setattr(prod_server, "_start_hotload",
                        lambda *a, **k: calls.append((a, k)))
    prod_server.build_app_from_disk(prod=True)
    assert calls == [], "hotload 缺省关：不得启动任何热载/同步"
    prod_server.build_app_from_disk(prod=True, hotload=True)
    assert len(calls) == 1, "显式开才装配热载"
