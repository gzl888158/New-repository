# r133 文档线：90 天路线 W1-2 账本口径矩阵＋外部流 v2 规格

> 纯文档，不涉装载。目的：先把"哪个数字以谁为准"钉死，再谈指标与告警，避免同一个「盈亏/回撤/拒单率」在不同页面各说各话。

## 1. 账本口径矩阵（source of truth）

| # | 指标 | 权威源（SoT） | 查询/计算 | 刷新 | 已知偏差与处置 |
|---|---|---|---|---|---|
| 1 | 订单生命周期状态 | `data/orders.db::orders.status`（唯一写者 `OrderStore.transition_status`） | status × trace_id | 实时（执行器/同步/巡检写入） | 五路写者口径不一（r133 §3）；`status_source` 列 P1 补齐；dashboard 禁止读 `active_orders` 做订单状态 |
| 2 | 成交数量/成交量 | `orders.db::orders.filled_quantity`（币数） | 同上 | 终态时写；sync 可补 | 历史 77.4% 为 0 不可回填（r133 §1）；**12-08 起装载后新单 ≥99% 有效** |
| 3 | 已实现盈亏（策略） | `data/trading.db::trades`（含 pnl/cost/出场结构） | 按平仓时间窗聚合 | 平仓时写 | 只覆盖引擎仓；手动仓不入账（−440.05 类缺口用交易所账单归因，§2） |
| 4 | 成交质量/滑点 | `trading.db::fill_quality` | `abs_slippage`/`direction_adjusted_slippage` | 每笔成交 | 以 exchange_order_id 为键；需 join `orders.db` 拿 trace |
| 5 | 权益（当前） | `data/risk_status.json::current_equity`（引擎视角） | 直接读 | 心跳写 | 与 `equity_curve` 最新行、交易所 totalEq 有秒级差异；对账窗口用 1min 均值 |
| 6 | 权益（历史） | `trading.db::equity_curve`（58,895 行） | 时间窗查询 | 周期写 | 与外部流表未做逐笔对齐（v2 解决，§2） |
| 7 | 峰值/回撤 | `risk_status.json` 峰值族（`_peak_equity/_engine_peak_equity`…） | 见 r132 对账文档 | 启动/心跳 | 四个历史峰值混入外部资金＋手动亏损（r132 §3）；peak_repair 待签字 |
| 8 | 外部流（充值/提现/划转） | `equity_monitor_state.json::recent_external_flows`（20 条上限） | 流表逐笔 | 60s 轮询 | **上限 20 会丢历史**；v2：`data/external_flows.jsonl` 全量账单（§2） |
| 9 | 拒单/漏斗 | `trading.db::order_attempts`（结构化事件） | event_type×layer×reason_code | 实时 | 事件秒级粒度；`REGIME_SWITCH` 占 57% 噪声，统计时排除 |
| 10 | 开单验证时间线 | r129 `/api/verification/trace`（decision→gates→intent→placed→fills） | trace_id | 实时 | 决策审计链 trace_id 全 0（12-06 前），B1 后新条目可匹配；旧条目不可回填 |
| 11 | 审计链 | `data/decision_audit_chain.json`（6,060 条） | entries[].timestamp | 决策时写 | `executed/outcome` 全 false/pending（B1 回写仅新条目）；末条 12-06T22:46（正常：暂停+硬停） |
| 12 | 对账差异 | `trading.db::pnl_reconciliation` | gap_alert 行 | 周期 | gap 60.5% 为历史存量；**新差异按 v2 流账重算**，旧账不回改 |
| 13 | 告警送达 | `data/alert_delivery.jsonl`＋`alert_records` | delivered/no_channel | 每告警 | r132 起 ledger_only 为正式兜底（`/api/alerts/delivery_recent`）；外部渠道未接 |
| 14 | 费用成本 | 成交账单 fee（OKX bills）为最终裁决；`trades.cost` 为估算 | 账单聚合 vs trades | 日结 | 44.1% 成本口径来自 trades 估算；月报以账单为准 |

统一规则（写进 W1-2 验收）：

- 任何"数量"必须标注单位（币/张），跨表 join 一律先换算到**币数**（#212）；
- 任何"金额"必须标注**含费/不含费**与**按成交价/按标记价**；
- dashboard 每个数字需能指向本矩阵某一行；新增指标先登记再上线；
- 历史脏数据只做标注（`legacy=1`），不做 `--update` 式回写；修复只对新数据生效。

## 2. 外部流 v2 规格（`external_flows_v2`）

### 2.1 目标

把"权益为什么变了"变成可逐笔审计的账：**每一分钱变动都能归到（外部划转 | 成交已实现 | 费用 | 资金费 | 残差）**，且全历史可查（不再受 20 条上限）。

### 2.2 数据源（全部只读）

- `GET /api/v5/asset/bills`（资金账户：充值/提现/内部划转），分页 `before` 游标；
- `GET /api/v5/account/bills` `instType=SWAP`（交易账户：成交/资金费/划转），无 `type` 过滤拿全类型；
- 已有：`equity_curve`（权益时间序列）、`risk_status.json`（当前权益）。

### 2.3 存储与 Schema（`data/external_flows.jsonl`，append-only）

```json
{"bill_id":"105910353588","src":"asset","ts":1764715517000,"type":"130","sub_type":null,
 "ccy":"USDT","amount":-150.15,"balance":150.15,"zone":"funding","class":"withdrawal",
 "pair_group":null,"ingested_at":"2026-12-08T11:00:00","replayed":true}
```

- 去重键：`bill_id`（缺失时 `src+ts+type+ccy+amount`）；水位：`last_ts + last_bill_id` 落 `data/external_flows_state.json`；
- `class` 枚举：`deposit | withdrawal | internal_transfer | funding_fee | trade_pnl | fee | other`；
- `pair_group`：60s 内同额反向的 asset 划转标记为成对（`#05/#06`、`#11/#12` 类），对账时净额计 0 但仍留痕；
- 保留全历史；`recent_external_flows`（20 条）降级为"最近视图"，**不再作为对账依据**。

### 2.4 采集与对账

- 采集：60s 轮询增量（重启回放水位之后，沿用 r122 语义）；首次安装执行一次全历史回填（分页限速）；
- 对账窗口：`[t0, t1]` 内 `Δequity` 应等于 `Σclass(amount)` ＋ `Σtrade_pnl` ＋ `Σfee` ＋ `Σfunding_fee` ＋ `residual`；
- SLA：自动对账每日一次，`|residual| ≤ max(1 USDT, 0.5% × equity)`；连续 3 日超限告警 `EXTERNAL_FLOW_GAP`；
- 输出：`/api/ops/external_flows`（只读）＋日报 §资金流 区块（逐笔表格可直接引用）。

### 2.5 验收（W2 末）

1. 回填后 11-22→今的 20 条已知流 100% 命中，且新增历史流（若有）逐笔列出；
2. 12-06 22:37→12-08 10:58 缺口重算：residual ≤ +20 USDT（r133 已用一次性账单脚本验证 −456.75 vs −440.05，残差 +16.70，口径一致）；
3. 任一提现 60s 内入库（`replayed` 重启回放不重复计数）；
4. `pnl_reconciliation.gap_alert` 新窗口为零（旧行标注 legacy）。

### 2.6 迁移

- 阶段 1：并行运行 v2 采集，对账仍用旧口径，仅比对差异；
- 阶段 2：对账切换 v2，旧 `equity_monitor_state` 只保留告警去重；
- 阶段 3（B4）：峰值/回撤基线改由 v2 流账重建（与 peak_repair 签字联动）。
