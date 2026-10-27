# 自适应旧数据自清理 — 分析 Epoch 基线机制

## Context

系统刚完成 P0+P1+P2 全部修复，于 2026-10-12 11:42 重启（heartbeat.json `start_time`）。修复前有 1405 笔历史交易（总盈亏 −24.76U），这些旧数据会污染修复后的分析：胜率/盈亏比/策略统计会把修复前的亏损算进来，使复盘报告无法准确反映修复后表现。

**目标**：自适应标记"修复基线时间点"，让分析查询只反映修复后表现，旧数据不删除（保留历史）但自适应归档到冷表。

## 污染源定位

| 污染点 | 文件:行 | 现状 | 修复后 |
|--------|---------|------|--------|
| `_load_history()` 全表累计 | core/trade_journal.py:262 | `SELECT * FROM trades` → 累计 `_realized_pnl`/`_wins`/`_losses` | 只累计 epoch 后 |
| `get_trade_stats()` L1245-1247 | core/trade_journal.py:1245 | `avg_win`/`avg_loss` 遍历 `_trades.values()` 全量 | 只遍历 epoch 后 |
| `get_account_summary()` L415-426 | core/trade_journal.py:415 | 返回 `realized_pnl`/`win_rate`/`total_trades` 全量 | 自动随累计器修复 |

**已有防护（无需改动）**：`get_trades_since()`、`get_trade_stats_since()`、`get_strategy_stats_since()`、`get_recent_strategy_pnl_authoritative()`（WHERE exit_time >= cutoff）、historical_analyzer（支持 since 参数）、contribution_analyzer（时间窗口）。

**保持不变**：`get_authoritative_realized_pnl()`（sqlite_storage.py:1108）全表累计 — 这是 PnL 对账的会计口径，不属于分析。

## 设计方案

### Layer 1: Epoch 基线（自适应，不删数据）

**自适应逻辑**：
- TradeJournal 初始化时读 `learning_state` key=`analysis_epoch_baseline`
- 如无（首次部署本特性）→ 读 heartbeat.json `start_time`（=2026-10-12 11:42:10）→ 持久化到 learning_state
- 如有 → 沿用已有基线（跨重启稳定）
- 重置 API → 设为 now（用于未来修复点）

**改动文件**：`core/trade_journal.py`
1. `__init__`（L75-121 附近）：加 `self._epoch_baseline: Optional[datetime] = None`，在 `_initialize_tables()` 后、`_load_history()` 前调用 `self._load_epoch_baseline()`
2. 新增 `_load_epoch_baseline()`：
   - 调 `await self.load_learning_state('analysis_epoch_baseline')` 或同步读 DB
   - 无则读 `data/heartbeat.json` 的 `start_time`，持久化
3. `_load_history()`（L259-295）：
   - 保留 `SELECT * FROM trades ORDER BY entry_time` 全量加载到 `_trades` dict（历史查询需要）
   - 累计器 `_realized_pnl`/`_wins`/`_losses` 加 epoch 过滤：`if self._is_post_epoch(trade):` 才累计
4. `get_trade_stats()`（L1241-1265）：
   - L1245-1247 的 `_trades.values()` 遍历加 epoch 过滤
5. 新增方法：
   - `get_epoch_baseline() -> Optional[datetime]`
   - `reset_epoch_baseline()` → 设为 now，持久化，重算累计器
   - `_is_post_epoch(trade) -> bool`（`trade.exit_time >= self._epoch_baseline`）
   - `_iter_epoch_trades()` → 只 yield epoch 后的交易（供 stats 计算）

**注意**：`_realized_pnl`/`_wins`/`_losses` 只在 trade_journal.py 内部使用（grep 确认生产代码无外部直接访问），修改累计口径自动惠及 `get_account_summary()` 和 `get_trade_stats()`。

### Layer 2: 自适应归档（清理热表，保留历史）

**改动文件**：`data/sqlite_storage.py`
1. 建表 `trades_archive`（与 trades 同 schema，加 `archived_at TEXT`）
2. 新增 `archive_pre_epoch_trades(epoch_baseline: datetime, batch_size=500) -> int`：
   - `INSERT INTO trades_archive SELECT *, :now FROM trades WHERE exit_time < :baseline AND exit_time IS NOT NULL`
   - `DELETE FROM trades WHERE exit_time < :baseline AND exit_time IS NOT NULL`
   - 分批处理，返回归档行数
3. 新增 `get_pre_epoch_trade_count(epoch_baseline: datetime) -> int`
4. 新增 `get_archived_trades_pnl() -> float`（归档表累计，供长期历史查询）

### Layer 3: 触发与 API

**改动文件**：`core/data_cleaner.py`
- T3 清理路径加自适应归档检查：当 `get_pre_epoch_trade_count(epoch_baseline) > archive_threshold`（默认 200）时触发 `archive_pre_epoch_trades()`

**改动文件**：`dashboard_api.py`
- `GET /api/epoch-baseline` → 返回基线时间 + pre-epoch 交易数 + 是否已归档
- `POST /api/epoch-baseline/reset` → 重置基线为 now

**改动文件**：`analysis/historical_analyzer.py`（次要）
- `_get_trades(since=None)` 时，如 journal 有 epoch_baseline，默认 `since = epoch_baseline`（防止无参数调用时全表污染）

## 不改动

- `get_authoritative_realized_pnl()` — 会计/对账口径，全表累计是正确的
- `contribution_analyzer.py` — 已用时间窗口
- `get_trades_since()` / `get_trade_stats_since()` / `get_strategy_stats_since()` — 已支持时间过滤
- `_trades` dict — 保留全量（历史查询 + 归档后重启仍可加载归档表）

## 验证

1. **单元测试**（新增 `tests/unit/test_epoch_baseline.py`）：
   - epoch 基线首次自适应读取 heartbeat.json
   - `_load_history()` 累计器只算 epoch 后
   - `reset_epoch_baseline()` 重算累计器
   - `archive_pre_epoch_trades()` 归档后 trades 热表只留 epoch 后
2. **回归**：`pytest tests/`（regression-verify skill）确保 3532+ tests 仍 pass
3. **手动验证**：启动后查 `GET /api/epoch-baseline`，确认基线时间 = 2026-10-12 11:42:10
