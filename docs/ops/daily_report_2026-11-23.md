# 运维日报 2026-11-23

> 依据 `docs/ops_agent_charter.md`：优先级 实盘资金安全 > 系统稳定性 > 策略收益 > 功能迭代。
> 每轮三处落地：本文件章节 + `docs/ops_action_ledger.md` 顶部摘要行 + 完整日报回复。
> 本文件为 11-23 当日新建；第 53 轮见 `daily_report_2026-11-22.md` §68。
> **章节编号延续前一文件**（本节起为第六十九节）。
> 时间谓词：日志窗同时读明文与 `.zip`（#238），每个数字都带扫描量与截止时刻（#245）；
> REAL epoch 列（`orders.create_time`）必须 `datetime(col,'unixepoch','localtime')`——本轮我自己踩到（69.7）。

## 六十九、第 54 轮：自适应策略层深化证伪（只读，零生产改动，无重启）

### 69.1 本轮要回答的唯一问题

自适应层（AGI 行情判断、AdaptiveTpSl、idle-cash 仓位加成、auto-tune/参数优化、学参）在实盘里
**是真的改变了下单行为，还是只是让自己看起来在改变**。判据一律取实盘产物（append-only 账本、
权威日志明文＋`.zip`、状态快照、`trading.db`/`orders.db` 只读查询），不采信「配置里开了」或「单测里通过」。
探针：`scripts/ops/_r54_adaptive_probe.py`（只读，未写文件、未发外部请求、未调交易所接口）。

两次独立读数：**10:09:26** 与 **10:13:44**（间隔 258 s）。闭合窗（11-22）逐项相同；未闭合窗（11-23）
按预期单调增长（扫描 126610→127471 行、观察窗阻塞 855→863 条、阈值放松拒绝 5556→5604 条），
无一条读数倒退 ⇒ 窗谓词可信。

### 69.2 结论：五件事为真，且方向一致

| # | 判据 | 实盘读数（截止时刻） | 性质 |
|---|---|---|---|
| ① | 前向调参是否到达运行实例 | 账本 50 行中 auto_tune 仅 22 行；`Adaptive strategy parameter applied` 11-22 **42 条**里 donchian/spot_grid/ema_trend **`runtime_changed=False`**，只有 grid/scalping 为 True | 调参对多数策略是**账面动作** |
| ② | 闭环能否为假 | 窗内 `Confirm` **6 条 / `Rollback` 0 条**，新成交样本数分布 **{0: 6}**；账本 21 行全 `confirmed` | **构造上不可证伪** |
| ③ | 唯一真正改变下单量的自适应杠杆 | 11-22 `Unified sizing OK` **69 条中 58 条 `boost=2.00`**；快照 `position_boost=2.0 / recommended_action=boost_aggressive / utilization_rate=0.0` | **进攻性**，与「限流开仓」结论相反 |
| ④ | 防守门禁是否真在挡 | `Signal-threshold relaxation skipped` 11-22 **11937** 条 / 11-23 **5604** 条，原因 100% `non_relaxable_rejections_dominant`；但快照 `signal_threshold_adaptation` **len=0** | 挡对了，**却不可审计** |
| ⑤ | 资金侧下游是否存在 | 11-22/11-23 `orders.db` **各 0 笔**（末笔 2026-11-21 10:56:08）；11-23 `Unified sizing OK` **0 条** | ③ 尚未吃到钱，但**已上膛** |

钱面对照（`trading.db` 只读，`close_time` 窗）：11-23 当日成交 **1 行**（`strategy=sync`，pnl −0.000297），
11-22 当日 **1 行**（`sync`，+0.7376），引擎自 11-21 02:37:31（scalping +0.02）后再无自平仓。

### 69.3 ①的前向调参：改的是内存字典，实例在 init 就定格

代码事实（不随探针变化）：写点只有 `risk/adaptive_controller.py:1104`
`self.config["strategies"][strategy_name].update(changes)`；策略实例在构造时快照
（`strategies/grid_strategy/_grid_strategy.py:249`、`strategies/scalping/_config.py:142`、
`strategies/trend/_config.py:63`），**只有回滚路径**热下发
（`risk/_adaptive_tuning_closed_loop.py:235`）。

账本轨迹（ema_trend，最近 12 条）：
`0.55 → 0.4 → 0.4 → 0.5 → 0.55 → 0.55 → 0.4 → 0.4 → 0.7 → 0.4 → 0.7 → 0.4`，
11-23 **09:21:29** 又回到 `0.35`（config.yaml 基准）重新起步；11-22 **07:21:28 / 07:21:41**
同一键在 13 秒内被写两次。config.yaml 静态基准：grid 0.45、trend 0.4、scalping/ema_trend/donchian
0.35、spot_grid 0.2 —— 即**重启即回到这里**，22 条调参记录里没有一条持久化。

### 69.4 ②的闭环：6 条确认全部 0 新成交，且「前后胜率」不是同一批样本

机制：`risk/_adaptive_tuning_closed_loop.py:219` 只在
`new_trades < 8 且 elapsed_h < 6.0` 时留在观察态；否则按 `new_trades >= 8 且 cur < base - 0.10`
判回滚，**其余全部落 `confirmed`**。平簿账户上 `new_trades` 恒 0 ⇒ 6 小时一到必然确认。

实窗日志（6 条全文）：

```
11-22 05:59:05 Confirm ema_trend=0.4:  win_rate 33.3% -> 25.0% over 0 new trades
11-22 10:27:28 Confirm scalping=0.4:   win_rate 37.5% -> 42.9% over 0 new trades
11-22 12:27:28 Confirm ema_trend=0.4:  win_rate 25.0% -> 33.3% over 0 new trades
11-22 19:21:28 Confirm ema_trend=0.7:  win_rate 33.3% -> 20.0% over 0 new trades
11-23 01:21:28 Confirm ema_trend=0.4:  win_rate 20.0% -> 20.0% over 0 new trades
11-23 07:21:28 Confirm ema_trend=0.7:  win_rate 20.0% -> 20.0% over 0 new trades
```

前四条在**样本数为 0 的情况下胜率还变了**——因为 `base` 取调参时刻的 3 天滚动窗快照、
`cur` 取结算时刻的 3 天滚动窗（`risk/adaptive_controller.py:1033 _analyze_strategy_performance(days=3)`），
窗随时间滑动就产生差值。11-23 两条才是同值。⇒ 这个「自我评价」不是在评估干预效果，是在评估时间流逝。

评估用的输入本身也小得可笑：ema_trend 的账本基线恒为 `base_wr=0.2 base_n=5`，对应
11-20 那 5 笔（+1.0072 / −0.1286 / −0.1449 / −0.1439 / −0.3835，唯一一笔盈利占该窗全部净利 0.2064 的
5 倍），而 `trade_records` 30 天口径 ema_trend 实际 **n=34、win_rate=0.412**、净 −0.4279。
同期 grid n=388 / wr 0.204 / −16.94，trend n=30 / wr 0.800 / +0.3353，scalping n=25 / wr 0.440 / −0.0685。
**用 5 笔窗口决定每一次开仓的门槛**，与 #239（先剥 β 再谈技能）同一条纪律冲突。

### 69.5 账本不闭合：19 行里 14 行的 `old` 不等于上一条的 `new`

对 `adaptive_tuning_ledger.json` 的 ema_trend `min_signal_quality` 19 行做链式核对：
**14 行断链**（18 confirmed / 1 observing / 0 rolled_back）。例：11-22T19:21 记 `0.35 -> 0.4`，
11-23T01:21 却记 `0.65 -> 0.7` —— 0.4→0.65 这一跳**没有任何登记**。scalping 3 行断 2 行。
写主是 `_apply_engine_signal_relaxation` / `_restore_strategy_signal_quality`
（`risk/_adaptive_signal_relaxation.py:88-115 / 243-255`，reason 分别为
`capital_utilization_engine` / `restore_initial_threshold`，11-22 窗 42 条即全由此产生）与重启回落。
方向统计也偏：账本 **收紧 22 / 放宽 0 / 持平 0**，而窗内 `Auto-tune` 日志是 **收紧 6 / 放宽 2**
（放宽原因 `low utilization 0%`）——放宽分支不调 `_record_tuning`（`risk/adaptive_controller.py:1066-1084`）。

### 69.6 ③④的落点：唯一真动过下单量的是加成，不是门槛

`boost=2.00` 的来源不是 `_apply_position_size_boost`（P24 分级 1.5/2.0/3.0/5.0，窗内
「Position size boost」日志 **0 条**），而是 `risk/_adaptive_capital_utilization.py:335-336`
`self._idle_cash_position_boost = self._cap_position_boost_by_risk_budget(report.position_boost)`：
`report.position_boost` 被饱和裁剪后**正好等于** `risk_budget.max_position_boost` 的 2.0。
消费点 `orchestration/scheduler/_risk_monitor.py:165-198` → `core/adaptive_position_sizer.py:349-352`
（名义、数量、风险额三者同乘）。11-23 窗 `Unified sizing OK` **0 条**——不是加成关了，
是 sizing 根本没再被调用；快照此刻（mtime 10:13:33）仍是 `utilization_rate=0.0 / boost=2.0 / boost_aggressive`。

④的方向是对的：阈值放松被 `non_relaxable_rejections_dominant` 挡了 11937＋5604 次，
与长线纪律（限流入场、不把闲钱换成弱信号）一致。但
`risk/_adaptive_capital_utilization.py:142-154` 每次重建 `_capital_utilization` 时不携带
`signal_threshold_adaptation` 键，落盘（:434-437）读它 ⇒ 快照恒 `len=0`，**这条正确的拦截在
实盘产物里拿不到任何证据**；顺带该量级 INFO 属 #232 噪声家族，且 `:438/:451` 用裸相对 `data/` 路径（并入 #242）。

### 69.7 我自己本轮的读错（如实登记，不改正旧结论）

第一次读 `orders.db` 用 `substr(datetime(create_time,'localtime'),1,10)` 分组，返回
**全部 905 行都落在 `2000-01-01`**（filled 101 / rejected 802 / cancelled 2）。原因：`orders.create_time`
是 REAL epoch 秒，而 SQLite 把**数字**时间参数按**儒略日**解释。改成
`datetime(create_time,'unixepoch','localtime')` 后的真实分布（同一只读连接）：

| 日期 | filled | rejected | cancelled |
|---|---|---|---|
| 2026-11-18 | 20 | 419 | — |
| 2026-11-19 | 39 | 257 | — |
| 2026-11-20 | 36 | 91 | 2 |
| 2026-11-21 | 6 | 35 | — |
| 2026-11-22 | **0** | **0** | — |
| 2026-11-23 | **0** | **0** | — |

⇒ 谓词纪律补一条（已并入 #245 第三种「假干净」形态：它产出的不是 0 而是**看似合理的假日期**）。
仓库生产代码 grep 无同类写法（只有 `datetime('now', ...)`），属 ops 探针口径缺陷。

### 69.8 遗留与下一步

- 新登记：**#248**（闭环到期即 Confirm、失败与无成交同形）、**#249**（前后胜率不同批、5 笔窗决定门槛）、
  **#250**（boost 恒钉 2.0 上限且已 58 次进入下单量）、**#251**（账本不闭合＋放宽零回执）、
  **#252**（`runtime_changed=False`＋拒绝理由快照恒空）；#245 描述补第三种形态。
- #246 / #247 的证据已在 69.3–69.6 / 69.2–69.6 取全，本轮为**只读轮**：无生产改动、无重启、
  未跑回归（因此不涉 #236），KillSwitch 保持引擎 11-22 21:46:54 自武装态（`risk_monitor:volatility
  value=1.0000`＝#243 饱和分），**解除只属您的命令**。
- 队列不变：#232→#149、#231、#234、#237、#243/#244/#245，其后 #211/#210/#197/#219/#212。
  自适应侧若要做**动作**，最小安全动作是把 #250 的进攻杠杆改判为「无成交证据即 1.0」——
  这属于放宽开仓上限的反向（收紧），但仍是改行为，须您点头后另起一轮。
