# scripts/legacy/

归档的一次性调试/分析/测试脚本。按企业升级计划(2026-09)从根目录迁入，保留留痕。

## 脚本分类

### 工具（可重复使用）

| 脚本 | 行数 | 用途 |
|------|------|------|
| `client.py` | 981 | Tkinter GUI 桌面客户端，连接 dashboard API |
| `desktop_app.py` | 186 | 桌面启动器：一键启动核心+Dashboard+窗口 |
| `verify_trading_system.py` | 514 | 系统综合验证（风控/执行/策略集成测试） |
| `analysis_report.py` | 535 | 历史交易数据分析报告（胜率/PnL/手续费） |
| `run_reconcile2.py` | 142 | PnL 对账修复工具（修正 pnl=0 的 closed 记录） |
| `_deep_analysis.py` | 140 | 交易诊断（网格磨损/黑名单候选/时段风险） |

### 调试检查（一次性）

| 脚本 | 用途 |
|------|------|
| `check_state.py` | 持仓+账户快速检查 |
| `check_positions.py` | 持仓+挂单+账户配置 |
| `check_db.py` | 数据库表结构+最近记录 |
| `check_instruments.py` | 合约参数查询 |
| `check_ctval.py` | 合约面值批量查询 |
| `check_util.py` | 资金利用率验证 |

### 测试（已被正式测试覆盖）

| 脚本 | 用途 |
|------|------|
| `test_order.py` | 下单模式测试（posSide/tdMode） |
| `test_margin.py` | 保证金需求测试 |
| `test_min_order.py` | 最小下单量测试 |
| `test_ml_engine_enhanced.py` | ML 决策引擎功能测试 |
| `cancel_test.py` | 撤单测试 |
| `tmp_api_check.py` | Dashboard API 端点探测 |

## 安全注意

- `tmp_api_check.py` 和 `check_util.py` 曾包含硬编码 API token，已替换为环境变量
- 运行需要交易所交互的脚本前，确认 `.env` 中的 API 密钥正确
- `test_order.py` / `test_margin.py` 会在交易所下真实订单，谨慎使用

## 路径约定

所有脚本使用 `__file__` 推导项目根目录，不依赖 CWD：
```python
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
```
