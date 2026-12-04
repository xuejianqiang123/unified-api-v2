"""面板额度查询：Loomy / CodeArts 现查上游 + 汇总（纯 Python，只读）。

照 Go 冷备功能对照实现（以 Go 行为为准，不发 go 命令）：
- Loomy：internal/server/panel_loomy.go:86-142 fetchLoomyPoints——
  GET https://loomy.xunfei.cn/web/api/auth/points-summary 取 data.permanent/data.daily，
  GET /web/api/auth/profile 取 nickname（装饰项，失败不影响额度），3s 超时，
  只认 loomy_web_session cookie（Accept/Cookie/Referer/Origin 头族），失败带 err。
- CodeArts：internal/codearts/client.go:230-248 Quota（GET statistics/plugin，SDK 签名）
  + client.go:266-295 Summarize（metrics[] 按 name 取 package_credit_remain，
  总额只认 usageTotalPackageCredit 不累加分类，临期只在总额 metric 取一次），4s 超时。

失败一律返回带 err 的字典（不抛、不伪造 0），由端点透传给前端显示「—」并带原因。
"""
from __future__ import annotations

import json
from typing import Any

from python_migration.unified_api import codearts_client
from python_migration.unified_api.relay import Request

__all__ = [
    "LOOMY_POINTS_URL", "LOOMY_PROFILE_URL", "fetch_loomy_points",
    "summarize_codearts", "fetch_codearts_quota",
]

LOOMY_BASE = "https://loomy.xunfei.cn"
LOOMY_POINTS_URL = LOOMY_BASE + "/web/api/auth/points-summary"
LOOMY_PROFILE_URL = LOOMY_BASE + "/web/api/auth/profile"


def _loomy_headers(cookie: str) -> dict[str, str]:
    """Go panel_loomy.go:97-105 头族：只认 cookie，无 bearer/CSRF。"""
    return {"Accept": "application/json", "Cookie": cookie,
            "Referer": LOOMY_BASE + "/web", "Origin": LOOMY_BASE}


def fetch_loomy_points(transport: Any, cookie: str) -> dict[str, Any]:
    """查 Loomy 额度与昵称；返回 {permanent,daily,nickname,err?}，失败不抛。"""
    out: dict[str, Any] = {"permanent": 0, "daily": 0, "nickname": ""}
    if not cookie:
        out["err"] = "无 loomy_web_session cookie"
        return out

    def _get(url: str) -> dict[str, Any] | None:
        try:
            resp = transport.send(Request(url=url, method="GET", headers=_loomy_headers(cookie)))
        except Exception as e:
            out["err"] = "额度查询失败: " + type(e).__name__
            return None
        if int(getattr(resp, "status", 0)) != 200:
            out["err"] = "上游 HTTP " + str(getattr(resp, "status", 0))
            return None
        try:
            obj = json.loads(getattr(resp, "body", b"") or b"")
        except Exception as e:
            out["err"] = "额度响应非 JSON: " + type(e).__name__
            return None
        return obj if isinstance(obj, dict) else None

    pts = _get(LOOMY_POINTS_URL)
    if pts is None:
        return out
    data = pts.get("data") if isinstance(pts.get("data"), dict) else {}
    out["permanent"] = int(data.get("permanent") or 0)
    out["daily"] = int(data.get("daily") or 0)

    # 昵称是装饰项：失败不影响额度结果（Go panel_loomy.go:132-140）。
    prof = _get(LOOMY_PROFILE_URL) if "err" not in out else None
    if prof is not None:
        pdata = prof.get("data") if isinstance(prof.get("data"), dict) else {}
        out["nickname"] = str(pdata.get("nickname") or "").strip()
    return out


def summarize_codearts(obj: Any) -> dict[str, Any]:
    """Go codearts.Summarize 同形：metrics[] 按 name 取 package_credit_remain。

    口径（client.go:250-254）：总额只认 usageTotalPackageCredit，不累加分类；
    临期只在总额 metric 取一次（分类上也有同名字段，累加会翻倍）。
    """
    out: dict[str, Any] = {"credits": 0, "basic": 0, "bonus": 0, "on_demand": 0,
                           "expiring": 0, "expiring_known": False, "package": ""}
    if not isinstance(obj, dict):
        return out
    metrics = obj.get("metrics")
    if not isinstance(metrics, list):
        metrics = []

    def _int(v: Any) -> int:
        if isinstance(v, bool):
            return 0
        if isinstance(v, (int, float)):
            return int(v)
        if isinstance(v, str):
            try:
                return int(float(v))
            except ValueError:
                return 0
        return 0

    for m in metrics:
        if not isinstance(m, dict):
            continue
        name = str(m.get("name") or "")
        remain = _int(m.get("package_credit_remain"))
        if name == "usageTotalPackageCredit":
            out["credits"] = remain
            if "package_credit_expiring_amount" in m:
                out["expiring"] = _int(m["package_credit_expiring_amount"])
                out["expiring_known"] = True
        elif name == "usageBasicPackageCredit":
            out["basic"] = remain
        elif name == "usageOnDemandPackageCredit":
            out["on_demand"] = remain
        elif name == "usageBonusPackageCredit":
            out["bonus"] = remain
    pkg = obj.get("package")
    if isinstance(pkg, dict):
        out["package"] = str(pkg.get("package_name_cn") or "")
    return out


def fetch_codearts_quota(transport: Any, cred: dict[str, Any]) -> dict[str, Any]:
    """GET statistics/plugin（SDK 签名，agent-type 进签名）→ Summarize；失败带 err。"""
    base = str(cred.get("base") or codearts_client.DEFAULT_BASE).rstrip("/")
    url = base + codearts_client.QUOTA_PATH
    try:
        hdrs = codearts_client.sign_request(
            str(cred.get("access_key_id") or ""), str(cred.get("secret_access_key") or ""),
            str(cred.get("security_token") or ""), "GET", url, b"", {"agent-type": codearts_client.AGENT_TYPE})
    except Exception as e:
        return {"err": "签名失败: " + type(e).__name__}
    hdrs["User-Agent"] = codearts_client.USER_AGENT
    hdrs["Accept"] = "application/json"
    try:
        resp = transport.send(Request(url=url, method="GET", headers=hdrs))
    except Exception as e:
        return {"err": "额度查询失败: " + type(e).__name__}
    status = int(getattr(resp, "status", 0))
    raw = getattr(resp, "body", b"") or b""
    if status != 200:
        tail = raw[:160].decode("utf-8", "replace").strip() if isinstance(raw, bytes) else str(raw)[:160]
        return {"err": "额度查询 HTTP " + str(status) + ": " + tail}
    try:
        obj = json.loads(raw)
    except Exception as e:
        return {"err": "额度响应非 JSON: " + type(e).__name__}
    return summarize_codearts(obj)
