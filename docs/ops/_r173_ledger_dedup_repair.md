# r173 账本 SUI 残仓去重修复（2026-12-12）

## 0. 授权与边界

- 用户指令：「① 账本 SUI 残仓 qty 7/margin 2.03 与交易所 qty 5/1.4546 的账本去重修复；② R1-1 子账户 .env 切换与装载」。
- 本轮只做 ①：代码修复 + 回归 + 备份/事务数据修复 + 仅读交易所复核。
- 未改 `.env`/config，未重启/装载，未下单/撤单/划转，未碰暂停/L0/shadow/手动仓。
- 截至 18:23 引擎仍停机，启动器 12660/32508 在输入提示；**18:24:02 用户从启动器启动引擎（代理未操作）**，
  `data/boot_fingerprint.json` 记录 commit `736dd5c`、`dirty_count=5`、`dirty_py` 含本轮 3 个代码文件
  与新增测试，`config_dirty=[]`。装载由用户实施，代理未发令、未重启。

## 1. 实盘事实（只读，2026-12-12）

- 入场单 `4177918681638744065`（clOrdId `okxqtgridSUISWA1797014080234grid`）限价卖 10 张 @0.58，分三笔成交 **7+1+2=10 张** @0.5818。
- 交易所持仓：SUI 空 **-5** @0.5818，margin **1.4545734676979101**，lever 2。
- 交易所条件单仍 live：
  - TP3 `2 @0.569`（algoId `4177919898423111681`）
  - SL `7 @0.6005`（algoId `4177918869879107585`）
- 已触发 TP：2 @0.5783、3 @0.5739；对应 tradeId `800188636`、`800192765`。

## 2. 根因（三处叠加）

### A. 终态成交按滞后累计量缩单

`execution/order_executor/_executor.py::_resolve_fill_info` 在 `state=filled` 但
`accFillSz=7`（首笔成交快照）时，仍把 `order_data["quantity"]` 从 10 缩到 7。
随后 `_fill_gate._save_entry_trade_record` 以 7 写 `trade_records.quantity=7`、
`margin=2.03`，TP/SL 也按 7 校准，交易所实际 10 → 3 张永久无账本归属。

**修复**：终态 `filled` 且累计成交量小于下单量时，先补查 0.1s/0.2s 两次；仍不足
则保留下单量并告警，绝不按滞后快照缩单。`partially_filled`/`canceled` 仍按实际
成交量缩单。

### B. 同一 algo 成交重复落账

`core/conditional_order_manager.py::_persist_algo_fill` 无幂等键。stale 清理与
下一轮同步在 0.9s 内各投递一次同一 `tradeId`，journal 对 TP1(2)/TP2(3) 各减仓
两次，累计 closed_quantity=10，写出 qty=10、fee=0.0028783、pnl=0.0532855 的
翻倍 `trades` 行。

**修复**：以 `tradeId:ordId` 为幂等键，在任何副作用（仲裁锚/fill_quality/
journal/trade_records）之前去重；键集有界（512，按插入顺序淘汰）。

### C. algo 触发成交从不回写 `trade_records`

原 `_persist_algo_fill` 只写 fill_quality 与 trades，open 行永久停在 7/2.03。

**修复**：journal 落 `trades`（保 stable trade_id）后，回写匹配 open 行：
- 部分平仓：`quantity=剩余`，`margin=剩余×开仓价/杠杆`，累加已实现 pnl/fee/成本；
- 剩余归零：`status=closed`、`filled_price`、`close_time`、`exit_reason`、
  累计 pnl/fee、`pnl_percent`。

### D. 重启后部分平仓聚合从 0 覆盖

`data/trade_journal.py::_load_history` 恢复 open 快照时未恢复已有 trades 聚合行
的 `closed_quantity`/累计盈亏/费用；重启后下一次部分平仓会覆盖同一 trade_id，
丢掉前半段历史。

**修复**：恢复快照时从 `trades[trade_id]` 初始化 `closed_quantity`、
`realized_pnl_usdt`、`total_fees`、三项成本、MFE/MAE、gross pnl、置信度等。

## 3. 红证 → 绿证

新增 `tests/unit/test_r173_ledger_dedup.py`（8 项）。

修复前（2026-12-12 18:11）：

```text
collected 7 items
TestTerminalFillQuantity::test_filled_with_stale_acc_fill_never_shrinks_requested_qty FAILED
  assert 7.0 == 10.0
TestAlgoFillDedupAndWriteback::test_same_trade_id_journals_and_updates_once FAILED
  assert 2 == 1  (journal fills)
TestAlgoFillDedupAndWriteback::test_full_close_marks_record_closed FAILED
  assert 'open' == 'closed'
TestAlgoFillDedupAndWriteback::test_different_trade_id_is_not_deduped FAILED
  assert 0 == 2  (storage updates)
4 failed, 3 passed
```

修复后：

```text
tests/unit/test_r173_ledger_dedup.py ........ 8 passed
```

定向回归（13 文件，含 r172/r120/r133/r127/conditional/algo/仲裁/保证金对账）：

```text
191 passed, 0 failed
```

## 4. 数据修复（备份 + 单事务）

- 备份：`data/trading.db.bak_r173_20261212_181516`（sqlite backup API，124,743,680 bytes，`PRAGMA quick_check=ok`）。
- 单事务 `BEGIN IMMEDIATE`，两条 UPDATE 均带旧值条件，rowcount≠1 即 rollback：

| 表 | 字段 | 修复前 | 修复后 |
|---|---|---|---|
| trade_records | quantity | 7.0 | **5.0** |
| trade_records | margin | 2.03 | **1.4545734676979101** |
| trade_records | pnl | 0.0 | **0.02664275** |
| trade_records | fees | 0.002909 | **0.00434815**（入场费 + 已平 5 张平仓费） |
| trade_records | slippage/funding/spread | 0/0/0 | **0.0014545 / 0.0002909 / 0.0008727** |
| trades | quantity | 10.0 | **5.0** |
| trades | fees | 0.0028783 | **0.00143915** |
| trades | pnl_usdt | 0.0532855 | **0.02664275** |
| trades | slippage/funding/spread | 0.002909 / 0.0005818 / 0.0017454 | **0.0014545 / 0.0002909 / 0.0008727** |
| trades | direction_gross_pnl_usdt | 0.0614 | **0.0307** |

- `trades.pnl`（收益率）保持 0.013578549329666583；`direction_realized` 保持 NULL（仍有剩余仓）。
- 校验：`0.0307 - 0.00143915 - 0.0014545 - 0.0002909 - 0.0008727 = 0.02664275`。
- r172 对账复算：`1.4545734676979101 + 12.000324 - 13.7629 = -0.3080025323`，在容差 5 内 → ok。

## 5. 修复后只读交易所复核（18:15）

```text
POS SUI-USDT-SWAP short pos=-5 avgPx=0.5818 margin=1.4545734676979101 lever=2
ALGO TP  sz=2 tpTriggerPx=0.569  live
ALGO SL  sz=7 slTriggerPx=0.6005 live
```

账本 `trade_records.quantity=5`、`margin=1.4545734676979101` 与交易所完全一致；
`trades.quantity=5` 只代表“已平 5 张”的聚合，`direction_realized=NULL` 表明生命周期
未结束。

## 6. 残余风险（不在本轮改动）

1. **SL 仍按旧残量 7 挂单**，而实际剩 5；reduceOnly 触发时最多平 5，不会反向开仓，
   但 TP3 先成交 2 后剩 3，SL 的 `sz=7` 会以实际 3 收盘——属“过挂”而非裸仓。
   是否改为 5 需用户明确发令；本轮未撤/未改任何交易所订单。
2. **手动挂单** SUI 卖 1022 @0.5871（clOrdId 空，imr 12.000324）仍属用户，未触碰；
   r172 外部挂单桶已能解释该占用。
3. **幂等键为进程内内存**：已消除同进程双同步路径重复；重启窗口内若 `active_orders`
   尚未落盘删除且历史被重扫，理论上仍可能重放一次。本次触发单在停机前已从
   `_active_orders` 移除并保存，不在重启重扫范围。若需跨重启强幂等，应另立批次加
   “成交幂等表”（DB schema 变更，需单独门禁）。
4. **真实部分成交后续补量**（`state=partially_filled` 先 7 后 10）仍走既有
   `_handle_partial_fill`，未在本轮扩展为“终态按总成交量校正账本”；与本次
   `state=filled` 滞后快照不是同一路径，留作后续观察项。

## 7. 全量回归与交付

- 命令：`python -m pytest tests -q --ignore=tests/integration/test_capital_integration.py`（引擎停机、普通优先级，后台 `b64avi0xz`）。
- 结果（2026-12-12 18:1x，441.24s）：**4 failed, 8890 passed, 82 warnings**；输出 `docs/ops/_regression_20261212_181900_full.out`。
- 4 条红与 `docs/ops/_r146_base_known_reds.txt` 登记的长期已知红**逐条一致**，无其它红：
  - `test_complexity_freeze.py::test_live_repo_matches_committed_baseline`（生产总 LOC +5522；不执行 `--update`）
  - `test_r74_census_predicate_gate_309.py::test_309_census_denominator_equals_the_frozen_baseline`（普查面 568 ≠ 冻结 553）
  - `test_r77_publish_fail_closed_324.py::test_census_denominator_self_proves`（同源 568 vs 553）
  - `test_r85_killswitch_disk_proof_375.py::test_only_the_kill_switch_class_writes_the_state_file`（`qbot/live_runner.py` 写 L0 状态文件）
- 复杂度门禁按“违规集条目名”复核：以 `git archive HEAD`（`736dd5c`，r172 文档清理提交，其父 `2ebb97a` 为 r171/r172 代码）为父提交运行同一脚本，与当前工作树逐条比对 —— **两侧各 63 条、新增 0、消失 0**；r173 只在 3 个已列入 [B] 的冻结文件内增加行数，未新增 [B]/[C] 条目。
- 未提交 git（用户未发令）。18:24 用户自行启动引擎，装载的正是上述未提交工作树
  （boot fingerprint 已记录脏树）；代理未装载、未重启、未下单/撤单/划转。
- R1-1 子账户 `.env` 切换仍无完成证据：启动后权益约 55.30U、used 13.75U、外部挂单占用
  12.00U，与此前主账户口径一致，未见 36.5U 子账户特征。
- 取证面提示：本证据文件与 `tests/unit/test_r173_ledger_dedup.py` 尚未入库；台账一旦点名，
  `test_r49_ledger_row_gate_217.py` 会按既有规则报“引用未入库证据”，属提交前预期窗口，
  待用户发令提交后消失。

## 8. 18:24 用户启动后的只读观察（2026-12-12 18:24–18:28）

- **进程与模式**：`start.py` → watchdog → `main.py`/`dashboard_api.py`；`OKXQT_SHADOW_MIRROR=off`
  （实盘）。引擎以脏工作树启动，`#368` 日志明确提示“这份指纹不能当 == HEAD 即已签字”。
- **启动期告警**：首个 tick `#486 权益未可信`（config 种子，等首次真实同步）；外部流
  `EXTERNAL_FLOW_STALE fetch_gap=6662s`；`No alert providers configured`；多次
  `slow patrol I/O fetch_open_orders` 1–6s；18:25:53 一次 positions `TimeoutError`。
- **对账**：18:25:08 `Reconciliation auto-repaired 1 orders, 1 positions`。源码
  `execution/order_synchronizer.py:560-652` 证实 auto-repair 只改内存订单状态/本地持仓，
  不写交易所；随后同步 `orders=0, positions=1` 告警后恢复一致。
- **SUI 生命周期结束（非引擎下单）**：18:26:18 交易所账单出现 SUI 平仓
  `pnl=-0.0055`、fee `0.00145725`、价约 `0.5829`；18:26:25 本地持仓清空；引擎无对应下单日志，
  判断为人工平仓/交易所侧成交，非本系统新开/平仓。Ghost bill backfill 于 18:26:33 以
  `exit_reason=recovered_close`、`filled_price=0.5829` 关闭 `trade_records` 行。
- **新账本缺口（本轮未修）**：ghost backfill 直接覆盖 `trade_records.pnl/fees`：
  修复前 `pnl=0.02664275 / fees=0.00434815`，关闭后变成 `pnl=-0.00695725 / fees=0.00145725`，
  **未累加**此前部分平仓损益；`trades` 行仍停在 `qty=5 / pnl_usdt=0.02664275 /
  fees=0.00143915 / direction_realized=NULL`。按现有口径的应有合计约为
  `pnl=0.0196855`、`fees=0.0058054`（record），`trades` 需并入最后 5 张并置 `direction_realized`。
  根因在 `execution/order_executor/_ghost_bill_backfill.py:59-62` 的 `{status: closed, **bill_updates}`
  覆盖写，不在 r173 已修的 algo 回写路径；需另立批次修复+测试，且不应在引擎运行时改库。
- **手动仓保护缺口**：18:26:37–43 `cleanup_orphaned_orders` 对 SUI 的 SL `4177918869879107585`
  与 TP3 `4177919898423111681` 各发了一次 `cancel-algos`；交易所返回 51400「已不存在」，
  实际无撤单效果。`cleanup_orphaned_orders` 撤单前未检查 manual_override 白名单；若这两单
  仍 live，会被引擎撤掉手动仓保护。属需修复的行为缺口。
- **外部挂单仍未处置**：`4179355097312768001`（SUI，clOrdId 空）在持仓归零后仍为
  `1 orders, margin=12.00`；引擎按 `okxqt` 前缀判定非本系统挂单并跳过，代理未撤/未改。
  该单在无持仓状态下继续挂着，需用户确认是撤是留。
- **未新开仓**：截至 18:27 未发现引擎新下单；18:26:21 SUI grid 信号被
  `single_position_limit` 拒绝，ARB/XRP 信号在流程中。观察窗继续只读，不改单、不重启。
