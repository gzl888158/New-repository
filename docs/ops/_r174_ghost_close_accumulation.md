# r174 幽灵平仓账本累计收口 + 手动仓保护单豁免（2026-12-12）

## 0. 授权与边界

- 用户指令：「先停引擎待 r174 修复后重启」。
- 代理按令执行 `python stop.py` 停栈（18:30:15），并完成本批 r174：代码/测试/文档、
  SUI 账本数据修复、备份、只读交易所复核、定向与全量回归。
- 未改 `.env`/config，未重启/装载，未下单/撤单/划转，未碰暂停/L0/shadow/手动仓，
  未提交 git。引擎仍停机（无 `data/app.lock`、8080 无监听），重启仍等用户确认。

## 1. 来源：18:26 人工平仓后的两处账本/保护缺口

- SUI 入场单 `4177918681638744065` 生命周期：10 张 @0.5818 开空；TP1 2 张 @0.5783、
  TP2 3 张 @0.5739 已由 algo 成交；剩余 5 张于 **18:26:18** 人工平仓 @0.5829。
- 平仓账单：`pnl=-0.0055`、`fee=-0.00145725`（净额 `-0.00695725`）。
- r173 修复后的合法账本应为：
  - `trade_records.pnl=0.02664275`、`fees=0.00434815`（不含最后 5 张）；
  - `trades.quantity=5`、`pnl_usdt=0.02664275`、`fees=0.00143915`、
    `direction_realized=NULL`（生命周期未结束）。
- 实际 r173 运行后的错误结果：
  - ghost backfill 用 `{status: closed, **bill_updates}` 覆盖 `trade_records`：
    `pnl=-0.00695725`、`fees=0.00145725`，前半段 TP1/TP2 损益被抹掉；
  - 同时把账单段的 `slippage_cost=0.014500000000000068` 覆盖进 record，二次扣减；
  - `trades` 聚合行未并入最后 5 张，仍停在 qty=5、`direction_realized=NULL`；
  - 18:26:37–43 `cleanup_orphaned_orders` 对 SUI SL/TP3 各发一次 `cancel-algos`，
    交易所返回 51400「已不存在」；若保护单仍 live，会被当作孤儿撤掉。
- 外部挂单 `4179355097312768001`（SUI，clOrdId 空，sell 1022 @0.5871）仍 live，
  持仓归零后仍占用约 12.30 USDT frozen；未撤、未改，待用户决定。

## 2. 根因

### A. 账单回填是覆盖写而非累计

`_ghost_bill_backfill` 命中平仓账单后直接 `update_trade_record(id, {status, **bill_updates})`。
`bill_updates` 只代表最后一笔平仓的净额与费用，不含此前 TP1/TP2 已实现部分；
`pnl/fees` 被整体覆盖，`slippage_cost` 也被账单段价差覆盖。归因从
`recovered_close` 两段跳，绩效统计与生命周期净值均错。

### B. 只关 record，不收口 journal 聚合

journal 内存快照仍持有该 symbol；ghost 路径只写 `trade_records`，不调用 journal，
`trades` 聚合行停在最后一段之前：quantity 停在 5、费用/净额不含人工平仓、
`direction_realized` 仍为 NULL。下一次重启 `_load_history` 还会从这条不完整聚合恢复。

### C. 孤儿条件单清理未查 manual_override 白名单

`cleanup_orphaned_orders` 在持仓查询瞬时缺失/解析异常时认为保护单“无持仓”，
撤单前未调用 `is_protected_symbol`，会扒掉手动仓的止盈止损。

## 3. 修复

### A. ghost 账单回填累计 + 先收口 journal（`_ghost_bill_accumulation.py`）

- 原实现迁至新模块 `execution/order_executor/_ghost_bill_accumulation.py`，
  `_ghost_bill_backfill.py` 改为 8 行 shim（守住原文件复杂度冻结基线 161 行）。
- 命中账单时：
  - 先 `journal.record_external_close(...)`，此时 `trade_records` 仍为 open，
    `build_reduced_trade` 可用 `get_oldest_open_record` 取到 stable trade_id；
  - 再写 `trade_records`：`pnl = existing_pnl + bill_net`、
    `fees = existing_fees + abs(bill_fee)`；
  - 按 `accumulated_pnl / margin × 100` 重算 `pnl_percent`（保证金口径，
    与 r173 algo 全平回写一致），避免停在部分平仓旧值；
  - 只回填 `close_time/exit_reason/filled_price`，**不写** `slippage_cost`；
  - `exit_reason=recovered_close`，journal 以账单净额/毛额收口并合并最后 5 张。
- 未命中账单：保留已有 `pnl/fees` 落 `ghost_close`，不再清零，交 PnLReconciler 兜底。
- 跨 reconcile 轮次的 bill 唯一键去重（`inst_id, dt, pnl, fee`）保留，防止同一账单
  被多条 open 记录重复回填。

### B. journal 权威外部平仓入口（`data/trade_journal.py`）

- 新增 `record_external_close`：`quantity<=0` 表示按快照剩余量全平；以交易所账单
  `pnl_usdt/gross_pnl_usdt/fees` 为唯一权威口径，跳过 `_compute_extra_costs` 与爆仓改写。
- `_reduce_position` 增加 `pnl_override/gross_override/pnl_pct_override/allow_early_close`；
  `pnl_pct_override = projected_pnl / (avg_cost × projected_qty)`，使
  `trades.pnl` 表达全生命周期净收益率，而不是最后一段价格波动。
- `build_reduced_trade` 在剩余量归零时置 `direction_realized=1`、写 `exit_reason`，
  聚合 quantity 并入最后平仓量；部分平仓仍保持 `direction_realized=NULL`。

### C. 手动仓保护（`core/conditional_order_manager.py`）

在 `cleanup_orphaned_orders` 的撤单分支前：

```python
if is_protected_symbol(symbol, "孤儿条件单清理"):
    guard_skip_receipt(symbol, "孤儿条件单清理")
    protected_skipped += 1
    continue
```

保护单留在 `_active_orders`，收据日志增加 `protected_skipped`，等待人工处置。

## 4. 红证 → 绿证

新增 `tests/unit/test_r174_ghost_close_accumulation.py`。

修复前（2026-12-12 18:35，5 项全红）：

```text
FFFFF
test_bill_backfill_accumulates_partial_close_values
  assert -0.00695725 == 0.0196855   # 覆盖而非累加
test_fallback_ghost_close_preserves_existing_values
  assert 0.0 == 0.02                # 无账单兜底把已有 pnl 清零
test_external_close_aggregates_last_leg_and_marks_direction_realized
  AttributeError: 'TradeJournal' object has no attribute 'record_external_close'
test_external_close_without_snapshot_is_noop
  AttributeError: 同上
test_protected_symbol_protection_orders_are_not_cancelled
  assert 1 == 0                     # 保护单被当孤儿撤掉
5 failed
```

修复后补入 journal 顺序锁 `test_journal_is_closed_before_record_status_changes`
（断言事件序列必须为 `["journal", "record_closed"]`），当前结果：

```text
tests/unit/test_r174_ghost_close_accumulation.py ...... 6 passed
```

## 5. 数据修复（备份 + 单事务）

- 备份：`data/trading.db.bak_r174_20261212_183730`
  （sqlite backup API，124,407,808 bytes，`PRAGMA quick_check=ok`）。
- 单事务 `BEGIN IMMEDIATE`，条件 UPDATE 均带修复前旧值守卫；rowcount≠1 即 rollback。
- `trade_records`（id `4177918681638744065`）：

| 字段 | 修复前 | 修复后 |
|---|---|---|
| quantity | 5.0 | 5.0（最后一段开仓量，保留） |
| margin | 1.45457346769791 | 1.45457346769791 |
| pnl | -0.00695725 | **0.0196855** |
| pnl_percent | -0.47830172586682307 | **1.3533520607353977** |
| fees | 0.00145725 | **0.0058054000000000005** |
| slippage_cost | 0.014500000000000068 | **0.0014545** |
| funding_cost | 0.0002909 | 0.0002909 |
| spread_cost | 0.0008727 | 0.0008727 |
| status / exit_reason | closed / recovered_close | closed / recovered_close |
| filled_price / close_time | 0.5829 / 18:26:18.230000 | 同左 |

- `trades`（trade_id `4177918681638744065`）：

| 字段 | 修复前 | 修复后 |
|---|---|---|
| quantity | 5.0 | **10.0**（TP1 2 + TP2 3 + 人工 5） |
| fees | 0.00143915 | **0.0028964** |
| pnl_usdt | 0.02664275 | **0.0196855** |
| pnl | 0.0135785493…（最后一段） | **0.0033835510484702654**（生命周期） |
| direction_gross_pnl_usdt | 0.0307 | **0.0252** |
| direction_realized | NULL | **1** |
| exit_price / exit_time | 0.5739 / 04:00:11 | **0.5829 / 18:26:18.230000** |
| exit_reason | take_profit | **recovered_close** |

- 校验：`0.0252 − 0.0028964 − 0.0014545 − 0.0002909 − 0.0008727 = 0.0196855`。
- 复核后 `trade_records` 中 SUI 该生命周期为 closed；全库 `status='open'` 0 条。
- 口径说明：`trade_records.pnl_percent` 是保证金口径（0.0196855 / 1.454573 ≈ 1.353%），
  `trades.pnl` 是入场名义本金口径（0.0196855 / (0.5818×10) ≈ 0.338%），两者分母不同。

## 6. 修复后只读交易所复核（18:40）

```text
POS     无任何持仓
ALGO    无任何条件单
ORDER   SUI-USDT-SWAP ordId=4179355097312768001 clOrdId='' sell
        posSide=net sz=1022 px=0.5871 state=live
ACCOUNT totalEq=55.269555400470516 USDT
        availBal=42.97957878129104 frozenBal=12.300332099999999 cashBal=55.27991088129104
```

- 账本 SUI 生命周期已与交易所事实一致（无持仓、无保护单）；外部挂单仍为用户所有，
  未撤/未改。
- 仍为主账户口径（约 55.27U），未见 R1-1 子账户 36.5U 特征；`.env` 未切换。
- `data/stop_inflight.json` 记录停栈时 1 笔 pending（即上述外部挂单，
  `expected_selfheal_s=608`）。重启时 `boot_fingerprint` 会带该字段，启动同步可能因
  dirty/pending 关闸，需要观察窗；是否先处理该挂单由用户决定。

## 7. 回归与门禁

- r174 单文件：**6 passed**。
- 拆分模块后定向回归（r174、r173、r120、pnl_bill_size_cap、ghost_position_cleanup）：
  **52 passed**。拆分前定向回归 300 tests 全绿。
- 台账取证面门禁：r173 证据文档此前未入库导致 `test_r49` 6 红；已将 r173/r174
  证据文档 `git add`（未 commit），`test_r49_ledger_row_gate_217.py` 复跑 **28 passed**。
- 架构门禁：`architecture_metrics.py` **PASS**（包 21、环 1，基线环 1）。
- 复杂度门禁：exit 1，仍为已知红 `[A]` 总 LOC 净增长（+5646）；`[B]` 46 条 + `[C]` 16 条
  与 r173 全量输出逐条比对 **62/62，新增 0、消失 0**。`_ghost_bill_backfill.py` 由 208 行
  降为 8 行 shim，未新增 `[B]`；新文件 `_ghost_bill_accumulation.py` 未被判 `[B]/[C]`。
- 全量回归：`python -m pytest tests -q --ignore=tests/integration/test_capital_integration.py`，
  引擎停机、普通优先级，最终运行结束于 2026-12-12 18:53：**4 failed, 8896 passed, 82 warnings /
  418.11s**；输出 `docs/ops/_regression_20261212_r174_full.out`。
- 4 条红与 `docs/ops/_r146_base_known_reds.txt` 登记的长期已知红逐条一致，无新增红：
  - `test_complexity_freeze.py::test_live_repo_matches_committed_baseline`
  - `test_r74_census_predicate_gate_309.py::test_309_census_denominator_equals_the_frozen_baseline`
  - `test_r77_publish_fail_closed_324.py::test_census_denominator_self_proves`
  - `test_r85_killswitch_disk_proof_375.py::test_only_the_kill_switch_class_writes_the_state_file`

## 8. 残余风险

1. **跨重启幂等**：ghost bill 的已消费键 `_consumed_ghost_bill_keys` 仍是进程内内存；
   同一账单跨重启理论上可再次被匹配。若发生，需另立 DB 幂等表（schema 变更）。
2. **先 journal 后 record 的非原子窗口**：若进程在两次写入之间崩溃，journal 已收口而
   `trade_records` 仍 open；重启后对账可能再次走 ghost 路径。当前以“journal 优先保证
   stable trade_id”为正确性优先，崩溃恢复幂等留作后续。
3. **手动仓保护单不会自动消失**：cleanup 现在跳过 protected symbol，若用户不再需要
   这些保护单，必须手工撤销/重置，否则会在 `_active_orders` 中反复出现收据日志。
4. **外部挂单未处置**：`4179355097312768001` 仍 live，frozen 12.30U；重启后可能触发
   启动同步关闸/dirty 告警，需用户决定撤或留。
5. **R1-1 未完成**：`.env` 仍是主账户 Key，重启将装载主账户（约 55.27U）；子账户
   36.5U 口径未生效。
6. **未提交**：r173/r174 代码、测试、证据均未提交 git；boot fingerprint 会记录脏树。
   台账取证门禁在提交前会按既有规则报“引用未入库证据”，属预期窗口。
