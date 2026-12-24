# r245 完整账本修复专项立项书（LEDGER-COMPLETE / 恢复验收前不上线）

- 状态：**已立项、待开工；上线门禁 HOLD**。本次仅完成专项定义、只读基线和排期，不改生产代码、配置、账本金额，不重启交易栈。
- 立项时间：2026-12-24 18:06（Asia/Shanghai）。
- 优先级：P1/P2（资金安全与账本真实性优先于量能/收益优化）；运行口径的净 PnL、胜率在专项收口前继续标注“账本不完整”。
- 事故标的：ARB-USDT-SWAP trend long，生命周期记录 `4214046094093168641`（2026-12-24 13:39 开仓 → 14:07 动态止损全平）。
- 直接依据：`docs/ops/_r240_ledger_root_cause.out`、`docs/ops/_r244_postload_audit.out`、`docs/ops/_r244_final_probe.out`、`_r245_ledger_complete_baseline.out`，以及本文件第 1 节所列只读代码/DB 事实。
- 关联但**不采用**的草案：r240 worktree 内未提交的 `data/trade_journal.py` 4 行改动及 `tests/unit/test_r240_non_authoritative_final_close.py`。它只把非权威终态也同步到 `trade_records`，没有终态快照、缺失成交腿、幂等组重放和隔离恢复；本专项不 cherry-pick、不装载该草案。

## 0. 立项结论（先定“什么叫修好”）

这次不是“补一条 SQL”或“把 ghost_close 改成 stop_loss”。要把账本修到可上线，必须同时满足四个闭合条件：

1. **终态可恢复**：一笔生命周期全平后，即使进程立刻崩溃/重启、内存 `_open_positions[symbol]` 被删除或同 symbol 已开新仓，仍能按稳定 record/trade id 取回与交易所事实一致的终态快照，供对账、重放和审计使用。
2. **权威成交不缺腿**：每笔影响该生命周期的交易所成交（含最后 1.1 张 / 11 币的动态止损、同一订单的多笔部分成交）都被权威账本覆盖；金额只取交易所 fills/bills 等权威证据，不用 order-tracking 估算补齐。
3. **重复重放不多记也不漏记**：同一成交、同一 ghost 账单组、同一 outbox key 在并发、重复轮询、进程重启、崩溃恢复后重复进入，最终账本、`trades`、`trade_records` 各只增加一次；不同 fill 即使同 ordId 也不能被误判为重复。
4. **隔离可恢复后再上线**：`ledger_quarantine id=2` 只有在权威证据齐全、候选账本全量对平、备份/干跑/白名单事务应用/独立复核全部通过后才能处置；恢复前不装载半成品、不改金额、不把隔离隐藏为 resolved，不重启上线。

**上线判定规则**：W1–W4 全部通过且 W5 门禁清单全绿前，生产运行保持现状；任何一项失败即 NO-GO，继续以“账本不完整”口径运行，不用估算金额对外汇报最终 PnL/胜率。

## 1. 只读事实基线（2026-12-24 18:05:28 +08:00）

只读连接 `data/trading.db`（`mode=ro`）`PRAGMA quick_check=ok`；`data/orders.db` 也只读。未写入任何业务表。完整摘录见证据文件。

### 1.1 事故账本现状

| 事实层 | 当前值（只读） | 应满足的口径 |
|---|---|---|
| 交易所/订单侧 | 动态止损订单 `4214101882899771393` 在 `orders.db` 为 `filled`、`filled_quantity=11.0`、`status=filled`；OKX 真实成交尚须在恢复阶段重新拉取 fills/bills 固化 | 每一笔真实成交都必须有唯一 ledger 事实并参与生命周期对账 |
| `authoritative_fill_ledger`（ARB） | 仅 2 行，均 `records_synced`：`4214050069555163137`（order_tracking，21 币，gross 0.00294，fee 0.001122975）和 `4214057955651989505`（algo，20 币，gross 0.0136，fee 0.0010749）；合计 qty=41、gross=0.01654、fee=0.002197875 | 3 条出口腿/等价聚合事实，数量合计 52 币；第 3 条（ord `4214101882899771393`，11 币）不得缺席 |
| `trade_records` | `status=closed`、`quantity=11.0`、`pnl=0.014342125`、`fees=0.004974935`、`exit_reason=ghost_close`、`filled_price=0.10681`、`close_time=14:08:11.818926` | 终态 `quantity` 应为累计已平 52；`pnl` 为权威三腿净额；`fees`=开仓费+全部平仓费；`exit_reason` 来自权威证据；不得保留半程累计值冒充终态 |
| `trades` | `quantity=52.0`、`pnl_usdt=0.013466866`、`fees=0.002785715`、`exit_reason=stop_loss`、`exit_price=0.10688`、`exit_time=14:07:04.671640` | 与权威 fills/bills、终态快照和 records 同源一致；当前由非权威估算闭仓写入，不能作为最终真相 |
| `ledger_quarantine` | `id=2`、`quarantine_key=ghost:4214046094093168641:journal_snapshot_missing`、`reason=journal_snapshot_missing`、`claim_key=''`、`resolved=0`；`id=1` 为历史已解决项（resolved=1） | 只允许在证据完整、候选对平后按白名单恢复并保留 resolution/evidence 引用；不得删除隔离或只改 resolved 标志 |
| 内存快照 | 事件后 `_open_positions[ARB]` 已删除；当前无持久化终态快照可按 record id 取回 | 全平前持久化终态快照；重启、同 symbol 再开仓后仍可按 id 读取且不被覆盖 |

> 注：`trade_records` 的 `quantity=11` 是最后一段剩余量口径；前两条 ledger 已平 41 币、41+11=52 与 `trades.quantity=52` 对上，这正证明“终态记录/快照缺失 + 最后出口缺账”是同一事故链，而不是可把 11 当最终平仓量的正常状态。`trades` 当前数值来自估算路径，**不能据此反推或写入最后一条权威金额**。

### 1.2 事故时间线与代码事实

- 14:06:59–14:07:02 动态初始止损下市价减仓单 `4214101882899771393`（sell 1.1 张，对应 11 币）成交；`orders.db` 记 `filled`/11.0。
- 14:07:03 交易所持仓查询为空，`position_manager` 清除本地记录；14:07:04.675 `TradeJournal._reduce_position` 记 `Position fully closed ... gross: 0.0008, fee: 0.0006, net PnL: -0.0009 ... reason: stop_loss`。这是非权威估算闭仓，并把 `_open_positions[ARB]` 删除（`data/trade_journal.py:1277`）。
- 14:07:09.187 order_tracking 的 `filled` 分支才处理同一订单，日志显示 “no matching position from get_positions()… initializing stop state with fallback quantity”；`_order_fill_via_ledger`（`execution/order_executor/_order_tracking.py:119-154`）没有为 `4214101882899771393` 留下 ledger claim。
- 14:07:19 / 14:07:40 / 14:08:00 ghost 账单轮询命中后调用 `apply_ghost_bills_with_ledger`；函数只取 `journal._open_positions[symbol]`（`data/ghost_bill_ledger.py:306`），此时为 `None`，故每次返回 `journal_snapshot_missing` 且“no amounts written”（同文件 321–322）。隔离 `id=2` 由此产生，金额未入账。
- 后来 ghost 兜底把 `trade_records` 改成 `closed/ghost_close`，但保留旧 `quantity=11`、旧两腿累计 pnl/fees；`trades` 已是带估算最后腿的 52 币聚合行。两表与权威 ledger 分裂，今日净 PnL/胜率因此不可当最终审计口径。

### 1.3 现有实现的四类缺口（立项要覆盖的“完整”）

1. **终态快照缺口**：`_reduce_position` 在对平后直接 `del self._open_positions[symbol]`；没有持久化 `closed_quantity / realized_pnl / entry_fee / exit_fees / avg_cost / exit_price / exit_reason / record_id` 的不可变终态记录。`ghost_bill_ledger` 只能读内存且按 symbol 取，重启/换生命周期都会丢。r240 草案只同步 records，不保存快照，不能供 ghost 校验、不能重启恢复、不能审计。
2. **权威成交缺腿缺口**：当前“权威账本”实际覆盖的入口分散在 conditional algo、order_tracking 全成交分支；最后一条动态止损由普通估算闭仓先删快照，没有进入 ledger。并且对同一订单多笔 fill 没有完整性对账；`claim` 对 `symbol+ord_id` 的“任一状态/任一 key 即重复”会把同单的不同 fill 当成重复（`data/fill_ledger.py:204-213`；ghost group 同逻辑 257–263）。当前没有按订单/生命周期核对“交易所累计成交 vs 已认领成交”的缺腿检测器。
3. **重复重放缺口**：`FillLedgerRuntime.recover_all` 对带 `group_id` 的中间态只在创建 60s 后隔离 `orphan_ghost_group_after_crash`，不验证/续跑已落盘的组级计划（`data/fill_ledger_runtime.py:121-156`）；ghost 组只有 primary 有 `ledger_trade_links` 的 before/expect，其余成员无组级计划。`apply_ghost_bills_with_ledger` 每次随机生成新 group_id，重复进入时可能因 pending/quarantined 而阻断，无法证明崩溃前后恰好一次。quarantine 行永不自动恢复，也缺少显式恢复 case。现有 r228 测试覆盖了部分顺序重放，但没有覆盖组级多步崩溃、同单多 fill、隔离后恢复和恢复后再次重放。
4. **隔离恢复缺口**：`ledger_quarantine id=2` 的 `claim_key` 为空，事故链中没有任何权威 claim 可续跑；仅把 r240 `if authoritative_fill or remaining_qty <= 0` 放上会让非权威估算写进 records（可能掩盖缺账、把不完整当终态）。恢复需要独立于普通自动重放的白名单 case：补齐权威最后腿、重建终态快照、重算生命周期三账、解释/关闭隔离，然后才允许迁移和上线。

### 1.4 本次只读边界

- 本次无代码、配置、数据金额、隔离状态、密钥或代理变更；未调用私有下单/撤单/划转接口；未执行 `stop.py`/`start.py`，未重启交易栈。
- 运行状态仍为 r243 引擎（pid `6940`，boot `501ff34`）；当前 XRP 多仓与两张交易所保护单由既有运行栈管理，本专项不触碰。
- 只读查询使用 SQLite URI `mode=ro`；基线记录只保存在 `docs/ops/` 和日报/台账，不写回 `data/`。

## 2. 目标、非目标与账本不变量

### 2.1 目标（Definition of Done）

- 新增/演进一个**事件事实源 → 幂等账本 → 两个投影表**的最小闭环，覆盖开仓费、部分平仓、algo TP/SL、order_tracking 最终段、ghost 外部平仓及崩溃恢复。
- ARB 事故回放（以及其通用化的多腿/多 fill 回放）在临时库中：ledger 3 条出口腿（或经证明等价的聚合事实）合计 qty=52；`trades.quantity=52`、`pnl_usdt`/`fees` 与 `trade_records.pnl`/`fees`/已平数量逐项一致；`trade_records.status=closed`；`ledger_quarantine` 中该 case 有处置记录且 `resolved=1`；再重复应用同一输入 10 次与重启后无任何金额变化。
- 生产候选库恢复前可重复干跑（第二次运行零 diff），生产上线后新发生的自然成交能按同口径闭环，且有可自动验证的后续监控。

### 2.2 非目标（防止专项失控）

- 不研究量能/焦点轮换/风险阈值/策略收益优化；不改 `single_position`、EV、成本门、风控阈值、杠杆、策略参数、代理或密钥。
- 不做全量历史 365 笔 trade 的重新结算；仅处置有明确权威证据且经评审的账本异常（本专项至少 ARB `ledger_quarantine id=2`）；其余历史数据保持不动。
- 不自动恢复任意 quarantined 行；不删除任何 ledger/quarantine 审计行；不以“把状态改成 resolved”代替证据对账。
- 不替换现有 SQLite/Redis 架构，不改公开 API/看板字段；只在必要处加 additive schema 和窄钩子。

### 2.3 账本不变量（所有实现和测试必须保持）

- **I1 权威优先**：OKX 原始 fills/bills（含成交/费用/时间/数量）是财务真相；`TradeJournal` 的估算、`orders.db` 的本地记录只用于定位候选/校验进度，不能证明金额正确。
- **I2 一笔经济成交只计一次**：同一个交易所 fill 或同组账单，在 ledger、`trades`、`trade_records` 各只产生一次增量；重复入口/并发/重启是幂等 no-op，不是再次写。
- **I3 不漏腿**：一个生命周期的权威成交应可枚举并与交易所累计成交对平；同 ordId 下不同 fill 不得被 “duplicate ordId” 吞掉；缺失时进入可跟踪的 pending/quarantine，不允许静默跳过。
- **I4 投影同源**：全平终态 `trades.quantity == trade_records.quantity == sum(已应用平仓事实的 closed coin qty)`；`trades.pnl_usdt == trade_records.pnl == 全生命周期权威净额`；`trades.fees == sum(平仓 fee)`，`trade_records.fees == entry_fee + sum(平仓 fee)`；`entry_fee` 只计一次。
- **I5 快照持久且只对应当前生命周期**：终态快照在内存删除前落库，按稳定 `record_id/trade_id` 键读取；新开同 symbol 不得复用老快照，旧快照不得被新生命周期覆盖。
- **I6 状态可证**：每次状态推进（尤其涉及 Journal/DB 副作用）都有持久化的 before/expected 或组级计划；崩溃后的恢复只能依据 DB 实际状态证明“已应用/未应用/歧义”，不得猜。
- **I7 隔离 fail-closed**：无法证明的输入只告警和隔离，绝不改任何金融金额；隔离必须记录 case/原因/证据，显式恢复后才能离开隔离。
- **I8 可回滚可审计**：恢复是备份 `quick_check` 后的白名单事务/可逆补丁，保留前后哈希、行级 diff、唯一 case id；任何门禁失败可恢复原库并让隔离保持未解决。

## 3. 工作包（W1–W5，按依赖顺序）

### W1　终态快照（P0 基础；先做）

**问题/落点**：`data/trade_journal.py` 的 `_reduce_position` 全平分支（1277 附近）及 `_try_close_from_trade_records`、`mark_position_closed` 等所有删除/关闭路径。当前 `ghost_bill_ledger.apply_ghost_bills_with_ledger` 只依赖内存 `_open_positions`。

**设计**：

1. 新增独立存储/纯函数模块（新文件优先，避免继续膨胀 `trade_journal.py`），提供 `save_lifecycle_snapshot(conn/record, snapshot, revision)`、`load_terminal_snapshot(record_id)`、`verify_terminal_snapshot(...)`。可新建 additive 表 `trade_lifecycle_snapshots`（record/trade id 主键，保存 schema_version、symbol、strategy、direction、opened_at、terminal_at、closed_quantity、remaining_quantity=0、avg_cost、last_exit_price、last_exit_reason、entry_fee、exit_fees、realized_pnl、leverage、revision、payload_json、snapshot_hash、created_at/updated_at）。不修改原表列语义。
2. 全平路径顺序改为：计算完聚合 snapshot → **先持久化终态快照**（含 closed_quantity=52、剩余 0、总 exit fees、realized net、entry fee、cause、exit last price、record id/side/strategy）→ 再写 projection / 释放资金 / 删除内存。内存删除只走一个 helper，禁止散落 `del _open_positions[symbol]`；若快照持久化失败，保留内存终态副本并落“快照缺失”可恢复标记，绝不让 ghost 靠猜继续写金额。
3. 快照读取优先级：按 `record_id` 读持久化终态（不能按 symbol 猜）→ 仅当内存快照的 lifecycle id 相同才用内存；两者冲突/缺失一律隔离。`ghost_bill_ledger` 改用 `snapshot_store` 接口并兼容既有内存单测。记录已 closed 且 snapshot 为终态时，若账单已全部覆盖，只做零增量收口，不得再调 `record_external_close` 二次减仓；有未入账权威腿则按 W2/W3 的幂等计划补差。
4. 无快照的旧 closed 记录不被新逻辑自动补金额；它们是 W4 白名单恢复输入。

**任务/文件（建议）**：新 `data/ledger_snapshots.py`（或同等新模块）+ `trade_journal`/`ghost_bill_ledger`/`fill_ledger_runtime` 窄接线；新单测文件。

**验收/测试**：

- 非权威估算全平也会留下与 journal 一致的终态快照；删除内存、浅拷贝/重建 Journal、重启新实例后仍可按 record id 读回。
- 全平后立即重启（不运行内存载入）→ ghost 再收到同一已覆盖账单 → 零增量、不隔离、不重复写 records。
- 全平后另一 symbol 记录或同 symbol 新生命周期开启 → 旧 record_id 的终态快照不变，新记录不继承旧 closed_quantity/pnl/fees。
- 每个全平入口（`_reduce_position`、`_try_close_from_trade_records`、`record_external_close`、`mark_position_closed` 等）都有快照持久化契约测试；若存在非全平清理路径，列出语义并测试不误把 open/partial 快照标 terminal。
- 浮点 dust（r230 的 8.88e-16 场景）仍按 tolerance 归一为全平，且终态快照 qty 不残留科学计数尾数污染。

### W2　权威成交完整性（修“缺腿”根因）

**问题/落点**：动态止损最后腿 `4214101882899771393` 没有 ledger 行；现有路径 `core/conditional_order_manager._persist_algo_fill_via_ledger`、`execution/order_executor/_order_tracking._order_fill_via_ledger`、`data/fill_ledger.py` 的 key/去重、ghost bills 分类逻辑。

**设计**：

1. 定义统一的权威成交事实模型：至少包含 `symbol, ord_id, exchange_trade_id, bill_id(如有), fill_time_ms, fill_sz(contracts), coin_qty, fill_px, gross_pnl, fee, fee_ccy, source, lifecycle_record_id, role(open/close), raw_payload, observed_at`。新增/演进 ledger key：优先稳定 `exchange_trade_id` 或 `bill_id`；无可信 id 时用 `symbol + ord_id + fill_time + fill_sz + fill_px + fee` 的稳定复合键；**不得仅按** `symbol+ord_id` 判重复而吞掉同单的第二/第三笔 fill。
2. 统一入口/意图：所有可能产生 Journal 平仓副作用的路径（条件单 algo、普通/动态止损 order_tracking、ghost 账单）先走同一 claim/gateway；不再让 `TradeJournal.record_fill` 的估算平仓路径越过 ledger 改终态。直接 `record_fill` 仅保留给显式 legacy 单测/禁用 ledger 的受控路径，并加运行期审计原因。
3. 处理聚合与明细的关系：order_tracking 常拿订单级 `accFillSz/avgPx/fee/pnl`（聚合），ghost/fills API 拿单笔明细。一个订单不能把“聚合事实 + 明细事实”相加；需要显式 cover/equivalence 映射：聚合行记录覆盖哪些明细/总量，明细行只作为组成；只有对平（qty、fee、gross 在容差内）才允许把 aggregate 标为 covered 或把 detail 挂到同一计划。不能对平的混合来源保持 pending/quarantine，不猜差额。
4. 增加**成交完整性对账器**（新只读/可恢复模块，周期与启动/终态后触发）：对近期引擎订单（以及 lifecycle）从 OKX `get_fills`/账单明细获取权威事实，按生命周期汇总：交易所成交币数 vs ledger 已覆盖币数 vs trades/records 已记数量；同时核 fees/gross。发现缺腿 → 走同一 claim/gateway 补账；有歧义 → quarantine case（带 ordId、预期/实际覆盖量、原始证据）。满足一次后重复扫描只读/幂等 no-op。
5. 入仓费：把开仓 fill 的费用/币数也纳入生命周期完整性审计（可只作证据/校验，不必把已有建仓路径全部改为 outbox）；确保 `entry_fee` 只计一次并能在终态快照中复算。至少趋势仓位以开仓订单实际 fee 为准，不靠回退估算补差。

**验收/测试**：

- 回放事故：entry 52 + exit 21/20/11 → ledger 覆盖全部出口币数 52（可三行或证明等价的聚合+链接），缺少的 11 币 ord `4214101882899771393` 被权威事实补上；`sum(出口 gross)-sum(出口 fee)` 与权威账单对上，records/trades 同源。
- 同 ordId 两笔不同 `tradeId/fillTime/billId` 的 fill 都保留且各计一次；相同 fill 同源重复 10 次/并发 8 次只计一次；相同 ordId 不同 tradeId 不被误去重。
- 聚合 order_tracking 后 ghost 明细到达：不重复加；只有未覆盖的明细才以差额进入计划；聚合与明细不能对平时 quarantine，金额零变化。
- `orders.db` 显示 filled 但 ledger 未覆盖 → 完整性扫描产生明确缺失 case 并（有快照/可证明时）自动补；`orders.db` 缺失而 OKX fills 存在也可发现；OKX 查询失败不误补零、不把估算当权威。
- 入口审计：事故时间线（14:07:04 估算闭仓 → 14:07:09 晚到 order_tracking → ghost 隔离）在新逻辑下最终只形成一个幂等生命周期，无第二次减仓；14:07:04 之前 ledger/快照先落，或原路径被 fail-closed 隔离而不是先写估算终态。

### W3　幂等重放与状态机（不多记、不漏记、可中断）

**问题/落点**：`data/fill_ledger.py`、`data/fill_ledger_runtime.py:recover_all/_apply_new_fill/_finish_records`、`data/ghost_bill_ledger.py:_apply_delta_group/_zero_increment_close/classify_matched_bills`；group_id 每次随机、组级无计划、仅进程 asyncio.Lock。

**设计**：

1. 明确并文档化状态机：`pending(已认领未应用)` → `journal_applied(Journal/trades 已提交)` → `records_synced(records 已验证且 outbox 完成)`；异常分支 `quarantined(case_id)` 不是普通失败重试，而是显式恢复入口。任何终态转换用 SQLite `BEGIN IMMEDIATE` 条件更新/CAS revision；重复调用返回当前状态并 no-op，不能把已 `records_synced` 的行重新降级。预留合法迁移：重复的 pending→pending 重试不重复副作用；journal_applied 只能补齐 records 再终态。
2. 组级计划：ghost delta 在产生任何 Journal 副作用前，用一个**确定性/持久化的 group plan**保存组 id、组内每个 claim_key、组总 delta(qty/gross/fee/pnl)、目标 record_id、before/expected（包含两个投影字段和 revision）。所有成员行关联同一 plan。恢复时先读取 DB 实际状态：等于 expected → 完成 records/状态，不再写；等于 before → 重试一次；其他 → 只隔离并保留证据。不再“60s 后一律 orphan quarantine”，也不允许半组 journal 已加但组计划找不到。
3. 幂等去重口径：claim 层按 W2 的权威事实 identity；组内重复列/重复 ordId 仅在是同一经济事实时合并，不是同一事实则拒绝为“组内歧义”；按 `_duplicate_of`/覆盖映射判断，绝不再把历史任意同 ordId 行当重复。为已存在的旧 ledger 行提供兼容读取/升级策略，不重写旧金额。
4. 并发/租约：同一 key/plan 在进程内锁之外，增加 DB 级 claim/lease（含 owner、到期时间、attempts），防多 worker/重启同时 resume；重试用退避/上限并保留 last_error。`recover_all` 要幂等处理 open 状态、可在启动/周期无限次运行。
5. quarantine case：新增显式 `case_id`/resolution 元数据（可由新表或 additive 列，例如 `resolved_at, resolution_code, resolution_ref, resolved_by, evidence_json`）；普通自动重放绝不把 quarantined 自动变 resolved。只允许显式白名单恢复器在证据/候选验证后关闭，并写入前后哈希。

**验收/测试（矩阵至少）**：

- 同一 key 顺序/并发 N 次 `resume` → ledger 一行、Journal/trades/records 增量恰一次；并发 8 个任务也同样。
- 故障注入在每一步之间：claim 已提交但 journal 未动、trades 已落 records 未落、journal 已落 link 仍 applying、组内部分成员已标 journal_applied、records 已写但状态未 finalize、进程被 kill 后重启。每例都要：最终各投影一致、无重复/无缺腿、可自动恢复或明确 quarantine 零金额。
- ghost 混合组（旧已入账 + 新未入账）：只加新差额一次；同一混合组重放 10 次/重启后第二次起零 delta；不全组重复记账。
- 旧行兼容：现有 8 条 records_synced XRP/ARB ledger 行及 2 条 links 不被迁移改金额；新逻辑读取兼容。
- `recover_all` 多次执行后 `pending+journal_applied` 收敛为 0；quarantine 未处理者保持 unresolved。

### W4　ARB 隔离恢复（只对证据完整的历史 case；在 W1–W3 稳定后）

**现状**：`ledger_quarantine id=2` 仍未解决；当前 records/trades/ledger 三方不一致如上。不可直接把 id2 的 resolved 置 1，不可只运行 r240 records 同步，也不可把 `trades` 的估算值当权威。

**恢复步骤（先在候选副本，生产只在 W5 维护门内执行）**：

1. **冻结与备份**：保存当前 `data/trading.db`（含 WAL 状态一致性）及 `orders.db` 的备份，记录 sha256、行数/schema、`quick_check`、隔离 id2 快照；确认恢复期间没有引擎写入（或只对停栈后的数据库副本操作）。
2. **收集外部真相**：只读拉取 OKX fills/bills（至少 ord 入仓 `4214046094093168641`、出口 `4214050069555165137`、`4214057955651989505`、`4214101882899771393`；以交易所实际返回的 tradeId/billId/fillPx/fillSz/fee/feeCcy/fillPnl/fillTime 为准），将原始响应脱敏后固化为证据文件（不含 key/token）。校验 ctVal 换算、fee 方向、tradeId 唯一性、是否还有同一生命周期其他 fill/账单。若缺失/失败：保持 unresolved，不做金额修复。
3. **生成恢复计划（dry-run）**：以交易所三条出口腿建立完整生命周期账本事实；在临时副本上构造终态快照（closed_quantity=52、剩余 0、entry_fee=入场权威费、exit_fees=三腿之和、realized_pnl=三腿净额总和、exit_reason/exit_price/exit_time 取权威最后腿）及幂等补账计划，输出每张受影响表的 before/after、差额、证据引用、预期哈希。**禁止**把缺少的第三腿金额直接从 `trades` 差或旧估算抄入；候选金额未从 OKX 获得时流程必须停在这里。
4. **候选验证**：在副本执行“补齐最后腿 → 应用/验证幂等状态 → 更新 records/trades 终态 → 写 resolution 元数据 → 隔离 resolved=1”的可重放程序；断言：ledger 3 条出口事实（或明确等价的聚合）qty 合计 52、net/fee 逐项对平；records quantity=52、status=closed、pnl/fees 与 trades/ledger 同源；其他表/其他行按行哈希不变；`PRAGMA integrity_check`；第二次干跑零 diff。恢复脚本必须先校验 expected current state 再改，任一前提变化即 refuse。
5. **白名单应用**：生产只允许一个针对该 record/claim/case 的显式脚本（带 `--apply` 与备份参数）在单一 SQLite 事务中执行；仅更新该生命周期的 snapshot/trades/trade_records/ledger/link 及 `ledger_quarantine` 白名单行，写恢复审计记录（操作者/时间/脚本哈希/证据哈希/before-after）。不改其他历史 ARB 行、其他表、策略/配置。应用后独立只读 verifier 验证；失败则用事务回滚/备份恢复，保持隔离 unresolved 并告警。
6. **关闭条件**：id2 `resolved=1` 且有 `resolution_code/resolution_ref/resolved_at`（若暂不加列，至少在独立审计表/证据中可一一追溯，不可单靠自由文本 detail）；无未解释的 pending/journal_applied；最终账本审计通过后方可进入 W5。

**W4 验收测试**：

- 在临时副本上复现当前事故态 → 运行恢复（使用测试固化的权威 fixtures）→ 三表/终态快照/ledger 对平 → 再次运行零变化 → 隔离 resolved 且证据可追溯。
- 前提被篡改（record pnl、trades 值、ledger 行、隔离状态、orders 证据任一不一致）时恢复脚本拒绝执行；缺少最后腿权威证据时拒绝并保持 unresolved。
- 幂等/并发/中断：恢复到任意一步后终止，重启 verifier 可判定进度并安全继续或回滚；不能重复追加 21/20/11 任何一条。
- 回滚演练：验证备份恢复后的镜像与恢复前一致，隔离仍 unresolved，后续可重试。

### W5　恢复后上线与观察（所有门禁的最终闸门）

**上线前必须先全部满足**：

- [ ] W1–W4 的代码/测试/文档已分别评审提交；无未提交改动、无临时开关默认打开、无 r240 半成品混入。
- [ ] `py_compile`/定向回归通过；新增回归覆盖第 5 节矩阵；全量回归零新增失败（以本轮实际基线为准，不把已知 r85 等既有失败当新增绿）。
- [ ] 复杂度冻结、架构指标、blocking REST、order mutation audit、dependency/init residue 等既有门禁通过，或对新增复杂度的 `--update` 有明确留痕理由；测试运行不触碰 `data/` 运行状态（既有已知污染项除外，需如实记录）。
- [ ] W4 候选恢复已干跑通过且第二次零 diff；生产备份+hash+integrity 已固化；恢复脚本仅白名单该生命周期。
- [ ] 运行栈现状已重新只读取证（当前可能已有新的自然成交/平仓/隔离）；若存在新的未解决隔离或持仓保护异常，暂停上线，先按本专项原则评估，不盲目恢复旧计划。
- [ ] 维护窗口：先只读 pre-probe（health、positions、pending、conditional、ledger stats、open trade_records）→ 备份 → stop.py 优雅停栈（确认本项目进程/端口退出）→ 应用迁移+恢复 → 独立 verifier → 启动/加载 r245+ → 验证 boot 指纹/tree_clean/health/heartbeat/risk fresh/仓位保护未丢。
- [ ] 加载后观察窗（至少 30 分钟，沿用前轮观察习惯；含启动、风控快照就绪、无新 quarantine/异常自锁）：ledger status 分布、未解决隔离、outbox 重放循环、订单/成交对平；若有新自然 fill，逐腿核对 ledger、trades、trade_records、交易所 fills/bills 一致；`recover_all` 多轮零增量。若出现新账本异常自动回退到加载前代码+DB 备份并告警，不以“先上线再观察补”的方式继续。

**上线动作边界**：本次立项/文档轮不执行上述任一装载、恢复、重启动作；只有 W1–W4 全部实现和验证后，才允许进入 W5 的维护窗口。

## 4. 建议模块/文件落点（供评审，不限定实现细节）

- 新：`data/ledger_snapshots.py`（终态/生命周期快照存储与校验；纯 DB/纯函数为主）；必要时新 `kernel/fill_fact_canonicalizer.py` 或 `data/fill_reconcile.py` 做权威事实归一/完整性扫描。
- 改窄钩子：`data/trade_journal.py`（全平前保存快照与统一删除 helper、权威/非权威终态口径）；`data/ghost_bill_ledger.py`（读终态快照、组级计划、零增量/补差逻辑）；`data/fill_ledger.py`（事实 identity、CAS/状态、case 元数据、组计划 schema）；`data/fill_ledger_runtime.py`（重放/恢复状态机）；`execution/order_executor/_order_tracking.py`、`core/conditional_order_manager.py`（统一 claim 入口和 / 或完整性触发点）。
- 新：`scripts/ops/r245_ledger_recovery_audit.py` / `..._recover_arb_4214046094093168641.py`（只读审计与白名单恢复；默认 dry-run，`--apply` 需显式参数/备份/expected-state CAS）；临时验证脚本不写生产。
- 新测试：`tests/unit/test_r245_terminal_snapshot.py`、`test_r245_authoritative_fill_completeness.py`、`test_r245_replay_idempotency.py`、`test_r245_arb_recovery_candidate.py` 等（文件可按最终命名拆）。

## 5. 测试与故障注入矩阵（最低覆盖）

| 维度 | 必测用例（每项至少一个可重复自动测试） |
|---|---|
| 终态快照 | 全平保存；重启可读；同 symbol 新生命周期隔离；旧 closed 无快照 fail-closed；dust=0 全平；快照字段与权威终态一致；删除内存后 ghost 只做零增量 |
| 权威事实/缺腿 | 事故三腿回放；同 ordId 多笔不同 fill；聚合 vs 明细等价/不等价；order_tracking 晚到；orders.db 与 OKX fills 不一致（以 OKX 权威）；查询失败不补零；entry fee/fill 审计 |
| 重放/状态机 | 同一输入 10 次、并发 8；每个提交边界 kill/restart；transient exception before/after commit；records 缺失补齐；group 混合/部分；重复 quarantine/resolved 重放；CAS 冲突；旧行迁移兼容 |
| 隔离恢复 | 当前 ARB 冻结态 fixtures；合法恢复；缺证据拒绝；expected state 改变拒绝；第二次零 diff；中途崩溃重启；失败回滚；隔离不自动消失；恢复后重放零增量 |
| 上线观察 | 启动后 outbox/quarantine 零异常；新自然成交（至少一个部分 TP 或全平）三账与 OKX fills/bills 一致；30 分钟健康/保护未变；回退流程可演练 |

所有金额断言需使用容差（尤其 float dust 与 fee 方向），但**不允许用容差放宽去掩盖真实缺腿/少计**；数量以交易所 ctVal 换算后校验，费用/净额以原始 bill/fill 币种归一后校验。

## 6. 实施顺序、批次与独立回滚点

| 批次 | 内容 | 前置 | 退出产物 |
|---|---|---|---|
| W0（本次） | 立项书、只读基线、日报/台账 | 无 | 本文件、`_r245_ledger_complete_baseline.out`、台账/日报条目；无代码/金额/重启变更 |
| W1 | 终态快照模块 + 全平路径接线 + 快照/重启测试 | 评审通过 | 独立提交、红→绿证据、定向/门禁记录；不装载 |
| W2 | 权威事实 identity/统一 claim + 完整性对账 + 回归 | W1（快照+claim 边界定稿） | 事故回放 3 腿/52 币通过；仍不写生产 |
| W3 | 组计划/CAS/状态机/quarantine case + 故障注入 | W1/W2 | 重复/并发/崩溃矩阵全过；旧 8 行兼容 |
| W4 | ARB 白名单恢复脚本 + 候选副本干跑/回滚演练 | W1–W3、OKX 权威证据已固化 | `recovery_candidate` 对平证据；生产仍未改 |
| W5 | 恢复验收后上线/观察 | W1–W4 全绿、W5 清单全绿 | 加载验收/观察报告；失败自动回退 |

每批独立提交、独立证据、独立回滚点；不在一次提交里混入策略/配置/无关数据修复。若 W2 事实模型导致范围膨胀，可拆 W2a（identity/入口）与 W2b（完整性 sweeper），但**缺腿未闭环前不得宣称完整账本修复完成**。

## 7. 风险与应对

- **热路径回归/延迟**：统一 claim/快照会增加 DB 写；用窄钩子、事务短、避免持锁跨 await/REST、只在相关成交/全平触发；压测与全量回归门禁。失败方向宁可保守隔离，不得吞真实成交。
- **过度去重导致缺腿**：移除 `ordId` 唯一判重后要同时保留跨来源等价覆盖，防 aggregate+detail 双计；用真实 ARB/XRP fixtures、同单多 fill 与混合组用例双向约束。
- **错误恢复造成二次记账/掩盖金额**：恢复脚本必须有 expected-state CAS、备份、单事务白名单、dry-run、零 diff、回滚演练；未拿到最后腿官方证据时保持 unresolved，禁止用 `trades` 估算补差。
- **运行中新增事件改变基线**：上线前重新快照/审计；W4 计划绑定具体 row hashes/revision，基线变化即重新生成计划，不照搬旧脚本数据。
- **把文档完成误当修复完成**：本文件状态明确“已立项待开工”；日报/最终汇报继续标注账本不完整，直到 W1–W4+W5 的独立验收证据出现。

## 8. 本次交付与下一步

本次（r245/docs-only）交付：

- 本立项书（目标、四域覆盖、设计约束、验收、排期、上线/回滚门禁）。
- 只读基线证据 `docs/ops/_r245_ledger_complete_baseline.out`（数据库时间点、三方账数值、ledger 行/隔离状态）。
- 当日日报与运维台账条目；代码/配置/生产 DB/运行进程均未改动。

下一步按排期直接从 W1 开工（不等待额外口头确认，但不越过各批门禁）：先写终态快照的失败红测与存储契约，再按 W1→W2→W3→W4 独立提交；在 W4 候选恢复/W5 门禁全部通过之前，任何“账本修复完成/已上线”的表述均不成立，运行口径的净收益/胜率仍按“账本不完整”展示。
