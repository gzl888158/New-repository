# r135 · B4 风控与对账 / 资金架构（D1 单一 Equity Ledger）设计

> 状态：**方案批（不动风控/资金行为）**。本批仅落地两个只读脚本＋红证＋体检证据；E1–E5 全部为设计，落地须另行签字。
> 基线：r133（bd67727 + 0101a92）HEAD；数据快照 2026-12-08 16:38–16:45（引擎/看板在跑，只读采集）。

## §1 只读体检

### 1.1 当前权益口径快照（`scripts/ops/equity_caliber_audit.py` 实跑）

| 来源 | 字段 | 值 |
|---|---|---:|
| risk_status | current_equity | 21.9721 |
| risk_status | engine_equity | 21.1864 |
| risk_status | peak_equity | **759.3470** |
| risk_status | effective_peak | 21.3298 |
| risk_status | engine_peak_equity | **461.2169** |
| risk_status | initial_capital | 21.5341 |
| equity_monitor | peak_equity | 22.0581 |
| equity_monitor | last_known_equity | 21.9721 |
| agi perception | equity | 21.9721 |
| agi equity_status | peak_equity | 22.0581 |
| account_history | max | 909.4970 @ 2026-12-06 22:37:14.96（提现前 ~6s） |
| account_history | latest | 21.9721 @ 2026-12-08 14:57:38 |

账户口径当前权益 4 源一致（21.9721）；`engine_equity` 21.1864 是按设计的外部流排除基准（−0.79 累计），**不参与**当前一致性判定。审计实跑 2 条 finding：`stale_peak_blocks_resume`（critical，见 1.2）＋`pause_time_missing`（warning，见 1.3），exit=1。

### 1.2 峰值族四分母与重启死螺旋（核心缺口）

「回撤」在同一进程里有四个分母并存：`peak_equity`（账户历史 MAX，759.35）、`effective_peak`（档位风控，21.33）、`engine_peak_equity`（r117 引擎连续段，461.22）、`initial_capital`（21.53）。`external_pnl_exclusion` 开启时引擎模式回撤用 `_engine_peak_equity`：

- `_initialize_equity` 仅在启动回撤 ≥ tier2 时把 `_effective_peak` 重锚为当前权益，但 `_engine_peak_equity` 从 `risk_status.json` 原样恢复（461.22）→ 引擎回撤 ≈95.4% → **每次 boot 重新触发 max_drawdown 暂停**，直到走签字的 peak_repair（提议值 ≈ max(current, initial) = 21.95；flow-adjusted 备选 244.52，见 `_r132_flow_peak_reconcile.md`）。
- 现状：引擎/看板处于暂停（owner=`engine:other_reason`，reason="Max drawdown exceeded"，`pause_time=null`），resume 收据 `rejected:pause_not_operator_resumable`。**重启即复现死螺旋**——这是 B4 最高优先缺口。
- `account_history.max` 909.50 是 12-06 22:37:14.96 提现前残留（22:37:20 提现 −150+），RiskManager 峰值取自该表 MAX；历史时间戳存在 space/ISO-T 混用（近 5 万行已统一 space，更早行混用，时间窗查询须归一）。

### 1.3 暂停/恢复拆权现状

`utils/pause_ownership.py` 已是封闭词表：4 owner（engine:equity_baseline / operator:intervention / engine:other_reason / unknown:no_reason），5 种 resume 收据（applied:intervention_claim / applied:equity_self_lock / rejected:not_paused / rejected:baseline_unavailable / rejected:pause_not_operator_resumable），5 种 claim 收据。缺口：

- **无 risk:drawdown 专属 owner**：回撤/小时亏损暂停落 `engine:other_reason`，无法按原因分权，也无法区分「可签字解除」与「纯操作性恢复」。
- **pause_time 断账**：`_handle_max_drawdown`/`_handle_hourly_loss` 不写 `_pause_time`（daily/weekly 写）；`_pause_time` 无行为消费方（仅导出）→ 纯账本问题，可无风险补齐。
- **#523 paused_strategies 与引擎实态不一致**：目前无对账出口（建议 alert-only 核对，不自动动作）。

### 1.4 nano 档分层预算（#524 专一模式旁路）

`focused_allocation.enabled=true`，`nano_equity_threshold=500`，`focus_strategy=spot_grid`（注释写 auto，**config 漂移**）。旁路链（均为现存行为，本批不动）：

1. `orchestration/scheduler/_risk_monitor.py:160–165`：`is_focused_mode()` 时静默覆盖 `dynamic_allocation` 为 `get_strategy_allocation`（聚焦=1.0，其余=0.0）——无决策日志、无优先级声明。
2. `core/capital_adaptive_allocator.py`：`evaluate_open` 硬门（single_position；symbol/strategy_not_focused；spot_grid `capital_focus_strategy_not_focused` 拒 472 次）。
3. 独立 BTC 高价门（services/signal_processor.py，`high_value_symbol_low_equity`，阈值 `trading.high_value_equity_threshold`=2000，ema_trend 拒 10,197 次）——与 nano 档无关的第三层预算。
4. signal_flow 累计（重放起点 12-06 23:15）：signal_rejected 61,408；by_layer 尝试计数 capital_allocation 7,611 / regime_gate 14,423 / risk_gate 15,090 / signal_processor 12,875 / strategy_filter 289,334。

**#524 权益跳变已闭环**：AGI 611.51(12-06 23:31)→18.67(12-08 11:25) 全由 r132/r133 已归因外流解释：611.51 −150.15(#18 提现) −440.05(#17→#18 缺口；账单归因 −456.75 +16.70 residual) ≈21.3，+0.80 入金 → 22.06。不存在隐匿资金流。

### 1.5 预算引擎现状

`risk/risk_budget_engine.py`（2,018 行）已在 `_config_builder.py:706` 初始化，但 sizing 路径的消费点未见（倾向 observability-only）——B4 实施阶段第一步须先确认（`grep RiskBudgetEngine` 全仓消费面），避免双预算源。

## §2 设计（E1–E5，均含验收指标；本批不实施）

### E1 单一 Equity Ledger（一源出所有分母）

- 新文件 `data/equity_ledger.json`（schema `equity_ledger.v1`）：`{ts, revision, account_equity, engine_equity, peaks{account, effective, engine}, initial_capital, drawdowns{account, engine}, tiers, writers, basis}`。
- 写方唯一：RiskManager 导出路径扩展为原子写（tmp+rename），其余组件（EquityMonitor/AGI/dashboard/审计脚本）全部改为**读快照**；迁移期 W1–W2 双写（旧文件保留），W3 读切换，W4 退役旧字段（兼容读保留）。
- `equity_caliber_audit.py` 升级为落地后监控：直接读 ledger 校验各读者缓存漂移。
- 验收指标：① `current_equity_divergence` critical=0 连续 72h；② ledger 写入 p99 间隔 ≤5s、原子写 0 撕裂读；③ 全部读者切换后旧源只写不读（grep 证据）；④ 审计脚本 exit 0 于一致快照。

### E2 暂停/恢复拆权

- 词表扩展：新增 owner `engine:risk_drawdown`（含子码 max_drawdown/hourly_loss/daily/weekly）与 `engine:risk_*` claim 收据；resume 策略明确：风险类暂停只能经 ①operator 签字 peak_repair/风险重置文件 或 ②`operator:intervention` 强恢复（留收据），self-lock 路径不适用于风险类。
- `_handle_max_drawdown`/`_handle_hourly_loss` 补写 `_pause_time` + 统一 `pause_journal`（JSONL：ts/owner/subcode/回撤分母快照）；`_pause_time` 保持零行为消费方。
- #523 对账：dashboard/ledger 增加 alert-only `paused_strategies_mismatch` 核对（暂停策略集 vs 引擎实态），不自动动作。
- 验收指标：① `pause_time_missing` warning=0（审计）；② pause_journal 对全部暂停/恢复转换 100% 覆盖；③ classify_resume 新 owner 单测全覆盖且 operator 通道语义不变；④ 台账/看板展示按 owner 分权可见。

### E3 nano 档分层预算显式优先级

- 删除静默覆盖：`_risk_monitor` 改为命名解析器 `resolve_dynamic_allocation()`，优先级显式声明 **focused_allocation > tier 档位预算 > 组合分配器**，每笔 `evaluate_open` 落一条 `allocation_decision`（策略/模式/额度/理由码）。
- config 漂移修正：`focus_strategy` 注释与值对齐（spot_grid vs auto）。
- 高价 BTC 门独立登记为第三层预算（文档+计数解释），不与 nano 档混用口径。
- 验收指标：① allocation_decision 日志覆盖率 100% 的 evaluate_open；② 472/10,197 类拒绝可由 by_layer 与 decision 日志逐笔互证；③ config 漂移=0；④ 行为等价性回归（同输入同拒绝/同额度）。

### E4 外部流 v2 落地接口

- `kernel/external_flow.py` 扩展 `ExternalFlowLedger`：JSONL `data/external_flows/external_flows_YYYYMM.jsonl`（记录 `{bill_id, ts, type, subType, ccy, amount, direction, source}`，bill_id 去重）；watermark `data/external_flows/watermark.json`（单调）；采集 cadence 60s（scheduler 注册）；`flows_since(ts)`→净流。
- `PeriodBaselineReanchor` 消费切换：watermark 新鲜（≤120s）时用 ledger 净流；过期回退启发式并出 `EXTERNAL_FLOW_STALE` 告警。
- 日对账任务：ledger 净流 vs (权益差 − 交易净盈亏)，SLA `|residual| ≤ max(1 USDT, 0.5%×权益)`；连续 3 日破约 → `EXTERNAL_FLOW_GAP` 告警（r133 矩阵 §2 口径）。
- 验收指标：① bill_id 重复入账=0；② watermark 单调且断流 >10min 出告警；③ 7 日 SLA 达标率 100%；④ 从 JSONL 重放可重建同一峰值序列（幂等）。

### E5 peak_repair 流程化（死螺旋解除通道）

- `scripts/ops/peak_repair_proposal.py`（只读）：由 v2 flow ledger 重建 flow-adjusted running peak + max(current, initial)，产出 `docs/ops/peak_repair_proposal_YYYYMMDD.json`（含 flows_digest、两套基准与 hash）。
- 操作员签字文件 `data/peak_repair.json`：`{signed_by, signed_at, basis, values, proposal_hash}`；boot 时 `_initialize_equity` 消费：hash 校验→设置峰值族→归档 `data/peak_repair_applied/`，`risk_status.repair_id` 记录溯源。
- 现状适用：本次提案 ≈21.95（max(current,initial)）；flow-adjusted 备选 244.52。**选哪套是资金语义决定，须签字**，本批只出流程。
- 验收指标：① 修复后首次重启死螺旋复现=0（boot 后回撤 <tier0）；② repair 应用产生审计行（journal + risk_status.repair_id）；③ proposal 幂等（同输入同 hash）；④ 未签字文件 boot 0 消费。

## §3 本批实施（小修，零风控行为改动）

- `scripts/ops/equity_caliber_audit.py`：只读多源口径审计 + findings（一致性判定不含 engine_equity 设计偏移）；exit 1 on critical。
- `scripts/ops/_r135_bill_attribution.py`：只读账单归因（begin/end 直查 + billId 游标 + bills-archive 兜底，规避 `get_all_bills_paginated` 的 ts 重复页早停）。
- 红证 `docs/ops/_r135_red_proof.txt`（9 failed，模块缺失态），实现后 9/9 绿；定向回归见本批台账行。
- 体检证据：`docs/ops/_r135_equity_caliber_audit_20261208.txt`、`docs/ops/_r135_bill_attribution_20261208.txt`。

## §4 −218.98 窗口归因（12-02 16:59:27 → 12-05 16:48:46）

数据：r132 流表 #09（+89.96 入金，流后权益 872.71）→ #10（−77.52 提现，流前推 653.73），gap −218.98。
本次只读拉取窗口账单 618 笔（`/account/bills` begin/end + billId 游标共 7 页；429 自动换钥退避）。
证据：`docs/ops/_r135_bill_attribution_20261208.txt`。

| 项 | 金额 | 说明 |
|---|---:|---|
| type=2 成交（397 笔） | +124.09 | pnl +164.06，fee −39.97 |
| type=5 强平（133 笔） | −179.31 | pnl −178.01，fee −1.30 —— 12-03/12-04 清算瀑布主亏 |
| type=8 资金费（3 笔） | −0.05 | |
| **已实现＋费用合计** | **−55.27** | 占 gap 25.2%（计入 explained） |
| type=1/6 划转（37 笔） | 内部零和 | 12-03 21:51 / 12-04 01:58 / 09:05 / 12-05 11:57 权益探针无跳变；type=1 成对自抵消，type=6 162 单腿 −523.08（bal=4.31）为子户内部划转——只报告不入 explained |
| asset bills（8 笔） | 0.00 | 金额全 0 |
| **残差** | **−163.71** | ＝两端权益读数（合成值 last_known±金额）的标记价时点差＋浮盈浮亏变动 |

分品种主亏：BTC −44.24（pnl −34.33/fee −9.91）、ZEC −18.26、MSTR −15.73、SPCX −4.07；
对冲：ETH +18.53、NVDA +17.17、UP +10.09。

校验 1（库内 tick 三角）：12-02 16:58:09 权益 782.99 ≈ 流前推 782.76；12-05 16:47:20 660.45 vs 流前推 653.73（差 5.4＝检测时点差）。
校验 2（DB 实测空间）：两端 Δ=−123.90（782.99→659.10），账单解释 −55.27 后残 −68.63（浮盈浮亏＋时点噪声）；
flow-space 残差 −163.71 与 DB-space 残差 −68.63 之差＝边界合成值差（+89.72 / −5.37），非资金异常。

结论：与 r132 定性一致——窗口内栈停摆，亏损来自手动/框架外交易的强平与费用（BTC/ZEC/MSTR 为主），**无未记录划转**；
残差闭合需 v2 ledger 逐 tick UPnL 快照（E4）后重算 SLA。

## §5 遗留决定点（需用户/签字）

1. **peak_repair 基准**：21.95（max(current,initial)）vs 244.52（flow-adjusted running peak）——影响回撤分母语义，二者不可混；建议 244.52 仅作对账展示、恢复用 21.95，待定。
2. EquityLedger 迁移窗口（建议 ≥3 天双写）与旧字段退役时点。
3. E2 风险类暂停的 operator 恢复通道是否引入（当前词表仅拒绝）。

## §6 验收指标总表（B4 落地判据）

| # | 指标 | 基线（今日） | 目标 |
|---|---|---|---|
| 1 | 当前权益多源分歧 critical | 0（4 源一致） | 连续 72h 保持 0（E1 后由 ledger 保证） |
| 2 | 死螺旋 boot 复现 | 每次 boot 必现 | 0（E5 签字后） |
| 3 | pause_time 缺失 | 1（当前暂停） | 0（E2 后审计 warning=0） |
| 4 | pause_journal 覆盖 | 无 | 100% 转换（E2） |
| 5 | allocation 决策可解释 | 静默覆盖 | 100% decision 日志（E3） |
| 6 | 外流对账 SLA | 窗口 residual 见 §4 | 7 日 100% 达标（E4） |
| 7 | bill_id 去重/重放幂等 | 无 ledger | 重复=0、重放同峰（E4/E5） |
| 8 | repair 流程闭环 | 无 | 提案→签字→消费→溯源 4 步可审计（E5） |
