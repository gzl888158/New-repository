---
name: regression-verify
description: Run the full pytest regression gate for this OKX quant trading repo. Use when the user asks to 跑全量回归, 回归验证, run all tests, 全量 pytest, or verify changes after code edits. Not for running a single test file.
---

# 回归验证（全量 pytest 门禁）

对本仓库执行放行级全量回归。改动生产代码或测试后、重启前、汇报完成前都应先过此门。

## 标准命令（PowerShell 5，cwd 必须是仓库根）

```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -q --ignore=tests/integration/test_capital_integration.py 2>&1 | Select-Object -Last 5
```

硬性约定：

- Shell 工具 timeout 设 600000（上限值）。全套约 112–118s，慢机或磁盘繁忙时可到 3 分钟，绝不能因超时误判失败。
- 不要加 `--timeout` 参数——pyproject.toml 已配置 pytest-timeout（timeout=60），插件已安装，命令行重复传参反而覆盖 per-test 配置。
- 不要用 `&&`（PS5 不支持）；多条命令用 `;` 分隔。
- `--ignore=tests/integration/test_capital_integration.py` 不可省略：该集成用例依赖真实账户环境，本地必失败。
- 必须用 `.\.venv\Scripts\python.exe`（项目 venv，Python 3.12.4），不要用系统 python。
- 输出用 `2>&1 | Select-Object -Last 5` 截尾防刷屏；需要排查失败时，去掉管道单独重跑失败的测试文件看完整 traceback。

## 判定标准

- 通过 = 末行 `N passed`，0 failed / 0 error。N 随测试新增递增（2026-10-11 基线 3389）。
- 约 25 条 warnings（sqlalchemy DeprecationWarning 等）为既有噪音，不算失败。
- 出现 failed：先重跑失败文件定位根因，禁止未经调查就归为"已知问题"。

## 伴随门禁（改动生产代码时追加）

```powershell
.\.venv\Scripts\python.exe scripts\complexity_freeze.py
```

复杂度冻结门禁：生产总 LOC / 存量文件行数 / 超长函数（≥150 行）任一净增长即 FAIL（退出码 1）。确认接受增长时须显式执行 `.\.venv\Scripts\python.exe scripts\complexity_freeze.py --update` 刷新基线，并在汇报中说明净增行数与理由。
