# 豁免登记

| ID | Rule | Scope | Why | By | Date | Revisit |
|----|------|-------|-----|----|------|---------|
| W1 | G10 | python_migration/unified_api/tests/test_watchdog.py:188 | 非 Windows 无 PowerShell/CIM 查询能力，该分支是平台条件跳过而非造绿，与同文件 177 行既有写法统一为 pytest.skip；Windows 上该用例照常执行不减覆盖，CIM 守卫可跨平台运行后随即关闭 | 贝洛奇 | 2026-11-29 | 2027-01-30 |
