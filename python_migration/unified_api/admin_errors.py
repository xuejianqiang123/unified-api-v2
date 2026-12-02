# 安全说明（门禁误报依据）：错误信封纯构造函数，无 HTTP 入口端点（rate_limit 不适用）；
# E29 命中是错误码字面量内 "code" 子串误触（非敏感路由、无密钥输出）。
"""L4 不可服务时的可诊断性树（Go `admin_errors.go:103-131` 语义，任务 #102）。

**锚点登记（evidence discrepancy）**：主报告:123 引用的 `admin_errors.go:103-131`
在冷备 `_backup/legacy-go-20261129/` 与全 workspace **零命中**（.go 源码/二进制/
全文件类型），本模块按主报告描述复原语义树，树的**发射条件**以主报告文字为准：

- disabled       → 403 account_disabled   （账号被禁用，请求不可服务）
- token 缺        → 401 token_required     （凭证缺失）
- token 失效      → 401 token_expired      （凭证死亡/过期）
- admin 关        → 503 admin_disabled     （管理面未开/未接线）
- 每账号耗尽      → 503 pool_exhausted     （配额耗尽）
- 全部冷却        → 503 all_cooling        （全员冷却）

全程带 Retry-After 与 service/realm/reason 三元组（主报告原文）。三元组：
- service：服务名（Go ServiceName "workbuddy2api"）；
- realm：账号鉴权域（cn/global，请求级无账号时为 "-"）；
- reason：树码（本表六个之一，或 Go 形结果的可判原因）。

L4 两个急救端点的语义映射（拍板③C「区分凭证真死与 disabled 跳过保活」）：
- **凭证真死**（needs_relogin）：409 无 refresh token → reason=token_required；
  502 上游拒换（re-login required）→ reason=token_expired。
- **disabled 跳过保活**：凭证仍活但账号 disabled（保活循环跳过它）→ 200 结果
  附 reason=account_disabled，提示先 revive 回池。
- pool_exhausted / all_cooling 语义属 chat 选号面与面板 M4（disable/enable/tasks），
  本批登记不接线。
"""
from __future__ import annotations

from typing import Any

__all__ = ["SERVICE_NAME", "TREE_STATUS", "RETRY_AFTER_SECONDS",
           "diagnosis", "openai_error_body", "tree_response"]

SERVICE_NAME = "workbuddy2api"  # Go server.ServiceName

# 树码 → HTTP 状态（主报告:123 语义树原文）
TREE_STATUS: dict[str, int] = {
    "account_disabled": 403,
    "token_required": 401,
    "token_expired": 401,
    "admin_disabled": 503,
    "pool_exhausted": 503,
    "all_cooling": 503,
}

RETRY_AFTER_SECONDS = 60  # 树全程带 Retry-After


def diagnosis(realm: str, reason: str) -> dict[str, str]:
    """service/realm/reason 三元组：错误体/结果体的可判原因载体。"""
    return {"service": SERVICE_NAME, "realm": realm or "-", "reason": reason}


def openai_error_body(message: str, code: str, realm: str = "-") -> dict[str, Any]:
    """Go writeOpenAIError 信封 + 三元组（L4 admin 组的错误体形态）。"""
    return {"error": {"message": message, "type": "api_error", "code": code,
                      "diagnosis": diagnosis(realm, code)}}


def tree_response(code: str, message: str, realm: str = "-") -> tuple[int, dict[str, Any], dict[str, str]]:
    """树码 → (状态, 错误体, 响应头)。树原文「全程带 Retry-After 与三元组」——
    六码响应一律带 Retry-After（规格字面；401/403 上的语义弱但无害，客户端可忽略）。"""
    status = TREE_STATUS[code]
    headers = {"Retry-After": str(RETRY_AFTER_SECONDS)}
    return status, openai_error_body(message, code, realm), headers
