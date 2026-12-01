# 豁免登记

| ID | Rule | Scope | Why | By | Date | Revisit |
|----|------|-------|-----|----|------|---------|
| W1 | G10 | python_migration/unified_api/tests/test_watchdog.py:188 | 非 Windows 无 PowerShell/CIM 查询能力，该分支是平台条件跳过而非造绿，与同文件 177 行既有写法统一为 pytest.skip；Windows 上该用例照常执行不减覆盖，CIM 守卫可跨平台运行后随即关闭 | 贝洛奇 | 2026-11-29 | 2027-01-30 |
| W4 | E06 | python_migration/unified_api/chat_core.py:123 | 活动流水写者外层 except 为响应路径最后防线（契约 §3.4：流水/审计写失败绝不影响业务响应）：activity_log.record 内部已兜底、AuditLog.write 失败 WARN + dropped 计数正交上报，此处静默为契约要求而非疏漏；同款模式在原 prod_gateway._rec 沿用多窗（E06 正则无注释豁免，只能登记） | 贝洛奇 | 2026-11-30 | 2027-01-30 |
| W5 | E06 | python_migration/unified_api/panel/requests_reader.py:48, python_migration/unified_api/panel/requests_reader.py:57 | 坏行容忍是契约明文纪律（§4.1 读侧：坏行跳过并计数 WARN，不炸整读）：_dt/_parse_row 对坏 at/坏行返回 None，由 read_rows 统一计数并 WARN（requests_reader.py:125）——正交上报在上层，非静默吞；E06 正则不识别「返回 None + 调用方计数 WARN」结构 | 贝洛奇 | 2026-11-30 | 2027-01-30 |
