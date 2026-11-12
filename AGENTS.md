# AGENTS.md

本仓库的自动化会话必须遵循 [docs/ops_agent_charter.md](docs/ops_agent_charter.md) 中的「自主运维优化 Agent 工作准则」（常驻契约）：
优先级为实盘资金安全 > 系统稳定性 > 策略收益 > 功能迭代；P0/P1 可先执行保护性动作（撤单、停策略、市价分批减仓止损）并留痕告警。
任务/巡检结束后按收益/风险自行排序并直接执行；核心交易逻辑、仓位模型、网格参数、风控阈值、资金分配、实盘/模拟盘切换与密钥变更均已授权自主决策，
但仍须遵守过程约束：提交/备份 → 语法导入检查 → 门禁与全量回归 → 验证后重启 → 观察期验证 → 失败自动回滚 → 执行后立即汇报；实盘环境或密钥类变更须单独告警。

关键操作约定：

- Python 解释器：`.\.venv\Scripts\python.exe`（仓库内虚拟环境；PowerShell 5 用 `;` 串联命令）。
- 改动闭环：备份/提交 → 语法导入检查 → 复杂度冻结门禁 + 架构指标门禁 + 全量回归 → 重启（须用户确认）→ 观察期验证 → 失败回滚。
- 全量回归命令：`.\.venv\Scripts\python.exe -m pytest tests/ -q --ignore=tests/integration/test_capital_integration.py`
