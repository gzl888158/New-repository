# AGENTS.md

本仓库的自动化会话必须遵循 [docs/ops_agent_charter.md](docs/ops_agent_charter.md) 中的「自主运维优化 Agent 工作准则」（常驻契约）：
优先级为实盘资金安全 > 系统稳定性 > 策略收益 > 功能迭代；P0/P1 可先执行保护性动作（撤单、停策略、市价减仓止损）并留痕告警，
但核心交易逻辑、仓位模型、网格参数、风控阈值、资金分配、实盘环境与密钥变更须先请示用户。

关键操作约定：

- Python 解释器：`.\.venv\Scripts\python.exe`（仓库内虚拟环境；PowerShell 5 用 `;` 串联命令）。
- 改动闭环：备份/提交 → 语法导入检查 → 复杂度冻结门禁 + 架构指标门禁 + 全量回归 → 重启（须用户确认）→ 观察期验证 → 失败回滚。
- 全量回归命令：`.\.venv\Scripts\python.exe -m pytest tests/ -q --ignore=tests/integration/test_capital_integration.py`
