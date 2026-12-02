"""L6 分组密钥测试（Go normalizeAPIKeys + buildAuthKeys + matchAuthKey +
adminKeyAllowed/withOps 四件平移）。

覆盖：fail-fast 三则文案逐字（空 key / 指纹重复含与主密钥比对 / 非法组名）/
groups 归一（trim/丢空/保序去重/空→不限）/ 密钥表构建（主密钥排第一）/
match 三态（主密钥全权、分组密钥带组、未命中）/ 全表不短路（时序面）/
命中副本不带明文（比 Go 严一档）/ ops 闸 403 形逐字 / 集成（withAuth + withOps +
G7 key 维度按命中指纹）。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import (  # noqa: E402
    admin_api, pool, prod_config, prod_gateway, relay, shadow_auth,
)

MAIN_KEY = "sk-main-l6"
GROUP_KEY = "sk-group-l6"
GROUP_FP = hashlib.sha256(GROUP_KEY.encode()).hexdigest()[:16]

GROUP_RE = r"^[a-z0-9][a-z0-9_-]{0,31}$"


def _fp(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16]


# ---------------------------------------------------------------- fail-fast 三则


def test_fail_fast_empty_key():
    with pytest.raises(ValueError) as ei:
        prod_config._normalize_api_keys([{"key": "   "}], MAIN_KEY)
    assert str(ei.value) == ("api_keys[0].key 为空：空密钥等于放行任何空 Bearer，"
                             "请填写密钥或删除该条目")


def test_fail_fast_duplicate_with_main_key():
    with pytest.raises(ValueError) as ei:
        prod_config._normalize_api_keys([{"key": MAIN_KEY, "name": "dev"}], MAIN_KEY)
    assert str(ei.value) == (
        f"api_keys[0]（dev） 与 api_key（主密钥） 的密钥相同（指纹 {_fp(MAIN_KEY)}）："
        f"重复密钥会让后者的 groups 绑定被静默忽略")


def test_fail_fast_duplicate_between_entries():
    with pytest.raises(ValueError) as ei:
        prod_config._normalize_api_keys(
            [{"key": "sk-a", "name": "first"}, {"key": "sk-a"}], MAIN_KEY)
    assert str(ei.value) == (
        f"api_keys[1] 与 api_keys[0]（first） 的密钥相同（指纹 {_fp('sk-a')}）："
        f"重复密钥会让后者的 groups 绑定被静默忽略")


def test_fail_fast_illegal_group_name():
    with pytest.raises(ValueError) as ei:
        prod_config._normalize_api_keys(
            [{"key": "sk-a", "name": "dev", "groups": ["BAD"]}], MAIN_KEY)
    assert str(ei.value) == (
        f'api_keys[0]（dev）.groups 含非法组名 "BAD"：须匹配 {GROUP_RE}'
        f"（组名要与账号文件的 groups 精确相等才生效，不接受大写与空白）")


def test_fail_fast_illegal_group_whitespace_and_upper():
    # TrimSpace 在 regex 之前（Go normalizeAPIKeys 逐条序）："dev " 归一成 "dev"
    # 属合法归一、不属错误；带内部空白/大写/非 ASCII 才是非法组名。
    for bad in ("dev team", " Dev", "组"):
        with pytest.raises(ValueError):
            prod_config._normalize_api_keys(
                [{"key": "sk-a", "groups": [bad]}], MAIN_KEY)


def test_fail_fast_shape_errors():
    with pytest.raises(ValueError, match="api_keys: 需为数组"):
        prod_config._normalize_api_keys({"k": 1}, MAIN_KEY)
    with pytest.raises(ValueError, match="api_keys\\[0\\]: 需为 object"):
        prod_config._normalize_api_keys(["x"], MAIN_KEY)


# ---------------------------------------------------------------- groups 归一


def test_groups_normalize_trim_drop_dedupe_preserve_order():
    out = prod_config._normalize_api_keys(
        [{"key": "sk-a", "groups": [" dev ", "", "qa", "dev", "ops"]}], MAIN_KEY)
    assert out == [{"key": "sk-a", "name": "", "groups": ["dev", "qa", "ops"]}]


def test_groups_absent_or_empty_means_unrestricted():
    """空/缺 groups → [] = 不限分组（合法语义，非错误）。"""
    out = prod_config._normalize_api_keys(
        [{"key": "sk-a"}, {"key": "sk-b", "groups": []}], MAIN_KEY)
    assert out[0]["groups"] == [] and out[1]["groups"] == []


def test_normalize_none_and_no_main_key():
    assert prod_config._normalize_api_keys(None, "") == []
    out = prod_config._normalize_api_keys([{"key": "sk-a"}], "")
    assert out == [{"key": "sk-a", "name": "", "groups": []}]


# ---------------------------------------------------------------- build_key_table


def test_build_key_table_main_first_then_extras():
    table = shadow_auth.build_key_table(
        MAIN_KEY, [{"key": GROUP_KEY, "name": "dev-key", "groups": ["dev"]}])
    assert [e["name"] for e in table] == ["主密钥", "dev-key"]
    assert table[0]["groups"] == [], "主密钥 = 全权（不限分组）"
    assert table[0]["fingerprint"] == _fp(MAIN_KEY)
    assert table[1] == {"key": GROUP_KEY, "name": "dev-key", "groups": ["dev"],
                        "fingerprint": GROUP_FP}


def test_build_key_table_skips_empty_and_non_dict():
    table = shadow_auth.build_key_table(
        "", [{"key": "  "}, "junk", {"key": "sk-a", "name": 7}])
    assert [e["key"] for e in table] == ["sk-a"]
    assert table[0]["name"] == ""


def test_build_key_table_all_empty_is_empty():
    assert shadow_auth.build_key_table("  ", None) == []
    assert shadow_auth.build_key_table("", []) == []


# ---------------------------------------------------------------- match_key 三态


def _table():
    return shadow_auth.build_key_table(
        MAIN_KEY, [{"key": GROUP_KEY, "name": "dev-key", "groups": ["dev"]}])


def test_match_three_states():
    table = _table()
    main = shadow_auth.match_key(table, f"Bearer {MAIN_KEY}")
    assert main is not None and main["name"] == "主密钥" and main["groups"] == []
    grp = shadow_auth.match_key(table, f"Bearer {GROUP_KEY}")
    assert grp is not None and grp["groups"] == ["dev"] and grp["fingerprint"] == GROUP_FP
    assert shadow_auth.match_key(table, "Bearer sk-nope") is None


def test_match_rejects_non_bearer_and_empty_table():
    table = _table()
    assert shadow_auth.match_key(table, "") is None
    assert shadow_auth.match_key(table, MAIN_KEY) is None, "缺 Bearer 前缀不认"
    assert shadow_auth.match_key(table, f"bearer {MAIN_KEY}") is None, \
        "前缀大小写敏感（Go 同）"
    assert shadow_auth.match_key([], f"Bearer {MAIN_KEY}") is None


def test_match_returns_copy_without_plaintext():
    table = _table()
    hit = shadow_auth.match_key(table, f"Bearer {GROUP_KEY}")
    assert "key" not in hit, "命中副本不带密钥明文（比 Go 严一档）"
    hit["groups"].append("MUTATED")
    assert table[1]["groups"] == ["dev"], "groups 深拷贝：改动副本不污染密钥表"


def test_match_no_short_circuit_full_table(monkeypatch):
    """全表不短路（Go matchAuthKey 时序注释平移）：命中即 return 会把
    「某密钥是否存在、排第几」透出去——比较次数必须恒等于表长。"""
    table = _table()
    calls = {"n": 0}
    real = shadow_auth.hmac.compare_digest

    def _count(a, b):
        calls["n"] += 1
        return real(a, b)

    monkeypatch.setattr(shadow_auth.hmac, "compare_digest", _count)
    shadow_auth.match_key(table, f"Bearer {MAIN_KEY}")  # 首条即命中
    assert calls["n"] == len(table), "命中首条仍要走完全表比较"
    calls["n"] = 0
    shadow_auth.match_key(table, "Bearer sk-nope")
    assert calls["n"] == len(table)


# ---------------------------------------------------------------- ops 闸


def test_ops_key_allowed_three_states():
    assert shadow_auth.ops_key_allowed(None) is True, "nil = 不鉴权部署，放行"
    assert shadow_auth.ops_key_allowed({"groups": []}) is True
    assert shadow_auth.ops_key_allowed({"groups": ["dev"]}) is False


def test_ops_gate_response_403_verbatim():
    resp = shadow_auth.ops_gate_response({"name": "dev-key", "groups": ["dev"],
                                          "fingerprint": GROUP_FP})
    assert resp is not None and resp.status_code == 403
    assert json.loads(bytes(resp.body)) == {"error": {
        "message": "this endpoint requires an unrestricted (non-group) API key",
        "type": "api_error", "code": "forbidden"}}


def test_ops_gate_response_passes_unrestricted():
    assert shadow_auth.ops_gate_response(None) is None
    assert shadow_auth.ops_gate_response({"groups": []}) is None


# ---------------------------------------------------------------- 集成


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: MAIN_KEY)


class _MemFS:
    def __init__(self, files=None):
        self.files = dict(files or {})

    def exists(self, path): return path in self.files

    def read_bytes(self, path): return self.files[path]

    def write_bytes(self, path, data, mode=0o600): self.files[path] = bytes(data)

    def rename(self, src, dst): self.files[dst] = self.files.pop(src)

    def makedirs(self, path, mode=0o755): pass

    def chmod(self, path, mode): pass


class _Audit:
    def __init__(self):
        self.rows: list[dict] = []

    def write(self, **kw):
        self.rows.append(kw)
        return True


class _Activity:
    def __init__(self):
        self.rows: list[dict] = []

    def record(self, **kw):
        self.rows.append(kw)


def _cfg_with_group_key():
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": MAIN_KEY,
        "aliases": {"m": {"providers": ["trae"]}},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}},
        "admin": {"enabled": True},
        "api_keys": [{"key": GROUP_KEY, "name": "dev-key", "groups": ["dev"]}],
    }).encode()
    return prod_config.load_prod_config(raw)


def _admin_service(audit):
    fs = _MemFS({})
    p = pool.Pool("data/state.json", clock=FakeClock(), fs=fs)
    p.add("u1")
    return admin_api.AdminService(
        accounts=p, auth_dir="auths",
        transport_send=lambda req: relay.Response(200, b"{}"),
        auth_fs=fs, glob_fn=lambda pattern: [], audit=audit,
        global_enabled=False, now_fn=lambda: 1_700_000_500.0)


def _app(audit=None, activity=None, transport=None):
    cfg = _cfg_with_group_key()
    transport = transport or relay.FakeTransport()
    client = relay.Client(
        relay.Pool(relay.Options(state_file=""), clock=FakeClock(),
                   state={"endpoints": []}), transport=transport)
    return prod_gateway.build_prod_app(
        cfg, client, _MemFS(), trae_transport=transport,
        admin_service=_admin_service(audit), activity_log=activity)


def _client(app, key):
    return TestClient(app, headers={"Authorization": "Bearer " + key})


def test_grouped_key_rejected_from_ops_403_and_no_audit():
    audit, activity = _Audit(), _Activity()
    c = _client(_app(audit=audit, activity=activity), GROUP_KEY)
    r = c.post("/admin/accounts/u1/revive")
    assert r.status_code == 403
    assert r.json() == {"error": {
        "message": "this endpoint requires an unrestricted (non-group) API key",
        "type": "api_error", "code": "forbidden"}}
    assert audit.rows == [], "403 拒绝不落审计（审计对象是「运维做了什么」）"


def test_main_key_passes_ops_gate():
    audit = _Audit()
    c = _client(_app(audit=audit), MAIN_KEY)
    r = c.post("/admin/accounts/u1/revive")
    assert r.status_code != 403, "主密钥（无分组）必须通过 withOps 闸"


def test_grouped_key_allowed_on_data_plane():
    """分组密钥可用对话面（withOps 只锁运维端点）。"""
    transport = relay.FakeTransport([relay.Response(
        200, b'{"id":"c1","object":"chat.completion","choices":[]}')])
    c = _client(_app(transport=transport), GROUP_KEY)
    r = c.post("/v1/chat/completions", json={"model": "m", "stream": False,
                                             "messages": [{"role": "user",
                                                           "content": "hi"}]})
    assert r.status_code == 200


def test_unknown_key_401_invalid_api_key_shape():
    c = _client(_app(), "sk-nope")
    r = c.get("/v1/models")
    assert r.status_code == 401
    assert r.json() == {"error": {
        "message": "missing or invalid API key", "type": "api_error",
        "code": "invalid_api_key"}}


def test_g7_client_key_is_hit_fingerprint_not_plaintext():
    """G7 key 维度：活动流水按**命中密钥指纹**区分客户端，绝不落明文。"""
    transport = relay.FakeTransport([relay.Response(
        200, b'{"id":"c1","object":"chat.completion","choices":[]}')])
    activity = _Activity()
    c = _client(_app(activity=activity, transport=transport), GROUP_KEY)
    r = c.post("/v1/chat/completions", json={"model": "m", "stream": False,
                                             "messages": [{"role": "user",
                                                           "content": "hi"}]})
    assert r.status_code == 200
    assert activity.rows, "应有活动流水行"
    assert activity.rows[-1]["key"] == GROUP_FP
    assert GROUP_KEY not in json.dumps(activity.rows), "流水绝不落密钥明文"
