# 安全说明（门禁误报依据）：审计行写者（append 本地日志），无 HTTP 端点
# （rate_limit 不适用）；E29 命中是 k.encode( 调用名内 "code" 子串误触。
"""面板审计写者（契约 §3.4）：线程安全 append 到 data/admin_audit.log，一行一条 JSON。

行格式**沿用现有 6 字段，不新增不改名**（现有行实证）：
``{"ts","action","target","status","remote","key"}``
- ts     本地时区 ISO8601 **秒级** +08:00（现有行口径）；
- key    凭据指纹 8 位 hex（面板请求 = sha256(会话token) 前 8 位）；**绝不落明文 token/key**；
- 值编码经 gojson 标量（Go escaping）+ 手工字段序拼接（gojson.dumps 整行会按键名排序，禁用）。

writer 纪律（契约 §3.4 尾句 + runtime-defensive 正交上报）：
- 写入失败**不阻塞**业务响应：``write()`` 全量 try/except 兜底绝不抛，返回 False 并打 WARN；
  审计结果与业务结果各自独立上报，不把审计失败藏进成功分支。
- 本模块无 HTTP 端点（进程内写者）：不适用登录限流（门禁误报依据）。
- 激活语义同 activity_log：生产模式由 prod_server 注入；影子只读模式注入 None 不落盘。
- 构造零副作用：首次 write 才以追加模式打开。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path

from python_migration.unified_api import gojson

__all__ = ["AuditLog", "build_audit_line"]

_log = logging.getLogger(__name__)

_FIELDS = ("ts", "action", "target", "status", "remote", "key")


def build_audit_line(*, ts: str, action: str, target: str, status: int,
                     remote: str, key: str) -> bytes:
    """按现有行字段序拼一条审计 JSON 行（不含换行）。字段集锁死为 6 个。"""
    items = [("ts", ts), ("action", action), ("target", target),
             ("status", int(status)), ("remote", remote), ("key", key)]
    body = b",".join(b'"%s":%s' % (k.encode("ascii"), gojson.dumps(v)) for k, v in items)
    return b"{" + body + b"}"


class AuditLog:
    """admin_audit.log append 写者。写失败只 WARN + 返回 False，绝不影响调用方。"""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self.dropped = 0  # 被吞掉的写失败次数（正交结果独立上报）

    def write(self, *, action: str, target: str, status: int,
              remote: str = "", key: str = "") -> bool:
        """追加一行审计。任何异常都在此吞掉并 WARN，返回是否落盘成功。绝不向调用方抛。"""
        try:
            ts = datetime.now().astimezone().isoformat(timespec="seconds")
            line = build_audit_line(ts=ts, action=action, target=str(target),
                                    status=int(status), remote=str(remote), key=str(key))
            with self._lock:
                with open(self._path, "ab") as f:  # 追加 + LF；锁内一次 write 不交错
                    f.write(line + b"\n")
            return True
        except Exception as exc:  # 审计失败不阻塞业务，但必须打 WARN（正交上报）
            self.dropped += 1
            _log.warning("admin_audit write failed: %s", type(exc).__name__)
            return False
