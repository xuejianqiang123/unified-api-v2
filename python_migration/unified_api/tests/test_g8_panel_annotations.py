"""G8 标注测试：面板壳（panel/index.html）如实措辞锁定。

G8 要求（与 G7 同批落地）：
- 用量卡片标注**统计起点口径**——今日=北京日界；累计=现存日志行累计、非终身累计；
  单调累计真值（since 起点）指到用量账本（runtime.usage / data/usage.json）。
- 流水窗口标注**如实语义**——「流水文件全量保留、无轮转」（Python 追加写无界），
  不得沿用 Go 内存环形「满 capacity 条后覆盖最旧」旧壳措辞进渲染文案。

UI 文案就是契约面：本文件锁字符串/形状，防止后续「顺手改文案」删掉如实提示。
"""
from __future__ import annotations

from pathlib import Path

_INDEX = Path(__file__).resolve().parents[1] / "panel" / "index.html"


def _html() -> str:
    return _INDEX.read_text(encoding="utf-8")


def test_g8_usage_card_statistical_start_disclaimer():
    html = _html()
    assert "统计口径：今日=北京日界 00:00" in html
    assert "非终身累计" in html
    assert "单调累计真值见用量账本" in html


def test_g8_log_window_honest_no_rotation_wording():
    html = _html()
    assert "流水文件全量保留、无轮转" in html
    assert 'id="log-window"' in html
    # 空态同口径（统计窗口 + 全量保留），不另造措辞。
    assert "统计窗口 500 条口径，流水文件全量保留" in html


def test_g8_no_stale_ring_buffer_wording_in_rendered_lines():
    # 「覆盖最旧」是 Go 内存环形旧壳措辞——只允许存在于差异标注注释，不得进渲染文案。
    html = _html()
    rendered = [ln for ln in html.splitlines()
                if "覆盖最旧" in ln and not ln.strip().startswith("//")]
    assert rendered == []
