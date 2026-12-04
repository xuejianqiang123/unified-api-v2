"""豆包额度查询（Go dbserver/quota.go 的纯 Python 同形移植，只读）。

生产链路：POST 8909 browser sidecar /quota → sidecar 在豆包页面内 fetch（JS 注入
a_bogus/msToken + 浏览器登录态），返回 envelope `{status,data,error}`。本模块只解析、
不逆向签名、不重导 Cookie、不碰签到写。

Go 基准行为（_backup/legacy-go-20261129/internal/dbserver/quota.go）逐条对齐：
- numOf：兼容 JSON 数字与数字字符串，清洗 `,` ` ` `¥` `$`（真实响应 total_amount="5,400"）；
- collectQuota：递归找出所有 window_limits，累加 total_amount/used_amount，跳过两者皆 0；
- parseQuotaBrowserResponse：error 非空 / status 非 0 且非 200 / data 空 / data.code 非 0
  → 判失败并带 error，绝不把 0 额度冒充成功（面板显示假 0 的根因）；
- result：remaining = total - used，负数夹 0；percent = int(used/total*1000)/10。

解析失败一律通过返回体的 `error` 字段如实透传，由前端 setQuotaCells 显示「登录过期/
查询失败」，不伪造数字。
"""
from __future__ import annotations

import json
from typing import Any

__all__ = [
    "DEFAULT_SIDECAR_QUOTA_URL", "num_of", "collect_quota",
    "parse_quota_browser_response", "quota_result", "DoubaoQuotaClient",
]

DEFAULT_SIDECAR_QUOTA_URL = "http://127.0.0.1:8909/quota"


def num_of(v: Any) -> float:
    """Go numOf：JSON 数字直取；字符串清洗 , 空格 ¥ $ 后 ParseFloat；失败回 0。"""
    if isinstance(v, bool):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        clean = v.replace(",", "").replace(" ", "").replace("¥", "").replace("$", "").strip()
        try:
            return float(clean)
        except ValueError:
            return 0.0
    return 0.0


def collect_quota(v: Any, out: dict[str, Any]) -> None:
    """递归找所有 window_limits 并累加（Go collectQuota 同形）。"""
    if isinstance(v, dict):
        limits = v.get("window_limits")
        if isinstance(limits, list):
            gname = v.get("feature_group_name")
            gname = gname if isinstance(gname, str) else ""
            for limit in limits:
                if not isinstance(limit, dict):
                    continue
                total = num_of(limit.get("total_amount"))
                used = num_of(limit.get("used_amount"))
                if total <= 0 and used <= 0:
                    continue
                out["total"] += total
                out["used"] += used
                out["groups"].append({
                    "name": gname, "total": total, "used": used,
                    "percent": num_of(limit.get("used_percent")),
                    "end_time": int(num_of(limit.get("end_time"))),
                })
        for child in v.values():
            collect_quota(child, out)
    elif isinstance(v, list):
        for child in v:
            collect_quota(child, out)


def _summary() -> dict[str, Any]:
    return {"total": 0.0, "used": 0.0, "groups": []}


def parse_quota_browser_response(raw: bytes) -> tuple[dict[str, Any], str]:
    """解析 sidecar /quota 响应 → (summary, error)。error 非空即失败，0 额度不冒充成功。"""
    try:
        env = json.loads(raw)
    except Exception as e:
        return _summary(), "解析 sidecar 响应失败: " + str(e)
    if not isinstance(env, dict):
        return _summary(), "解析 sidecar 响应失败: 顶层非对象"
    err = env.get("error")
    if isinstance(err, str) and err:
        return _summary(), err
    status = env.get("status")
    if status not in (None, 0, 200):
        return _summary(), "上游 HTTP " + str(status)
    data = env.get("data")
    if data is None or data == "" or data == "null":
        return _summary(), "上游 data 为空（额度不可用）"
    if not isinstance(data, dict):
        return _summary(), "解析上游 data 失败: 非对象"
    # data 内部业务码兜底（sidecar 已查一层，这里再兜一层，与 Go 一致）。
    code = num_of(data.get("code"))
    if code != 0:
        msg = data.get("msg")
        msg = msg if isinstance(msg, str) else ""
        return _summary(), "上游业务码 " + str(code) + ": " + msg
    out = _summary()
    collect_quota(data, out)
    return out, ""


def quota_result(account: str, summary: dict[str, Any], error: str = "") -> dict[str, Any]:
    """Go quotaSummary.result：remaining 夹 0，percent 截断到 0.1。"""
    total = float(summary.get("total") or 0)
    used = float(summary.get("used") or 0)
    remaining = total - used
    if remaining < 0:
        remaining = 0.0
    percent = float(int(used / total * 1000)) / 10 if total > 0 else 0.0
    out: dict[str, Any] = {
        "account": account, "total": total, "used": used,
        "remaining": remaining, "percent": percent, "groups": summary.get("groups") or [],
    }
    if error:
        out["error"] = error
    return out


class DoubaoQuotaClient:
    """额度出站包装：只持 transport + sidecar URL（不含 cookie，账号由 query 参数注入）。"""

    def __init__(self, transport: Any, *, sidecar_url: str = DEFAULT_SIDECAR_QUOTA_URL) -> None:
        self.transport = transport
        self.sidecar_url = sidecar_url

    def query(self, account: dict[str, Any]) -> dict[str, Any]:
        """POST sidecar /quota；只发账号 name/cookie/device_id，不落日志、不逆向签名。"""
        from python_migration.unified_api.relay import Request
        name = str(account.get("name") or "default")
        payload = {
            "account": name,
            "cookie": str(account.get("cookie") or ""),
            "device_id": str(account.get("device_id") or ""),
        }
        body = json.dumps(payload, ensure_ascii=False).encode()
        try:
            resp = self.transport.send(Request(
                url=self.sidecar_url, method="POST",
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                body=body))
        except Exception as e:
            return quota_result(name, _summary(), "额度查询失败: " + str(e))
        status = getattr(resp, "status", None)
        raw = getattr(resp, "body", b"") or b""
        if status != 200:
            tail = raw[:160].decode("utf-8", "replace").strip() if isinstance(raw, bytes) else str(raw)[:160]
            return quota_result(name, _summary(), "sidecar HTTP " + str(status) + ": " + tail)
        summary, error = parse_quota_browser_response(raw)
        return quota_result(name, summary, error)
