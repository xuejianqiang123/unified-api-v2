# WB2A 调度补偿（包 A 过渡顶班）

> **已退役（2026-12-06）**：三个计划任务 WB2A-Checkin-0900 / WB2A-Checkin-2100 /
> WB2A-Keepalive-2200 已注销（`unregister_tasks.ps1`，PowerShell cmdlet 形态，
> `Get-ScheduledTask` 核对三任务消失）。接棒者：Python 调度器 `python_migration/
> unified_api/scheduler/`（六类排程在 8900 prod_server 进程内按 `config.json`
> schedule 真跑；一次性触发走 `scripts/sched_run.py <kind>`）。退役依据：cutover
> 四轮真实验证通过（`docs/plans/调度器接线与签到流水回写-实现计划-20261205.md`
> 步骤 6，2026-12-06），流水回写两文件与面板实时恢复。脚本与 logs/state 保留
> 留证，不再被任何计划任务调用；`wb2a_compensate.py` 的豆包 DayGate 状态文件
> 与调度器共用（红线链语义不变）。

Go 调度器（六类定时任务）随 Go 全面退役（2026-11-29）消失，Python 网关只有
`config.json` 的 `schedule` 配置、没有执行体（缺口台账 L1，P0）。本目录是 A'
（Python 移植）落地前的**最小补偿顶班**：外部 Windows 计划任务 + 一个自包含脚本，
到点补做「签到 / 保活」，止住账号每日衰减。

**定位是顶班，不是第二个调度器**：无 jitter、无失败重试、无任务台账。
保真度差异见下方「与 Go 原语义的差异」，A' 落地后本目录整体退役。

## 覆盖范围

| 动作 | 内容 | 对应 Go 任务 |
|------|------|--------------|
| `checkin`（workbuddy） | `POST /v2/billing/meter/daily-checkin` 每日签到 + 余额只读记录 | taskCheckin（9/21） |
| `checkin`（豆包） | 只读 detail 查 `checked_in_today`，未签才经 sidecar `/checkin` 打一次 | Go 调度器未覆盖（dbserver 手动签到链路），红线守卫版 |
| `keepalive` | `POST /v2/plugin/auth/token/refresh` 全量续期并原子回写 `auths/*.json` | taskKeepalive（22） |

未覆盖（A' 移植时一并补）：travel（9/21）、activity（10）、school（12）、cat（1）、
CodeArts 签到（DPoP 签名链路，非最小可复刻）。

## 依赖

- Python 3.8+ 标准库（无第三方包）。默认用 `trae\.venv\Scripts\python.exe`（与
  `scripts/prod-launch.cmd` 同一解释器），找不到则回落 PATH 上的 `python.exe`。
- 8909 sidecar（`browser-runtime`，豆包写链路）在运行。sidecar 不可用时豆包侧跳过写。
- 凭据现读：`auths/workbuddy-*.json`（续期会回写）、`doubao2api/accounts.json`（只读）。
- `data/state.json` 仅只读取禁用标记（跳过禁用账号），绝不写回。

## 用法

```
python wb2a_compensate.py checkin            # 补签到（workbuddy + 豆包）
python wb2a_compensate.py checkin --only doubao
python wb2a_compensate.py keepalive          # 保活（token 续期 + 落盘）
python wb2a_compensate.py all
python wb2a_compensate.py checkin --dry-run  # 只读探测，不发任何写（非验收路径）
```

日志：`logs/wb2a-compensate-YYYYMMDD.log`（结构化单行，不含 token/cookie 明文）。
退出码：0 全部正常；1 至少一个失败；2 配置错误（大声失败）。

环境变量（失败路径演练 / 特例覆盖）：`WB2A_COMP_AUTHS_DIR`、`WB2A_COMP_DOUBAO_ACCOUNTS`、
`WB2A_COMP_STATE_FILE`、`WB2A_COMP_LOG_DIR`、`WB2A_COMP_STATE_DIR`、`WB2A_COMP_CHAT_BASE`、
`WB2A_COMP_BILLING_BASE`、`WB2A_COMP_DOUBAO_BASE`、`WB2A_COMP_SIDECAR`、
`WB2A_COMP_STRICT_FAILSTOP=1`（workbuddy 签到写也启用「当日只打一次」闸）。

## 计划任务

```
powershell -File register_tasks.ps1      # 注册（幂等，-Force 覆盖）
powershell -File unregister_tasks.ps1    # 回滚：注销三个任务
```

| 任务名 | 触发 | 动作 |
|--------|------|------|
| WB2A-Checkin-0900 | 每日 09:00 | checkin |
| WB2A-Checkin-2100 | 每日 21:00 | checkin |
| WB2A-Keepalive-2200 | 每日 22:00 | keepalive |

以 SYSTEM 运行（不依赖登录）；StartWhenAvailable（睡眠错过整点后补跑一次）；
单次执行上限 10 分钟；不叠加实例。窗口与 `config.json` schedule 一致
（checkin 9/21、keepalive 22；`jitter_minutes=0`，整点即 Go 生产语义）。

## 豆包签到红线（docs/调研/豆包签到反代失败根因.md）

1. 写请求只走 BrowserOnly sidecar `/checkin`（页面内 fetch），不逆向 `a_bogus` 签名；
2. 先只读查 `checked_in_today`，确认未签才打一次（详情读失败即跳过写，绝不盲签）；
3. 写一旦发出，当日对该账号不再发第二次（成败都算，落 `state/write-attempts-*.json` 闸）；
4. `710010702` 未根治：失败如实上报即停，不重试、不换姿势硬试（失败写可能消耗当天签到资格）。

## 与 Go 原语义的差异（完整清单随任务回传，此处为运维要点）

1. 无确定性抖动（jitter）——生产 `jitter_minutes=0`，整点触发即等价；若日后开抖动需人工错峰。
2. 无当日失败重试（Go `RetryDelayMinutes` 生产亦为 0，等价）；无内存台账/`/metrics` 透出，
   观测面 = 本目录日志文件。
3. 余额只读记录，不回写 `data/state.json`（Go 的解冻 `ReenableIfCredits`/`SetCreditsDetailed` 未复刻）。
4. 豆包「当日只打一次」比 Go 手动链路更保守（Go 面板可反复点）；workbuddy 签到默认照 Go
   双窗口语义（09:00 失败 21:00 还会试一次），`WB2A_COMP_STRICT_FAILSTOP=1` 可收紧。
5. Go 的 12153 连续 3 次禁用（NoteSessionDead）未复刻：续期失败只记日志，不动账号状态。
6. 任务错过后（睡眠/关机）StartWhenAvailable 补跑一次；Go 是进程内 timer 迟到补跑、
   重启后不补跑。
7. 未覆盖 travel/activity/school/cat/CodeArts 签到（见「覆盖范围」）。

## 出问题怎么办

| 症状 | 判定 | 处置 |
|------|------|------|
| 日志出现 `result=fail` + `710010702` | 已知未根治问题 | 不处理（红线禁重试）；等 A' 排期根治 |
| 日志出现 `sidecar unreachable` | 8909 sidecar 挂了 | 查 `UnifiedAPIV2-Watchdog` 是否拉起 8909；`curl http://127.0.0.1:8909/healthz` |
| `result=fail` + `refresh` 401/12153 | 凭证可能真失效 | 人工走重新登录/导入流程（L4 急救端点缺失，见缺口台账） |
| `config` 级 ERROR（退出码 2） | 凭据目录/配置缺失 | 按日志 detail 补路径或环境变量，不许带病运行 |
| 想停掉补偿 | — | `powershell -File unregister_tasks.ps1`（日志与幂等闸文件保留） |

演练记录：`docs/演练记录-WB2A调度补偿顶班-20261202.md`。
Go 调度器任务清单（六任务调用面盘点）：`docs/Go调度器任务清单-冷备盘点-20261202.md`。
