"""任务 #8（包 C 重写，G16/G17/G17b/G9/G24）：/v1/models 形状对齐 Go handler_models.go。

重写说明（一次修期望，改前 git 核验：本文件期望零动过）：旧 4 用例钉的是「上游 8000
context_window 映射」偏差行为（context_window / context_window_source / 上游穿透），
包 C 已按 Go 平移删除。新钉：
- G16 字段集：条目 = {id, object:"model", owned_by, 可选 name, 可选
  context_length+max_tokens（同值）}；**无** created / context_window /
  context_window_source（多余去、缺失补）；sort.Strings 字母序。
- G9 owned_by 真值：alias.provider 单值旧格式字段，空串合法，无 providers[0] 兜底。
- G17 别名路径零网络（读快照语义，不是加缓存）：transport 一次都不许被调用。
- G17b fork：别名表空 → 动态路径（"cn:"/"global:" 前缀、created 1753600000、
  owned_by "workbuddy"、context/max_output 四级查找、applyModelInfoFields 空值省略、
  effort 透出、addListingCompat 只增不改）+ ModelsFetchCache 正 1h/负 5min/无号不进负缓存。
FakeTransport 预设上游响应仅用于证明「不被调用」；不打真实 8000；不改 data/ 与生产 config。
"""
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
    models_listing, prod_config, prod_gateway, relay, shadow_auth,
)
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

TEST_KEY = "sk-prod-selftest-4c1d9e2a7b"


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: TEST_KEY)


def _cfg(aliases):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": TEST_KEY,
        "aliases": aliases,
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
                      "relay": {"enabled": True, "state_file": "./data/relay.json",
                                "selection_mode": "round_robin"}},
        # G12 验收双跑判据组合（同 test_prod_gateway）：修复前启动即崩。
        "pool": {"selection_mode": "priority"}, "session_sticky": {"enabled": False},
    }).encode()
    return prod_config.load_prod_config(raw)


class _RO:
    def exists(self, path): return False
    def read_bytes(self, path): return b"{}"


def _app(cfg, transport):
    pool = relay.Pool(relay.Options(state_file=""), clock=FakeClock(), fs=_RO(),
                      state={"endpoints": []})
    client = relay.Client(pool, transport=transport)
    return prod_gateway.build_prod_app(cfg, client, _RO(), trae_transport=transport)


def _client(app):
    return TestClient(app, headers={"Authorization": "Bearer " + TEST_KEY})


def _models_transport(rows):
    body = json.dumps({"object": "list", "data": rows}).encode()
    return relay.FakeTransport(relay.Response(200, body, {"Content-Type": ["application/json"]}))


def _aliases_with_mbp():
    return {
        "deepseek-v4-flash": {"providers": ["trae"], "model_by_provider": {"trae": "deepseek-v4.1-flash"}, "model": "deepseek-v4-flash"},
        "deepseek-v4-pro": {"providers": ["trae"], "model_by_provider": {"trae": "DeepSeek-V4-Pro"}, "model": "deepseek-v4-pro"},
        "glm-5.3": {"providers": ["trae"], "model_by_provider": {}, "model": "glm-5.3"},
        "glm-5.3-flash": {"providers": ["trae"], "model_by_provider": {"trae": "glm-5.3-flash"}, "model": "glm-5.3-flash"},
        "kimi-k3": {"providers": ["trae"], "model_by_provider": {}, "model": "kimi-k3"},
    }


# ---- G16/G9 别名形状（aliasModelList 逐键） ----

def test_alias_shape_go_fields_only():
    aliases = {
        "a-array-only": {"providers": ["trae"], "model_by_provider": {}, "model": "a-array-only"},
        "b-provider-str": {"provider": "workbuddy", "providers": ["trae"],
                           "model_by_provider": {"trae": "x"}, "model": "b-provider-str",
                           "name": "B 名称"},
        "c-cl": {"providers": ["trae"], "model_by_provider": {}, "model": "c-cl",
                 "name": "", "context_length": 262144},
        "d-zero-cl": {"providers": ["trae"], "model_by_provider": {}, "model": "d-zero-cl",
                      "context_length": 0},
        "e-bool-cl": {"providers": ["trae"], "model_by_provider": {}, "model": "e-bool-cl",
                      "context_length": True},
        "not-a-dict": "boom",  # 非 dict 项过滤（Go 解析期等价）
    }
    r = _client(_app(_cfg(aliases), _models_transport([]))).get("/v1/models")
    assert r.status_code == 200
    # 精确相等 = 字段集恰为 Go 形：多余键（created/context_window/context_window_source）
    # 或缺失键都会红；name 空不出、context_length 门=int 非 bool 且 >0、两键同值。
    assert r.json()["data"] == [
        {"id": "a-array-only", "object": "model", "owned_by": ""},
        {"id": "b-provider-str", "object": "model", "owned_by": "workbuddy", "name": "B 名称"},
        {"id": "c-cl", "object": "model", "owned_by": "",
         "context_length": 262144, "max_tokens": 262144},
        {"id": "d-zero-cl", "object": "model", "owned_by": ""},
        {"id": "e-bool-cl", "object": "model", "owned_by": ""},
    ]  # 字母序（Go sort.Strings）；not-a-dict 被过滤


def test_g9_owned_by_single_value_truth():
    cfg = _cfg({
        "m1": {"provider": "workbuddy", "providers": ["trae", "relay"]},  # 单值真值胜出
        "m2": {"provider": "", "providers": ["trae"]},                    # 空串合法
        "m3": {"providers": ["trae"]},                                    # 无 provider 键 → 空串
        "m4": {"provider": ["trae"], "providers": ["trae"]},              # 非 str → 空串
    })
    got = {m["id"]: m["owned_by"] for m in models_listing.alias_model_list(cfg)}
    # 无 providers[0] 兜底——绝不从数组猜。
    assert got == {"m1": "workbuddy", "m2": "", "m3": "", "m4": ""}


# ---- G17 别名路径零网络（读快照语义） ----

def test_g17_alias_path_zero_network():
    rows = [{"id": "deepseek-v4.1-flash", "context_window": 1000000}]
    t = _models_transport(rows)  # 喂上游行：旧偏差会消费它映射 cw
    r = _client(_app(_cfg(_aliases_with_mbp()), t)).get("/v1/models")
    assert r.status_code == 200
    assert t.calls == []  # 一次上游调用都没有（不是加缓存，是去上游调用）
    # 期望即 G16 最小形：上游行完全不被消费。
    assert r.json()["data"] == [
        {"id": k, "object": "model", "owned_by": ""} for k in sorted(_aliases_with_mbp())
    ]


def test_models_no_shadow_placeholders():
    cfg = _cfg(_aliases_with_mbp())
    t = _models_transport([{"id": "deepseek-v4.1-flash", "context_window": 1000000}])
    text = _client(_app(cfg, t)).get("/v1/models").text
    for marker in ("shadow", "chatcmpl-shadow", "__SHADOW_INTERNAL__"):
        assert marker not in text


# ---- G17b fork：空别名 → 动态路径 ----

def test_g17b_gateway_empty_aliases_fork_dynamic_empty():
    t = _models_transport([{"id": "whatever", "context_window": 1}])
    r = _client(_app(_cfg({}), t)).get("/v1/models")
    assert r.status_code == 200
    # 动态路径生产不注取数缝 = 无号 → 空列表（Go PickExcludingForRealm nil 同语义）。
    assert r.json() == {"object": "list", "data": []}
    assert t.calls == []


def test_g17b_cn_entry_shape_full_and_bare():
    full = models_listing.ModelInfo(
        id="deepseek-v4.1-flash", context_window=123456, max_tokens=4567,
        name="DS", description="desc", credits="x0.05 credits", tags=["t1"],
        vendor="v", is_default=True, supports_images=True, supports_reasoning=True,
        supports_tool_call=True, max_allowed_size=999,
        reasoning_effort="high", reasoning_summary="sum",
        efforts=["low", "high", "max"], default_effort="high")
    bare = models_listing.ModelInfo(id="ghost-model")
    view = models_listing.ModelsView(_cfg({}), clock=FakeClock(),
                                     cn_fetch=lambda: [full, bare])
    assert view.data() == [
        {  # applyModelInfoFields 全字段 + effort 远端权威 + addListingCompat 只增不改
            "id": "cn:deepseek-v4.1-flash", "object": "model",
            "created": 1753600000, "owned_by": "workbuddy",
            "context_length": 123456, "max_output_tokens": 4567,
            "name": "DS", "description": "[x0.05 credit] desc",  # fmtCreditsPrefix 前缀
            "credits": "x0.05 credits", "tags": ["t1"], "vendor": "v",
            "is_default": True, "supports_images": True, "supports_reasoning": True,
            "supports_tool_call": True, "max_allowed_size": 999,
            "reasoning_effort": "high", "reasoning_summary": "sum",
            "reasoning_supported_efforts": ["low", "high", "max"],
            "reasoning_default_effort": "high",
            "modalities": {"input": ["text", "image"]},
            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"},
                                           {"effort": "max"}],
        },
        {  # 空值省略：only_reasoning=False 不出；无 name/description/... 一律不出
            "id": "cn:ghost-model", "object": "model",
            "created": 1753600000, "owned_by": "workbuddy",
            "context_length": 1000000,  # 无远端无 cap → 1M 兜底
        },  # max_output_tokens 缺省不出（cap miss → (0, False)）
    ]


def test_g17b_cn_cap_fallback_and_effort_tables():
    view = models_listing.ModelsView(
        _cfg({}), clock=FakeClock(),
        cn_fetch=lambda: [models_listing.ModelInfo(id="glm-5.3"),
                          models_listing.ModelInfo(id="kimi-k2.8-preview"),
                          models_listing.ModelInfo(id="hy4-preview-x")])
    assert view.data() == [
        {  # cap 表兜底：(1M, 131072)；静态 CN effort 表默认 high
            "id": "cn:glm-5.3", "object": "model", "created": 1753600000,
            "owned_by": "workbuddy", "context_length": 1000000,
            "max_output_tokens": 131072,
            "reasoning_supported_efforts": ["low", "high", "max"],
            "reasoning_default_effort": "high",
            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"},
                                           {"effort": "max"}],
        },
        {  # cap (1048576, 0)：max_output 为 0 → 不出键
            "id": "cn:kimi-k2.8-preview", "object": "model", "created": 1753600000,
            "owned_by": "workbuddy", "context_length": 1048576,
        },
        {  # effort 默认空串 → reasoning_default_effort 不出（Go default 门）
            "id": "cn:hy4-preview-x", "object": "model", "created": 1753600000,
            "owned_by": "workbuddy", "context_length": 1000000,
            "max_output_tokens": 64000,
            "reasoning_supported_efforts": ["high"],
            "supported_reasoning_levels": [{"effort": "high"}],
        },
    ]


def test_g17b_global_branch_gate_and_shape():
    probe = models_listing.GlobalProbe(
        ids=["gpt-6-astra", "ghost"],
        infos={"gpt-6-astra": models_listing.ModelInfo(
            id="gpt-6-astra", context_window=777, max_tokens=888,
            name="GA", supports_images=True)},
        efforts={"gpt-6-astra": ["low", "medium", "high"]},
        defaults={"gpt-6-astra": "high"})
    view = models_listing.ModelsView(_cfg({}), clock=FakeClock(),
                                     cn_fetch=lambda: [],
                                     global_probe=lambda: probe, global_enabled=True)
    assert view.data() == [
        {  # global 分支同构字段管线："global:" 前缀 + apply 字段 + 远端 ctx/effort
            "id": "global:gpt-6-astra", "object": "model", "created": 1753600000,
            "owned_by": "workbuddy", "name": "GA", "supports_images": True,
            "context_length": 777, "max_output_tokens": 888,
            "reasoning_supported_efforts": ["low", "medium", "high"],
            "reasoning_default_effort": "high",
            "modalities": {"input": ["text", "image"]},
            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"},
                                           {"effort": "high"}],
        },
        {  # 无 info：ctx 兜底 1M、mo/effort 缺省不出
            "id": "global:ghost", "object": "model", "created": 1753600000,
            "owned_by": "workbuddy", "context_length": 1000000,
        },
    ]


def test_g17b_global_disabled_probe_not_fetched():
    calls = []

    def gp():
        calls.append(1)
        return models_listing.GlobalProbe(ids=["x"])

    view = models_listing.ModelsView(_cfg({}), clock=FakeClock(),
                                     global_probe=gp, global_enabled=False)
    assert view.data() == []
    assert calls == []  # GlobalEnabled 门：关门连探测都不发生


# ---- ModelsFetchCache（Go fetchDynamicModels 缓存语义） ----

def test_fetch_cache_positive_ttl_1h():
    clock = FakeClock()
    calls = []

    def fn():
        calls.append(1)
        return ["m"]

    c = models_listing.ModelsFetchCache(fn, clock=clock)
    assert c.fetch() == ["m"] and c.fetch() == ["m"]
    assert len(calls) == 1
    clock.advance(3599)  # 正缓存 1h 内
    assert c.fetch() == ["m"] and len(calls) == 1
    clock.advance(2)     # 越过 3600s
    assert c.fetch() == ["m"] and len(calls) == 2


def test_fetch_cache_negative_5min_and_success_clears():
    clock = FakeClock()
    calls = []
    state = {"p": []}

    def fn():
        calls.append(1)
        return state["p"]

    c = models_listing.ModelsFetchCache(fn, clock=clock)
    assert c.fetch() is None and len(calls) == 1   # 空 → 失败/空负缓存 5min
    state["p"] = ["m"]
    clock.advance(10)
    assert c.fetch() is None and len(calls) == 1   # 负窗内不重拉（即使已有好数据）
    clock.advance(300)                              # 越过 5min 负窗
    assert c.fetch() == ["m"] and len(calls) == 2   # 重拉成功并清负缓存
    assert c.fetch() == ["m"] and len(calls) == 2   # 转入正缓存


def test_fetch_cache_no_account_no_negative_cache():
    clock = FakeClock()
    c = models_listing.ModelsFetchCache(None, clock=clock)  # 生产缺省 = 无号
    assert c.fetch() is None
    assert c.fetch() is None
    # 无号语义（Go acct==nil 不进负缓存）：号后来可用（缝注入）时立即取数，
    # 不被 5min 负窗拦。
    c._fetch_fn = lambda: ["m"]  # noqa: SLF001 —— 模拟「号后到」的缝注入
    assert c.fetch() == ["m"]
