# Go/Python 对拍 oracle（阶段 0 地基）

本目录只做两件事：提供**确定性基础设施**（G1）与**语言中立的 golden 数据**（G2）。
不实现任何业务函数、不改任何生产代码、不写对拍 runner。

## 1. 用途与边界

- 目标：为后续阶段 1–4 的 Python 业务实现准备一套可复用的「给定输入 → 期望输出」基线，
  让 Go 原测试行为可被逐条对拍。
- 输入来源：`docs/_draft_go_behavior_inventory.md`（go-inventory 取证草稿，354 行），
  并逐条回查了对应的 Go 测试源码以确认字段与期望值。
- 允许写入范围：仅 `python_migration/oracle/**`。
- 禁止事项：不实现 `isEmptyCompletion` / `parseFreeCall` / `jitterOffset` / `pythonCmd` 等业务函数；
  不修改 `internal/**`、`trae/**`、`trae2api/**`；不 git 提交；
  不使用 `skip` / `xfail` 制造假绿。

## 2. 目录结构

```
python_migration/oracle/
├── README.md                       本说明
├── clock.py                        FakeClock / Cancellation（虚拟时钟）
├── rng.py                          FakeRNG（固定种子可重放）
├── transport.py                    FakeResponse / FakeTransport（假上游）
├── test_clock.py                   G1 真实单测
├── test_rng.py                     G1 真实单测
├── test_transport.py               G1 真实单测
├── test_golden_integrity.py        G2 golden 结构完整性真实单测
└── golden/
    └── phase0_pure_functions.json  27 条语言中性金向量
```

## 3. 运行

```bash
cd unified-api-v2
python -m pytest python_migration/oracle -q
```

环境要求：Python 3.13 + pytest。当前单测全部为真实断言，无 skip、无 xfail。

## 4. G1 确定性基础设施

### FakeClock（`clock.py`）

- `now() -> datetime`：带时区的虚拟时刻（默认 UTC 起点 2026-01-01）；`monotonic() -> float` 为虚拟经过秒数。
- `advance(seconds) -> int`：唯一的时间推进入口，返回本次到点唤醒的等待者数量。
- `sleep(seconds)`：可被 `advance()` 唤醒的阻塞等待；内部不调用 `time.sleep` 或任何带 timeout 的真实等待。
- `new_cancellation()` → `Cancellation`；`wait(seconds, cancellation)` / `wait_until(target, cancellation)` 返回
  `True`=到点、`False`=取消，对应 Go 的 `sleepCtx`。
- `await_grace(planned, grace_seconds, cancellation, late_threshold=1.0)`：对应
  scheduler 的 `awaitWakeupGrace`——准点/阈值内抖动零延迟放行；迟到超过阈值才等满宽限；取消立即返回 `False`。
- 可观测字段：`sleep_calls`、`wait_calls`、`pending_waits`，便于断言「没有发生真实等待」。

### FakeRNG（`rng.py`）

- `FakeRNG(seed)`：`int64(n)` 保持 Go `SetRandomSource` 的 `func(n int64) int64` 签名，返回 `[0, n)`；
  另有 `random()`、`choice(seq)`。
- `reset()` 回到初始种子并清空 `calls`，同种子序列逐值可重放。
- 注意：本类只保证 **Python 侧**同种子可重放，不承诺与 Go `math/rand` 逐位同流。
  阶段 1 若某条金向量依赖随机选择，应把随机值作为 golden 输入显式传入，而不是假设两边随机流相同。

### FakeTransport（`transport.py`）

- `FakeTransport(responses)`：响应可写为 `FakeResponse` / `{"status":200,"body":...}` / 纯状态码 / 纯 body 字符串。
- `send(request=None, **kwargs)` 按预设顺序返回下一个响应，并将每次请求深拷贝记录到 `calls`。
- 响应耗尽直接抛 `RuntimeError`，避免静默返回假成功；`remaining` / `reset()` / `set_responses()` 供重放。

## 5. G2 golden 数据

文件：`golden/phase0_pure_functions.json`，共 **27 条**：

| 组 | 条数 | 内容 |
|---|---:|---|
| SRV-S01 | 8 | `isEmptyCompletion` 8 个参数化分支 |
| SRV-S03 | 2 | JSON 2xx 延迟提交：空壳判失败 / 正常 body 判成功，`successful()` 无提交副作用 |
| SRV-S05 | 1 | 4xx + Flush 不得提交、下游未写出 |
| RLY-Q07 | 1 | `window_used=0.999998` 浮点容差必须判窗口耗尽 |
| RLY-Q08 | 3 | HTML / `success:false` / `{}` 三种坏响应必须报错 |
| SCH-J01~J08 | 8 | jitter 精确整点、窗口、确定性、不重复派发、边界、任务类/日期分离、helper 边界、实例盐 |
| SCH-P04 | 4 | `WB2A_PYTHON` 空/空白/显式值/带空格绝对路径 trim |

每条 case 的字段：

- `case_id`：唯一标识，参数化条目用 `.<序号>` 后缀。
- `behavior`：人类可读行为描述。
- `input`：语言中性输入（JSON 值）。
- `expected`：期望输出；精确值直接写键值，范围/集合性质写 `constraints`。
- `source_go_test`：`file` / `test` / `case` / `inventory_id`，可回溯到 Go 测试。
- `requires_virtual_clock`：本批全部为 `false`（纯函数）。

### `constraints` 判据写法

```
{"field": "offset_seconds", "op": "in_range", "min": 0, "max_exclusive": 1800}
{"field": "at.hour", "op": "eq", "value": 9}
{"field": "nextWake_results", "op": "all_equal"}
{"field": "offset_seconds_by_salt", "op": "all_distinct"}
{"field": "distinct_offsets_across_40_days", "op": "count_gte", "value": 2}
```

支持 `eq` / `ne` / `gte` / `gt` / `lte` / `lt` / `in_range` / `all_equal` / `all_distinct` / `count_gte`。
数组字段上的 `in_range` / `all_equal` / `all_distinct` 表示对数组每个元素/整体成立。
`value_ref` 表示引用本次调用中已算出的中间量（如 `due`）。

时区约定：涉及时刻的输入统一为 UTC ISO-8601；Go 原测试使用 `time.Local`，
阶段 1 的对拍 runner 必须给 Python 实现注入固定 `tzinfo` 后再比较。

## 6. 阶段 1 如何接入对拍

1. Python 业务函数落地后，在 `python_migration/oracle/` 新增 runner（例如 `run_golden.py`）：
   读取 `golden/phase0_pure_functions.json`，按 `case_id` 分派到对应 Python 函数。
2. 每个 case 用 G1 基础设施注入依赖：涉及时钟传 `FakeClock`、随机传 `FakeRNG`、
   上游传 `FakeTransport`、时区传固定 UTC。
3. 精确期望直接逐字段断言；`constraints` 按上节判据解释执行。
4. 断言失败即真实失败（打印 `case_id` + `source_go_test` 便于回溯），**不得跳过**。
5. 后续批次沿用同一 schema 追加 golden 文件，由 `test_golden_integrity.py` 扩展条数校验。

## 7. 为什么当前没有对拍 runner

Python 业务实现要到阶段 1–4 才存在。现在写 runner 只能靠 `skip` / `xfail` 占位，
会产生「测试全绿」的假象，违反 QA 红线。因此阶段 0 只交付：
可运行的基础设施 + 真实断言的单测 + 可被任何语言读取的 golden 数据；
runner 在实现就绪后一次性接上，立即产生真实红/绿信号。
