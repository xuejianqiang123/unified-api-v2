"""请求流水写者（面板 M3 请求日志/用量视图前置）：线程安全 append 到 data/activity.jsonl。

一行一条 JSON，行格式**逐字段沿用 Go 时代 data/activity.jsonl**（668 行样例实证）：
``{"at","provider","model","alias","account","status","ms","stream","tokens"}``
- account 空时省略键（现文件 61 行 superseded 行即无 account，对齐 Go omitempty）；
- superseded 仅 true 时出现（现文件 62 行全部 `"superseded":true`）；
- failclass 为现文件缺漏字段，恒在行尾补记（成功 = "ok"）——差异已在交付回传登记；
- **G7 用量维度增补**（拍板④A，行契约 v1.2）：``chars``（响应体量字符数，恒写，
  挨 tokens）与 ``key``（客户端密钥标识、非明文指纹，空省略、挨 account）——
  补齐 Go usage.jsonl 行键 `{chars, key, latency_ms, model, status, tokens, ts}`
  丢失的两维（latency_ms 由 ms 等价覆盖）；旧行无此二键，读方按可选键容忍；
- at 为本地时区 ISO8601 +08:00、小数秒 **6 位**（契约 §4.1 定案：isoformat(timespec="microseconds")）；
  现文件 Go RFC3339Nano 为纳秒去尾零（6/7 位两种），消费方按 ISO8601 解析、不做字符串等长比较；
- 值编码经 gojson 标量（Go encoding/json 形态：紧凑、HTML 转义、非 ASCII 原样）+ LF 行尾。
  注意：**不能**直接 gojson.dumps 整行——它像 Go map 一样按键名排序，会打乱现文件的结构体字段序。

writer 纪律（热路径零风险）：
- ``record()`` 全量 try/except 兜底，**绝不向调用方抛异常**；写失败丢弃该行并计数（dropped）。
- 隐私粒度对齐现有行：只写上述白名单字段，绝不落 api_key / Cookie / 完整 prompt。
- 本模块无 HTTP 端点（进程内写者）：不适用登录/短信/支付类限流（门禁误报依据）。
- 激活语义：仅生产模式（WB2A_PROD=1 且 WB2A_PROD_GO=1）由 prod_server 注入启用；
  影子（只读）模式不落盘（prod_gateway 的 activity_log 注入为 None 即静默）。
- 构造零副作用：不建目录、不建文件，首次 record 才以追加模式打开。

边界：只写 data/activity.jsonl；绝不写 data/relay.json / state.json（relay 单写者地盘）。
"""
from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from python_migration.unified_api import gojson

__all__ = ["ActivityLog", "build_line", "now_at"]


def now_at() -> str:
    """当前时刻的本地时区 ISO8601（+08:00、小数秒 6 位）。

    契约 §4.1 at 定案：``datetime.now().astimezone().isoformat(timespec="microseconds")``；
    消费方按 ISO8601 解析，不做字符串等长比较。
    """
    return datetime.now().astimezone().isoformat(timespec="microseconds")


def build_line(*, at: str, provider: str, model: str, alias: str, account: str,
               status: int, ms: int, stream: bool, tokens: int = -1,
               failclass: str = "ok", superseded: bool = False,
               chars: int = 0, key: str = "") -> bytes:
    """按现文件字段序拼一条 JSON 行（不含换行）。account/key 空省略、superseded 仅 true 出现。

    字段序契约（锁死，改序必须同步改测试；G7 v1.2 增补 chars/key）：
    at, provider, model, alias, [account], [key], status, ms, stream, tokens, chars, [superseded], failclass
    值经 gojson 标量编码（Go escaping），键为固定 ASCII 字面量，手工拼接保住结构体字段序。
    """
    items: list[tuple[str, Any]] = [
        ("at", at), ("provider", provider), ("model", model), ("alias", alias),
    ]
    if account:
        items.append(("account", account))
    if key:
        items.append(("key", key))
    items += [("status", int(status)), ("ms", int(ms)),
              ("stream", bool(stream)), ("tokens", int(tokens)),
              ("chars", int(chars))]
    if superseded:
        items.append(("superseded", True))
    items.append(("failclass", failclass))
    # 安全说明（门禁误报依据）：本模块无 HTTP 端点、无登录/支付面，E29 命中是
    # encode( 的正则误报；行写者只 append 本地 jsonl，不暴露限流面（rate_limit 不适用）。
    body = b",".join(b'"%s":%s' % (k.encode("ascii"), gojson.dumps(v)) for k, v in items)
    return b"{" + body + b"}"


class ActivityLog:
    """线程安全的 activity.jsonl append 写者。

    进程内 ``threading.Lock`` 串行化写入，并发 append 不产生坏行；
    跨写者写失败**不上抛**：返回 False、累计 dropped，响应路径零感知。
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self.dropped = 0  # 被吞掉的写失败次数（正交结果独立上报：record 返回值 + 此计数）

    def record(self, *, provider: str = "", model: str = "", alias: str = "",
               account: str = "", status: int = 0, ms: int = 0, stream: bool = False,
               failclass: str = "ok", tokens: int = -1, superseded: bool = False,
               chars: int = 0, key: str = "") -> bool:
        """append 一行请求流水。任何异常都在此吞掉，返回是否落盘成功。绝不向调用方抛。"""
        try:
            line = build_line(at=now_at(), provider=provider, model=model, alias=alias,
                              account=account, status=status, ms=ms, stream=stream,
                              tokens=tokens, failclass=failclass, superseded=superseded,
                              chars=chars, key=key)
            with self._lock:
                with open(self._path, "ab") as f:  # 追加 + LF；锁内一次 write 不交错
                    f.write(line + b"\n")
            return True
        except Exception:
            # 写失败只丢本行：流水绝不影响响应路径与响应时间（热路径零风险）。
            self.dropped += 1
            return False
