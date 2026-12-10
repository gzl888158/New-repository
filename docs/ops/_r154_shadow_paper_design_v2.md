# r154 影子纸面撮合 v2：保证金/并发约束＋权益路径回撤＋bps 口径＋ATR 归位＋双成交口径（预注册稿）

- 状态：**预注册稿（待签字）**。本文件不替换 v1（`_r148_shadow_paper_design.md`）：
  Stage 1 当前窗口的判据**仍为 v1**，v1 报告冻结。签字采纳 v2 即按 growth plan §5 规则
  **重置窗口**（100 笔计数重起、≥4 周重新计）；v1 窗口归档、不得再作晋级依据。
- 动机：r153 红查（`_r153_stage1_red_analysis.md`）证实 v1 存在实质口径缺陷——
  P1 无保证金/并发约束（并发峰值 104 笔、名义 1,924U ≈ 27× 资金）、P2 回撤以固定基准
  累加闭仓净额（终值 −38.18U、370.9% 不可解释）、P3 USDT 均值随 notional 缩放、
  P4 ema_trend 括号未按 ATR 设计且 CLI 未喂 15m、P5 限价触价单口径的逆向选择无法评估、
  P7 参考漂移（设计已预注册）未实现。本稿逐项修正，其余口径尽量与 v1 保持一致，
  保证「只差被证明有缺陷的部分」。
- 原则（与 v1 相同）：纯离线、确定性、可重放；零网络、零交易所调用、零执行器 import；
  不写回任何交易状态。v2 为离线工具升级，**不装载、不触达引擎**；采纳与否由签字决定。

## 1 输入与合格意图（与 v1 相同）

1. 输入：`data/shadow_intents.jsonl`（Step 1 账本）＋ OKX 公共 1m K 线缓存＋（可选）
   OKX 公共 15m K 线缓存（ATR 用）。网络取数仅在 CLI 层，模块只收内存数组。
2. 合格意图 = v1 口径（passed 或仅被 `trading_paused:*` 拦下；`is_close` 不入撮合；
   同 `signal_id` 取首条；price/qty 非法计 invalid）。v2 复用 v1 的
   `join_intents`/`is_would_trade`，不另起口径。

## 2 与 v1 的差异（仅以下七项）

| # | 项 | v1 | v2 |
|---|---|---|---|
| P1 | 保证金/并发 | 无，无限叠加 | max_open（默认 12＝`position_manager.max_total_positions`）＋保证金占用上限（见 §4）|
| P2 | 回撤 | cumsum(closed net)/固定基准；无 open MTM；可负权益 | 权益路径（含 open MTM）相对 running peak；破产钳制 100% 并终止 |
| P3 | 期望指标 | mean/sum net（USDT） | **主指标 bps**（net/notional）；USDT 保留辅助；阈值按 bps |
| P4 | ATR/括号 | ema_trend 落 `_default` 1.5%；CLI 未喂 15m | ema_trend 与 trend 同族 ATR 括号 `min(2×ATR14(15m),2%)`/TP 3%；CLI 供 15m 并计数回退 |
| P5 | 成交口径 | 仅按 intent order_type（实为全限价） | 双口径平行：L=限价触价（主口径，闸门用）；M=次根 open 市价（对照，非闸门）|
| P6 | 分组 | 无 | 按 strategy/symbol 固定输出（不改总闸门）|
| P7 | 漂移 | 仅 mirror vs 真实成交（无样本即 null） | 增参考漂移观测（non-gating）：成交价 vs 触发后首根 1m open（入）/触发根 close（出）|

## 3 成交与退出模型（L 主口径；M 对照口径）

- 时间轴、限价 15 分钟触价、maker 0.02%、市价次根 open＋3.6bp 滑点、taker 0.05%、
  SL 市价＋3.6bp、TP 限价 maker、同根 K 线 SL/TP 同触按 SL（悲观）、scalping 30min 时间
  退出——**全部沿用 v1 实现**（`execution/paper_matcher.py` 的 `_fill_entry`/`_simulate_exit`
  语义），v2 不重定义。
- **L 口径**（主）：按 intent `order_type`/`price` 原样撮合（与 v1 相同）。
- **M 口径**（对照，非闸门）：忽略 intent 价，所有意图按“下一整分钟首根 1m open＋3.6bp
  不利滑点、taker”入场；退出模型同 L。用于回答“若实盘用市价/止损单入场会怎样”。
- 括号表（v2）：

| 策略 | SL | TP | 其他 |
|---|---|---|---|
| grid | 1.5% | +0.9% | 无（分层独立）|
| scalping | 0.2% | +1.5% | ≥30min 收盘 taker 平 |
| ema_trend / trend | min(2×ATR14(15m)/entry, 2%)；15m 不足回退 2%（计 `atr_fallback`）| +3% | 无 |
| 其他 | 1.5% | +3% | 无 |

## 4 保证金、并发与破产（P1/P2 核心）

对 L/M 各跑一次独立的组合模拟；逐笔先按 §3 得到“撮合结果”，再按以下规则做**组合过滤**
（被拒的计入 `capacity_rejected`，不进入 PnL）：

1. 记 `notional = entry_price × quantity`，`margin = notional / leverage`（leverage 取 intent，
   缺失/≤0 回退 5）。`max_open` 默认 12（config `position_manager.max_total_positions`）。
2. 按 `entry_ts` 升序处理；先释放 `exit_ts ≤ entry_ts` 的持仓（同分钟先出后进），把其
   net 计入已实现。
3. 可用权益 `equity_avail = base + Σ已实现 + Σ_open min(0, uPnL)`（**未实现盈利不计入、
   亏损全额计入**，悲观口径）。uPnL 以该分钟前最近 1m close 计，扣入场费。
4. 接受条件：`open_count < max_open` 且 `used_margin + margin ≤ equity_avail`；
   `equity_avail ≤ 0` ⇒ 进入破产态，后续全部拒绝（reason=bankrupt）。
5. 拒因计数：`slots` / `margin` / `bankrupt`。
6. 权益路径（dd 用）：在 [首个入场, 数据尽头] 逐分钟采样
   `equity(t) = base + Σ已实现(exit≤t) + Σ_open uPnL(t)`（开仓含入场费；闭仓用 net 含两腿费）。
   `dd = max_t (peak−equity)/peak`，peak 自 base 起；`equity ≤ 0` 当刻记 `bankrupt_ts`，
   `dd=100%` 并终止。**dd 永远 ≤100%**。
7. 数据尽头未退出的仓记 open：不产生已实现，但 uPnL 进权益路径、保证金占到最后。

## 5 绩效指标与 Stage 1 v2 验收映射

逐笔：`net`（含两腿费用与滑点，同 v1 公式）、`ret_bps = net / notional × 1e4`。
汇总（仅 closed）：`mean_net_bps`（逐笔 bps 均值，**主指标**）、`weighted_bps`
（Σnet/Σnotional）、`mean/sum_net_usdt`（辅助）、胜率、`Σcost/Σgross`、SL-MFE≤0 占比、
分组统计（strategy/symbol）。

| Stage 1 指标（growth plan §5） | v2 口径（L 主口径） |
|---|---|
| ≥100 笔影子单 | accepted（容量过滤后成交）≥100 |
| 税后期望 >0 | `mean_net_bps > 0` 且 `sum_net_usdt > 0`（两者同时）|
| 成本/毛利 ≤30% | 同 v1（closed 子集）|
| SL 从未先盈利 ≤40% | 同 v1 |
| shadow 零委托率 100% | 结构性 100%（工具无任何下单 API）|
| mirror 覆盖率 ≥99% | 同 v1 join（layer=risk_gate、reason=trading_paused*；±2s/trace）|
| 漂移 p50≤10bp / p90≤30bp | 闸门仍旧仅由 mirror vs 真实成交喂样本；参考漂移（P7）**仅观测、不计否决** |
| 影子最大回撤 ≤10% | §4.6 权益路径 dd（含 open MTM、破产钳制）|

`stage1_ready = 全部非 null 项为 true`（同 v1 语义）。

## 6 输出、确定性、红线

- 模块：`execution/paper_matcher_v2.py`（纯函数/类，零网络、零交易状态；复用 v1 的
  撮合原语；AST 门禁：无下单/撤单/网络 import，单测锁定）。
- CLI：`scripts/ops/shadow_paper_report_v2.py`（只读账本＋只读 K 线缓存；`--fetch` 可抓
  OKX 公共 1m/15m K 线，只读零鉴权；输出 `data/shadow_paper_report_v2.json`）。
- 确定性：同输入同输出（无随机、无墙钟；ts 全来自账本/K 线）。双口径各产出独立结果；
  Stage 1 flags 只取 L 口径。
- 红线：不 import 交易执行器/OKX 客户端；无下单/撤单/划转能力（AST 门禁）；离线运行，
  不装载、不接引擎、不写交易状态。

## 7 明确不做（v2 边界）

- 不做部分成交/排队位置/资金费/逐档盘口；不做跨保证金精确模型（简化见 §4）；
  不做复利 sizing（notional 仍来自 intent）；不做平仓 intent；不模拟强平引擎（以
  equity≤0 破产钳制代替）；不改信号生成与仓位生成。
- 参考漂移仅是观测；不把任何纸面结果写回交易状态。

## 8 采纳流程（签字后执行，未签字则一切照 v1）

1. 用户签字采纳本稿（视为 Stage 1 v2 预注册定版）。
2. v1 首窗报告归档（`_r153_shadow_stage1*.out` 保留），Stage 1 判据切换为 v2（L 口径）；
   100 笔计数与 ≥4 周窗口自切换时点重起。
3. 日常：`python scripts/ops/shadow_paper_report_v2.py --fetch`；九项 flags 全 true 且
   满 4 周 ⇒ 晋级评审；期间任何口径再改 ⇒ 阶段作废（growth plan 规则）。
4. v2 不装载进引擎：装载动作仍按独立批与用户指令执行。

## 9 采纳记录（2026-12-10，用户授权"待签与遗留授权执行"）

- **本稿已采纳为 Stage 1 v2 预注册定版**；v1 判据自此仅为历史对照（v1 首窗证据保留：
  `_r153_stage1_red_analysis.*`、`data/shadow_paper_report_v1_same_window.json`）。
- **窗口重置**：100 笔计数与 ≥4 周窗口自 **2026-12-10T10:57:13（+08:00，采纳提交
  `4e8d59d` 时刻）** 重起。日常报告须带 `--since-ts 2026-12-10T10:57:13`，仅统计该时点
  及之后的意图（r155 实现并发测试锁定）；不带该参数时退化为全账本口径，仅作观测，
  不得用于 Stage 1 判定。
- 采纳动作未改 §1–§7 任何口径（预注册完整性保持）；实现侧仅新增窗口过滤参数与
  报告元数据，撮合/容量/指标逻辑零改动（r154 测试 19P 回归不受影响）。
