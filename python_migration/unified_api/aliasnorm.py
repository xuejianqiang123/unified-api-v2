"""aliasnorm.py 别名归并：把「同一个模型的不同写法」收拢成一条多候选别名（G21）。

对齐 Go internal/server/aliasnorm.go 全文件（两套实现同口径、不同码）。

背景（Go 文件头，用户 2026-11-22 明确要求）：`glm-5.3-flash` / `GLM-5.3-Flash` /
`codearts-glm-5.3-flash` 在业务上是同一个模型，却因大小写与 provider 前缀被拆成
三条别名、各自只挂一家——「明明五家都有，却不会自动切换」。归并把它们收成一条
多候选别名，且**每个原始键都指向合并后的同一条**（客户端写哪种写法都路由到全量
候选，而不是「写对大小写才有多家」）。

归并规则只做两件事，刻意保守（Go aliasnorm.go:7-12）：
  1. 转小写（上游大小写不统一：codearts 的 GLM-5.2 是大写、glm-5.3 是小写）；
  2. 剥掉已知 provider 前缀（由注册表派生、按长度倒序匹配，只剥首个）。
**不做**「. 与 - 互换」「v 前缀归一」：`deepseek-v4.1-flash` 与 `deepseek-v4-flash`
是不同版本，误合并会把请求静默发到错的模型上（Go 文件头原文理由）。

对账口径（勿写反）：归并的是**配置内多写法**——客户端请求里写未注册键仍 400
（resolve_alias 按归并后键面精确匹配），不是「Go 对客户端大小写不敏感」。

调用点（Go 双落点同款）：启动（prod_config.load_prod_config ← Go handler.go:337-339
「别名表：初始值来自配置，经归并后存入」）与热载（hotreload.apply_aliases 入口 ←
Go hotconfig.go:31 ReloadAliases 归并）。

零包内 import（防环：prod_dispatch → prod_config → 本模块）；候选解析自备一份
UnifiedAlias.Candidates() 平移，不 import prod_dispatch。
"""

# 安全说明（门禁误报依据）：E29 SENSITIVE_ROUTE 命中为本文件 docstring 引号串内
# provider 名 "codearts" 含 "code" 子串被引号对跨段截取（W6/W8 同族误报机理）；
# 本模块是纯别名归并（转小写 + 剥 provider 前缀），零 HTTP 端点、无登录/短信/支付面，
# 速率限制（rate_limit）语义不适用。
from __future__ import annotations

import logging
from typing import Any

__all__ = ["PROVIDER_ORDER", "canonical_alias_name", "merge_alias_variants",
           "normalize_alias_key", "provider_prefixes"]

_log = logging.getLogger(__name__)

# provider 注册表六家，Go provider_table.go Order 10-60 注册序
# （workbuddy 10 / doubao 20 / trae 30 / loomy 40 / codearts 50 / relay 60）。
# 前缀剥离表由它派生（provider_prefixes），不另行硬编码（Go :21「由注册表派生，
# 不硬编码」同旨）。
PROVIDER_ORDER = ("workbuddy", "doubao", "trae", "loomy", "codearts", "relay")


def provider_prefixes() -> list[str]:
    """会被从别名里剥掉的前缀（Go Handler.providerPrefixes，由注册表派生）。

    剥离顺序按长度倒序（Go aliasnorm.go:23-29），防 `workbuddy-` 被更短前缀误伤；
    同长前缀相对序无关紧要（normalize_alias_key 只剥首个匹配即 break）。
    """
    return [n + "-" for n in sorted(PROVIDER_ORDER, key=len, reverse=True)]


def _go_list(items: list[str]) -> str:
    """Go fmt %v of []string：形如 [a b]（空表 []）。"""
    return "[" + " ".join(items) + "]"


def _candidates(alias: dict[str, Any]) -> list[str]:
    """UnifiedAlias.Candidates() 平移（unified.go:122-138）：去空去重保序。

    providers 非空优先，空回落 provider 单数形，再空返回 []（G20 后无 workbuddy
    兜底，与 prod_dispatch.candidates 同式）。自备一份只为零包内 import 防环。
    """
    src = alias.get("providers")
    if not isinstance(src, list) or not src:
        p = alias.get("provider")
        src = [p] if isinstance(p, str) and p.strip() else []
    out: list[str] = []
    seen: set[str] = set()
    for p in src:
        p = p.strip() if isinstance(p, str) else ""
        if not p or p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out


def normalize_alias_key(name: str, prefixes: list[str]) -> str:
    """别名归一到「比较用」形态（Go normalizeAliasKey 平移）。

    转小写 + 去空白 + 剥首个前缀（`len(k) > len(p)` 严格大于——前缀本身不是别名）。
    返回空串表示无法归一（全空白），调用方应保持原样。
    """
    k = name.strip().lower()
    if not k:
        return ""
    for p in prefixes:
        if k.startswith(p) and len(k) > len(p):
            k = k[len(p):]
            break
    return k


def canonical_alias_name(names: list[str], prefixes: list[str]) -> str:
    """一组等价别名里的规范名（Go canonicalAliasName 平移）。

    优先「已全小写且未被剥前缀」的那个；没有就用排序后第一个。
    """
    for n in names:
        if n == n.lower() and normalize_alias_key(n, prefixes) == n:
            return n
    return names[0]


def merge_alias_variants(inp: dict[str, Any], prefixes: list[str]) -> dict[str, Any]:
    """归一后相同的别名合并成一条多候选别名（Go mergeAliasVariants 平移）。

    合并规则（Go aliasnorm.go:83-116 逐条）：
    - providers = 各变体候选并集（保序去重）；failover 先 true、并集 ≤1 家回 false；
    - model_by_provider[p] = 首见变体的**顶层 model**（Go :97-99 取 a.Model——变体
      自带的 model_by_provider 不透传，各家叫法不同不能互相顶替）；
    - name / require / context_length = 首个非空 / 首个非 None / 首个非零；
    - model = **规范名那条**的顶层 model（选名规则，非随机取一条）；
    - 每个原始键都指向合并后的同一条；单条组**原样透传**（不复制不归一）。
    合并条为共享引用，消费方只读（Go 值语义各键独立副本的宽化，行为面无差）。
    日志「别名归并：%v → %d 家候选 %v」逐字镜像 Go :118（%v = [a b c] 括号空格形）。
    """
    if not inp:
        return inp
    groups: dict[str, list[str]] = {}
    for name in inp:
        k = normalize_alias_key(name, prefixes) or name  # 归一空 → 保持原样（Go :69-71）
        groups.setdefault(k, []).append(name)

    out: dict[str, Any] = {}
    for names in groups.values():
        if len(names) == 1:
            out[names[0]] = inp[names[0]]
            continue
        names.sort()  # Go sort.Strings：合并序确定、回落名取字典序首条

        providers: list[str] = []
        seen: set[str] = set()
        model_by: dict[str, str] = {}
        name_f = ""
        require: Any = None
        ctx: Any = 0
        for n in names:
            a = inp[n] if isinstance(inp[n], dict) else {}
            for p in _candidates(a):
                if p not in seen:
                    seen.add(p)
                    providers.append(p)
                if p not in model_by:  # 该家用它自己声明的模型名；同家多次保留第一次
                    m = a.get("model")
                    model_by[p] = m if isinstance(m, str) else ""
            if not name_f:
                nm = a.get("name")
                name_f = nm if isinstance(nm, str) else ""
            if require is None:
                require = a.get("require")
            if not ctx:
                v = a.get("context_length")
                ctx = v if isinstance(v, int) and not isinstance(v, bool) else 0

        canon = inp[canonical_alias_name(names, prefixes)]
        m = canon.get("model") if isinstance(canon, dict) else None
        merged: dict[str, Any] = {
            "failover": len(providers) > 1,
            "model": m if isinstance(m, str) else "",
            "providers": providers,
        }
        if model_by:
            merged["model_by_provider"] = model_by
        if name_f:
            merged["name"] = name_f
        if require is not None:
            merged["require"] = require
        if ctx:
            merged["context_length"] = ctx

        _log.info("别名归并：%s → %d 家候选 %s",
                  _go_list(names), len(providers), _go_list(providers))
        for n in names:
            out[n] = merged
    return out
