"""G21 别名归并（aliasnorm.py，Go aliasnorm.go 全规则平移）+ 双落点集成。

机械纪律锚点：
- 归并只做两件事：转小写 + 剥首个 provider 前缀（长度倒序、严格大于）；
  **不做** `.`/`-` 互换、`v` 前缀归一（deepseek-v4.1-flash ≠ deepseek-v4-flash）；
- 合并条：providers 并集保序去重、failover 派生（>1 家才 true）、
  model_by_provider[p] = 首见变体顶层 model（变体自带 model_by_provider 不透传）、
  name/require/context_length = 首个非空/非 None/非零、model = 规范名那条；
- 每个原始键都指向合并条；单条组原样透传（同一对象，不复制不归一）；
- 双落点：启动 prod_config.load_prod_config（Go handler.go:337-339）+
  热载 hotreload.apply_aliases 入口（Go hotconfig.go:31）。
- 对账口径：归并配置内多写法，客户端写未注册键仍 400——勿写「Go 对客户端
  大小写不敏感」。
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import aliasnorm, hotreload, prod_config  # noqa: E402

_P = aliasnorm.provider_prefixes()


# ---------------------------------------------------------------- 前缀表 / normalize ----------------------------------------------------------------

def test_provider_prefixes_derived_length_desc():
    # 由注册表派生（不硬编码）；按长度倒序防 workbuddy- 被更短前缀误伤。
    assert _P == ["workbuddy-", "codearts-", "doubao-", "loomy-", "relay-", "trae-"]


def test_normalize_alias_key_rules():
    n = aliasnorm.normalize_alias_key
    assert n("WorkBuddy-K3", _P) == "k3"          # 小写 + 剥首个前缀
    assert n("  TRAE-x ", _P) == "x"              # 去空白
    assert n("kimi-k3", _P) == "kimi-k3"          # 无前缀不动
    assert n("", _P) == "" and n("   ", _P) == ""  # 全空白 → 空串（调用方保持原样）
    assert n("trae-", _P) == "trae-"              # 严格大于：前缀本身不是别名
    assert n("doubao-doubao-x", _P) == "doubao-x"  # 只剥首个
    assert n("glm.5.3", _P) == "glm.5.3"          # 不做 . / - 互换
    assert n("v2-glm", _P) == "v2-glm"            # 不做 v 前缀归一
    assert n("deepseek-v4.1-flash", _P) == "deepseek-v4.1-flash"
    assert n("deepseek-v4-flash", _P) == "deepseek-v4-flash"  # 版本不同不归一


def test_canonical_alias_name_prefers_lowercase_untouched():
    c = aliasnorm.canonical_alias_name
    assert c(["GLM-5.3-Flash", "glm-5.3-flash", "workbuddy-glm-5.3-flash"], _P) \
        == "glm-5.3-flash"
    assert c(["WorkBuddy-X", "Trae-X"], _P) == "WorkBuddy-X"  # 无合格者回落 names[0]
    assert c(["workbuddy-x", "x"], _P) == "x"  # 剥前缀者不合格（normalize != 自身）
    assert c(["glm-5.3-flash"], _P) == "glm-5.3-flash"


# ---------------------------------------------------------------- merge_alias_variants ----------------------------------------------------------------

def _variants() -> dict:
    return {
        "glm-5.3-flash": {"provider": "loomy", "model": "m-loomy",
                          "context_length": 128000, "require": "web"},
        "workbuddy-glm-5.3-flash": {"provider": "codearts", "model": "m-codearts"},
        "GLM-5.3-FLASH": {"provider": "doubao", "model": "m-doubao", "name": "GLM"},
        "kimi-k3": {"providers": ["trae", "relay"], "model": "kimi"},
    }


def test_merge_three_variants_single_entry_all_keys_point_to_it():
    inp = _variants()
    out = aliasnorm.merge_alias_variants(inp, _P)
    assert set(out) == set(inp)  # 每个原始键都在
    merged = out["glm-5.3-flash"]
    assert out["GLM-5.3-FLASH"] is merged and out["workbuddy-glm-5.3-flash"] is merged
    # providers 并集（names 排序后逐条收集：GLM 先、glm 次、workbuddy 尾）。
    assert merged["providers"] == ["doubao", "loomy", "codearts"]
    assert merged["failover"] is True  # >1 家派生
    # model_by_provider[p] = 首见变体顶层 model（变体自带 model_by_provider 不透传）。
    assert merged["model_by_provider"] == {"doubao": "m-doubao", "loomy": "m-loomy",
                                           "codearts": "m-codearts"}
    # model = 规范名（glm-5.3-flash）那条的顶层 model。
    assert merged["model"] == "m-loomy"
    # name/require/context_length = 首个非空/非 None/非零。
    assert merged["name"] == "GLM"
    assert merged["require"] == "web"
    assert merged["context_length"] == 128000


def test_merge_single_variant_passthrough_same_object():
    inp = {"kimi-k3": {"providers": ["trae", "relay"], "model": "kimi"}}
    out = aliasnorm.merge_alias_variants(inp, _P)
    assert out["kimi-k3"] is inp["kimi-k3"]  # 单条组原样透传，不复制不归一


def test_merge_failover_false_when_single_provider():
    inp = {"mini": {"provider": "trae", "model": "m1"},
           "trae-mini": {"provider": "trae", "model": "m2"}}
    out = aliasnorm.merge_alias_variants(inp, _P)
    merged = out["mini"]
    assert merged["providers"] == ["trae"]  # 同家去重
    assert merged["failover"] is False       # ≤1 家回 false
    assert merged["model"] == "m1"           # 规范名 mini 那条
    assert merged["model_by_provider"] == {"trae": "m1"}  # 同家多次保留第一次


def test_merge_never_merges_version_or_dot_variants():
    inp = {"deepseek-v4.1-flash": {"provider": "trae", "model": "a"},
           "deepseek-v4-flash": {"provider": "trae", "model": "b"},
           "glm.5.3": {"provider": "trae", "model": "c"},
           "glm-5.3": {"provider": "trae", "model": "d"}}
    out = aliasnorm.merge_alias_variants(inp, _P)
    assert len(out) == 4  # 版本与 . / - 写法互不合并（误合并会发错模型）
    assert out["deepseek-v4.1-flash"]["model"] == "a"
    assert out["glm-5.3"]["model"] == "d"


def test_merge_logs_go_shape(caplog):
    inp = {"glm-5.3-flash": {"provider": "loomy", "model": "m"},
           "GLM-5.3-FLASH": {"provider": "doubao", "model": "n"}}
    with caplog.at_level(logging.INFO, logger="python_migration.unified_api.aliasnorm"):
        aliasnorm.merge_alias_variants(inp, _P)
    assert "别名归并：[GLM-5.3-FLASH glm-5.3-flash] → 2 家候选 [doubao loomy]" \
        in caplog.text  # Go %v = [a b] 括号空格形


# ---------------------------------------------------------------- 双落点集成 ----------------------------------------------------------------

def _config_bytes(aliases: dict) -> bytes:
    return json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test",
        "aliases": aliases,
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}},
        "pool": {}, "panel": {"enabled": False},
    }).encode()


def test_startup_merge_via_load_prod_config():
    # 落点一（Go handler.go:337-339「初始值来自配置，经归并后存入」）。
    cfg = prod_config.load_prod_config(_config_bytes(_variants()))
    merged = cfg.aliases["glm-5.3-flash"]
    assert cfg.aliases["GLM-5.3-FLASH"] is merged
    assert cfg.aliases["workbuddy-glm-5.3-flash"] is merged
    assert merged["providers"] == ["doubao", "loomy", "codearts"]
    assert cfg.aliases["kimi-k3"]["providers"] == ["trae", "relay"]  # 不受影响


def test_hotreload_merge_via_apply_aliases():
    # 落点二（Go hotconfig.go:31 ReloadAliases 入口归并）。
    cur: dict = {}
    added, removed, changed = hotreload.apply_aliases(cur, _variants())
    assert (added, removed, changed) == (4, 0, 0)  # 四个原始键各算新增
    assert cur["GLM-5.3-FLASH"] is cur["glm-5.3-flash"]
    assert cur["glm-5.3-flash"]["providers"] == ["doubao", "loomy", "codearts"]


def test_empty_aliases_not_merged_silently():
    # Go hotconfig.go:31：len(next) > 0 才归并；空表原样。
    assert aliasnorm.merge_alias_variants({}, _P) == {}
    cur: dict = {"old": {"provider": "trae"}}
    hotreload.apply_aliases(cur, {})
    assert cur == {}  # 空表热载 = 全删（diff 语义不变）
