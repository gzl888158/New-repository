# r148 影子信号镜 Step 2：虚拟撮合与纸面绩效（设计说明 v1，预注册口径）

- 背景：r147 Step 1 已在 `_run_risk_check` 入口落 `data/shadow_intents.jsonl`（intent+verdict 两行/信号，暂停期也有样本）。Step 2 在不触达交易所的前提下，把“若恢复交易会发生什么”算成纸面成交与绩效，作为 `_growth_plan_14u.md` Stage 1 的判定输入。
- 原则：**纯离线、确定性、可重放**；不新增运行时进程、不改交易链路、零交易所委托。设计口径一经本文件定版，Stage 1 窗口内不得中途修改（growth plan Stage 1 否决项）。

## 1 输入

1. `data/shadow_intents.jsonl`（Step 1 产出）：intent 行（ts/trace_id/signal_id/symbol/strategy/signal_type/direction/order_type/price/quantity/leverage/confidence/is_close）＋verdict 行（intent_id/verdict/reason）。
2. OKX 公共 1m K 线（`/api/v5/market/history-candles`，只读、可分页）；撮合器只接受内存中的 K 线数组，网络取数在 CLI 层，便于测试与重放。

## 2 合格意图（would-trade）判定

| verdict | 计入 would-trade | 说明 |
|---|---|---|
| `passed` | 是 | 若未暂停会走到执行器 |
| `blocked`，reason 以 `trading_paused:` 或 `risk_gate_timeout_trading_paused` 开头 | 是 | 仅被“暂停”这一层拦下，其余风控已通过 |
| 其他 `blocked` / `exception` | 否（计数留痕） | 波动率/保证金/幂等/容量等门在阶段 1 仍按实盘口径生效 |
| `is_close=true` | 否（v1 不入撮合） | 暂停期无真实持仓，不会产生真实平仓信号；纸面退出由撮合器自管（§4） |

去重：同一 `signal_id` 只取首条 intent；`price/quantity` 缺失或 ≤0 的意图计入 invalid（不撮合）。

## 3 开仓成交模型（v1）

- 时间轴：从 intent `ts` **之后的下一个整分钟**开始逐根 1m K 线（不吃当分钟，避免前视）。
- 限价类（`price>0` 且 order_type ∈ limit/post_only/ioc 或空）：
  - buy：某根 `low ≤ price` → 成交价 `price`；sell：某根 `high ≥ price` → 成交价 `price`。
  - 15 分钟内未触价 → `unfilled`（记录并计入未成交率，不撮合出场）。
- 市价类（`price` 缺失/0）：下一根 1m `open` 成交，并加**不利滑点 3.6bp**（取 30d 实盘逐笔滑点 p50，来源 `_growth_plan_14u.md` §2）。
- 费率：限价成交按 maker **0.02%**；市价成交按 taker **0.05%**（config Lv1 实费）。
- 同一 intent 只撮合一次；不模拟部分成交与排队位置（v1 简化，方向为“乐观价、悲观费”可再收紧）。

## 4 纸面持仓与退出模型（v1，按策略预注册）

暂停期没有真实持仓，因此退出由撮合器按以下固定括号管理（入场后从下一根 K 线起逐根判定；同根 K 线同时触 SL/TP 时**按先触 SL 处理**，悲观口径）：

| 策略 | 止损 SL | 止盈 TP | 其他退出 |
|---|---|---|---|
| grid | 1.5%（`stop_loss_pct`） | +0.9%（`grid_spacing_min` 下沿；layer 各自独立） | 无 |
| scalping | 0.2%（`stop_loss`） | +1.5%（`profit_target_min`） | 持仓 ≥30min 按收盘价平（taker） |
| ema_trend / trend 族 | min(2×ATR15m, 2%)（`atr_sl_mult=2`、`max_stop_loss_pct`） | +3%（`take_profit_pct`） | 无（v1 不含 trailing/time-exit） |
| 其他策略 | 1.5% | +3% | 无 |

- SL 退出＝市价：成交价 = 触发价 ×(1∓3.6bp)，taker 0.05%；TP 退出＝限价：成交价 = 目标价，maker 0.02%。
- ATR 口径：入场时最近 15 根 15m K 线 Wilder ATR(14)；K 线不足则退化为 2% 上限止损（留痕）。
- 每个 intent 独立成笔（grid 分层天然独立；trend 的 max_additions=0 由信号侧保证不重复，撮合器不再合并）。

## 5 绩效与验收指标（Stage 1 口径映射）

逐笔：`gross = |exit-entry| × qty`；`cost = 两腿费用 + 滑点成本`；`net = 方向收益 − cost`。
MFE：入场后至退出前最高浮盈（按 K 线 high/low），用于“SL 从未先盈利”。

| Stage 1 指标（growth plan §5） | 本工具口径 |
|---|---|
| ≥100 笔影子单 | 已成交纸面笔数（filled）≥100 |
| 税后期望 >0 | mean(net) > 0 且总 net > 0 |
| 成本/毛利 ≤30% | Σcost / Σgross（gross>0 的子集；全负毛利单独报） |
| SL 从未先盈利 ≤40% | SL 退出中 MFE≤0 的占比 |
| shadow 零委托率 100% | 结构性 100%：本工具无任何下单 API；账本仅追加 |
| mirror 覆盖率 ≥99% | 同窗口 `order_attempts` 中 layer=risk_gate 且 reason 以 `trading_paused` 开头的行数 vs 对应 intent 行数（时间±2s、symbol、strategy 三元组对齐） |
| 漂移 p50≤10bp / p90≤30bp | 装载后 mirror 模式对照真实成交（沿用 `scripts/ops/shadow_mirror_report.py` 口径）；pause/shadow 期以“成交价 vs 触发后首根 1m 收/开”作参考漂移，仅观测不计否决 |
| 影子最大回撤 ≤10% | 以 14U 为基准：cumsum(net)/14.1354 的最大峰谷 |

## 6 输出与运行方式

- 模块：`execution/paper_matcher.py`（纯函数，无 I/O 网络）；CLI：`scripts/ops/shadow_paper_report.py`（只读 JSONL + 只读公共 K 线，输出 `data/shadow_paper_report.json`＋stdout 摘要；数据文件 gitignored）。
- 确定性：同输入 → 同输出（无随机、无墙钟依赖，ts 一律来自账本/K 线）。
- 红线：不 import 交易执行器；无私有 API；无下单/撤单/划转能力（评审以 AST 门禁锁定）。

## 7 明确不做（v1 边界）

- 不做部分成交/排队位置/资金费/保证金占用模拟；不做 trailing、分批 TP、time-exit（除 scalping 30min）；不模拟平仓 intent；不把纸面盈亏写回任何交易状态。
- 装载前提：Step 1 随引擎重启装载后账本开始积累；本工具可在任意时刻离线跑历史窗口（≥100 笔后出第一份 Stage 1 预检报告）。
