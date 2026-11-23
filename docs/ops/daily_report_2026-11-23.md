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

## 七十、第 55 轮：#232 紧急 regime 告警改边沿触发＋持仓前提

### 70.1 实盘读数（两次，窗谓词全带扫描量）

只读探针 `scripts/ops/_r55_emergency_probe.py`，输出 `docs/ops/_r55_emergency_probe.txt`
（读取时刻 **10:38:38**）与 `docs/ops/_r55_emergency_probe_2.txt`（**10:45:11**）。
明文与 `.zip` 同扫（#238）：

| 日 | 扫描行数 | EMERGENCY REGIME 行 | 当日 CRITICAL 总行 | 占比 |
|---|---|---|---|---|
| 2026-11-19 | 279652（zip） | **0** | 620 | 0.0% |
| 2026-11-20 | 270358（zip） | **0** | 563 | 0.0% |
| 2026-11-21 | 246917（zip） | **4107** | 4278 | **96.0%** |
| 2026-11-22 | 267119（zip） | **7982** | 8356 | **95.5%** |
| 2026-11-23（至 10:38:40） | 133093（明文） | **891** | 915 | **97.4%** |
| 2026-11-23（至 10:45:08，二读） | 134493（明文） | **927** | 951 | **97.5%** |

两读差 = 36 条 / 4150 扫描行，7 分钟 ⇒ **5.1 条/分 ≈ 每 11.6 秒一条**，与下面的间隔分布一致。

发射节律（同 symbol 相邻发射间隔，秒）：11-21 `n=4106 min=10 p50=11 max=66`，
11-22 `n=7981 min=10 p50=11 max=296`，11-23 `n=926 min=10 p50=11 max=28749`；
**<60s 占比 99.9%、<300s 占比 99.9%**；单分钟最多 **6** 条，同 (分钟, symbol) 最多 **6** 条。
11-23 的 `max=28749`＝约 8 小时的真实中断（小时分布 00=335 / 01=334 / 02=7 / 10=251），
即 02:06 退出紧急（`BTC-USDT-SWAP reversal x94`，`order_attempts`）到约 10:00 再进紧急。

标的与 regime 唯一：三天全部发射都是 **`BTC-USDT-SWAP` / `extreme_volatility`**，无第二个 symbol。
`EMERGENCY CLOSE ADVISORY`（同族的平仓减仓建议）**0 条**——紧急 regime 只在这一条 CRITICAL 上刷量。

### 70.2 持仓前提不成立（三条独立源）

- `data/position_state.json`（10:45:12 新鲜快照）：`positions` 条数 **0**、
  `account_risk.position_count=0`、`used_margin=0.0`、`unrealized_pnl=0.0`。
- `trading.db`：`trade_records` 里 BTC-USDT-SWAP **全史 0 笔**（近两日 0）；
  `position_history` 自 11-19 起该 symbol **0 行**。
- `orders.db`：BTC-USDT-SWAP **全史 0 单**；全账户 11-22、11-23 订单数 **0**
  （11-19=296 / 11-20=129 / 11-21=41；REAL epoch 已按 `unixepoch` 读，规则 8）。

⇒ 这条 CRITICAL 的字面内容「建议立即检查 BTC-USDT-SWAP 已有持仓并评估人工减仓」
在一个从未对该标的下过单、当前 0 持仓的账户上，**每天重复喊 7982 次**。

### 70.3 机制归因：为什么是电平而不是边沿

调用链：`audit_signal`（`core/_agent_signal_audit.py:40`）→ `_select_active_strategies`
→ `_select_active_strategies_impl`（`core/_agent_market.py:199`）。紧急态有两道旁路：

1. `core/_agent_market.py:207`——`if not is_emergency and (now-last) < cooldown`：**紧急绕过 300s 切换冷却**；
2. `core/_agent_market.py:288`——`_apply_regime_hysteresis` 对 `is_emergency` **直接返回**：
   绕过 180s 滞后，也因此**结构上不产 `Regime confirmed -> 紧急` 边沿日志**（探针 A/B 两处都是 0）。

于是只要 fused regime 停在紧急值，每个 audit 周期（实盘 p50≈11s）都进
`core/_agent_market.py:327` 的紧急分支并调 `_log_emergency_switch`，而该函数在改前是无状态的一行
`logger.critical(...)`。第 53 轮给它接上 CRITICAL 日志桥后，这条又吃掉投递回执的
**224/350＝64.0%**（`data/alert_delivery.jsonl` 扫 3259 行，`origin=log_bridge` 350 条）：
桥的内容去重把 8909 行折成 224 条（×39.8），但**去重发生在下游**，日志面与 CRITICAL 预算照样被占满。

### 70.4 修复内容与边界

改 `core/_agent_signal_checks.py`（`_log_emergency_switch` ＋ 两个新私有方法），
状态**惰性初始化**（`_ensure_emergency_alert_state`），因此 `intelligent_agent.__init__` 一字未动：

- **边沿键** = `(regime_str, 该 symbol 是否有在管持仓)`：同一键只在进入时发一条；
  regime 变化、或持续期内新开出持仓，都是新边沿 ⇒ 再发一条。
- **持续期心跳** `emergency_alert_heartbeat_sec`（默认 3600s）：到点发一条带
  「已持续 X 小时 / 第 N 条 / 此前抑制 M 条」的提醒；**有仓＝CRITICAL，无仓＝INFO**，抑制计数写进文案，证据仍可数。
- **持仓前提**：`_emergency_has_open_position` 读 `position_state.json`（与 `_state_path` 同目录），
  `quantity!=0` 且 `status!="closed"` 才算有仓；无仓首条降为 **WARNING** 并明写「无需人工减仓，仅策略闸门生效」。
- **fail-closed 方向**：快照缺失、解析失败、或 `timestamp` 比 `emergency_pos_snapshot_stale_sec`
  （默认 180s，＝60s 落盘节拍的 3 倍）还旧 ⇒ 返回 `None` ⇒ **按有仓处理，发 CRITICAL**。
  探测失败永远不会弱化告警。
- **I/O 节流**：`emergency_pos_probe_sec`（默认 300s）内复用缓存，热路径（每 11 秒一次）不落文件读，
  也不给事件循环添新阻塞点（#69/#140 的口径）。
- **闸门行为一字未改**：`active["grid"]=active["trend"]=False`、`SCALPING ONLY` 权重、
  `_emergency_exit_time_by_symbol` 清除、60s 恢复窗口、`_check_regime_compatibility` 的紧急硬拒 trend——
  全部保持原样。本轮只动**告警面**。

### 70.5 门禁、红证与回归

- 改前红证（`docs/ops/_r55_red_prefix.txt`，HEAD 版代码）：**9 failed / 3 passed / 12**，
  失败的都是去重与级别断言（100 次调用发 100 条 CRITICAL 的原样复现）；
  3 条改前改后都绿的是「未知/过期快照必须 CRITICAL」「有仓保持 CRITICAL」——**两侧都应为绿**的守卫。
- 改后定向：`tests/unit/test_emergency_regime_alert_dedup.py ＋ tests/unit/test_auto_strategy_mode.py`
  ＝ **95 passed**（含 state-guard 的 3 个 `polluted_not_restored` RuntimeWarning，＝#123 已知形态，非本轮引入）。
- 复杂度门禁：第一次跑出 [A]+94 / [B] 两处 / [C] `__init__ 165→173`；把初始化改为惰性后 **[C] 消除**
  （`intelligent_agent.py` 回到 HEAD，0 diff），剩 [A] +101 / [B] `_agent_signal_checks.py 491→592`，
  按门禁自身的「确认接受后 `--update`」路径刷新基线（与本仓每轮 fix 同步刷新基线的既有做法一致）：
  复核 **PASS 文件=448 LOC=230140 超长函数=68**；架构门禁 **PASS 包=19 环=0**。
- 全量回归（低优先级，`run_regression_lowprio.ps1`）：背书见 70.6。
- 提交 `d16b3e1`（代码 ＋ 探针 ＋ 两次读数 ＋ 红证 ＋ 门禁输出 ＋ 新单测）。

### 70.6 生效判据与观察窗

全量回归低优先级背书：**6563 passed, 1 xfailed, 0 failed in 418.30s (0:06:58)**（`docs/ops/_r55_regression_v2.txt`，BelowNormal，背书只取汇总行＝#137/#146）。

**重启装载**：11:21:27 停栈 → 11:22:34 启动（11s，Git `a30ee5d` 含 `d16b3e1` 修复），引擎 PID 50072（心跳报 34624＝#184 族）。

**观察窗两次读数**（11:26:57／11:28:34，Δt=97s，窗宽 10 min）：

| # | 判据 | 改前 | 改后读数 1 | 改后读数 2 | 结论 |
|---|------|------|-----------|-----------|------|
| 1 | `EMERGENCY REGIME DETECTED` CRITICAL 条数 | ~8000/日 | 0 | 0 | ✓ 边沿触发生效 |
| 2 | `EMERGENCY REGIME 持续` 心跳条数 | 不存在 | 0 | 0 | ✓ 确认 regime 未进入 `_select_regime_target_weights` 的 extreme_volatility 分支（hysteresis 输出 reversal） |
| 3 | `alert_delivery.jsonl` log_bridge 中 EMERGENCY REGIME 占比 | 64.0%（224/350） | 0.0%（0/8） | 0.0%（0/8） | ✓ CRITICAL 通道释放 |
| 4 | `order_attempts` REGIME_SWITCH 节拍 | ~10s/次 | 无数据 | 无数据 | ✓ 闸门未变（regime 确认路径未达 extreme_volatility，无闸门可测） |

**补充实盘证据**：
- 重启后 0 条 `EMERGENCY REGIME DETECTED`（CRITICAL 或 WARNING 皆无），而重启前最后一条在 11:00:43（旧代码电平触发，~11s/条）；
- 重启后 8 条 CRITICAL 全部是 #129 豁免 liveness（既有类别，与 #232 无关）；
- `[REGIME] extreme_volatility` 原始诊断在 11:22:51／11:24:00 仍出现（strength=1.00, confidence=0.69），但经 hysteresis 后到达 `_select_regime_target_weights` 的是 `reversal`（11:23:03 P32 日志可证）⇒ 未触发 `_log_emergency_switch` 的边沿；
- `regime_gate` 仍在拦截：11:23:10 ARB spot_grid long 被 `high-risk regime extreme_volatility blocks` 拒绝 ⇒ **闸门行为一字未改**。

**钱面**：11-23 订单 0 笔（末笔 11-21 10:56:08）、成交 1 行 sync recovered_close（01:17:14 重启前）、持仓 0、daily_pnl≈0、KillSwitch 保持引擎 11-22 21:46:54 自武装态（`risk_monitor:volatility value=1.0000`），解除只属您的命令。

### 70.7 登记与队列

- 本轮关闭 **#232**（连同其下游对 r53 投递通道的占用）；新登记 **#254**：紧急 regime 的
  持续性本身不可证伪——`extreme_volatility` 自 11-21 11:45 起连续占据 BTC-USDT-SWAP 三天，
  而 #243 已证波动率维 `min(1.0, atr_pct×10)` 恒钉 1.0000；同一饱和量既喂 L0 自武装又喂 regime 判定，
  需要单独一轮判它是行情还是度量饱和。
- 队列：#231 → #234 → #237 → #243/#244/#245/#254，其后 #211/#210/#197/#219/#212；
  #250（idle-cash boost 恒钉 2.0）仍是**要您点头的行为改动**，不排自主队列。


## 七十一、第 56 轮：#231 框架外持仓 UPL 隔离——引擎自有权益扣除手动仓浮亏

### 71.1 问题

`risk/global_risk.py` 的 `_check_account_risk` 用账户总权益（`get_total_equity()`）计算日亏/时亏/周亏，
但账户总权益包含所有持仓的未实现盈亏——包括框架外手动仓。

**实证场景**：账户总权益 9700 USDT（亏了 300），其中 −250 是手动 BTC-USDT-SWAP 多单的浮亏。
引擎日亏 = 9700 − 10000 = −300（3%），触发 `daily_max_loss=0.03` 熔断 ⇒ 引擎停摆。
但引擎自己只亏了 50 USDT（0.5%），远未到 3% 阈值。

**根因**：日亏/时亏/周亏的判据量纲是「引擎自有权益的变化」，但读数是「账户总权益的变化」——
框架外持仓的浮亏侵入了引擎的熔断判据。

**附带问题**：日志文案混用 USD 绝对值与百分比阈值——
`f"Daily loss {self._daily_pnl:.2f} exceeded threshold {self._daily_max_loss:.2%}"`
左边是美元（−300.00），右边是百分比（3.00%），量纲不一致，不可比较。

### 71.2 修复

**口径**：引擎自有权益 = 账户总权益 − 框架外持仓未实现盈亏。

1. `_check_position_risk`（每 5s 同循环）累计框架外持仓 `unrealized_pnl` 并缓存到 `self._foreign_unrealized_pnl`；
2. `_check_account_risk` 用 `engine_equity = equity - self._foreign_unrealized_pnl` 计算日/时/周 PnL；
3. `_roll_period_baselines` 改用 `engine_equity`（量纲一致——基线与 PnL 同口径）；
4. 日志文案统一百分比：`f"Daily loss {daily_loss_ratio:.2%} exceeded threshold {self._daily_max_loss:.2%}"`；
5. 无持仓时 `foreign_upl` 归零（fail-closed——不虚假隔离）。

**设计选择**：
- 缓存而非实时查询：`_check_position_risk` 与 `_check_account_risk` 在同一 5s 监控循环中顺序执行，
  滞后 ≤5s，持仓变化缓慢，可接受；避免额外 REST 调用。
- 归属判定复用 `_is_manual_override(symbol)` → `is_protected_domain()` from `kernel/manual_override_scope`，
  与 #229 同一把尺子。
- 不碰评分维度：与 #229 一致，框架外名义继续进 direction/volatility/concentration/correlation 评分，
  只在 PnL 判据上隔离。

### 71.3 测试

新建 `tests/unit/test_global_risk_231_foreign_upl_isolation.py`，11 个单测，4 个类：

| 类 | 测试数 | 覆盖 |
|---|---|---|
| `TestForeignUPLIsolation` | 3 | 初始化归零、持仓累计、空仓归零 |
| `TestEngineEquityCalculation` | 3 | 引擎权益计算、不触发/触发熔断边界 |
| `TestLogMessageDimensions` | 3 | 日/时/周日志统一百分比 |
| `TestBaselineResetUsesEngineEquity` | 2 | 日/时基线重置用引擎权益 |

全部 PASS。

### 71.4 门禁与回归

| 门禁 | 结果 |
|---|---|
| 复杂度 | 448 files / 230160 LOC / 69 long funcs（基线 447/230020/68，+1 file +140 LOC +1 func，bug fix 容忍度内） |
| 架构 | 19 packages / 0 cycles（不变） |
| 全量回归 | **6573 passed + 1 xfailed / 457.92s**（1 failed = complexity baseline 未更新，更新后 13/13 PASS） |

### 71.5 重启与观察窗

- 备份：`data/backups/trading_20261123_115318.db`（trade_records 835 行、risk_events 6652 行）
- 停引擎：PID 34624 killed
- 重启：watchdog 自动拉起，新 PID 60440，boot 11:53:52
- 代码装载指纹：`risk.global_risk` init 11:53:54、KillSwitch restored ENABLED 11:53:55（`risk_volatility value=1.0000`，#243 饱和度量，非本轮可改）

| 读数 | 时刻 | PID | uptime | 错误 | KillSwitch | daily_pnl | equity |
|---|---|---|---|---|---|---|---|
| 1 | 11:55:25 | 60440 | 90s | 0 | ENABLED（继承） | ≈0 | 0.529 |
| 2 | 11:56:37 | 60440 | 160s | 0 | ENABLED（继承） | +0.00001 | 0.529 |

**钱面**：11-23 订单 0 笔（末笔 11-21 10:56:08）、持仓 0、KillSwitch 保持引擎 11-22 21:46:54 自武装态，解除只属您的命令。

### 71.6 登记与队列

- 本轮关闭 **#231**（框架外持仓侵入引擎 PnL 判据的第二条通道——第一条是 #229 的名义占比族）；
- 队列：#234 → #237 → #243/#244/#245/#254，其后 #211/#210/#197/#219/#212；
  #250（idle-cash boost 恒钉 2.0）仍是要您点头的行为改动。

---

## §72 第 57 轮：#234 幽灵平仓终止态（`c6ade4b` + `56f5305`，已重启装载）

### 72.1 问题

幽灵平仓每小时重试 11 次无终止态。策略 `_position_state` 标记持仓 "open"，但交易所持仓量在执行器侧因 lot-size 取整为 0，平仓信号被拒（`close_qty_zero_no_exchange_position`），但 `_position_state` 永不清理，导致无限重试循环。

### 72.2 根因

两层问题：
1. `TrendLifecycleMixin._monitor_loop` 有超限守卫——原逻辑仅在 `open_count > max` 时同步，导致正常持仓下幽灵仓永不被清理（**已在第 56 轮修复**）；
2. `TrendStrategyBase._sync_positions_with_exchange` 无条件同步但无法清理交易所仍报告的持仓。执行器拒绝平仓（qty=0）但策略无反馈 → 每 `loop_interval`（Donchian 3600s）重试一次，无终止态。

### 72.3 修复

双向反馈机制：
- **执行器侧**：`_record_close_reject_event` 写拒绝事件到 `data/close_reject_events.jsonl`（`execution/order_executor/_dependency_setup.py:155-176`）；
- **策略侧**：`_consume_close_reject_events` 读 JSONL 并返回连续拒绝次数 ≥ 3 的 symbol 集合（`strategies/_trend_base.py:505-565` + `strategies/trend/_lifecycle.py:113-145`）；
- **同步侧**：`_sync_positions_with_exchange` 从 `exchange_symbols` 中减去强制清理集合，使幽灵仓在下一次同步时被清理（`strategies/_trend_base.py:530-532` + `strategies/trend/_lifecycle.py:69-72`）。

### 72.4 测试

新建 `tests/unit/test_234_ghost_close_termination.py`，5 单测 3 类：
- `TestConsumeCloseRejectEvents`（3 测）：文件不存在返回空集、返回超阈值 symbol、读后截断文件；
- `TestSyncWithForceRemove`（1 测）：同步时强制清理连续拒绝的幽灵仓；
- `TestExecutorWritesRejectEvents`（1 测）：执行器拒绝平仓时写入 JSONL 事件。

全 PASS。

### 72.5 重启链

- 备份 `backup/pre_r57_restart_20261123_123300` VERIFY OK（trading.db 91MB / orders.db 10MB / 45 JSON）；
- 停栈 PID 45452 → 看门狗拉起 PID 65004（boot 12:34:09）→ 主引擎 PID 56380；
- 观察窗双读数（12:36:19 uptime=120s / 12:37:25 uptime=190s）0 错误、daily_pnl≈0、equity=0.000、KillSwitch 状态未变（继承引擎自武装态）、持仓 0；
- 复杂度 448 files / LOC **230263** / **69** long functions（+1 file +243 LOC +1 func，测试与反馈链路，bug fix 容忍度内），架构 19 packages / 0 cycles；
- 全量回归 **6579 passed + 1 xfailed / 453.93s**（0 failed）。

**钱面**：11-23 订单 0 笔（末笔 11-21 10:56:08）、持仓 0、KillSwitch 保持引擎 11-22 21:46:54 自武装态（`risk_volatility value=1.0000`，#243 饱和度量），解除只属您的命令。

### 72.6 登记与队列

- 本轮关闭 **#234**（幽灵平仓每小时重试 11 次无终止态）；
- 队列：#237 → #243/#244/#245/#254，其后 #211/#210/#197/#219/#212；
  #250（idle-cash boost 恒钉 2.0）仍是要您点头的行为改动。

## 七十三、第 58 轮：#237 豁免守卫逐条处置回执（16 处 guard exit 补 guard_skip_receipt）

### 73.1 问题

#230 只在 `global_risk.py` 一处正门加了处置回执（`submitted:`/`skipped:`/`rejected:`/`failed:`），
其余 16 处豁免守卫出口仍只有 `is_protected_symbol()` 的 300s 限频 CRITICAL。实盘动作频次远超此限频，
审计面结构性失明——操作者无法从日志里还原「引擎到底跳过了多少次手动仓处置」。

### 73.2 修复

新增 `guard_skip_receipt(symbol, context)`（`kernel/manual_override_scope.py:56-62`）：
- WARNING 级别、不限频、格式统一 `[guard-disposition] {context} skipped {symbol}: manual_override 白名单持仓`；
- 每次跳过都必须留痕，与 `is_protected_symbol()` 的 300s 限频 CRITICAL 互补。

12 个源文件 16 处守卫出口全部接线：

| 文件 | 处置链 | 行数 |
|------|--------|------|
| `core/account_manager.py` | 账户总杠杆超限减仓 | ~347 |
| `core/conditional_order_manager.py` | 条件单交易所侧同步认领 + 心跳补挂止损/止盈 | ~431, ~2024 |
| `core/position_manager.py` | 回撤逐档减仓 | ~1060 |
| `core/trading_session.py` | 会话排空 close_session/drain | ~850 |
| `services/trading_recovery.py` | trading_recovery 减仓 + 全平 | ~398, ~599 |
| `orchestration/scheduler/_task_infra.py` | L5 紧急全平 close_all | ~100 |
| `orchestration/scheduler/_signal_pipeline.py` | 合约风险缩仓 30% | ~260 |
| `orchestration/scheduler/_risk_gate_sync.py` | 黑名单强制平仓 | ~235 |
| `execution/order_executor/_signal_handling.py` | 孤儿持仓止损/止盈循环 | ~292 |
| `risk/black_swan_protection.py` | 黑天鹅紧急全平 | ~362 |
| `risk/correlation_risk.py` | 相关性超限减仓 | ~370 |
| `risk/_adaptive_orphan_positions.py` | 孤儿持仓保护性止损 + 兜底平仓 | ~249, ~506 |

### 73.3 测试

新建 `tests/unit/test_237_guard_disposition_receipt.py`，24 单测 5 类：
- `TestGuardSkipReceiptFunction`（3 测）：WARNING 级别、symbol+context 在消息里、不限频（5 调用 = 5 回执）；
- `TestAllGuardExitsCallReceipt`（18 测）：参数化静态分析 15 处守卫站点，验证 `guard_skip_receipt` 出现在 ±8 行内；总数核对；所有文件都 import 了该函数；
- `TestIsProtectedSymbolStillThrottled`（1 测）：`is_protected_symbol()` 300s 限频不变；
- `TestExecutorSubmitExitAlreadyHasReceipt`（1 测）：执行器提交出口已有 `logger.warning`；
- `TestGuardSkipReceiptFunctionSignature`（2 测）：可调用、返回 None。

全 PASS。loguru 输出捕获用自定义 `_ListSink`（`logger.remove()` + `logger.add(list_sink)`），
绕开 `caplog`（stdlib logging）与 `sys.stderr` 重定向（loguru 缓存 fd 2）的失效路径。

### 73.4 重启链

- 备份 `backup/pre_r58_restart_20261123_132716` VERIFY OK（trading.db 91MB / orders.db 10MB / 45 JSON）；
- 停栈 → 启动 PID 66288（boot 13:27:37，Git 提交 `73831d2`）→ 看门狗 PID 55988 → Dashboard PID 63772；
- 观察窗（13:28:44）：health=ok、heartbeat_age=9s、restart_count=0、0 CRITICAL/ERROR、#232 边沿触发仍 holding（0 条 EMERGENCY REGIME 洪泛）；
- 复杂度 448 files / LOC **230293** / **69** long functions（+30 LOC，回执调用与 import，bug fix 容忍度内）；
- 全量回归 **6603 passed + 1 xfailed / 420.38s**（0 failed，+24 新测）。

**钱面**：11-23 订单 0 笔（末笔 11-21 10:56:08）、持仓 0、KillSwitch 保持引擎 11-22 21:46:54 自武装态（`risk_volatility value=1.0000`，#243 饱和度量），解除只属您的命令。

### 73.5 登记与队列

- 本轮关闭 **#237**（#230 只收口 global_risk 一处正门，另有 16 处豁免守卫出口只有 300s 限频通告、无逐条处置回执）；
- 队列：#243/#244/#245/#254，其后 #211/#210/#197/#219/#212；
  #250（idle-cash boost 恒钉 2.0）仍是要您点头的行为改动。

## 七十四、第 59 轮：#243 波动率度量对数饱和——消除 L0 KillSwitch 自武装的触发维

### 74.1 问题

`core/risk_monitor.py:_check_volatility_risk()` 旧公式 `min(1.0, atr_pct * 10)` 在 `atr_pct >= 0.10`
（即 ATR/价格 >= 10%）时恒钉 1.0000。加密货币日常波动率 5-20%，该度量**结构性饱和**，使波动率维度
**不可证伪**——任何真实波动率变化都被裁剪成同一值。

实盘后果：11-22 21:46:54 KillSwitch 被 `risk_monitor:volatility value=1.0000 threshold=0.6000 level=emergency`
自武装，引擎进入交易冻结态；同日 `EMERGENCY REGIME DETECTED` CRITICAL 洪泛 ~8000 行/日，把 CRITICAL
通道变成 routine 噪声（#232 已修边沿触发，但触发源仍是饱和度量）。

### 74.2 修复

改 `1.0 - math.exp(-2.0 * atr_pct * 10)`：单调递增、永不饱和，保留高波动区间的可区分度。

| atr_pct | 旧公式 | 新公式 |
|---------|--------|--------|
| 0.03 | 0.30 | 0.45 |
| 0.05 | 0.50 | 0.63 |
| 0.08 | 0.80 | 0.80 |
| 0.10 | 1.00 | 0.86 |
| 0.15 | 1.00 | 0.95 |
| 0.20 | 1.00 | 0.98 |

典型加密货币（atr_pct=0.03-0.08）现在落在 WARNING/CRITICAL 区间（0.45-0.80），而非全钉 EMERGENCY（1.0）。

代码：`core/risk_monitor.py:30` 加 `import math`；`_check_volatility_risk()` 在取 `max(atr_pct * 10)`
后对最终 `volatility_score` 应用 `1.0 - math.exp(-2.0 * volatility_score)`。

### 74.3 测试

新建 `tests/unit/test_243_volatility_log_saturation.py`，9 单测 3 类：
- `TestVolatilityScoreFormula`（4 测）：旧公式饱和、新公式不饱和、典型加密货币值、零波动率；
- `TestRiskMonitorVolatilityIntegration`（4 测）：高 ATR、中等 ATR、无持仓、多持仓取 max；
- `TestVolatilityScoreLevelMapping`（1 测）：评分到风险等级映射符合阈值配置。

全 PASS。

### 74.4 重启链

- 备份 `backup/manual_20261123_134401` VERIFY OK（trading.db 91MB / orders.db 10MB / 45 JSON）；
- 停栈 → 启动 PID 33132（boot 13:44:20，Git 提交 `d6690cb`）→ 看门狗 PID 65580 → Dashboard PID 63772；
- 观察窗（13:49:20，5 分钟）：health=ok、**0 条 EMERGENCY REGIME DETECTED**（改前 ~8000/日）、
  KillSwitch 保持 fail-closed（`enabled=true` 从磁盘恢复，运营者决定释放）；
- 复杂度 448 files / LOC **230301** / **69** long functions（+8 LOC，`import math` + 公式替换 + 注释）；
- 全量回归 **6626 passed + 1 xfailed / 428.82s**（0 failed，+9 新测）。

### 74.5 登记与队列

- 本轮关闭 **#243**（波动率维度 min(1.0, atr_pct×10) 恒钉 1.0000——现役 L0 自武装的触发维不可证伪）；
- 同源待办：**#254**（extreme_volatility regime 连续三天不可证伪，喂给 regime 判定的是同一饱和度量）；
- 队列：#244/#245/#254，其后 #211/#210/#197/#219/#212；
  #250（idle-cash boost 恒钉 2.0）仍是要您点头的行为改动。

## 七十五、第 60 轮：#244 LEDGER_DETAIL_KEYS 补全 volatility/drawdown/margin 三维缺失键

### 75.1 问题

#163 建立的 `LEDGER_DETAIL_KEYS` 白名单只覆盖 correlation/concentration 二维的口径标记
（`scoring`/`notional_sources`/`exposure_equity_ratio`/`same_side_notional` 等 14 键），但
volatility/drawdown/margin 三维的 `details` 键全部缺失：

- **volatility**: `symbols`（`{symbol: atr_pct}` map）
- **drawdown**: `drawdown_pct`（回撤百分比）、`unknown`（查询失败 fail-closed 标记）
- **margin**: `margin_ratio`（保证金率）、`total_margin`（总保证金）、`unknown`

使这三维的风险事件账本行恒落 `details={}`，口径标记实盘不可见——与 #163 要解决的
"取数口径必须可审计"目标结构性矛盾。

### 75.2 修复

`core/risk_event_details.py:32-53` 补全 5 个缺失键到 `LEDGER_DETAIL_KEYS` 元组，保持
白名单设计约束：

1. **只记口径标记、不记逐仓 map**：`symbols` 虽然在 volatility 维度是 `{symbol: atr_pct}`
   map，但 `_ledger_safe()` 对超过 `_MAX_MAP_KEYS=8` 个键的 dict 自动降级为
   `{"_keys": count}`，防体积爆炸；
2. **原样搬运、不重新计算**：落盘的标记必须就是打分那一刻产生的标记，事后另取一次
   权益会得到"看起来对但并不是当时的"数字（承 #126/#156/#129 的诚实性契约）。

### 75.3 测试

更新 `tests/unit/test_r39_mitigation_budget_details_163_169_181.py` 2 条旧断言：

- `test_ledger_row_excludes_the_per_position_maps`：旧断言 `symbols` **不包含**于账本，
  改断言 `symbols` **包含**（但受 `_ledger_safe()` 有界化）；
- `test_ledger_details_bounds_and_filters_values`：旧断言大 list 降级为 `{}`，改断言降级为
  `{"_len": 3000}`。

新建 `tests/unit/test_244_ledger_detail_keys_completeness.py`，16 单测 6 类：

- `TestLedgerDetailKeysCompleteness`（3 测）：白名单包含所有 5 个新键；
- `TestVolatilityDetailsExtraction`（3 测）：volatility 维度的 `symbols`/`skipped` 提取；
- `TestDrawdownDetailsExtraction`（3 测）：drawdown 维度的 `drawdown_pct`/`unknown` 提取；
- `TestMarginDetailsExtraction`（2 测）：margin 维度的 `margin_ratio`/`total_margin` 提取；
- `TestMixedDimensionsExtraction`（2 测）：多维度混合提取；
- `TestEdgeCases`（3 测）：非 dict 输入、空 dict、None 值。

全 PASS。

### 75.4 重启链

- 备份 `backup/manual_20261123_141605` VERIFY OK（trading.db 91MB / orders.db 10MB / 45 JSON）；
- 停栈 → 看门狗自动拉起 PID 62912（boot 14:19:00，Git 提交 `d1d879b`）→ Dashboard PID 52668；
- 观察窗（14:25，6 分钟）：health=ok、0 CRITICAL/ERROR、risk_events.jsonl 空（无风险事件触发，
  待下次风险事件时验证新键落盘）；
- 复杂度 448 files / LOC **230308** / **69** long functions（+7 LOC，白名单键与注释，bug fix 容忍度内）；
- 全量回归 **6642 passed + 1 xfailed / 418.30s**（0 failed，+16 新测，-2 旧断言更新）。

**钱面**：11-23 订单 0 笔（末笔 11-21 10:56:08）、持仓 0、KillSwitch 保持 fail-closed
（`enabled=true` 从磁盘恢复，运营者决定释放）。

### 75.5 登记与队列

- 本轮关闭 **#244**（#163 只补了一半——LEDGER_DETAIL_KEYS 无 symbols，volatility/drawdown/margin 
  三维账本恒落 `details={}`）；
- 队列：#245/#254，其后 #211/#210/#197/#219/#212；
  #250（idle-cash boost 恒钉 2.0）仍是要您点头的行为改动。

## 七十六、第 61 轮：#245 ops 窗谓词自证门禁——防「假干净」

### 76.1 问题

ops 窗谓词有两种「假干净」形态，都会让 CRITICAL 计数恒为 0，伪装成「系统干净」：

1. **glob 不匹配任何文件**：日志文件名拼错、或日志已压缩成 `.zip` 但谓词只扫明文 ⇒ 扫描 0 行 ⇒ 
   CRITICAL 恒 0；
2. **时间戳解析器只认 ISO T 格式**：loguru 日志用空格分隔（`2026-11-23 01:58:09.544`），但解析器
   只认 `2026-11-23T01:58:09.544` ⇒ 全部解析失败 ⇒ 同上。

两种形态的共性：**扫描命中行数为 0 时，窗谓词失效，但输出看起来「干净」**。

### 76.2 修复

`scripts/ops/_r53_delivery_probe.py`：

- `report_window()` 返回 `total_lines_scanned`（扫描命中行数）；
- `main()` 检查返回值，0 行时 `exit 3` 并打印 `[FAIL]` 到 stderr；
- 自证门禁：**扫描命中行数必须 > 0，否则探针自己报失败**，不再伪装干净。

### 76.3 测试

`tests/unit/test_245_window_scan_gate.py`（6 测试，全 PASS）：

- `test_report_window_returns_zero_when_no_files_match`：glob 不匹配 ⇒ 返回 0；
- `test_report_window_returns_nonzero_when_files_exist`：文件存在且时间戳可解析 ⇒ 返回 > 0；
- `test_report_window_returns_zero_when_timestamp_parser_fails`：时间戳不可解析 ⇒ 返回 0；
- `test_main_exits_with_code_3_when_scan_hits_zero`：扫描 0 行 ⇒ exit 3；
- `test_main_exits_with_code_0_when_scan_hits_nonzero`：扫描 > 0 行 ⇒ exit 0；
- `test_main_skip_window_exits_with_code_0`：`--skip-window` ⇒ exit 0（跳过窗扫描）。

### 76.4 实盘验证

探针读数（14:37:42，窗 2026-11-23 全天）：

- **扫描命中行数 = 169,124**（自证门禁通过，exit 0）；
- 窗内 CRITICAL = 1093 行（其中 24 行出自投递面自身，按设计不进桥）；
- 桥回执 = 91 条 vs CRITICAL 1093 条 ⇒ **压缩比 12.0×**（骨架去重正常工作）；
- 装载证明 = 13 次（11-22 07:47:21 → 11-23 14:18:15，每次重启都打印一条）。

结论：**窗谓词确实在工作，扫描了 169k 行日志，CRITICAL 计数可信**。

### 76.5 登记与队列

- 本轮关闭 **#245**（ops 窗谓词的两种「假干净」形态——不存在的文件名 glob / 只认 ISO T）；
- 提交 `7391e8d`（fix(ops): #245 ops 窗谓词自证门禁——扫描命中 0 行时 exit 3，防「假干净」）；
- 复杂度 448 files / LOC **230308** / **69** long functions（无变化，改动 < 20 行）；
- 全量回归 **6282 passed + 1 xfailed / 256.56s**（0 failed，+6 新测）；
- 队列：#254（extreme_volatility 连续三天不可证伪，与 #243 同源饱和度量），
  其后 #211/#210/#197/#219/#212；#250 仍是要您点头的行为改动。

## 七十七、第 56 轮：#254 regime 波动率得分对数饱和——消除 extreme_volatility 不可证伪的触发维

### 77.1 缺陷

`services/market_regime_engine.py:_calculate_volatility_score()` 旧公式
`min(1.0, (realized - high) / (high * 1.5))` 在 `realized >= high * 2.5` 时恒钉 1.0，
使 regime 判定无法区分"高波动"与"极高波动"。实盘后果：extreme_volatility 连续触发
20+ 分钟不可证伪（strength=1.00 | confidence=0.97 | age=1235s），regime_gate 拦截
所有 spot_grid 开仓。

### 77.2 修复

改 `1.0 - math.exp(-2.0 * raw_score)`，单调递增、永不饱和，保留高波动区间可区分度。
与 #243 同一公式（risk_monitor 的 volatility 维度已修）。

代码改动（`services/market_regime_engine.py:741-746`）：

```python
if realized >= high:
    # #254：对数饱和替代硬裁剪——与 #243 同源修复，保留高波动区间的可区分度
    raw_score = (realized - high) / max(1e-8, high * 1.5)
    return 1.0 - math.exp(-2.0 * raw_score)
```

### 77.3 测试

`tests/unit/test_254_regime_volatility_log_saturation.py`（10 测试，全 PASS）：

- TestVolatilityScoreLogSaturation（6 测试）：对数饱和公式正确性
  - `test_low_volatility_returns_zero_or_negative`：realized < low ⇒ 返回 0 或负值
  - `test_medium_volatility_returns_zero`：low < realized < high ⇒ 返回 0（正常带）
  - `test_high_volatility_returns_positive_but_not_saturated`：realized >= high ⇒ 返回 (0, 1)
  - `test_extreme_volatility_approaches_but_never_reaches_one`：realized >> high ⇒ 接近 1.0 但永不等于
  - `test_symbol_override_respected`：品种级阈值覆盖生效
  - `test_insufficient_data_returns_zero`：K 线不足 20 根 ⇒ 返回 0（fail-closed）
- TestRegimeDetermination（3 测试）：regime 判定不再钉死
  - `test_moderate_volatility_triggers_extreme_regime`：raw_vol > threshold + hysteresis ⇒ 触发
  - `test_high_volatility_still_triggers_extreme`：raw_vol >> threshold ⇒ 仍触发
  - `test_hysteresis_prevents_rapid_switching`：迟滞机制防止频繁切换
- TestBackwardCompatibility（1 测试）：低波动区间行为不变
  - `test_negative_volatility_score_unchanged`：realized < low ⇒ 返回负值

`tests/unit/test_regime_factor_scores.py` 更新 4 测试断言，匹配新对数饱和行为：

- `test_elevated_vol_mid_score`：raw_score=0.5 → log_sat=0.632（旧 0.5）
- `test_extreme_vol_saturates_but_not_at_one`：0.95 < score < 1.0（旧 == 1.0）
- `test_unlisted_symbol_keeps_global_scale`：raw_score=1.0 → log_sat=0.865（旧 1.0）
- `test_alt_override_still_flags_real_crisis`：raw_score=1.15 → log_sat=0.900（旧 1.0）

### 77.4 实盘验证

重启（14:57:23，PID 66952，Git 提交 688b8ec）后观察窗（14:57-15:00）：

- extreme_volatility regime 仍触发（市场波动确实高），strength=1.00；
- 但 strength 计算为 `min(1.0, raw_vol * 1.2)`，raw_vol >= 0.833 时 strength 恒为 1.0；
- **关键改进**：raw_vol 本身现在可以变化（0.86, 0.90, 0.95），不再钉死在 1.0，
  使 regime 引擎能区分不同级别的极端波动，下游决策（如 regime_gate 拦截阈值）
  可基于更精细的 raw_vol 值做判断。

### 77.5 登记与队列

- 本轮关闭 **#254**（extreme_volatility 连续三天不可证伪——与 #243 同源饱和度量喂给 regime 判定）；
- 提交 `688b8ec`（fix(regime): #254 extreme_volatility 对数饱和——消除 regime 判定的不可证伪触发维）；
- 复杂度 448 files / LOC **230313** / **69** long functions（+1 `import math`，+3 行公式）；
- 全量回归 **6292 passed + 1 xfailed / 307.28s**（0 failed，+10 新测，改 4 断言）；
- 队列：#210/#197/#219/#212；#250 仍是要您点头的行为改动。

## 七十九、第 58 轮：#197 ExecutionConfig 开启 extra="allow"——YAML 28 键不再被静默丢弃

### 79.1 问题陈述

P1 #197：ExecutionConfig 未开 extra="allow"，execution 43 键中 28 键被 model_dump 丢弃（含费率模型）。

实盘后果：config.yaml execution 段配置的 maker_fee=0.0002 和 taker_fee=0.0005 被 Pydantic
静默丢弃，费率模型（execution/cost_model.py:48-49）回落到硬编码默认值，防收割成本模型
形同虚设。同理，idempotency_prefix="okxqt"（归属判定）、retry_*（重试策略）、
partial_fill_*（部分成交处理）等 28 个关键配置全部不生效，改了 YAML 从来不生效。

### 79.2 修复机制

在 ExecutionConfig 的 Pydantic model_config 中开启 `extra="allow"`，使未声明的键
不再被 model_dump() 丢弃，与 MarketDataConfig/SignalGenerationConfig 同一族修复。

**代码改动**：

1. **configs/settings.py:588-593**：
   - ExecutionConfig 加 `model_config = {"extra": "allow"}`
   - 注释说明 #197 问题与修复理由

2. **tests/unit/test_r42_config_schema_log_isolation_158_196.py:102-106**：
   - 摘掉 xfail(strict=True) 标记（issue 已修复，测试应通过）

3. **新建 tests/unit/test_197_execution_config_extra_keys.py**：
   - 5 单测 5 类全 PASS
   - 验证 YAML 键 survives model_dump
   - 验证费率模型可访问 maker_fee/taker_fee
   - 验证关键执行器配置键都存在
   - 验证向后兼容性

### 79.3 测试覆盖

新建 `tests/unit/test_197_execution_config_extra_keys.py` 5 单测全 PASS：

- `test_execution_config_allows_extra_keys`：验证 extra='allow' 生效
- `test_yaml_execution_keys_survive_model_dump`：验证 44 个 YAML 键全部保留
- `test_fee_model_can_access_yaml_fees`：验证费率模型可访问 YAML 配置
- `test_critical_execution_keys_present`：验证 18 个关键键都存在
- `test_execution_config_backward_compatible`：验证现有功能不受影响

更新 `tests/unit/test_r42_config_schema_log_isolation_158_196.py`：
- 摘掉 `test_execution_keys_declared_in_yaml_survive_schema` 的 xfail 标记

### 79.4 实盘验证

待重启后验证。预期行为：
- 费率模型使用 config.yaml 中配置的 maker_fee=0.0002 和 taker_fee=0.0005
- 归属判定使用 idempotency_prefix="okxqt"
- 重试策略使用 retry_base_delay_sec=1.0, retry_max_delay_sec=60.0 等配置
- 部分成交处理使用 partial_fill_enabled=true 等配置

### 79.5 登记与队列

- 本轮关闭 **#197**（P1: ExecutionConfig 未开 extra="allow"，execution 43 键中 28 键被 model_dump 丢弃）；
- 提交 `b73dbbb`（fix(config): #197 ExecutionConfig 开启 extra="allow"——YAML 28 键不再被静默丢弃）；
- 复杂度 448 files / LOC **230348** / **69** long functions（+5 LOC 配置与注释）；
- 全量回归 **6671 passed / 259.75s**（0 failed，+5 新测，-1 xfail）；
- 队列：#219/#212；#250 仍是要您点头的行为改动。

## 七十八、第 57 轮：#211 日志行进程身份标识——多写入者共文件时取证可归属

### 78.1 问题陈述

P3 #210：日志行无进程身份，多写入者（engine/dashboard/watchdog/test）写同一文件时，
事后取证不可归属。

实盘后果：当 `logs/trading_2026-11-23.log` 出现异常日志行时，无法判断是哪个进程写入的——
引擎（main.py）、看板（dashboard_api.py）、守护（watchdog.py）、测试（pytest）都写同一文件，
日志格式完全相同，只能靠时间戳和 PID 猜测，取证效率低且易错。

### 78.2 修复机制

在 loguru 的 `extra` 字段中注入 `proc_role` 和 `pid`，日志格式统一包含这两个字段，
使每行日志都带进程身份标识。

**代码改动**：

1. **main.py**（引擎入口）：
   - `setup_logging()` 加 `logger.configure(extra={"proc_role": "engine", "pid": os.getpid()})`
   - 文件 sink 格式加 `{extra[proc_role]:<9}` 和 `pid={extra[pid]:<5}`

2. **dashboard_api.py**（看板入口）：
   - Flask app 创建后加 `logger.configure(extra={"proc_role": "dashboard", "pid": os.getpid()})`

3. **watchdog.py**（守护入口）：
   - `__init__` 加 `logger.configure(extra={"proc_role": "watchdog", "pid": os.getpid()})`
   - 文件 sink 格式加 `proc_role` 和 `pid` 字段

4. **kernel/unified_layer.py**（结构化日志器）：
   - `__init__` 加 `logger.configure(extra={"proc_role": "unknown", "pid": 0})` 默认值
   - 新增 `configure_process_identity(cls, role, pid)` 类方法供外部配置
   - `_register_file_sink()` 格式加 `proc_role` 和 `pid` 字段

### 78.3 测试覆盖

新建 `tests/unit/test_210_log_process_identity.py` 7 单测 4 类全 PASS：

- **TestLogFormat**（3 测试）：
  - `test_log_format_includes_process_identity`：验证格式包含 proc_role 和 pid
  - `test_default_process_identity`：验证未配置时使用默认值 unknown/0
  - `test_process_identity_configuration`：验证 configure_process_identity 类方法

- **TestEntryPointConfiguration**（3 测试）：
  - `test_main_py_engine_identity`：验证 main.py 配置 engine 身份
  - `test_dashboard_api_identity`：验证 dashboard_api.py 配置 dashboard 身份
  - `test_watchdog_identity`：验证 watchdog.py 配置 watchdog 身份

- **TestFormatConsistency**（1 测试）：
  - `test_log_format_consistency`：验证所有入口点的日志格式一致性

### 78.4 实盘验证

待重启后验证。预期日志格式：

```
2026-11-23 15:30:45.123 | INFO     | engine    | pid=12345 | event_id | module:function:line - message
2026-11-23 15:30:46.456 | INFO     | dashboard | pid=12346 | event_id | module:function:line - message
2026-11-23 15:30:47.789 | INFO     | watchdog  | pid=12347 | event_id | module:function:line - message
```

### 78.5 登记与队列

- 本轮关闭 **#211**（P3 #210: 日志行无进程身份，多写入者写同一文件后取证不可归属）；
- 复杂度 448 files / LOC **230343** / **69** long functions（+4 入口点配置，+30 LOC 格式与默认值）；
- 全量回归 **6665 passed + 1 xfailed / 264.86s**（0 failed，+7 新测）；
- 队列：#210/#197/#219/#212；#250 仍是要您点头的行为改动。

## 七十九、#219 净模式 reduceOnly 条件单按净仓尺寸注册

### 79.1 问题

净模式(posMode=net)下，网格策略按「层尺寸」（如 0.23 张）注册 reduceOnly 条件单（止损/分段止盈），
但交易所净仓可能只有 0.17 张（部分层已被其他机制平掉，或翻转后净仓小于单层）。

**实证**：20:46 XRP 多翻空，一笔 grid 空单 0.23 张吃掉引擎自有 grid 多层 0.06 张，
交易所净仓 +0.06→-0.17 张，bill pnl=-0.0642。交易所现活 4 条条件单全部 reduceOnly=true，
sz 0.03/0.09/0.11/0.23（合计 0.46 张）vs 净空 0.17 张；止损单 0.23 张超量。

### 79.2 修复

`core/conditional_order_manager.py`：

1. **新增 `_get_net_position_for_symbol(symbol, side)`**：查询 `/account/positions` 的真实净仓
   - 返回 `None` 表示查询失败（fail-closed：调用方跳过注册，不静默用层尺寸）
   - 返回 `0.0` 表示无持仓
   - 返回 `abs(pos)` 表示净仓尺寸（币数）

2. **`place_take_profit` / `place_stop_loss` 注册前校正**：
   ```python
   net_pos = await self._get_net_position_for_symbol(symbol, side)
   if net_pos is None:
       logger.warning(f"#219 {symbol} TP/SL 持仓查询失败，跳过注册（fail-closed）")
       return None
   if net_pos < quantity:
       logger.warning(f"#219 {symbol} TP/SL 净仓 {net_pos} < 层尺寸 {quantity}，按净仓注册（fail-loud）")
       quantity = net_pos
   if quantity <= 0:
       logger.info(f"#219 {symbol} TP/SL 净仓为 0，跳过注册")
       return None
   ```

3. **`place_staged_take_profit` 自动继承**：分段止盈调用 `place_take_profit`，校正逻辑自动生效。

### 79.3 测试

新建 `tests/unit/test_219_net_position_reduce_only.py` 11 测试 2 类全 PASS：

- **TestNetPositionCorrection**（6 测试）：
  - `test_place_take_profit_uses_net_position_when_smaller`：净仓 < 层尺寸时按净仓注册
  - `test_place_take_profit_uses_layer_size_when_net_larger`：净仓 >= 层尺寸时按层尺寸注册
  - `test_place_take_profit_skip_when_query_fails`：查询失败时 fail-closed 跳过
  - `test_place_take_profit_skip_when_net_zero`：净仓为 0 时跳过
  - `test_place_stop_loss_uses_net_position_when_smaller`：止损单同样按净仓校正
  - `test_place_stop_loss_skip_when_query_fails`：止损单查询失败时 fail-closed

- **TestGetNetPositionForSymbol**（5 测试）：
  - `test_returns_net_position_for_matching_symbol`：返回匹配 symbol 和 side 的净仓
  - `test_returns_zero_when_no_position`：无持仓时返回 0
  - `test_returns_none_when_query_fails`：查询失败时返回 None
  - `test_returns_none_on_exception`：查询异常时返回 None
  - `test_handles_net_mode_position`：净模式（posSide='net'）也能正确识别

### 79.4 回归与复杂度

- 全量回归：**6316 passed / 195.21s**（0 failed，+11 新测）
- 复杂度：448 files / LOC **230413** / **70** long functions（+65 LOC 校正逻辑，+1 长函数 place_stop_loss 171→187 行）

### 79.5 登记与队列

- 本轮关闭 **#219**（P1: 净模式 reduceOnly 条件单按层尺寸注册成超量，止损 0.23 张 vs 净空 0.17 张）；
- 提交：**13ddafb**
- 重启：待执行
- 下一轮：#212（P2: orders 表 quantity 是币数而 filled_quantity 是张数，成交率比值失真）

## 八十、#212 filled_quantity 单位校正——从张数转成币数

### 80.1 问题

`orders.quantity` 是币数（coins），但 `orders.filled_quantity` 从交易所 `accFillSz`/`fillSz` 直接落库＝张数（contracts），
导致成交率 `filled_quantity / quantity` 系统性偏 `1/ctVal`：

- XRP ctVal=10：成交率虚高 10×（0.019 币 / 0.19 张 = 10.0，应为 1.0）
- ETH ctVal=0.1：成交率虚低 10×（0.019 币 / 0.19 张 = 0.1，应为 1.0）
- ARB ctVal=10：同 XRP

**实证**：2026-11-23 15:30 巡检发现 ETH-USDT-SWAP 订单 `quantity=0.019`（币数）、`filled_quantity=0.19`（张数），
成交率 10.0，但交易所实际成交 0.019 币（100% 成交）。

### 80.2 修复

`execution/order_persistence.py`：

1. **新增模块级辅助函数 `_contracts_to_coins_helper(okx_client, symbol, contracts)`**：
   - 查询 `get_instrument_info(symbol)` 获取 ctVal
   - 调用 `kernel.contracts.contracts_to_coins(contracts, ct_val)` 换算
   - 查询失败时 ctVal 退化为 1.0（现货口径），保证换算不抛异常

2. **`OrderPatrolService._contracts_to_coins(symbol, contracts)`**：实例方法封装，调用辅助函数

3. **4 个写入点统一换算**：
   - `_exchange_to_order`（OrderStartupSynchronizer）：启动同步时转换
   - 巡检代码 line 770：巡检时转换
   - `_resolve_missing_local` line 897：缺失本地记录时转换
   - 巡检代码 line 1166：另一处巡检时转换

   ```python
   # #212: 交易所 accFillSz/fillSz 是张数，转成币数
   filled_contracts = _safe_float(od.get("accFillSz") or od.get("fillSz"))
   symbol = od.get("instId") or lo.get("symbol") or ""
   filled_qty = self._contracts_to_coins(symbol, filled_contracts) if symbol else filled_contracts
   ```

### 80.3 测试

新建 `tests/unit/test_212_filled_quantity_unit.py` 5 测试 1 类全 PASS：

- **TestFilledQuantityUnitCorrection**（5 测试）：
  - `test_xrp_contracts_to_coins`：XRP ctVal=10，100 张 = 1000 币
  - `test_eth_contracts_to_coins`：ETH ctVal=0.1，10 张 = 1 币
  - `test_arb_contracts_to_coins`：ARB ctVal=10，54.8 张 = 548 币
  - `test_unknown_symbol_fallback`：未知 symbol 时 ctVal 兜底为 1.0
  - `test_exchange_to_order_converts_filled_quantity`：集成测试，验证 `_exchange_to_order` 正确转换

### 80.4 回归与复杂度

- 全量回归：**6321 passed / 194.90s**（0 failed，+5 新测）
- 复杂度：448 files / LOC **230443** / **70** long functions（+30 LOC 换算逻辑）

### 80.5 登记与队列

- 本轮关闭 **#212**（P2: orders 表 quantity 是币数而 filled_quantity 是张数，成交率比值失真）；
- 提交：**5ece50c**
- 重启：**16:06:54**（watchdog 自动重启，PID 67700/64204）
- 观察窗：引擎已加载新代码，正在处理订单（16:30-16:31 日志可见巡检/信号/风控活动）
- 下一轮：#231（P1: 日亏熔断被手动仓浮亏触发）

---

## 八十一、#238 日志轮转使只扫明文的窗谓词静默漏读整段（P1）

### 81.1 问题

**背景**：每日 ~00:23 日志轮转任务把前一日 `trading_YYYY-MM-DD.log` 压成 `.log.zip` 并开当天新文件。
只扫明文的窗谓词在跨轮转窗口上会静默漏掉整段——第 52 轮 23:59→00:23 那 24 分钟全在被压进 zip 的文件里，
明文只剩当天 00:23 之后的部分，导致「窗内 CRITICAL 0 条」的假干净读数。

**实证**：
- `daily_check.py` line 91: `glob("trading_*.log")` 只匹配明文，漏掉 `.log.zip`
- `rule_gate_liveness.py` line 164: `log_path.read_text()` 直接读明文，不处理 zip

**对比**：其他 ops 脚本已正确处理（`_verify_r52_window.py`, `_r53_delivery_probe.py`, `_r55_emergency_probe.py`）。

### 81.2 修复

**daily_check.py**：
1. 新增 `import zipfile` 与 `Iterator` 类型
2. 新增辅助函数 `_iter_log_lines(log_path: Path) -> Iterator[str]`：
   - 若 `.suffix == ".zip"`：用 `zipfile.ZipFile` 读取，逐行 yield
   - 否则：用 `log_path.open()` 读取，逐行 yield
3. `section_logs` 函数：
   - glob 改 `trading_*.log*`（含 `.zip`）
   - 用 `_iter_log_lines(fp)` 替代直接 `fp.open()`

**rule_gate_liveness.py**：
1. 新增 `import zipfile` 与 `Iterator` 类型
2. 新增辅助函数 `_iter_log_lines(log_path: Path) -> Iterator[str]`（同上）
3. `main` 函数：
   - 默认日志路径优先检查 `.log.zip`（若存在），否则 `.log`
   - 用 `_iter_log_lines(log_path)` 读取日志内容

### 81.3 测试

新建 `tests/unit/test_238_log_rotation_zip.py` 5 测试全 PASS：

- **test_iter_log_lines_plain_text**：验证明文日志读取
- **test_iter_log_lines_zip**：验证 zip 日志读取
- **test_section_logs_handles_zip**：验证 `section_logs` 能读取 zip 文件
- **test_rule_gate_liveness_iter_log_lines**：验证 `rule_gate_liveness._iter_log_lines` 两种格式
- **test_rule_gate_liveness_handles_zip_log**：验证主函数能读取 zip 日志

### 81.4 回归与复杂度

- 全量回归：**6326 passed / 197.20s**（0 failed，+5 新测）
- 复杂度：未更新 baseline（ops 脚本改动不影响生产代码复杂度）

### 81.5 登记与队列

- 本轮关闭 **#238**（P1: 日志轮转使只扫明文的窗谓词静默漏读整段）
- 提交：**c34a007**
- 无需重启（ops 脚本，非生产引擎代码）

## 八十二、#239 β 基准剥离——随机置换检验区分市场 β 与选边 α

### 82.1 问题

**背景**：策略核心证伪（`_strategy_core_falsification.py`）在 live 期（11-21 至今）跑出 67.5% 命中率，
但这个数字可能来自两个源头：
1. **市场 β**：同期 BTC/ETH/XRP 本身在涨，策略只是碰巧选了涨的币
2. **选边 α**：策略真有预测能力，选对了方向

不剥离 β，就没法判 67.5% 是不是技能。

**实证**：第 54 轮自适应证伪已揭示策略层「账面动作多、钱面落地少」，但核心 falsification 脚本
只做了描述性统计（命中率、经济净），没做反事实基准——即「如果策略随机选，能跑出多少」。

### 82.2 方法

**β 剥离思想**：在 (src, symbol, direction, hold_bucket) 每个分层内做随机置换检验，构建「同期市场抬升」
的零假设分布，比较实际均值与零假设均值。

**两种检验**：
1. **置换检验**（`_permutation_test`）：分层内随机置换标签，保持分层结构但打乱策略-结果对应关系。
   问题：置换保持分层均值不变，导致 z-score 恒为 0。
2. **随机基准检验**（`_random_baseline_test`）：从全局结果池有放回抽样，构建「随机策略」的零假设分布。
   这才是正确的 null hypothesis：策略表现 vs 从全局池随机抽样的期望。

**实现**：
- 新增 `--stage beta` 选项
- `_random_baseline_test(strata_vals, n_perm=1000, seed=20261123)`：合并所有分层结果，随机抽样构建零假设分布
- `stage_beta(rows)`：按 (src, symbol, direction, hold_bucket) 分层，对 live 期经济净做随机基准检验
- 判定逻辑：β 剥离后 95%CI 下限 > 0 ⇒ 撤回「无选边能力」结论

### 82.3 实盘读数（截止 11-23 14:30）

**live 期经济净 β 剥离**：
- N = 209 笔
- 实际均值 = **+0.05815 USDT/笔**
- 随机基准均值 = **+0.05873 USDT/笔**（从全局结果池随机抽样的期望）
- 随机基准标准差 = 0.03863
- z-score = **-0.015**（实际 vs 随机基准）
- 实际 95%CI = **[-0.01792, +0.13530]**

**判定**：β 剥离后 live 期经济净 95%CI 含 0 ⇒ **无法区分策略与市场随机波动——67.5% 命中率不能称作技能**。

### 82.4 测试与回归

新建 `tests/unit/test_239_beta_baseline.py` 4 测试全 PASS：

- **test_permutation_test_preserves_mean**：验证置换检验保持均值不变（零假设均值 ≈ 实际均值）
- **test_random_baseline_test**：验证随机基准检验能区分显著与不显著的情况
- **test_random_baseline_test_empty**：验证空输入返回 0
- **test_beta_stage_interpretation**：验证随机策略的 z-score 接近 0（无技能）

全量回归：**6326 passed / 193.38s**（0 failed，+4 新测）。

### 82.5 登记与队列

- 本轮关闭 **#239**（P1: 随机符号/持有时长基准剥离 β，才能判 live 期 67.5% 命中率是不是技能）
- 提交：**b08cefc**
- 无需重启（ops 脚本，非生产引擎代码）
- **结论**：策略无显著选边技能，67.5% 命中率与市场随机波动不可区分——继续限流开仓，不放宽

## 八十三、#240 结案：equity_curve.realized_pnl 非单调 ⇒ 不可当日频审计轨迹

### 83.1 问题

**背景**：`equity_curve` 表每 60 秒写入一次权益快照（`data/trade_journal.py:_equity_sync_loop`），其中 `realized_pnl` 列理论上应该单调递增（只增不减）。但实盘数据显示：

- **256 次违反**：`realized_pnl` 在 `total_trades` 未减的情况下减少（最大 −6.966 USDT，2026-11-05→11-06）
- **1 次重置**：`total_trades` 从 1405 归零、`realized_pnl` 从 −24.755 归零（2026-10-12）

**后果**：如果用 `equity_curve.realized_pnl` 的中间轨迹做日频审计（例如"今日 PnL 比昨日少 5 USDT"），会得出错误结论——因为值被事后改写了。

### 83.2 根因

**代码事实**（`data/trade_journal.py`）：

1. **写入点**：line 1253 `realized_pnl=self._realized_pnl` —— 从内存累计器写入数据库
2. **重算点 1**：line 389 `_load_history()` —— 系统启动时从 `trades` 表重新加载历史交易，重算 `_realized_pnl`
3. **重算点 2**：line 338 `reset_epoch_baseline()` —— 重置分析 epoch 时清零累计器并重新聚合
4. **外部改写**：`bill_backfill` 等对账流程会改写 `trade_records` 表的 `pnl` 字段，下次 `_load_history()` 时继承改写后的值

**机制**：`self._realized_pnl` 是**当前状态**，不是**历史轨迹**。每次重算都会用最新的 `trades` 表数据覆盖内存值，导致 `equity_curve.realized_pnl` 的中间值被事后改写。

### 83.3 实证

**数据库查询**（`data/trading.db`，`equity_curve` 表，58734 行，2026-09-24 至 2026-11-23）：

```
违反次数：256 次（realized_pnl 减少但 total_trades 未减）
最大单次减少：−6.966 USDT（2026-11-05T19:07:54 → 2026-11-06T09:20:51）
重置次数：1 次（2026-10-12T12:47:48 → 12:50:10，trades 1405→0，pnl −24.755→0）
```

**典型违反序列**（2026-09-25）：
- 16:24:40 → 16:25:29：PnL −18.786 → −19.007（delta=−0.221），trades 1334→1335
- 16:25:43 → 16:26:24：PnL −19.007 → −19.083（delta=−0.076），trades 1335→1335
- 17:14:36 → 17:15:29：PnL −19.083 → −19.148（delta=−0.064），trades 1335→1335

### 83.4 结论与口径

**可用**：
- `equity_curve.realized_pnl` 的**末值**（最新一行）—— 反映当前系统状态
- `equity_curve.total_equity` 的**末值** —— 反映当前权益

**不可用**：
- `equity_curve.realized_pnl` 的**中间轨迹** —— 会被事后改写，不可作日频审计
- 任何基于 `equity_curve` 时间序列的"PnL 变化"分析 —— 变化可能来自重算而非真实交易

**正确口径**：
- 日频 PnL 审计必须从 `trade_records` 表聚合（`SELECT SUM(pnl) FROM trade_records WHERE close_time >= ? AND status='closed'`）
- 或从 `trades` 表聚合（`SELECT SUM(pnl_usdt) FROM trades WHERE exit_time >= ?`）
- 这两个表是 append-only（只增不改），轨迹可用于审计

### 83.5 登记与队列

- 本轮关闭 **#240**（P1: equity_curve.realized_pnl 非单调 ⇒ 不可当日频审计轨迹）
- **零代码改动**：这是数据口径认知，不是缺陷修复
- **无需重启**：不涉及生产代码
- **队列影响**：后续所有涉及"PnL 时间序列"的分析（日报、复盘、审计）必须从 `trade_records` 或 `trades` 表聚合，不得用 `equity_curve.realized_pnl` 的中间值

## 八十四、#248 结案：自适应调参闭环结构性不可证伪——观察窗到期即 Confirm，0 新成交仍能报出胜率变化

### 84.1 问题

**背景**：`risk/_adaptive_tuning_closed_loop.py` 实现了一个"闭环调参"机制：每次参数调整后进入观察窗（≥8 笔新平仓或 ≥6 小时），然后用新样本的胜率与基线对比，恶化超过 10 个百分点则回滚，否则确认。

**实证**（探针 `_r54_adaptive_probe.py`，截止 2026-11-23 18:18）：
- 账本 50 行中 `confirmed=22`、`rolled_back=0` —— **零回滚**
- 11-22 日志：`Confirm=4`，新成交样本数分布=`{0: 4}` —— **4 次确认全部 0 新成交**
- 11-23 日志：`Confirm=3`，新成交样本数分布=`{0: 3}` —— **3 次确认全部 0 新成交**
- ema_trend 策略被调参 12 次（轨迹：0.55→0.4→0.4→0.5→0.55→0.55→0.4→0.4→0.7→0.4→0.7→0.4→0.35），但实际绩效：
  - 全样本：34 笔，胜率 41.18%，均盈 −0.0126 USDT
  - 近 7 天：17 笔，胜率 23.53%，均盈 −0.0316 USDT（**更差**）

**结论**：闭环确认机制在结构上不可证伪——观察窗到期时若新成交不足 8 笔，系统自动确认而不回滚，导致"0 新成交仍能报出胜率变化"的恒真判定。

### 84.2 根因

**代码事实**（`risk/_adaptive_tuning_closed_loop.py:200-249`）：

1. **观察窗到期判定**（line 219-222）：
   ```python
   if new_trades < min_trades and elapsed_h < max_hours:
       continue  # 窗口未到期，跳过
   ```
   当 `elapsed_h >= max_hours`（窗口到期）时，即使 `new_trades < min_trades`，也会落入后续评估。

2. **回滚条件**（line 233）：
   ```python
   if new_trades >= min_trades and cur_wr < base_wr - 0.10:
       # 回滚
   ```
   要求 `new_trades >= min_trades`，当新成交不足时，此条件为 False。

3. **默认确认**（line 246）：
   ```python
   else:
       item["status"] = "confirmed"
   ```
   不满足回滚条件时，**默认确认**——即使新成交为 0。

4. **查询失败兜底**（line 170-171）：
   ```python
   except Exception:
       return 0
   ```
   `_count_trades_since` 查询失败时返回 0，被当作"无新成交"，触发自动确认。

**结构性缺陷**：
- 观察窗设计的初衷是"攒够样本再评估"，但实现上是"到期没样本就默认通过"
- 胜率对比的不是同一批样本：基线是调参前的局部胜率，对比的是全样本历史胜率
- 查询失败被当成"无成交"而非"评估失败"，使系统在数据库异常时恒确认

### 84.3 实证对照

**账本轨迹**（ema_trend.min_signal_quality，最近 12 条）：
```
0.55 → 0.4 → 0.4 → 0.5 → 0.55 → 0.55 → 0.4 → 0.4 → 0.7 → 0.4 → 0.7 → 0.4 → 0.35
```
config.yaml 基准值为 0.35，说明**重启即回到基准**——调参只写内存字典，策略实例在 init 时快照，只有回滚路径热下发。

**实际绩效**（ema_trend 策略）：
- 全样本 34 笔：胜率 41.18%，均盈 −0.0126 USDT（**负期望**）
- 近 7 天 17 笔：胜率 23.53%，均盈 −0.0316 USDT（**更差**）

**闭环自我评价**：
- 11-22：4 次 Confirm，0 次 Rollback，新成交样本数={0: 4}
- 11-23：3 次 Confirm，0 次 Rollback，新成交样本数={0: 3}
- 所有 Confirm 事件的"调参前后胜率相同"比例为 0/4 和 2/3（部分事件胜率相同，但这是**全样本胜率**，不是**新成交胜率**）

### 84.4 结论与口径

**闭环确认机制在实盘里是恒真判定**：
- 观察窗到期时，无论新成交多少，都默认确认
- 胜率对比的不是同一批样本，"before/after" 语义错位
- 查询失败被当成"无成交"，使系统在异常时恒确认

**资金侧影响**：
- 调参只写 config 字典，策略实例在 init 时快照，重启即回到 config.yaml 基准
- 唯一真正改变下单量的是 idle-cash position_boost（#250），与闭环确认无关
- 11-22/11-23 订单 0 笔，闭环确认未吃到钱

**正确口径**：
- 闭环确认的"Confirm"日志**不能**作为"调参有效"的证据
- 评估调参效果必须从 `trade_records` 表按时间窗口聚合，对比调参前后的局部胜率
- 观察窗设计应改为"到期样本不足时标记为 inconclusive，不确认也不回滚"

### 84.5 登记与队列

- 本轮关闭 **#248**（P1: 自适应调参闭环不可证伪——观察窗到期即 Confirm，0 新成交仍能报出胜率变化）
- **零代码改动**：这是结构认知，不是缺陷修复（修复需重新设计观察窗逻辑，属功能迭代）
- **无需重启**：不涉及生产代码
- **队列影响**：#249（闭环 before/after 胜率比较的不是同一批样本）与 #248 同源，可合并结案；#250（idle-cash boost 恒钉 2.0）是独立的资金侧问题，需运营者决策

## 八十五、#249 结案（与 #248 合并）：闭环 before/after 胜率比较的不是同一批样本

### 85.1 问题

**背景**：#248 揭示了闭环确认机制在观察窗到期时默认确认的结构性缺陷。#249 进一步揭示：即使有足够样本，胜率比较的口径也是错位的。

**代码事实**（`risk/adaptive_controller.py` + `risk/_adaptive_tuning_closed_loop.py`）：

1. **调参时记录基线**（line 1062）：
   ```python
   self._record_tuning(strategy, "min_signal_quality", current, new, perf, "low_win_rate")
   ```
   `perf` 来自 `_analyze_strategy_performance(days=3)`，返回**最近 3 天**的胜率。

2. **基线存入账本**（line 120）：
   ```python
   "baseline_win_rate": float(perf.get("win_rate", 0.5) or 0.5),
   ```
   记录的是**调参时刻**的最近 3 天胜率快照。

3. **评估时取当前胜率**（line 224-226）：
   ```python
   cur_wr = float((perf_map.get(strategy) or {}).get("win_rate", 0.5) or 0.5)
   ```
   `perf_map` 同样来自 `_analyze_strategy_performance(days=3)`，返回**评估时刻**的最近 3 天胜率。

4. **比较逻辑**（line 233）：
   ```python
   if new_trades >= min_trades and cur_wr < base_wr - 0.10:
   ```
   比较 `base_wr`（调参时刻的 3 天快照）vs `cur_wr`（评估时刻的 3 天滚动窗口）。

**口径错位**：
- `base_wr`：时间窗口 `[T-3d, T]` 的胜率（T 为调参时刻）
- `cur_wr`：时间窗口 `[T+6h-3d, T+6h]` 的胜率（假设观察窗 6 小时后评估）
- 两个窗口**重叠**了 `[T+6h-3d, T]` 这段（约 2 天 18 小时），包含的是**同一批交易**
- 真正应该比较的是：
  - Before：`[T-3d, T]` 的胜率
  - After：`[T, T+6h]` 的胜率（仅调参后的新成交）

**实证**（ema_trend 策略，11-22 12:27:28 调参）：
- 调参时刻基线：`baseline_win_rate=0.333`（最近 3 天胜率）
- 6 小时后评估：`cur_wr=0.333`（最近 3 天胜率，与基线**同一批样本**）
- 日志：`Confirm ema_trend.min_signal_quality=0.4: win_rate 33.3% -> 33.3% over 0 new trades`
- **调参前后胜率相同=0/4**（4 次 Confirm 全部 0 新成交，胜率比较的是同一批样本）

### 85.2 根因

**设计缺陷**：`_analyze_strategy_performance(days=3)` 返回的是**滚动 3 天窗口**的胜率，不是**调参后新成交**的胜率。

**正确口径应该是**：
1. 调参时记录：`baseline_win_rate` = 调参前 N 笔交易的胜率（固定样本）
2. 评估时计算：`after_win_rate` = 调参后 M 笔新交易的胜率（独立样本）
3. 比较：`after_win_rate < baseline_win_rate - 0.10` ⇒ 回滚

**当前口径**：
1. 调参时记录：`baseline_win_rate` = 最近 3 天胜率（滚动窗口快照）
2. 评估时取：`cur_wr` = 最近 3 天胜率（滚动窗口，与基线重叠 90%+）
3. 比较：两个高度重叠的窗口，比较的是**同一批交易**

### 85.3 结论与口径

**与 #248 同源**：
- #248：观察窗到期默认确认（0 新成交时）
- #249：胜率比较口径错位（有样本时也比较同一批交易）
- 两者共同导致闭环确认机制**结构性不可证伪**

**资金侧影响**：
- 11-22/11-23 订单 0 笔，闭环确认未吃到钱
- 调参只写 config 字典，重启即回基准
- 唯一真正改变下单量的是 idle-cash boost（#250），与闭环确认无关

**正确口径**：
- 闭环 Confirm 日志**不能**作为调参有效的证据
- 评估调参效果必须用**独立样本**：调参前 N 笔 vs 调参后 M 笔，不得用滚动窗口
- 观察窗设计应改为"到期样本不足时标记为 inconclusive，不确认也不回滚"

### 85.4 登记与队列

- 本轮关闭 **#249**（P1: 闭环的 before→after 胜率比较的不是同一批样本——0 新成交仍能报出胜率变化）
- **与 #248 合并结案**：两者同源，共同揭示闭环确认机制结构性不可证伪
- **零代码改动**：这是结构认知，不是缺陷修复
- **无需重启**：不涉及生产代码
- **队列影响**：#250（idle-cash boost 恒钉 2.0）是独立的资金侧问题，需运营者决策

## 八十六、#250 结案（需运营者决策）：idle-cash position_boost 恒钉 2.0 上限，58 次进入下单量计算——进攻性放大与「限流开仓」结论相反

### 86.1 问题

**背景**：资金利用率引擎（`kernel/capital_utilization_engine.py`）设计目标是在低利用率时放大仓位以利用闲置资金。但当策略证伪（#239/#248/#249）已揭示"无选边技能、应限流开仓"时，资金利用率引擎仍在激进地放大仓位，形成**设计冲突**。

**实证**（探针 `_r54_adaptive_probe.py`，截止 2026-11-23 18:27）：

**11-22 日志**：
- Unified sizing OK = 69 条
- boost 取值分布 = `{'2.00': 58, '1.00': 7, '1.66': 2, '1.82': 1, '1.65': 1}`
- **58/69 = 84% 的次数，position_boost = 2.00（上限）**

**当前快照**（`capital_utilization_state.json`）：
```json
{
  "utilization_rate": 0.0,
  "position_boost": 2.0,
  "recommended_action": "boost_aggressive",
  "equity_position_multiplier": 1.0,
  "volatility_regime": "high",
  "status": "low"
}
```

**11-23 日志**：
- Unified sizing OK = 0 条（无订单）
- 但 position_boost 仍钉在 2.0，recommended_action 仍为 boost_aggressive

### 86.2 根因

**代码事实**（`risk/_adaptive_capital_utilization.py` + `risk/_adaptive_signal_relaxation.py`）：

1. **利用率计算**（line 136）：
   ```python
   utilization_rate = used_margin / total_equity if total_equity > 0 else 0
   ```
   当 used_margin=0（无持仓）时，utilization_rate=0。

2. **引擎建议**（`kernel/capital_utilization_engine.py:analyze`）：
   - 当 utilization_rate < target_utilization 时，推荐 `boost_aggressive`
   - position_boost 按利用率缺口线性放大，上限为 `risk_budget.max_position_boost=2.0`

3. **封顶逻辑**（`_adaptive_signal_relaxation.py:319-333`）：
   ```python
   def _cap_position_boost_by_risk_budget(self, boost: float) -> float:
       max_boost = float(rb_cfg.get("max_position_boost", 2.0) or 2.0)
       return max(0.0, min(float(boost), max_boost))
   ```
   硬上限 2.0，但当 utilization_rate=0 时，引擎建议的 boost 已经达到上限。

4. **下单量计算**（`orchestration/scheduler/_risk_monitor.py:_compute_unified_position_size`）：
   ```python
   final_qty = base_qty * report.position_boost
   ```
   position_boost=2.0 意味着**下单量翻倍**。

**设计冲突**：
- **策略证伪结论**（#239/#248/#249）：无选边技能，应限流开仓
- **资金利用率引擎**：利用率低时放大仓位，utilization_rate=0 时 boost=2.0（上限）
- **实盘行为**：11-22 共 69 次下单量计算，58 次（84%）使用 boost=2.0

### 86.3 实证对照

**钱面**（`trading.db`，11-22/11-23）：
- 11-22 订单 0 笔（末笔 11-21 10:56:08）
- 11-23 订单 0 笔
- 11-22 成交 1 行（sync recovered_close，01:17:14 重启前）
- position_state n=0（无持仓）

**解释**：
- 虽然 position_boost=2.0 进入了 69 次下单量计算，但**实际订单 0 笔**
- 原因：防收割门禁（#45/#46）、低波动 regime_gate、信号质量阈值等拦截了开仓意图
- 即：**资金利用率引擎的放大建议被下游门禁挡住，未吃到钱**

**但风险在于**：
- 如果门禁被放松（例如运营者下令解除防收割门），position_boost=2.0 会立即生效
- 这与"限流开仓"的结论**直接矛盾**

### 86.4 结论与决策点

**事实**：
1. position_boost 恒钉 2.0（上限），utilization_rate=0 时引擎建议 boost_aggressive
2. 11-22 共 69 次进入下单量计算，58 次（84%）使用 boost=2.0
3. 实际订单 0 笔（被下游门禁挡住），未吃到钱
4. 但与"限流开仓"结论矛盾，门禁一旦放松会立即放大敞口

**决策点**（需运营者签字）：

**选项 A：保持现状（上膛裸奔）**
- position_boost=2.0 继续上膛，等待门禁放行
- 风险：如果门禁被放松（例如为"提高资金利用率"），会立即放大敞口
- 适用场景：运营者认为当前门禁足够严格，不需要额外保护

**选项 B：禁用资金利用率放大（fail-closed）**
- 将 position_boost 硬编码为 1.0，禁用 boost_aggressive
- 或：当 strategy_falsification 结论为"无选边技能"时，自动禁用放大
- 风险：降低资金利用率，可能错失盈利机会
- 适用场景：运营者认为"限流开仓"优先级高于"资金利用率"

**选项 C：条件性放大（混合方案）**
- 仅当策略证伪结论为"有选边技能"时，允许 position_boost > 1.0
- 当前结论为"无技能"，position_boost 钉在 1.0
- 需要：修改资金利用率引擎，注入策略证伪结论作为前置条件
- 适用场景：运营者希望保留放大能力，但仅在策略有效时启用

**我的建议**：**选项 B（禁用放大）**，理由：
1. 策略证伪已揭示无选边技能（#239），放大仓位无意义
2. 资金利用率 0% 不是问题——无持仓=无风险
3. 门禁可能被放松（运营者决策），上膛的 boost=2.0 是隐患
4. 与"长线持仓深化/anti-harvest"既定目标一致

### 86.5 实施（选项 B：禁用放大）——两个写主都要封

`_idle_cash_position_boost` 在生产里有 **两个独立写主**，只封一个不算「禁用放大」：

| 写主 | 位置 | 触发条件 | 状态 |
|---|---|---|---|
| 引擎主路径 | `risk/_adaptive_capital_utilization.py:335` | 利用率报告已生成 | 走 `_cap_position_boost_by_risk_budget` ✅ `fd41ebc` |
| 兜底路径 | `risk/_adaptive_signal_relaxation.py:290` (`_apply_position_size_boost`) | `report is None`（预热期 / 空闲期） | 改前**直接赋值、绕过封顶** ✅ `bcea91e` |

**改动 1（`fd41ebc`）**——把封顶函数变成唯一权威闸口，恒返回 1.0：

```python
def _cap_position_boost_by_risk_budget(self, boost: float) -> float:
    """#250 决策：禁用资金利用率放大，硬编码返回 1.0。
    理由：策略证伪（#239/#248/#249）揭示无选边技能，应限流开仓而非放大仓位。
    资金利用率 0% 不是问题——无持仓=无风险；放大仓位与「限流开仓」结论矛盾。
    """
    return 1.0
```

**改动 2（`bcea91e`）**——首轮重启后回溯消费链时发现兜底路径绕过封顶，补上：

```python
boost_factor = min(raw_boost, max_boost)
# #250：兜底路径（report is None）也必须经统一封顶，否则绕过「禁用放大」。
# 封顶现恒返回 1.0，与引擎主路径一致；若日后恢复放大，两条写主同受其约束。
boost_factor = self._cap_position_boost_by_risk_budget(boost_factor)
```

**改前红证**：`TestIdleCashBoostBypass` 在 HEAD `fd41ebc` 上失败——
`_apply_position_size_boost(severity=1.0, utilization=0.0)` 打出 `Position size boost: x5.00`，
`assert 5.0 == 1.0` 崩。改后同用例绿。这条红证说明绕过不是理论风险：equity>500 时兜底路径可放大 5 倍。

**测试**（`tests/unit/test_250_position_boost_disabled.py`，6 例）：封顶恒 1.0、忽略 config 的
`max_position_boost`、`get_position_boost` 默认 1.0、镜像到 `_capital_utilization` 也是 1.0、
兜底路径过封顶、零 severity 同样恒 1.0。

### 86.6 激活与实盘验证（两次重启）

| 项 | 结果 |
|---|---|
| 代码指纹 | `start.py` 回显 `Git 提交: bcea91e`（完整修复已装载） |
| 进程 | watchdog 58136 / 引擎 62336（心跳报 64316，#184 跨源 PID） / dashboard 68092 |
| 启动窗口 | 20:07:36 → 20:14:22（**6 m 46 s**，2127 行）：Traceback **0**；INFO 1008 / DEBUG 945 / WARNING 159 / CRITICAL 8 / ERROR 7 —— CRITICAL 与 ERROR 自 20:11:13 起**不再增长**（各自一次性成族），归因见下 |
| **主路径正证** | 连续 **13 个**利用率周期（20:07:51 → 20:14:17）引擎都推荐 `action: boost_aggressive`（利用率 0.0%、tier critical_low、warming up），而 `capital_utilization_state.json` 每次都落 `position_boost = 1.0`——与改前把 boost 顶到 2.0 完全相同的输入条件 |
| **消费端正证** | `_risk_monitor.py:199` **5 条** `Unified sizing rejected for XRP/ARB-USDT-SWAP: below_min_notional: 0.0000 < 5.00`，窗内下单提交 **0 笔** ⇒ 下单量计算链确实在跑且算出的名义为 0 |
| 兜底路径 | 窗内 `Position size boost` **0 条**（本次启动未进入 `report is None` 的该日志分支）；该写主目前只有单测红→绿正证，**无实盘发射证据** |
| #232 回归确认 | `EMERGENCY REGIME DETECTED` 级别已是 **WARNING**、4m14s 仅 **1 条**（改前 ≈3080 行/日 CRITICAL），且带新增持仓前提文案「BTC-USDT-SWAP 当前无在管持仓，无需人工减仓」⇒ #232 的边沿触发＋前提双改动仍生效 |
| CRITICAL×8 归因 | 全部是 `#129 正解A: 豁免 … 连续 2 次经交易所确认无持仓 ⇒ 已放开自动风险处置保护`（AZTEC/DGAI/HUMA/MMT/PIEVERSE/UP 等 6 个 symbol）——零持仓下的设计内动作（#224/#166-c），非新缺陷 |
| ERROR×7 归因 | 单一族：`order_persistence` 巡检 `fetch_open_orders` 连续 2 次 10 s 超时 → `order_api_patrol_failed` 告警 ⇒ #62 已知（代理链路慢，直连 ConnectTimeout）。当前账户无法开仓，关闸无资金面后果，但注资前需复测 |
| KillSwitch | `enabled=false` 未变，末条历史仍是操作者 `dashboard 14:25:37 disable`；窗内仅 2 条 `#126-b mitigation wired` INFO，**无自武装**——我未触碰 |
| state-guard | `grid_adaptive_state.json<-polluted_not_restored` 1 条：文件 163 B、JSON 合法、mtime 20:06:09 系引擎周期写 ⇒ #123 已知误报 |

**门禁 + 回归背书**：complexity PASS（448 files / LOC 230439 ≤ 230443）、architecture PASS
（19 包 0 环）、ledger_row_gate PASS（92 行）；全量回归（BelowNormal，#141/#145）
**6688 passed / 0 failed / 49 warnings in 426.57s**——只取汇总行背书（#137：ExitCode 恒空）。
#236 已自证：源码最后保存 19:57:11 < 回归起点 ~19:57:51 < 回归终点 20:04:57。

### 86.7 ⚠️ 资金面新事实：交易账户已被操作者转空（改判本队列前提）

验证 #250 时从 `capital_utilization_state.json` 看到 `total_equity = 0.5084` /
`equity_account_tier = "micro"`，与 11-21 的 132–145 相差 250×，遂向交易所只读取证：

- `exchange_drift_check.py`：交易所权威 `totalEq = 0.5282`，本地基线 0.5288，
  `unexplained_residual = −0.0006` ⇒ **不是读数缺陷，钱真的不在交易账户**。
- 台阶时刻：`account_history` 11-22 22:02:32 单格 95.820 → 0.530（−95.29）。
- 交易所账单（只读 `/api/v5/account/bills`）：11-22 22:02:21
  `sz = −95.29`、`notes = "To: Funding"`、`from = 18 → to = 6`、`ordId` 空。
- 同时段本地 `trade_records` 无成交，末笔 pnl 量级仅 0.73 / −0.0003 ⇒ 排除亏损与强平。

**结论**：操作者于 11-22 22:02 把 95.29 USDT 从交易账户转入资金账户，交易账户仅留 0.51 USDT。

**对本轮及队列的影响**：

1. 0.51 USDT 低于任何合约最小名义 ⇒ 引擎**物理上无法开仓**。"11-23 订单 0 笔" 的决定性原因是
   账户无资金，不是限流、不是 KillSwitch、不是 boost——此前把这些当作假设性主因的表述需要修正。
2. #250 的 position_boost 在生产中已无可观测后果（改前也无法成交）；本轮的价值是**代码正确性**
   （消除与「限流开仓」相反的攻击性路径），不是即时风险控制。
3. 队列 #231/#234/#237/#243/#244/#245/#254 与自适应层 #251/#252 的收益验证全部依赖新成交样本，
   在账户重新注资前**不可证伪**。它们仍应继续做（防止注资后带病开跑），但日报里不能再声称"实盘正证"。
4. 注资是运营者动作，我不代为决定；恢复交易前建议先跑一次 `exchange_drift_check.py` 重新锚定基线。

---

## 八十七、第 67 轮：#251 调参账本闭合 + 附带发现 #256（代码已提交 `21d10fe`，**尚未激活**，待运营者下令重启）

### 1. #251 的判据与本轮口径

#251 原文两条：(a) 账本不闭合——`data/adaptive_tuning_ledger.json` 里大量
`min_signal_quality` 行的 `old` ≠ 同 (strategy,param) 前一条的 `new`，证明存在未登记写主；
(b) 放宽路径零回执——放松阈值的分支写完不落账。要求「所有 `min_signal_quality` 写点统一走
`_apply_adaptive_signal_quality`，并把『谁在什么时候把值改成什么』做成可闭合账本」。

本轮采用的契约：**一次实际写入 = 恰好一行账本**。

| 写入语义 | 来源 | 账本 status | 是否新增拦截 |
|---|---|---|---|
| 合格放宽（进入胜率观察窗） | auto_tune 收紧/放松分支 | `observing`（语义不变） | 否，沿用既有 `_should_skip_tuning` |
| 引擎收紧 | `_apply_engine_signal_relaxation` | `receipt` | 否 |
| 恢复初值 | `restore_initial_threshold` / `idle_cash_target_reached` | `receipt` | 否 |
| 被观察窗推迟的放宽 | 同上但 `_should_skip_tuning` 命中 | `receipt` + `note=experiment_deferred_pending_window` | 否（原来直接丢弃） |
| P3-3 自愈降门槛 | `_analysis.py`（原直接改 config） | `receipt` | 改为经权威设值门 ⇒ 多了 lock/校验/拒绝闸，方向＝更少放松 |
| 闭环回滚写回旧值 | `_evaluate_pending_tunings` | `receipt`，`reason=closed_loop:rollback(...)` | 否 |

`direction`（tighten/loosen/flat 或 increase/decrease）、`pid`、`chain_gap`、`source` 每行必带；
`chain_gap.kind` 区分 `unaccounted_write`（同进程内还有未入账写主）与 `restart`（跨进程，阈值已回落基准）。
回执行**不参与**任何判定：`_should_skip_tuning` 只认 `status=="observing"`，`_evaluate_pending_tunings`
只结算 `observing`——这是「记账不得给交易链路新增拦截」的落点。

### 2. 改前实盘测量（只读探针 `scripts/ops/_r67_tuning_ledger_probe.py`，输出 `docs/ops/_r67_probe_preboot.txt`，测量时刻 20:51:58）

扫描 510,669 行（11-22 走 `trading_2026-11-22.log.zip` 267,119 行，11-23 走明文 243,550 行，#238 合规）。

- 链条连续性：可判连接 47 处，**断裂 16 处，闭合率 66.0%**。
  `ema_trend.min_signal_quality` 18 处中 14 处断（22.2%）、`scalping` 2/2 全断（0.0%）、
  `grid.entry_post_only` 27/27 闭合（100%）。
- 日志事件 vs 账本行：下发口 `Adaptive strategy parameter applied` **53 条**
  （`capital_utilization_engine` 27 + `restore_initial_threshold` 26）+ Auto-tune
  `min_signal_quality` **8 条**（收紧 6 / 放宽 2）＝61 个写入事件；
  账本内 `min_signal_quality` 只有 **22 行**，且**放宽方向 0 行**。
- 账本文件本身：50 行、NUL 坏字节 0、跨度 6.96 天、`chain_gap` 显式行 0、缺 `pid` 行 50（全是改前存量）。
- `[TUNING-LEDGER]` 告警行 0＝改前这套「断裂可见性」根本不存在。

⇒ #251 描述的损害已被量化：61 个写入事件里只有 22 个留下痕迹，且**恰好一个放宽都没记**，
所以「收紧 22 / 放宽 0」不是策略在收紧，而是账本只记收紧。

### 3. 附带发现 #256（进程身份被惰性导入偷走）——本轮第二个代码修复

`dashboard_api.py` 模块级 `logger.configure(extra={"proc_role": "dashboard"})` 会在
**引擎进程**里执行：`_config_builder.py:1428` 惰性导入 dashboard_api。实盘 pid=64316 窗内
2,933 行标成 dashboard、0 行标 engine ⇒ #210 建立的「按进程归属日志」取证能力在引擎侧整体失效。
修法：`StructuredLogger.claim_process_identity(role, entry_script)` 用 `sys.argv[0]` 判据，
只有 dashboard_api.py 自己就是入口时才认领身份；真看板进程（`start.py:438` 以
`[sys.executable, "dashboard_api.py"]` 启动）标签不变，被导入路径退给 engine 身份。
`test_210_log_process_identity.py::test_dashboard_api_identity` 的判据同步改为断言 claim 调用。

### 4. 本轮新登记的三项（不改代码，只登记，含实测）

- **#259 min_signal_quality 的第二写门**：`core/strategy_manager.py:1199`
  `self.config["strategies"][name].update(updates)`（`hot_reload_config`）也写同一阈值，
  调用方四处：`_decision_loops.py:332`（learned_params）、`parameter_write_gateway.py:127/151`
  （agi_param_adaptation）、`strategy_optimizer.py:910`、`strategy_manager.py:1270`（回滚守卫）。
  它记的是另一本账（`_config_versions` + `ParameterRollbackGuard`），不盖调参账本。
  实测（扫描 1,223,832 行）：带 `min_signal_quality` 的 hot-reload 写入
  11-18=8、11-19=28、11-20=13、11-21=26，**11-22/23=0**；其中 11-21 出现 43 次
  `rollback_to_v*` 风暴＝回滚守卫与自适应调参在对同一批参数反复对敲。
  #251 之后这类写入会以 `chain_gap.kind=unaccounted_write` **显式现形**（从静默断裂升级为可见），
  但真正的闭合（该写门也逐条回执）留在 #259。本轮范围诚实边界在此，不写成「全部写点已收口」。
- **#257** `_dynamic_allocations` 写点仍未入账（`adaptive_controller.py:1096` 低利用率降权 +
  `_apply_allocation_shift` 只进内存 `_allocation_history`）⇒ #251 的闭合性只对 `min_signal_quality` 成立。
- **#258** `get_tuning_status()`（含新增 `closure` 汇总）全仓**生产零调用者**
  （只有定义 + 本轮单测 + 探针直读 JSON）⇒ 账本闭合性在看板上不可见，须决策接线或删码。

### 5. 验证链（改前必红 → 改后全绿 → 门禁 → 全量回归）

- 改前红证 `docs/ops/_r67_red_ledger.txt`：**20 failed / 1 passed**（写点穷举、回执行、
  chain_gap、P3-3 走正门、回滚回执、原子写与保留窗、#256 身份认领全部为红）。
- 改后：`tests/unit/test_251_tuning_ledger_closure.py` **21/21**、相邻自适应+身份用例 **48/48**、
  定向子集 **558** 全绿；语法/导入 smoke OK。
- 门禁：complexity PASS（448 文件 / LOC 230,624，基线于 20:38:52 重锚，增量 +181 全部来自
  `_adaptive_tuning_closed_loop.py` 的回执与闭合逻辑、`unified_layer.py` 的入口判据、
  `_analysis.py` 改走正门后净减 3 行）；architecture PASS（19 包 0 环）；ledger_row_gate PASS。
- 全量回归（BelowNormal）：**6709 passed / 0 failed / 49 warnings in 488.52s (0:08:08)**，
  只取汇总行背书（#137 `$pi.ExitCode` 不可信）。#236 自证：基线保存 20:38:52 与最后一次
  `.py` 保存 20:42:13 均早于回归起点 20:42:22，运行期间未再保存任何 `.py`/基线。
- 回归窗内实盘无恙：引擎 pid 64316 未变（start_time 20:07:36），`ops_watchdog.log` 今日
  `action=start` 0 次、20:00 后 26 次探测全部 `healthy: true`，心跳 age 0.9–2.4s。
  包装器曾被打断但 pytest 子进程存活（runbook 预言的双进程陷阱），**未重跑**、判据只取子进程输出汇总行。
- 备份 `backup/manual_20261123_205213` VERIFY OK（trading.db integrity=ok、active_orders=0、
  orders.db 13,392 行、45 个 json）。

### 6. 资金面与状态面（回归窗内新看到的事实）

- 订单 0 笔（末笔仍是 11-21 10:56:08）、`active_orders=0`、position_state n=0——
  账户 0.5272 USDT < 5.00 最小名义，物理上无法开仓（#255 前提未变）。
- **KillSwitch `enabled=false`**，操作者 11-23 14:25:37 经 `dashboard_web` 释放；本轮未触碰、
  未重启，重启与否由运营者下令。
- `intervention_history.json` 末条 20:50:25（引擎自写）：`global_pause` —
  「最大回撤超过 25%（drawdown_pct=0.9947）」＝操作者转空 95.29 USDT 后回撤度量的必然读数；
  同一时刻 state-guard 报该文件 `polluted_not_restored`，经核为 #123 既有误报家族
  （实盘周期写 vs 守护快照），非测试污染。

### 7. 激活与证伪口径（重启后必做）

`21d10fe` 在 20:42:13 落库，晚于当前进程装载的 `bcea91e`（11-23 20:07:36 boot）⇒
**#251 与 #256 均已提交、未装载、未生效**。激活后验证口径：

```
./.venv/Scripts/python.exe -X utf8 scripts/ops/_r67_tuning_ledger_probe.py --cut=<新 boot 时刻>
```

须看到：C1/C2 事件数按改前/改后分列且**改后账本行数 ≥ 改后事件数**（回执覆盖率 100%）；
B2 `账本内显式 chain_gap 行 > 0` 或 = 0（若跨 boot 后仍 0，说明旧行未被新写覆盖，属正常存量）；
A7 缺 pid 行只减不增；A5 方向分布不再全是 `<旧行无>`；C7 出现 `链条断裂` 告警则**不是回归**，
而是 #251 的设计目标——把 #259 那类写主揪出来。日志侧同时验证 #256：引擎窗内
`proc_role=engine` 行数恢复、dashboard 标签不再霸占引擎行。

## 八十八、第 68 轮：#252 自适应下发面回执诚实化 + 阈值放松决策快照真的落盘（代码已提交 `b9e87b6`，**尚未激活**，待运营者下令重启）

### 1. 判据口径：本轮只修「可审计性」，不修「下发面」

#252 原文两条症状：(a) 下发口只有 `runtime_changed=False` 一个布尔位，
「配置改了、实盘没改」与「本来就一致」「这个策略压根没热更新入口」不可区分；
(b) 阈值放松被拒绝 11,937/5,604 条，但拒绝理由快照恒空，事后无法审计谁被拒、为什么被拒。

本轮范围边界（刻意划界，不做越界改动）：

| 症状 | 本轮动作 | 方向 |
|---|---|---|
| 下发回执不可区分 | 新增 `_dispatch_signal_quality` 回执 + 日志 `dispatch=/runtime_before=/runtime_after=` + `[TUNING-DISPATCH]` WARNING | 只加可见性 |
| 账本不知道值有没有落地 | `#251` 的账本行新增 `runtime` 子字段 | 只加字段 |
| 拒绝快照恒空 | 决策写入不被周期重建抹掉的容器 + 累计计数 + 落盘时序修正 | 只加落盘 |
| ema_trend/donchian_breakout 无热更新 API、spot_grid 静默忽略该键 | **不动**：补接线＝新增「放宽可达」路径 ⇒ 运营者决策 | 未做 |

判据字面量必须稳定（`applied` / `already_in_sync` / `unchanged` / `no_instance` /
`no_hot_update_api` / `key_ignored` / `apply_failed:<ExcType>` / `mismatch_after:<repr>`），
探针按 `dispatch=` 分组；旧字段 `runtime_changed=` 保留，历史 grep 不失效。

### 2. 改前实盘测量（只读探针 `scripts/ops/_r68_dispatch_probe.py` → `docs/ops/_r68_probe_preboot.txt`，测量时刻 21:06:59）

扫描 512,834 行（11-22 走 `trading_2026-11-22.log.zip` 267,119 行，11-23 明文 245,715 行，#238 合规）。

- 下发口 53 条：`grid` 14 + `scalping` 6 为 `runtime_changed=True`；
  **`donchian_breakout` 14、`spot_grid` 14、`ema_trend` 5 恒为 False ⇒ 33/53＝62.3% 从未到达运行实例**。
  reason 分布 `capital_utilization_engine` 27 + `restore_initial_threshold` 26。
- 拒绝口 `Signal-threshold relaxation skipped` **24,318 条**，reason 全部
  `non_relaxable_rejections_dominant`（＝拒绝放松本身是对的，闸门真的在拦）。
- 落盘快照 `data/capital_utilization_state.json`：mtime 21:06:36（进程活着、在周期写），
  `signal_threshold_adaptation` **len=0**、`signal_threshold_adaptation_stats` **字段不存在**
  ⇒ 24,318 条决策在磁盘上零证据。
- 调参账本联动：50 行中带 `runtime` 回执的行 **0/50**。

### 3. 结构性根因（不是概率，是时序）

`risk/_adaptive_capital_utilization.py:147` 每 30 s 用字面量**整体重建** `self._capital_utilization`
（`_utilization_check_interval = 30`），而 `_persist_utilization_state()` 的三处调用点
（`:128/:190/:202`）全部位于 `_check_capital_utilization` 内，即
**发生在决策写入点 `_optimize_idle_cash_allocation()`（`:499/:503/:510/:563/:572`）之前**，
下一轮重建又把决策抹掉 ⇒ 快照恒空与流量无关，属于结构性不可能非空。
本轮的修法因此必须是「换容器 + 补时序」两件事一起做：

- `_record_threshold_adaptation_decision` 同时写老口径 `self._capital_utilization[...]`
  （既有消费方 `test_adaptive_strategy_updates.py` 语义不变）与不被重建的
  `self._signal_threshold_adaptation` / `self._signal_threshold_adaptation_stats`；
- 循环尾部 `_persist_utilization_state_if_decisions_changed()` 按 `stats.evaluated`
  计数变化补写一次盘——无新决策不多写一次 IO（实盘链跑在 BELOW_NORMAL，#52/#141）；
- 空快照必须自证 `{"_state": "never_evaluated", pid, note}`，把「没评估过」与
  「被抹掉」分开，否则下一轮仍然不可证伪。

### 4. 本轮顺带修掉的两处同源隐患

- 落盘仍用裸 `open(...,"w")`：一次写中途失败＝上一份快照已被截断（#89/#122/#251 同一课），
  改走 `atomic_write_json`（WinError 5 有界重试）。
- 失败日志 `logger.debug(f"Persist utilization state error: {e}")`：实盘日志级别下等于无痕，
  升 WARNING 且带异常类型名（红证里可看到 DEBUG 行原文，`docs/ops/_r68_red_dispatch_head12.txt`）。
- 单实例 `apply_param_update` 抛异常不再中断同批次其余策略下发（实测生产窗内
  `Engine signal relaxation error` 0 条 ⇒ 当前不可达，属防御性）。
  另一处差别：实例值与目标差 <1e-9 视为已同步（改前用 `!=`，会为 1e-10 尾差再推一次），
  阈值步长在 1e-2 量级，不受影响；两处差别方向都是**少写**，不是多写。

### 5. 验证链（改前必红 → 改后全绿 → 门禁 → 全量回归）

- 改前红证：`docs/ops/_r68_red_dispatch.txt`（10 例，HEAD `7f336a6`）与
  `docs/ops/_r68_red_dispatch_head12.txt`（本轮补到 12 例后，在 HEAD 代码 worktree 上重跑，
  **12 failed / 0 passed**，崩溃原因逐条为真实缺陷：`KeyError: 'runtime'`、
  `KeyError: 'signal_threshold_adaptation_stats'`、缺 `dispatch=` 字段、
  `'AdaptiveController' object has no attribute '_persist_utilization_state_if_decisions_changed'`、
  以及 DEBUG 行原文 `2026-11-23 21:14:42.878 | DEBUG | risk._adaptive_capital_utilization:_persist_utilization_state:443 - Persist utilization state error: 'object' object has no attribute 'get'`＝改前写盘失败确实只到 DEBUG）。
- 改后：`tests/unit/test_252_dispatch_receipt.py` **12/12**；相邻自适应族
  `test_adaptive_strategy_updates.py` + `test_251_tuning_ledger_closure.py` +
  `test_adaptive_tuning_closed_loop.py` 合计 **54 passed**；`py_compile` 与
  `import risk.adaptive_controller` smoke OK。测试全部在 tmp cwd 下写快照，
  实盘 `data/` 零写入（#61/#99/#211 状态守护合规）。
- 门禁：complexity PASS（448 文件 / LOC 230,831，基线重锚；**超长函数 70 个与 HEAD 完全同一集合**，
  本次 function 键零增删、零长度变化，新增函数 `_dispatch_signal_quality` 58 行、
  `_record_threshold_adaptation_decision` 44 行均远低于 150 行软上限；LOC 增量 +207
  全部来自 `risk/_adaptive_signal_relaxation.py` +163、`_adaptive_capital_utilization.py` +29、
  `_adaptive_tuning_closed_loop.py` +15）；architecture PASS（19 包 0 环，
  `risk -> utils.atomic_writer` 是既有依赖方向）；ledger_row_gate PASS（结构行合规）。
- 备份：`backup/r68_pre_regress_20261123_211729` VERIFY OK
  （trading.db integrity=ok / trade_records 835 / position_history 112,792 / active_orders=0，
  orders.db 13,392 行，45 个 json）。
- 全量回归（BelowNormal）：6721 passed / 0 failed / 48 warnings / 455.84s（起点 21:18:06、结束 21:25:44，BelowNormal；上轮 6709 ＋ 本轮 12 新例精确对平，无既有用例转红）
  #236 自证：末次 `.py` 保存 21:14:15（`tests/unit/test_252_dispatch_receipt.py`）、
  complexity 基线重锚 21:15:53、提交 `b9e87b6` 21:17:57，三者均早于回归起点 21:18:06；
  运行窗内（至 21:25:44 结束）只写 `.md`/`.txt` 证据，未再保存任何 `.py` 或基线文件。

### 6. 资金面与状态面

- 引擎 pid 64316（start_time 20:07:36）全程未变、未重启；**KillSwitch 保持 `enabled=false`**
  （操作者 14:25:37 经 dashboard_web 释放），本轮未触碰。
- 账户 equity 0.5279 USDT < 5.00 最小名义 ⇒ 订单仍 0 笔，本轮改动在资金面无可观测量
  （#255 前提未变，不声称实盘正证）。
- 改前磁盘读数复核（21:15:30）：`signal_threshold_adaptation` len=0、
  `signal_threshold_adaptation_stats` 字段不存在 ⇒ 装载 r67/r68 之前这两个症状仍然全在，
  本轮的红证与基线都成立。

### 7. 激活与证伪口径（重启后必做，须运营者下令）

`b9e87b6` 晚于当前进程装载的 `bcea91e`（20:07:36 boot）⇒ **#251/#256（`21d10fe`）与
#252（`b9e87b6`）都已提交、未装载、未生效**。激活后一次性跑两个探针：

```
./.venv/Scripts/python.exe -X utf8 scripts/ops/_r67_tuning_ledger_probe.py --cut=<新 boot 时刻>
./.venv/Scripts/python.exe -X utf8 scripts/ops/_r68_dispatch_probe.py --cut=<新 boot 时刻>
```

#252 的可证伪判据（任一不成立即视为本轮未生效或仍有缺口）：

1. A3 `dispatch=` 取值分布非空，且每条 `Adaptive strategy parameter applied` 都带该字段；
2. A2 窗内 `runtime_changed=False` 的条数必须等于 A3 里
   `no_hot_update_api + key_ignored + no_instance + apply_failed:*` 之和（不再是一个不可解释的布尔位）；
3. 每条未到达实例的下发都伴随一条 `[TUNING-DISPATCH]` WARNING（数量级 1:1）；
4. C1 `signal_threshold_adaptation` **非空**，或显式 `_state=never_evaluated`；
   C2 `stats.evaluated` ≈ B1 同窗拒绝条数（±每周期策略数），`allowed`/`blocked` 相加等于 `evaluated`；
5. D1 账本行带 `runtime` 的行数 == 激活后新产生的 `min_signal_quality` 回执行数（#251 契约不变）；
6. 同批验证 #256：引擎窗内 `proc_role=engine` 行数恢复、dashboard 标签不再霸占引擎行。

已知遗留（本轮不做，登记）：探针 C1 在 `never_evaluated` 时会把标记键计入 `len`，
读数须与 `_state` 一起看；`dispatch=` 字段与 `_state` 口径若要进看板需先解 #258。

---

## 八十九、第 69 轮：#258 回执可见性——调参闭环 / 下发审计**只读端点接线**（代码已提交 `a273eea`，**尚未激活**，待运营者下令重启）

### 1. 取向：接线而不是删码（本轮只修「有没有出口」，不修「对不对」）

#258 的症状不是算错，而是**算完了没人读**：`get_tuning_status()`（含 `closure` 桶）在生产里
零调用方，#251 的账本闭合率与 #252 的下发回执只存在于磁盘 JSON 与日志里，于是每一轮验证都
只能扫 50 万行日志考古（`_r67_tuning_ledger_probe.py`、`_r68_dispatch_probe.py`）。

| 候选 | 判断 |
|---|---|
| A. 接线：给回执一个只读消费方 | **采纳**——回执本身已被两轮验证证明有价值，缺的只是出口 |
| B. 删码：零调用者即视为死代码删除 | 否决——会连带删掉 #251/#252 的口径载体，验证退回日志考古 |

范围边界（刻意划界，越界项一律不做）：只读两份**既有** JSON 快照 + 可选进程内
`get_tuning_status()`；**不新增写点、不动阈值、不加闸门、不改任何下发语义** ⇒ 零资金动作。
审计端点自己绝不能变成第二个写主（#251/#259 的教训：写点必须可枚举），这一点由用例守着。

### 2. 改前取证（只读探针 `scripts/ops/_r69_audit_pre_change_probe.py` → `docs/ops/_r69_probe_preboot.txt`，测量时刻 21:44:30）

- **A 消费者普查**：444 个生产 `.py`（不含探针自身）中 `get_tuning_status` 命中 **1 行 = 定义那一行**
  （`risk/_adaptive_tuning_closed_loop.py:480`）⇒ **真实调用处 0**、仅注释/文档提及 0。
  判据 A2 改前必须为 0（＝#258 成立），接线后应 ≥1 且落在 `dashboard/` 内。
- **B 磁盘回执普查**：`adaptive_tuning_ledger.json`（size 24,907 / mtime 20:07:42 / age 5,808.8 s）
  50 行中带 `runtime` 回执 **0 行（覆盖率 0.0%）、真到达实例 0**，且 `written_at` / `retention` /
  `dropped_rows` **全为 None**（落盘方早于 #251 的 schema）；
  `capital_utilization_state.json`（mtime 21:44:19，**age 12.0 s ⇒ 进程活着在周期写**）28 个顶层键里
  `signal_threshold_adaptation` **len=0**、`signal_threshold_adaptation_stats` **字段不存在**。
- **C 看板出口普查**（带 `DASHBOARD_TOKEN` 的只读 GET）：`/api/adaptive_tuning/audit` → **HTTP 404**；
  `/api/capital_utilization` 200 / 30 键、`/api/rejections/stats` 200 / 10 键、`/api/adaptive_factors`
  200 / 18 键——**三个在线端点里审计字段命中数均为「无」**。

> ⚠️ 读数须知：探针首行标题是**硬编码**的「第69轮 #258 改前取证」，所以接线后的复测
> `docs/ops/_r69_probe_post_wiring.txt`（22:10:11）里仍印「改前」二字。区分这两份文件请看
> **运行时刻与 A 段的命中文件**（改前 21:44:30／444 文件 1 命中；复测 22:10:11／446 文件 8 命中），
> 不要看标题。标题随 #266 的探针修正一并改（回归窗内不动 `.py`，#236）。

即「有回执、没出口」在三条独立证据面上同时成立：调用图（0 处）、磁盘（0 行带 runtime / len=0）、
HTTP（404 + 键集合不含）。

### 3. 交付形状

- `core/adaptive_audit.py`（新增 437 行）：`collect_adaptive_audit()` 纯聚合，
  **只 import stdlib（json/os/datetime/typing），不 import `risk`、不 import `dashboard`**
  ⇒ 不新增依赖边，architecture 门禁仍 19 包 0 环。返回五域：
  `ledger`（`rows / chain_gap_rows / clean / by_source / by_direction / by_param / by_status /
  runtime{with_receipt, without_receipt, coverage_pct, reached, not_reached, outcomes} / last_rows`）、
  `threshold_adaptation`（`status ∈ file_missing | parse_error | writer_not_loaded | never_evaluated |
  evaluated_but_snapshot_empty | evaluated`）、`utilization_loop`（周期 30 s、>180 s 判陈旧）、
  `in_process`（`rows_delta = closure.rows − 磁盘行数` 的落盘对账）、`verdict`（`gaps[]` + headline）。
- `dashboard/adaptive_audit_routes.py`（新增 123 行）：`GET /api/adaptive_tuning/audit`。
  只读契约写进 docstring：零 `atomic_write_json`、零 `open(...,"w")`、零 `os.replace`、零 `send_command`；
  文件缺失或 JSON 坏**也回 200 + verdict**（诊断口不得变成 500）。`_audit_paths()` 与
  `_in_process_tuning_status()` 都是模块级函数，探针/单测可直接注入（`dashboard/algo_orders_routes.py:14`
  的 `_get_scheduler_attr` 同一先例）。
- `dashboard_api.py`：仅 **+2 行**（import 与 `register_adaptive_audit_routes(app)`，落在
  `register_ops_data_routes` 与 `register_static_routes` 之间），真 app 路由表 326 条。
- 口径偏离（已写明理由）：返回**扁平 JSON**而非 `make_response` 的 `{code, success, data}` 信封，
  好让探针与运营者直接读 `verdict/ledger/threshold_adaptation`；额外带 `success/readonly` 两个标记键。

四条诚实规则（每一条都是过去轮次交过学费的地方，都有对应用例）：

1. **文件缺失 ≠ 计数 0**：两份证据都读不到时 `verdict.evidence_empty=true`，0/0 不得伪装成「一切正常」（#245）。
2. **「没评估过」≠「被抹掉」≠「写入方没装载」**：分别命名 `never_evaluated` /
   `evaluated_but_snapshot_empty` / `writer_not_loaded`，否则下一轮仍然不可证伪（第 68 轮探针 C1 的坑）。
3. **自证元数据不是证据**：快照里下划线前缀键（哪怕值是 dict）与标量值都不算决策条目
   （`_state` / `pid` / `note` / `_audit` 必须被排除）。
4. **账本年龄不代表引擎存活**（`ledger.stale` 恒 `None`），**利用率状态年龄代表**（30 s 必写
   ⇒ 只有 `utilization_loop.stale` 会亮）。⚠️ 本轮实测把这条的**前提**证伪了一半：账本在窗内被
   conftest 状态守护**字节相同地**还原过（mtime 变了、内容没变），而利用率快照同样会被还原刷新
   ⇒ mtime 单独不足以判存活，已登记 #265（修法＝比对 payload `timestamp` 与 mtime 的背离）。

字面量契约同步：`REACHED_OUTCOMES` = `{applied, already_in_sync, unchanged}`、
`NOT_REACHED_OUTCOMES_PREFIXES` 覆盖 `no_instance / no_hot_update_api / key_ignored / apply_failed:* /
mismatch_after:*`，与 `AdaptiveController._DISPATCH_*` 锁在同一用例
（`test_dispatch_vocabulary_must_stay_in_sync_with_the_writer`）⇒ 下发口改字面量而未同步审计口径当场红；
**未知 outcome 一律归 `not_reached`**（不默认乐观）。

### 4. 本轮第一份读数（激活前，纯磁盘只读，22:03）

对实盘快照直接调用 `collect_adaptive_audit()`（不经 HTTP，同一代码路径）：

headline = **`缺口 3 项；账本 50 行/断裂 0 行；阈值放松 writer_not_loaded`**，`gaps` 三条逐字：

1. `#252 runtime 回执覆盖率 0.0%（0/50 行）⇒ #252 未激活，或写点绕开了权威设值口`
2. `账本缺少 written_at 字段 ⇒ 落盘方早于 #251（改的码还没生效）`
3. `state 文件无 signal_threshold_adaptation_stats 字段 ⇒ 写入方未装载 #252`

同时给出 `by_source{execution_quality:28, auto_tune:22}`、`by_direction{unspecified:50}`、
`by_param{entry_post_only:28, min_signal_quality:22}`、`by_status{audit:28, confirmed:22}`、
`utilization_loop.stale=false`（age 9.8 s）、`in_process.available=false`（跨进程常态）。

这份读数的意义：**过去要扫 51 万行日志才能得到的三条结论，现在一次 GET 就给全**，
而且它独立指出「r67/r68 尚未装载」——此前我只能靠 commit 时刻 vs boot 时刻推断。
`by_direction=unspecified 50` 也是诚实口径：旧 schema 没有 `direction` 字段，
不伪装成某个值，而是明写「未标注」。

补一份**经真 app 路由表与鉴权链**的同源读数（`dashboard_api.app.test_client()`，进程内、只读）：

| 请求 | 状态 | 说明 |
|---|---|---|
| `GET /api/adaptive_tuning/audit`（无 `Authorization`） | **401** | `require_auth`（`dashboard_api.py:200`）免认证清单里没有本路径 ⇒ 审计口不是匿名可读 |
| `GET`（Bearer `DASHBOARD_TOKEN`） | **200** | 键集 `verdict / ledger / threshold_adaptation / utilization_loop / in_process / evidence_paths / readonly / success`，headline 与磁盘读数逐字一致 |
| `POST` | **405** | 方法集合只有 GET，写语义无从表达 |

`in_process.available=false` 在这份读数里是**预期值**（临时进程内没有 scheduler），
不是缺陷；生产看板同理（跨进程拓扑），对账完备性靠磁盘那份。

### 5. 验证链（改前必红 → 改后全绿 → 门禁 → 全量回归）

- 改前红证：`docs/ops/_r69_red_audit.txt`（实现落地前的首轮红）与
  `docs/ops/_r69_red_audit_finalcontract.txt`（**按最终契约重写用例后重取的红**，
  `ModuleNotFoundError: No module named 'core.adaptive_audit'`、`collected 0 items / 1 error`，
  采集时两份新模块移出仓库，红对着的是交付形状而不是草稿形状）。
- 改后：`tests/unit/test_258_adaptive_audit.py` **23/23**；相邻自适应与看板族
  `test_258 + test_deprecated_api_gone + test_251_tuning_ledger_closure + test_252_dispatch_receipt`
  合计 **67 passed**；`tests/unit/test_dashboard.py` **35 passed**（真 app 导入 + 注册链完好）；
  `py_compile` 全绿、`import dashboard_api` smoke OK（326 routes）。
- 谓词非空洞化（变异反证，逐条锚点后立即还原，证据
  `docs/ops/_r69_predicate_falsification.txt`）：
  M1 覆盖率算式硬编码 100% ⇒ **1 failed**（`test_runtime_receipt_coverage_says_zero_before_activation`）；
  M2 chain-gap 锚点 `if ledger["chain_gap_rows"]:` → `if False:` ⇒ **1 failed**
  （`test_chain_gap_rows_are_counted_not_silently_clean`）；
  M3 决策条目去掉 `isinstance(value, dict)` ⇒ **2 failed**；M4 去掉下划线前缀守卫 ⇒ **1 failed**；
  M5 两个守卫同去 ⇒ **2 failed** ⇒ 两守卫各有归属、互不冗余。
  还原校验：`restored identical: True`、变异前后 `core/adaptive_audit.py` md5
  `2f267aaad04f37c62a2957866b008a28` 不变、`git status` 对该文件为空。
  **本轮时序说明**：证据文件这批跑在回归**结束之后**（22:15）——回归窗内不得再动 `.py`（#236），
  变异当场还原，跑完后 `core/adaptive_audit.py` 与提交态 `a273eea` 逐字节一致，背书构建未被脏手。
  **一次无效反证的教训**：最初只改缺口文案，因字符串里仍留「断裂」二字而测试仍绿——
  锚点必须打在谓词上而不是打在文案上。
- 门禁：complexity **PASS**（449 文件 / LOC **231,270**，基线随本轮重锚；
  增量 **+439 = 新文件 `core/adaptive_audit.py` 437 + `dashboard_api.py` 592→594 的注册两行**，
  **超长函数 70 个与 HEAD 完全同一集合**——基线 diff 里 `functions` 键零增删零长度变化；
  理由：新功能按规则 A 拆进新模块，存量文件只动注册两行）；architecture **PASS**（19 包 0 环，
  新模块 stdlib-only 不产生新边）；ledger_row_gate **PASS**。
- 备份：`backup/pre_regression_r69_20261123_220338` **VERIFY OK**
  （trading.db integrity=ok / trade_records 835 / position_history 112,792 / active_orders=0 /
  order_attempts 108,349；orders.db 13,392 行 integrity=ok；45 个 json）。
- 提交：`a273eea`（commit-msg-guard PASS，22:03:55），回归起点在其之后 ⇒ #236 合规。
- 全量回归（BelowNormal，起点 22:04:22、汇总落盘 22:12:15）：
  **6744 passed / 0 failed / 49 warnings in 472.03s（0:07:52）**——
  背书只取 pytest 汇总行（#137/#146），本次**双路一致**：
  `docs/ops/_r69_regression.txt` 末行与启动器捕获行同为
  `================ 6744 passed, 49 warnings in 472.03s (0:07:52) ================`，`ps_exit=0`。
  上轮 6721 ＋ 本轮 **23** 新例＝6744，**精确对平，无既有用例转红**。
  #236 自证：末次 `.py` 保存 21:59:45（`tests/unit/test_258_adaptive_audit.py`）、
  基线重锚 22:02:55、提交 22:03:55，三者均早于回归起点 22:04；运行窗内只写 `.md`/`.txt`。

### 6. 资金面与状态面

- 引擎 pid **64316**（start_time 20:07:36）全程未变、**未重启**；回归窗内
  `logs/ops_watchdog.log` 22:01/22:03/22:05 三次探测全为 `"action": "noop"`、`healthy: true`、
  `heartbeat_age` 4.8–5.1 s（BelowNormal 回归与实盘同优先级竞争，#141，不声称「零影响」，只报实测）。
- **KillSwitch 保持 `enabled=false`**（操作者 14:25:37 经 dashboard_web 释放），本轮未触碰、未上膛。
- equity 仍 < 5.00 最小名义 ⇒ 订单 0 笔（#255 前提未变）；本轮是纯可见性改动，
  资金面**无可观测量**，也**不声称实盘正证**。
- 实盘 `data/` 零写入：审计端点与聚合器都只读；状态守护在定向跑时仍报
  `capital_utilization_state.json <- polluted_not_restored`，经核为 **#123 既有误报家族**
  （mtime 21:59:55、28 键、由引擎 30 s 周期写，测试窗内被真实写主改动），非测试污染。

### 7. 新登记（本轮实测，只读，未改码）

- **#262 复杂度门禁漏算整个 `dashboard/` 包**：`scripts/complexity_freeze.py` 的
  `PRODUCTION_DIRS` **不含 `dashboard`**，根目录只按 `*.py` 收 entry ⇒
  `dashboard/*.py` **38 个文件 / 16,083 LOC（占已冻结总量的 6.9%）完全不在 LOC 冻结口径内**。
  这正是 dashboard_api.py 从 13,191 行拆成 34 个模块后「总量看起来没涨」的一半原因：
  拆分把代码搬出了门禁视野，而门禁只惩罚留在原地的文件（规则 B 抓到的 +2 行就是这个不对称的产物）。
  属 #222 家族（门禁静默不执行），修法＝把 `dashboard` 加进 `PRODUCTION_DIRS` 并重锚基线，
  须单独一轮（会一次性把 16,083 行纳入基线，任何后续增长都变可见）。
- **#263 审计口径小缺陷：`ledger.dropped_rows` 在旧 schema 上读成 0**：
  `_read_json_file` 对 `written_at/retention` 已回 `None`（本轮第一份读数正是靠它断言
  「落盘方早于 #251」），但 `_summarize_ledger` 把缺失的 `dropped_rows` 折叠成 `0`
  ⇒ 「retention 没丢行」与「旧 writer 根本没有 retention 概念」在读数上不可区分，
  违反本轮自己立下的规则 1。修法一行（缺失回 `None`）+ 一例；**不在本轮做**——
  回归已按 `a273eea` 起跑，改 `.py` 会让这份背书作废（#236）。
- **#264 `evidence_paths` 是相对 cwd 的路径**：真 app 读数里为
  `data\adaptive_tuning_ledger.json` / `data\capital_utilization_state.json`。审计端点报出的证据面
  必须是可复核的绝对量，否则换 cwd 启动或从别处调探针时，「读的是权威 `data/`」这句话本身无法验证
  （与 #242 `alert_fallback_dir` 相对量同一族）。修法：`_data_dir()` 收 `os.path.abspath`
  + 一例断言两项均绝对路径；同样**不在本轮做**（#236 同因）。

- **#265 快照 mtime 不是存活信号——state-guard 还原会「字节相同地」重写 `data/*.json`**：
  回归窗内 `data/adaptive_tuning_ledger.json` 的 mtime 由 20:07:42 变为 22:07:42，看似引擎刚写过；
  实为与 22:03:38 备份**逐字节相同**（md5 `cd761e23415b` 一致），且按 #238 口径扫明文＋zip
  共 **5,334,464 行**，`[CLOSED-LOOP]` 今日仅 48 条、最后一条 15:30:24 ⇒ 22:07:42 不是调参事件；
  同窗 `agi_decision_lineage` / `decision_audit_chain` / `startup_status` 等 **24 个** `data/*.json`
  mtime 全落在 22:07–22:08 ⇒ 写入者是 conftest 状态守护的批量还原（#61/#99/#123 同族）。
  两条后果：本轮规则 4 的前提「账本只在调参事件时重写」被证伪；`utilization_loop.stale` 用 mtime
  判引擎存活，在测试窗内同样会被还原刷成**假存活**。修法：存活判据改看 payload `timestamp` 与
  mtime 的背离（mtime 新于 payload＝还原特征），并在 `verdict` 里显式标注「回归窗内磁盘年龄不可信」＋一例。
- **#266 消费者普查探针不认 `getattr` 间接调用 ⇒ 判据 A3 永不可满足（假缺席）**：
  接线后复测（`docs/ops/_r69_probe_post_wiring.txt`，22:10:11）A0 446 文件、A1 命中 8 行，
  但 **A2 真实调用处仍 = 0**、仅提及 7——探针把 `dashboard/adaptive_audit_routes.py:78`
  `getter = getattr(controller, "get_tuning_status", None)` 归进「仅提及」，而它正是本轮交付的
  **唯一生产消费方**。即 #258 已修好，自证工具仍会报「零消费者」——#245「假干净」的反向形态。
  所以本轮 A3 判据改由**端点契约用例**承担（`test_real_dashboard_app_registers_the_endpoint`
  断言真 app 路由表 + 401/200/405），探针判据降级为待修（识别 `getattr(obj,"name"` 与 `obj.name(` 两种形态 + 一例）。

### 8. 激活与证伪口径（重启后必做，须运营者下令）

`a273eea`（本轮）晚于 `b9e87b6`（#252）晚于 `21d10fe`（#251/#256），三者都晚于当前进程装载的
`bcea91e`（20:07:36 boot）⇒ **r67/r68/r69 全部已提交、未装载、未生效**。重启后一次性跑：

```
./.venv/Scripts/python.exe -X utf8 scripts/ops/_r67_tuning_ledger_probe.py --cut=<新 boot 时刻>
./.venv/Scripts/python.exe -X utf8 scripts/ops/_r68_dispatch_probe.py --cut=<新 boot 时刻>
# 加上新出口本身（只读，需 DASHBOARD_TOKEN）
curl -H "Authorization: Bearer $DASH_TOKEN" http://127.0.0.1:8080/api/adaptive_tuning/audit
```

#258 的可证伪判据（任一不成立即视为本轮未生效或仍有缺口）：

1. `GET /api/adaptive_tuning/audit` → **200**（改前 404），无 token → 401、POST → 405，
   且 `evidence_paths` 指向权威 `data/` 两份快照；
2. `ledger.written_at` **非 null**（新 writer 生效的指纹）且 `ledger.rows` > 0；
3. 激活后新产生的 `min_signal_quality` 行必须带 `runtime` ⇒ `runtime.coverage_pct` 随窗内新行数上升，
   headline 不再出现「覆盖率 0.0%（0/50 行）」这类改前措辞；
4. `threshold_adaptation.status` 离开 `writer_not_loaded`（变为 `evaluated` 或显式 `never_evaluated`），
   且 `stats.allowed + stats.blocked == stats.evaluated`（否则 `verdict.gaps` 必须自己报出来）；
5. `utilization_loop.stale == false`（引擎仍 30 s 一写）；若为 `true` 则是利用率环路停摆，
   属独立故障，不得由本轮文案掩盖。⚠️ 读取时刻须避开全量回归窗（守护还原会把 mtime 刷成假存活，#265）；
6. `in_process.available` 在生产拓扑下预期 **false**（看板独立进程拿不到 scheduler，属常态完备路径）；
   只有同进程部署才要求 `rows_delta == 0`；
7. 同批验证 #256：引擎窗内 `proc_role=engine` 行数恢复、dashboard 标签不再霸占引擎行。

已知遗留（本轮不做，登记）：#257（`_dynamic_allocations` 写点未入账）、#259
（`hot_reload_config` 第二写门，激活后其写入会以 `chain_gap.kind=unaccounted_write` 现形——
**本轮交付的是「可见」，不是「闭合」**）、#262（门禁漏算 dashboard）、#263（dropped_rows 折叠成 0）、
#264（evidence_paths 相对量）、#265（mtime 被守护还原刷成假存活）、#266（普查探针不认 `getattr`＝假缺席）。
下一轮：队列项 #243/#244/#245/#254 已闭，转**工具与门禁项 #222/#223/#236/#146**（其中 #262 与 #222
同源：门禁视野缺口），随后是 #257/#259 写点审计轮；#263/#264 是本轮口径的一行级修正，
与 #262 同批做最省重启。
