"""loomy 别名→上游模型映射判据（2026-12-10 性能诊断方案 B）。

现场证据（只读探测 loomy 账号 `/web/api/models`，12 个模型）：
- 账号实际可用：`deepseek-v4.1-flash-1017`（有 `.1`）；
- 生产 config.json 曾写：`deepseek-v4-flash-1017`（漏 `.1`）→ 上游 422 /
  2xx `100003 该模型不在您的可用范围内` → 每次白等约 2s 再 failover。

本文件锁定「映射目标必须是账号实际存在的模型名」，防止回退到漏字版本。
不联网（真机列表是取证证据，判据用静态值锁定，CI 可稳定复现）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _production_config() -> dict:
    p = _ROOT / "config.json"
    if not p.exists():
        pytest.skip("生产 config.json 不在本工作区（仅本地配置）")
    return json.loads(p.read_text(encoding="utf-8"))


def test_v1_deepseek_flash_loomy_mapping_matches_available_model():
    """`deepseek-v4-flash` 的 loomy 映射必须是账号实际可用的模型名。"""
    cfg = _production_config()
    alias = (cfg.get("aliases") or {}).get("deepseek-v4-flash") or {}
    mapping = (alias.get("model_by_provider") or {}).get("loomy")
    assert mapping == "deepseek-v4.1-flash-1017", \
        f"loomy 映射 {mapping!r} 不在账号可用模型列表（实测可用 deepseek-v4.1-flash-1017）"


def test_v2_all_loomy_mappings_are_nonempty_strings():
    """任何 loomy 映射都不得为空/非字符串（空值会走同名直传，可能直传错误模型）。"""
    cfg = _production_config()
    bad = []
    for name, alias in (cfg.get("aliases") or {}).items():
        mapping = (alias.get("model_by_provider") or {}).get("loomy")
        if mapping is not None and (not isinstance(mapping, str) or not mapping.strip()):
            bad.append(name)
    assert bad == [], f"loomy 映射为空或非字符串: {bad}"
