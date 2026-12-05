"""概览用量卡片数据源判据（2026-12-05）。

现场演进两轮：
1. 第一轮：`data/usage.json` 与 `/api/panel/runtime` 的 `data.usage` 已有真值
   （today_tokens 百万级），但卡片仍显示 `0 / 0`——因为卡片只取
   `/api/panel/requests` 的 `summary.models[].tokens`，而 activity.jsonl 的
   `tokens` 对 trae/relay/codearts/loomy 恒为 -1（Go recordDispatchAttempt 保真项），
   `Math.max(0,-1)=0`。
2. 第二轮：卡片改版对齐设计稿——主数值紧凑单位（1238.3M）+ 输入/输出/缓存三行明细。

判据锁四件事：
1. 卡片优先取 L5 账本（runtime.usage）——单调累计真值；
2. runtime 缺席时回退日志派生，不因单源失败印假零；
3. 明细三行消费账本的 prompt/completion/cache 字段，不自行按比例反推；
4. 明细必须标注统计起点（detail_since），否则会让人误以为覆盖全部历史累计。
"""
from __future__ import annotations

from pathlib import Path

_INDEX = Path(__file__).resolve().parents[1] / "panel" / "index.html"


def _html() -> str:
    return _INDEX.read_text(encoding="utf-8")


def test_usage_card_prefers_runtime_ledger():
    html = _html()
    # 卡片必须消费 runtime 的 usage 键（账本真值），不能只用日志派生。
    assert "rvm" in html
    assert "usageOf(" in html or "rvm.usage" in html, "卡片未接入 runtime.usage 账本"
    assert "today_tokens" in html


def test_usage_card_keeps_log_derived_fallback():
    html = _html()
    # 账本缺席时仍按日志派生，不得因单源失败显示 0 冒充真值。
    assert "sumTok(" in html


def test_usage_card_disclaimer_matches_ledger_source():
    html = _html()
    # 口径提示必须说明账本来源，不能只留「日志派生」旧措辞。
    assert "用量账本" in html
    assert "单调累计" in html


# ---------- 第二轮改版：明细三行 ----------

def test_usage_card_shows_input_output_cache_detail():
    """卡片必须渲染输入/输出/缓存三行明细（设计稿口径）。"""
    html = _html()
    assert "total_prompt_tokens" in html, "未消费账本输入明细"
    assert "total_completion_tokens" in html, "未消费账本输出明细"
    assert "total_cache_tokens" in html, "未消费账本缓存明细"
    for label in ("输入", "输出", "缓存"):
        assert label in html, f"缺少「{label}」明细标签"


def test_usage_card_detail_marks_start_point():
    """明细必须标注统计起点，不得让人误以为覆盖全部历史累计。"""
    html = _html()
    assert "detail_since" in html, "未消费 detail_since 起点"
    assert "无明细可拆" in html, "缺少「历史无明细」的口径说明"


def test_usage_card_uses_compact_units():
    """主数值用紧凑单位（1238.3M / 76.8M），与设计稿一致。"""
    html = _html()
    assert "compact(" in html
    assert "'M'" in html and "'B'" in html


def test_usage_card_icons_are_inline_svg_not_emoji():
    """图标必须是内联 SVG（团队 P0：禁 emoji）。"""
    html = _html()
    assert "card-ico" in html
    assert "<svg viewBox=" in html
    # 卡片区域内不得出现 emoji 图标
    start = html.find("const ICON_COINS")
    assert start > 0
    seg = html[start:start + 900]
    assert not any(ord(ch) > 0x1F000 for ch in seg), "卡片图标区出现 emoji"


# ---------- 明细行必须单行显示（2026-12-05 用户两次反馈后定稿） ----------
#
# 演进史（判据随需求反转，不是降判据）：
#   ① 首版容器 white-space:nowrap → 文字溢出压到相邻卡片（用户反馈「超边距」）；
#   ② 二版容器 flex-wrap:wrap → 不溢出了，但数值变长就折成两行（用户反馈「调整为一行」）；
#   ③ 定稿：**容器也不许换行**，靠「加宽卡片 + 收紧内距」把单行所需宽度做够，
#      并对长数值留压力余量。两种失败模式都要被判据挡住。

def _css_block(html: str, selector: str) -> str:
    """精确截取某条 CSS 规则的声明体（到匹配的右花括号为止）。

    不能用固定长度窗口——窗口越界会把下一条规则（如 .card-sub .item 的 nowrap）
    算进本规则，造成假阳性/假阴性（本判据首版即踩此坑）。
    """
    start = html.find(selector + "{")
    assert start >= 0, f"未找到规则 {selector}"
    i = html.find("{", start) + 1
    depth = 1
    while i < len(html) and depth:
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
        i += 1
    return html[start:i]


def test_card_sub_never_wraps():
    """明细行必须单行：容器不得 flex-wrap:wrap（用户明确要求一行显示）。"""
    block = _css_block(_html(), ".card-sub")
    assert "flex-wrap:wrap" not in block, "容器允许换行，数值变长会折成两行（用户要求单行）"
    assert "nowrap" in block, "容器未声明 nowrap，明细可能折行"


def test_card_sub_items_keep_nowrap_inside_group():
    """组内须 nowrap，避免「输入 304.2K」被拆成两行。"""
    block = _css_block(_html(), ".card-sub .item")
    assert "nowrap" in block, "明细组内未保持 nowrap，标签与数值可能被拆行"


def test_card_sub_has_overflow_guard():
    """单行前提下必须防溢出：容器需有 overflow 兜底，不能压到相邻卡片。"""
    block = _css_block(_html(), ".card-sub")
    assert "overflow:hidden" in block, "单行 + 无 overflow 兜底会让文字压到相邻卡片"


def test_cards_min_width_keeps_three_columns():
    """卡片最小宽须落在「三列并排」区间，同时明细能单行。

    实测锚点（2026-12-05，1280 视口参数扫描）：280–320px 为三列档
    （卡片 324px、内容区 245px）；≥340px 会掉成两列（第三张卡换行）。
    故取值须在 [280, 330] 区间内——下限保证明细不被压太窄，上限保证不掉列。
    """
    import re
    block = _css_block(_html(), ".cards")
    m = re.search(r"minmax\((\d+)px", block)
    assert m, "未找到 minmax 最小宽度声明"
    width = int(m.group(1))
    assert 280 <= width <= 330, (
        f"卡片最小宽 {width}px 超出三列区间 [280,330]："
        f"<280 明细空间不足，>330 会掉成两列（第三张卡换行）")


def test_card_sub_font_size_fits_single_line():
    """明细字号须 ≤11.5px：12px 时压力值（1,234.5K×2 + 1,234.5M）需 254px，
    而 1280 视口内容区仅 245px，会被 overflow 裁切（实测）。"""
    import re
    block = _css_block(_html(), ".card-sub")
    m = re.search(r"font-size:\s*([\d.]+)px", block)
    assert m, "未找到明细字号声明"
    size = float(m.group(1))
    assert size <= 11.5, f"明细字号 {size}px 过大，长数值下会被裁切"
