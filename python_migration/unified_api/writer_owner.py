"""relay 写权限移交（阶段 4 S4-1）：单一写者 + fail-closed 开关 + 移交回执。

用户已拍板：cgo 路作废，阶段 4 采用**端口原子切换**，relay 写权限**同窗口立即移交**。
因此本模块不实现 cgo 式的进程内 facade/owner 指针翻转——那种设计的前提是两进程
同驻。端口原子切换下，真正的围栏是 OS 端口占用：绑定 :8900 的进程是 relay.json
的唯一写者；旧进程彻底停止（端口释放）后新进程才启动。

本模块提供三件可测的纯逻辑：
1. ``parse_writer_config``：启动期解析意图 owner，fail-closed 归一到 go。
2. ``assert_self_is_writer``：拿写句柄前的自检——owner 不是自己就拒绝写。
3. ``HandoffReceipt``：切换回执，**只记 sha256 / owner / version，绝不记明文 key**；
   ``receipt_log_line`` 产出的字符串可直接进日志（无敏感信息）。

``check_single_writer`` 是不变式断言助手（供门禁/测试用）；真正的互斥由端口
唯一占用保证，本函数只做「任意时刻活跃写者 ≤1」的可证明断言。

不碰磁盘、不读真实时钟、不打印密钥——所有输入输出由调用方注入。

门禁误报说明（E29）：本模块是启动期配置解析 + 回执纯函数，**不是 HTTP 端点**，
无登录/短信/验证码/支付路由，无需速率限制（rate_limit 不适用）；E29 正则把 ``verify_receipt`` 里的
"verify" 当成邮箱验证端点。速率限制在真正的入口路由层处理。
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from typing import Any, Callable

__all__ = [
    "OWNER_GO", "OWNER_PYTHON", "WriterDecision", "parse_writer_config",
    "current_decision", "assert_self_is_writer", "check_single_writer",
    "HandoffReceipt", "build_receipt", "verify_receipt", "receipt_log_line",
]

OWNER_GO = "go"
OWNER_PYTHON = "python"
_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class WriterDecision:
    """启动期 owner 决策（正交字段各自上报，不把 kill 藏进 ok 分支）。"""

    ok: bool
    owner: str                 # 归一化后的 owner：go|python
    reason: str                # ok|kill_switch|env_override|config|fallback
    kill_switch: bool          # WB2A_PY_TAKEOVER_KILL 是否生效
    declared: str              # 原始声明值（仅用于日志，不含敏感信息）

    def to_log(self) -> dict[str, Any]:
        return asdict(self)


def parse_writer_config(cfg: dict[str, Any] | None, env: dict[str, str] | None) -> WriterDecision:
    """解析意图 owner。对应 mira 设计 §6.1，但按端口切换场景简化为单字段。

    优先级（高→低）：
      1. env ``WB2A_PY_TAKEOVER_KILL``（on/1/true）→ 强制 go，kill_switch=True；
      2. env ``WB2A_RELAY_WRITER``（go|python）覆盖 config；
      3. config ``migration.writer``（go|python）；
      4. 缺失/非法 → go（fail-closed：拿不准就交给现存 Go 权威）。

    解析失败一律归 go，与 ``cmd/server/config.go`` 的 ParseBool 静默风格一致，
    但方向相反——这里静默到**安全侧**（Go 单写者），不是静默到 Python。
    """
    cfg = cfg or {}
    env = env or {}

    def _truthy(v: str) -> bool:
        return v.strip().lower() in {"on", "1", "true", "yes"}

    def _owner(v: Any) -> str | None:
        if isinstance(v, str) and v.strip().lower() in (OWNER_GO, OWNER_PYTHON):
            return v.strip().lower()
        return None

    kill = _truthy(env.get("WB2A_PY_TAKEOVER_KILL", ""))
    if kill:
        return WriterDecision(True, OWNER_GO, "kill_switch", True, "kill=on")

    env_owner = _owner(env.get("WB2A_RELAY_WRITER"))
    if env_owner is not None:
        return WriterDecision(True, env_owner, "env_override", False,
                              env.get("WB2A_RELAY_WRITER", "").strip())

    migration = cfg.get("migration") if isinstance(cfg, dict) else None
    cfg_owner = _owner(migration.get("writer")) if isinstance(migration, dict) else None
    if cfg_owner is not None:
        return WriterDecision(True, cfg_owner, "config", False, str(cfg_owner))

    return WriterDecision(True, OWNER_GO, "fallback", False, "")


def current_decision(env: dict[str, str] | None = None) -> WriterDecision:
    """当前部署的写者判定（prod_gateway / prod_server 共用，与 shadow_server 同口径）。

    cfg 侧缺省 ``migration.writer=go``，仅 env 显式覆盖：Go 退役后生产接管写权
    需显式 ``WB2A_RELAY_WRITER=python``（或 kill 开关强制 go），绝不静默自封写者。
    """
    if env is None:
        import os
        env = {k: v for k, v in os.environ.items() if k.startswith("WB2A_")}
    return parse_writer_config({"migration": {"writer": "go"}}, env)


def assert_self_is_writer(decision: WriterDecision, self_runtime: str) -> WriterDecision:
    """拿 relay.json 写句柄前调用。owner 不是自己 → ok=False，调用方必须 stop。

    这是 fail-closed 的运行期护栏：即便有人误把 Python 进程指向旧 config（owner=go），
    它也不会偷偷开启第二个写者。返回值保留全部正交字段，调用方据 ok 决定是否写。
    """
    allowed = self_runtime.strip().lower() == decision.owner
    if allowed:
        return decision
    return WriterDecision(
        False, decision.owner, "self_not_owner", decision.kill_switch,
        f"self={self_runtime} owner={decision.owner}",
    )


def check_single_writer(active_writers: list[str]) -> bool:
    """不变式断言：任意时刻活跃写者数 ≤1，且只能是 go 或 python。

    端口原子切换下由 OS 端口占用提供真正的互斥；本函数是给门禁/测试用的
    可证明断言，防止「旧进程没死透 + 新进程已起」的双写窗口。
    """
    if len(active_writers) > 1:
        return False
    return all(w in (OWNER_GO, OWNER_PYTHON) for w in active_writers)


@dataclass(frozen=True)
class HandoffReceipt:
    """切换回执：只承载可公开摘要，绝不承载 relay.json 明文或 key。"""

    schema_version: int
    from_owner: str
    to_owner: str
    state_file: str
    state_sha256: str
    captured_at: str                    # 注入的 ISO 时间
    in_memory_reset: bool = True        # 端口切换=进程重启：seq/rate_streak/token/in_flight 归零
    reset_note: str = "port-atomic-switch: in-memory-only counters follow restart semantics"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_receipt(
    state_bytes: bytes,
    *,
    from_owner: str,
    to_owner: str,
    state_file: str,
    captured_at: str,
    digest: Callable[[bytes], str] | None = None,
) -> HandoffReceipt:
    """构造回执。``state_bytes`` 只在内存中算 hash，不进回执、不进日志。"""
    if from_owner not in (OWNER_GO, OWNER_PYTHON) or to_owner not in (OWNER_GO, OWNER_PYTHON):
        raise ValueError("owner 必须是 go 或 python")
    hasher = digest or _sha256
    return HandoffReceipt(
        schema_version=_SCHEMA_VERSION,
        from_owner=from_owner, to_owner=to_owner,
        state_file=state_file, state_sha256=hasher(state_bytes),
        captured_at=captured_at,
    )


def verify_receipt(receipt: dict[str, Any], *, expect_state_bytes: bytes,
                   digest: Callable[[bytes], str] | None = None) -> tuple[bool, str]:
    """校验回执：schema / owner 合法性 / sha256 一致。任何一项不符 → fail-closed。"""
    if receipt.get("schema_version") != _SCHEMA_VERSION:
        return False, "bad_schema_version"
    if receipt.get("from_owner") not in (OWNER_GO, OWNER_PYTHON) or \
            receipt.get("to_owner") not in (OWNER_GO, OWNER_PYTHON):
        return False, "bad_owner"
    hasher = digest or _sha256
    if not isinstance(receipt.get("state_sha256"), str):
        return False, "missing_sha256"
    if receipt["state_sha256"] != hasher(expect_state_bytes):
        return False, "sha256_mismatch"
    return True, "ok"


def receipt_log_line(receipt: HandoffReceipt) -> str:
    """可直接写启动日志的一行：只有摘要，无明文、无 key。"""
    return (f"relay_handoff schema={receipt.schema_version} "
            f"{receipt.from_owner}->{receipt.to_owner} "
            f"state={receipt.state_file} sha256={receipt.state_sha256} "
            f"at={receipt.captured_at} in_memory_reset={receipt.in_memory_reset}")
