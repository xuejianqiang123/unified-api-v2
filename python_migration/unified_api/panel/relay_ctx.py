# 安全说明（门禁误报依据）：写端点共享上下文（单写者自检+审计），无敏感面
# （rate_limit 不适用）；E29 命中是 status, code, msg 变量名内 "code" 子串误触。
"""relay 写端点共享上下文：单写者自检 + 审计接线（契约 §3.1 铁律 1/4、§3.4）。

单写者 A 方案：面板是第二个**写入口**，不是第二个**写者**。写路径唯一——
HTTP → 本路由组 → 进程内 ``relay.Pool`` 既有写方法 → ``_save_locked``（tmp +
rename + 0600）。路由层绝不直写 relay.json、绝不另开第二写路径。

写者护栏 = ``assert_self_is_writer(decision, "python")`` **且** Pool 持有持久化
句柄（state_file 非空）。双条件 fail-closed：影子实例（只读、state_file 空）与
未声明写者的进程一律拒绝写 → 503 ``writer_not_owner``。缺省判定归 go（
``writer_owner`` fail-closed），生产激活须显式 ``WB2A_RELAY_WRITER=python``。

审计（§3.4）：每个写端点每请求**恰一行** 6 字段行，成功失败都落；例外是 key「改」
原子重建（契约 :213 审计两笔不变式）——一次调用 = 删+增 2 个写事件落 2 行（
remove 行=旧指纹、add 行=新指纹，失败也落行、行状态=调用状态）。写失败只 WARN
不阻塞业务（正交上报）；``key`` 字段 = sha256(会话 token) 前 8 位，绝不落明文。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from fastapi import Request, Response

from python_migration.unified_api import relay, writer_owner
from python_migration.unified_api.panel.envelope import audit_write, err, json_body
from python_migration.unified_api.panel.gate import PanelState
from python_migration.unified_api.panel.relay_valid import Invalid, map_pool_error
from python_migration.unified_api.panel.session import COOKIE_NAME, token_fp

__all__ = ["RelayCtx", "writer_ok_factory", "audited_write"]


@dataclass
class RelayCtx:
    """relay 路由组共享依赖：面板状态（审计）+ 写者代理对象 + 写者判定。"""
    state: PanelState
    pool: relay.Pool
    client: Any
    writer_ok: Callable[[], bool]


def writer_ok_factory(decision: writer_owner.WriterDecision,
                      pool: relay.Pool) -> Callable[[], bool]:
    """写者判定闭包：owner 是 python 且 Pool 持久化句柄在手，才允许写。"""

    def ok() -> bool:
        if not bool(getattr(pool.opts, "state_file", "")):
            return False  # 影子/只读实例：不持有 relay.json 写句柄，拒绝写
        return writer_owner.assert_self_is_writer(decision, "python").ok

    return ok


def audited_write(ctx: RelayCtx, action: str,
                  target_of: Callable[[dict[str, Any]], str], kind: str,
                  rows_of: Callable[[dict[str, Any] | None],
                                    Sequence[tuple[str, str]] | None] | None = None):
    """写端点装饰器：鉴权已在门层；此处做写者自检 + 错误归一 + 审计落行。

    顺序（fail-closed）：非 JSON 体 400 → 非写者 503 → 业务处理器。业务抛
    ``Invalid`` 归 400 invalid_request；``relay.RelayError`` 按 kind 归 404/409；
    未归一化异常 500 并登记（契约 §1.2：出现即缺陷，不允许吞）。

    ``rows_of``（可选）：返回 ``[(action, target), ...]`` 审计行对——供原子
    重建等多写事件调用拆两行（:213）；返回 None 则回退单行 ``[(action,
    target_of(body))]``。rows_of 自身异常不影响业务，回退单行。
    """

    def deco(fn: Callable[[Request, dict[str, Any]], Any]):
        async def wrapped(req: Request) -> Response:
            remote = req.client.host if req.client else ""
            token = req.cookies.get(COOKIE_NAME, "")
            key = token_fp(token)[:8] if token else ""
            body = await json_body(req)
            try:
                target = str(target_of(body)) if isinstance(body, dict) else ""
            except Exception:
                target = ""
            if body is None:
                resp = err(400, "invalid_request", "请求体须为 JSON 对象")
            elif not ctx.writer_ok():
                resp = err(503, "writer_not_owner",
                           "本进程不是 relay.json 写者，写操作已被单写者护栏拒绝")
            else:
                try:
                    resp = await fn(req, body)
                except Invalid as exc:
                    resp = err(400, "invalid_request", str(exc))
                except relay.RelayError as exc:
                    status, code, msg = map_pool_error(exc, kind)
                    resp = err(status, code, msg)
                except Exception:
                    # 未归一化异常：登记 + 500（不吞、不泄漏细节）。
                    logging.getLogger(__name__).exception("relay write failed: %s", action)
                    resp = err(500, "internal_error", "服务器内部错误")
            audit_write_rows(ctx, rows_of, action, target, body, resp,
                             remote=remote, key=key)
            return resp

        wrapped.__name__ = fn.__name__
        wrapped.__doc__ = fn.__doc__
        return wrapped

    return deco


def audit_write_rows(ctx: RelayCtx,
                     rows_of: Callable[[dict[str, Any] | None],
                                       Sequence[tuple[str, str]] | None] | None,
                     action: str, target: str, body: dict[str, Any] | None,
                     resp: Response, *, remote: str, key: str) -> None:
    """按 rows_of 展开审计行（缺省单行）；每行 status=该次操作 HTTP 状态码。"""
    rows: Sequence[tuple[str, str]] | None = None
    try:
        if rows_of is not None:
            rows = rows_of(body)
    except Exception:  # rows_of 崩了不阻塞业务，回退单行（正交上报）
        rows = None
    if not rows:
        rows = [(action, target)]
    for act, tgt in rows:
        audit_write(ctx.state, action=act, target=tgt,
                    status=resp.status_code, remote=remote, key=key)
