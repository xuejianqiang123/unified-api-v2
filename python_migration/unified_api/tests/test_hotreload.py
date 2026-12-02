"""L2 热载组件测试（Go cmd/server/hotconfig.go + internal/server/hotconfig.go +
internal/pool/watch.go 三件平移的 Python 面）。

覆盖：warn 五字段固定序与日志原文 / apply_aliases 计数与活表就地改 /
same_alias 字段面（含 model_by_provider Go quirk 保真）/ parse_watch_cfg
（plain json 整数保形）/ ConfigWatch tick（mtime 严格 After、坏 JSON 保旧不重试）/
AuthDirWatch 三态入口日志与计数双日志。

端到端（真文件 + 真池）归 test_l2_watch.py。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import hotreload  # noqa: E402


def _log_sink() -> tuple[list[str], object]:
    lines: list[str] = []
    return lines, (lambda msg: lines.append(msg))


def _boot(**over) -> hotreload.WatchCfg:
    base = dict(listen="127.0.0.1:8900", api_key="sk-boot", auth_dir="./auths",
                providers={"relay": {"state_file": "./data/relay.json"}},
                state_file="./data/relay.json",
                aliases={"a": {"model": "m"}})
    base.update(over)
    return hotreload.WatchCfg(**base)


# ---------------------------------------------------------------- warn 五字段


def test_warn_five_keys_fixed_order_and_go_log_form():
    boot = _boot()
    nxt = hotreload.WatchCfg(listen=":9000", api_key="sk-next", auth_dir="./other",
                             providers={}, state_file="./data/other.json",
                             aliases={})
    lines, log = _log_sink()
    items = hotreload.warn_restart_required(boot, nxt, log=log)
    assert items == ["listen", "api_key", "auth_dir", "providers", "state_file"], \
        "五键必须按 Go append 序：listen/api_key/auth_dir/providers/state_file"
    assert lines == ["WARN: 以下字段已变更但**必须重启**才生效："
                     "[listen api_key auth_dir providers state_file]"]


def test_warn_no_change_no_log():
    lines, log = _log_sink()
    assert hotreload.warn_restart_required(_boot(), _boot(), log=log) == []
    assert lines == [], "无变更不落日志"


def test_warn_providers_deep_compare():
    boot = _boot(providers={"relay": {"state_file": "a"}})
    nxt = _boot(providers={"relay": {"state_file": "b"}})
    lines, log = _log_sink()
    assert hotreload.warn_restart_required(boot, nxt, log=log) == ["providers"]
    assert lines == ["WARN: 以下字段已变更但**必须重启**才生效：[providers]"]


def test_warn_aliases_change_not_in_warn_list():
    """aliases 是唯一热载字段，不进「必须重启」名单。"""
    boot = _boot(aliases={"a": {}})
    nxt = _boot(aliases={"b": {}})
    lines, log = _log_sink()
    assert hotreload.warn_restart_required(boot, nxt, log=log) == []
    assert lines == []


def test_warn_state_file_from_relay_section():
    """state_file 取 Python 实际消费的 providers.relay.state_file（差异登记：Go 对比顶层）。"""
    raw = (b'{"listen":":1","api_key":"k","aliases":{},'
           b'"providers":{"relay":{"state_file":"./data/x.json"}}}')
    cfg = hotreload.parse_watch_cfg(raw)
    assert cfg.state_file == "./data/x.json"


# ---------------------------------------------------------------- parse_watch_cfg


def test_parse_keeps_int_keys_as_int():
    """plain json（非 gojson）：context_length 等整数键不许变 32000.0——
    热载值要与启动载入的 aliases 值同形。"""
    raw = b'{"aliases":{"m":{"require":{"context":32000}}}}'
    cfg = hotreload.parse_watch_cfg(raw)
    assert cfg.aliases["m"]["require"]["context"] == 32000
    assert isinstance(cfg.aliases["m"]["require"]["context"], int)


def test_parse_rejects_non_object():
    for raw in (b"[]", b'"x"', b"1"):
        try:
            hotreload.parse_watch_cfg(raw)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{raw!r} 顶层非 object 应抛 ValueError")


def test_parse_api_key_stripped_and_missing_fields_default():
    cfg = hotreload.parse_watch_cfg(b'{"api_key":"  sk-x  "}')
    assert cfg.api_key == "sk-x"
    assert cfg.listen == "" and cfg.auth_dir == "" and cfg.aliases == {}


# ---------------------------------------------------------------- same_alias


def test_same_alias_field_face():
    base = {"model": "m", "failover": ["p1"], "name": "n",
            "providers": ["p1", "p2"], "require": {"context": 10, "images": True}}
    assert hotreload.same_alias(base, dict(base))
    assert not hotreload.same_alias(base, {**base, "model": "x"})
    assert not hotreload.same_alias(base, {**base, "failover": ["p2"]})
    assert not hotreload.same_alias(base, {**base, "name": "x"})
    assert not hotreload.same_alias(base, {**base, "providers": ["p2", "p1"]}), \
        "Candidates 比序：换序算变更"
    assert not hotreload.same_alias(base, {**base, "require": {"context": 11,
                                                               "images": True}})
    assert not hotreload.same_alias(base, {**base, "require": {"context": 10}}), \
        "images 键存在性参与对比"


def test_same_alias_require_presence_shape():
    a = {"model": "m"}
    assert not hotreload.same_alias(a, {**a, "require": {"context": 0}}), \
        "require 存在性（dict 与非 dict）算变更"


def test_same_alias_ignores_model_by_provider_go_quirk():
    """Go sameAlias 不比 model_by_provider（漏比）——只改该字段时计数不增、
    不落日志，但整表照样替换、路由照常生效。此处逐字镜像不「顺手修好」（差异登记）。"""
    a = {"model": "m", "model_by_provider": {"p1": "x"}}
    b = {"model": "m", "model_by_provider": {"p1": "y"}}
    assert hotreload.same_alias(a, b), "Go quirk 保真：model_by_provider 不参与对比"


# ---------------------------------------------------------------- apply_aliases


def test_apply_aliases_counts_and_go_log_form():
    cur = {"a": {"model": "m"}, "b": {"model": "m"}}
    nxt = {"a": {"model": "m2"}, "c": {"model": "m"}}
    lines, log = _log_sink()
    added, removed, changed = hotreload.apply_aliases(cur, nxt, log=log)
    assert (added, removed, changed) == (1, 1, 1)
    assert lines == ["配置热载：别名 +1 -1 ~1（当前 2 条）"]
    assert set(cur) == {"a", "c"}
    assert cur["a"]["model"] == "m2"


def test_apply_aliases_in_place_mutation():
    """活表就地改（dispatcher/models_listing 按引用持有同一 dict）。"""
    cur = {"a": {"model": "m"}}
    ident = id(cur)
    hotreload.apply_aliases(cur, {"b": {"model": "m"}})
    assert id(cur) == ident and set(cur) == {"b"}


def test_apply_aliases_no_change_no_log():
    cur = {"a": {"model": "m"}}
    lines, log = _log_sink()
    assert hotreload.apply_aliases(cur, {"a": {"model": "m"}}, log=log) == (0, 0, 0)
    assert lines == []


# ---------------------------------------------------------------- ConfigWatch


def _write(path: Path, content: bytes, mtime: float | None = None) -> None:
    path.write_bytes(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_config_watch_tick_strict_after_mtime(tmp_path):
    p = tmp_path / "config.json"
    _write(p, b'{"aliases":{"a":{"model":"m"}}}', mtime=1000.0)
    cur: dict = {"a": {"model": "m"}}
    w = hotreload.ConfigWatch(str(p), boot=_boot(), aliases=cur)
    w._last_mtime = 1000.0  # noqa: SLF001 —— 基线同 mtime

    assert not w.tick(), "mtime 相同不算变化（严格 After）"
    _write(p, b'{"aliases":{"b":{"model":"m"}}}', mtime=1000.0)  # 同 mtime 换内容
    assert not w.tick(), "mtime 未推进：内容变了也不动"
    _write(p, b'{"aliases":{"b":{"model":"m"}}}', mtime=2000.0)
    assert w.tick()
    assert set(cur) == {"b"}, "热载后活表已换"


def test_config_watch_bad_json_keeps_old_and_no_retry(tmp_path):
    p = tmp_path / "config.json"
    _write(p, b'{"aliases":{"a":{"model":"m"}}}', mtime=1000.0)
    cur: dict = {"a": {"model": "m"}}
    lines, log = _log_sink()
    w = hotreload.ConfigWatch(str(p), boot=_boot(), aliases=cur, log=log)
    w._last_mtime = 1000.0  # noqa: SLF001

    _write(p, b'{"aliases":', mtime=2000.0)  # 半截 JSON（用户可能正在编辑）
    assert not w.tick()
    assert set(cur) == {"a"}, "解析失败绝不替换活表"
    assert len(lines) == 1 and lines[0].startswith("配置热载：解析失败，保留旧配置: ")

    lines.clear()
    assert not w.tick(), "坏 JSON 不重试（mtime 已先记），直到下次 mtime 变"
    assert lines == []


def test_config_watch_stat_failure_silent(tmp_path):
    cur: dict = {}
    lines, log = _log_sink()
    w = hotreload.ConfigWatch(str(tmp_path / "gone.json"), boot=_boot(),
                              aliases=cur, log=log)
    assert not w.tick()
    assert lines == [], "stat 失败静默 continue"


def test_config_watch_start_unreadable_logs_disabled(tmp_path):
    lines, log = _log_sink()
    w = hotreload.ConfigWatch(str(tmp_path / "gone.json"), boot=_boot(),
                              aliases={}, log=log)
    assert w.start() is False
    assert len(lines) == 1 and lines[0].startswith("配置热载未启用（") \
        and "不可读" in lines[0]


def test_config_watch_start_ok_log_form(tmp_path):
    p = tmp_path / "config.json"
    _write(p, b'{"aliases":{}}')
    lines, log = _log_sink()
    w = hotreload.ConfigWatch(str(p), boot=_boot(), aliases={}, log=log)
    try:
        assert w.start() is True
    finally:
        w.stop()
    assert lines == [f"配置热载已启用：{p}（每 5s 检查；只热载 aliases，其余变更需重启）"]


# ---------------------------------------------------------------- AuthDirWatch


class _FakePool:
    def __init__(self, ok=True, changed=False, uids=(), boom=None):
        self._ok = ok
        self._changed = changed
        self._uids = list(uids)
        self._boom = boom
        self.seen_dir = None

    def start_watch(self, dir_path):
        self.seen_dir = dir_path
        return self._ok

    def watch_tick(self, loader):
        if self._boom is not None:
            raise self._boom
        return self._changed

    def available_uids(self):
        return list(self._uids)


def test_auth_dir_watch_three_entry_states():
    # ① 未配置
    lines, log = _log_sink()
    w = hotreload.AuthDirWatch(_FakePool(), "", log=log)
    assert w.start() is False
    assert lines == ["[watch] auths 目录未配置，跳过热加载监听"]

    # ② 不可读
    lines, log = _log_sink()
    w = hotreload.AuthDirWatch(_FakePool(ok=False), "./auths", log=log)
    assert w.start() is False
    assert lines == ["[watch] auths 目录 ./auths 不可读，跳过热加载监听（加账号后需手动重启）"]

    # ③ 已启用
    lines, log = _log_sink()
    w = hotreload.AuthDirWatch(_FakePool(ok=True), "./auths", log=log)
    try:
        assert w.start() is True
    finally:
        w.stop()
    assert lines == ["[watch] auths 目录监听已启用（每 5s 检查一次，"
                     "新增账号自动加载，无需重启）"]


def test_auth_dir_watch_tick_count_change_and_hold_logs():
    # 账号数变化：before 计数在 tick 内取——首调 available_uids 给 1 个、after 给 2 个
    lines, log = _log_sink()
    pool = _FakePool(changed=True, uids=["u1", "u2"])
    w = hotreload.AuthDirWatch(pool, "./auths", log=log)
    calls = {"n": 0}

    def _uids():
        calls["n"] += 1
        return ["u1"] if calls["n"] == 1 else ["u1", "u2"]

    pool.available_uids = _uids
    assert w.tick() is True
    assert lines == ["[watch] auths 目录变化：账号数 1 → 2（已热加载，无需重启）"]

    # 账号数保持（凭证更新）
    lines, log = _log_sink()
    pool2 = _FakePool(changed=True, uids=["u1"])
    w2 = hotreload.AuthDirWatch(pool2, "./auths", log=log)
    assert w2.tick() is True
    assert lines == ["[watch] auths 目录变化：账号数保持 1（已热加载凭证更新）"]


def test_auth_dir_watch_no_change_silent():
    lines, log = _log_sink()
    w = hotreload.AuthDirWatch(_FakePool(changed=False), "./auths", log=log)
    assert w.tick() is False
    assert lines == []


def test_auth_dir_watch_loader_failure_warns_and_keeps_pool():
    lines, log = _log_sink()
    pool = _FakePool(boom=RuntimeError("boom"))
    w = hotreload.AuthDirWatch(pool, "./auths", log=log)
    assert w.tick() is False
    assert lines == ["WARN: [watch] 重新加载 ./auths 失败: boom（保持现有池状态）"]


# ---------------------------------------------------------------- auths_loader


def test_auths_loader_dict_shape(monkeypatch):
    """auth.load_dir → sync_to_dir 的 dict 形（Go main.go:168 LoadDir → :180 SyncToDir）。"""
    a1 = SimpleNamespace(uid="u1", realm="", groups=None, nickname="n1", expires_at=0)
    a2 = SimpleNamespace(uid="u2", realm="global", groups=["dev"], nickname=None,
                         expires_at=123)
    monkeypatch.setattr(hotreload.auth_mod, "load_dir", lambda d: [a1, a2])
    out = hotreload.auths_loader("./auths")
    assert out == [{"uid": "u1", "realm": "cn", "groups": [], "nickname": "n1",
                    "expires_at": 0},
                   {"uid": "u2", "realm": "global", "groups": ["dev"],
                    "nickname": None, "expires_at": 123}]
