# 运维日报 2026-11-21

> 依据 `docs/ops_agent_charter.md`：优先级 实盘资金安全 > 系统稳定性 > 策略收益 > 功能迭代。
> 每轮三处落地：本文件章节 + `docs/ops_action_ledger.md` 顶部摘要行 + 完整日报回复。
> 本文件为 11-21 当日新建；11-20 及其第 37–50 轮见 `daily_report_2026-11-20.md`（其 §六十四 已声明"第 51 轮起改用本文件"）。
> **章节编号延续前一文件**（本节起为第六十五节），避免同一观察窗被劈成两份文件。
> 本节所有实盘数字按 `re.match(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d')` 严格时间戳谓词取，池＝`data/logs/system_2026-11-21.log`，
> 且**每个窗口数字都带截止时刻**（第 50 轮纪律：13.7→22.4 分钟曾把 CRIT 从 101 抬到 150）。

## 六十五、第 50 轮补充行动：解除引擎 03:14:36 自武装的 L0 KillSwitch（操作者命令兑现，21:54–21:59）

### 65.1 命令与前置核验（为什么"现在"可以解除）

命令原文：**「按序自主执行，解除引擎 03:14:36 自武装的 L0」**。这兑现了第 50 轮记在台账里的"须您定⑧"——
在此之前我把它写成「解除属操作者命令，我不执行」（#103/#72 先例：18:34:44 看板解除＝正式恢复交易，那是人的决定）。
本节的性质是**保护态变更**，不是代码轮：零生产代码改动、零重启、因此也不产生回归背书需求。

解除前必须先回答的问题只有一个：**#229 的饱和前提还在不在**。前提＝一笔名义 ≥ 权益的框架外单边仓被
`Orphan position tracked` 采纳进 `get_all_positions()`。21:52 实测：

| 判据源 | 实测值 | 结论 |
|---|---|---|
| `data/position_state.json` | `positions={}`、`position_count=0`、`used_margin=0.0`、`risk_level=normal` | 无在管/无框架外仓 ⇒ 方向维度输入为空 |
| `data/risk_status.json` | `is_paused=false`、`daily_pnl=+0.0004`、`current_drawdown=0.419%` | #231 的日亏熔断不在位（基线已按 `_roll_period_baselines` 设计滚动） |
| `data/risk_gate_status.json` | `trading_paused=false`、`l5.emergency_triggered=false` | L4/L5 无第二道锁 |
| `data/kill_switch_state.json` | `enabled=true`、`enabled_by=risk_monitor:direction`、`triggered_at=2026-11-21T03:14:36` | 唯一还在拦的就是 L0 本身 |

即：**解除的时机条件是"账户已平"，而这个条件成立**；若当时 UP/HUMA 那类手动单边仓还在，解除会在一个风控周期内被同一判据重新按下去。

### 65.2 执行链（走正门，不改状态文件）

1. 留痕备份：`scripts/ops/backup_state.py --label pre_ks_release_r51` → `VERIFY OK`
   （trading.db 87 048 192 B `integrity=ok`、orders.db 10 756 096 B / 13 392 行、json 45 份 → `backup/pre_ks_release_r51_20261121_215437`）。
2. **只读**可达性证明（先证鉴权，再谈写入）：`GET /api/kill_switch/status` 返回
   `enabled=true / enabled_by=risk_monitor:direction / triggered_at=03:14:36`（Bearer `DASHBOARD_TOKEN`，127.0.0.1:8080＝PID 45316 `dashboard_api.py`）。
3. **正门下发**：`POST /api/kill_switch/toggle` `{"enable": false, "by": "ops", "reason": "操作者命令解除：引擎 03:14:36 自武装 L0(#229)，账户已平仓 used=0，恢复开仓"}`
   → `immediate=false`（跨进程，`dashboard` 进程里没有 `risk_gate` 实例）→ 落 `data/control_commands.jsonl`，`request_id=5090a7bf60844c8f8b8c92c497287460`。
4. 引擎侧消费：`orchestration/scheduler/_monitoring.py:406/435` 注册表 → auto_recovery 循环（`:501`，≤60 s）→
   `risk_gate.disable_kill_switch()` → `core/kill_switch.py::disable()`（写 history + `_save()`）。
   从下发到生效 **12 s**（21:54:50 requested → 21:55:09 applied）。

我**没有**手改 `data/kill_switch_state.json`：那条路只改文件不改内存里的 `_enabled`，下一轮快照还会把它盖回去，
等于伪造一次"已解除"。

### 65.3 验证（三源同刻 + 告警可见性）

- `21:55:09.642869 | INFO | ✅ Global KillSwitch DISABLED: 操作者命令解除…`
- `21:55:09.643191 | WARNING | Kill Switch DISABLED via control channel: …`
- `data/control_audit.jsonl`：同 `request_id`，`result="disabled"`（幂等键在位）
- `data/kill_switch_state.json`：`enabled=false`、`enabled_by="ops"`、`triggered_at=null`，history 末条 `disable @21:55:09.640441`
- **第 41 轮 #101 的解除告警首次在实盘可见**：`Alert [kill_switch_disabled]: ✅ KillSwitch 已解除 — 开仓恢复… 操作者: ops`
- 附带正证（第 41 轮 #193 阈值门禁仍在跑）：`[#193] 手动恢复未计入回撤: 0.42% < 门限 12.00%`

### 65.4 观察窗（21:55:09–21:59:38，**4.5 分钟**，778 条严格时间戳行）

| 计数项 | 结果 | 读法 |
|---|---|---|
| `KillSwitch ENABLED` / `RISK_L0_KILL_SWITCH` | **0 / 0** | 未复燃（#229 前提确实消失） |
| `RiskGate BLOCKED` | **0**（21:54:32 是窗内最后一条） | L0 拦截确实停了，不是换了文案 |
| `Global KillSwitch` | 1（就是 DISABLED 那条） | 无第二次翻转 |
| orders.db 自 21:55:09 起 | **0 笔** | 见 65.5 |
| trade_records / trades 总数 | 843 / 209（与解除前一致） | 资金面零变化 |
| `Capital utilization reconciliation failed` | 0（`Capital utilization` 8 条） | #233 只在有框架外保证金时才现形，空仓下必然 0——**不能当"已修"** |
| `EMERGENCY REGIME DETECTED` | 26（BTC，111 s 内） | #232 的量级再次自证（≈3 080 条/日），平簿照发 |
| `trading gate CLOSED` | 0 | 21:45–21:47 那段 `patrol_api_failed` 抖动未延续（登记为待观察，不据此下结论） |

窗只有 4.5 分钟，短于 direction 维度的饱和周期；所以"未复燃"当前只意味着**尚未观察到**，
真正的判据是 65.1 那张表（前提不存在），不是这个窗。**这是本节的窗口局限，如实写在这里。**

### 65.5 解除 L0 ≠ 立即开仓（引擎仍然被下游拦住）

窗内引擎确实在产生开仓意图，但**没有一笔走到交易所**：

- `21:55:38.875 Scalping pending entry recorded: XRP-USDT-SWAP short` → `21:55:38.881 [FUNNEL] reject … gate=regime_gate reason=reversal confirmation insufficient (probability=0.00)`
  → `21:56:03.944 Pending entry expired for XRP-USDT-SWAP (age=25s > 15s), dropping`（本地意向，非挂单）
- `[FUNNEL] reject symbol=BTC-USDT-SWAP strategy=ema_trend gate=signal_processor reason=high_value_symbol_low_equity`
- `Scalping filter: SUI-USDT-SWAP signal_quality_low`（0.28/0.31 < 0.35）
- `Grid rebuild suppressed for XRP-USDT-SWAP: futile cooldown active (5 consecutive empty rebuilds)`

这条区分很重要：**"为什么现在还没交易"的答案不再是 KillSwitch**，而是防收割门禁（第 45 轮 #45/#46 系）与
低波动/无效重建冷却。恢复交易的授权已兑现，收益仍要等门禁自己放行——这与"长线持仓深化/抑制换手"的既定目标一致。

### 65.6 遗留与下一步（不动判据的边界）

1. **#229 未修**：口径（决策⑨＝"只按引擎自有名义打分" vs "保留真实账户敞口但禁止框架外仓武装 L0"）仍是设计选择。
   一旦再出现一笔名义 ≥ 权益的手动单边仓，引擎会**再次自武装 L0**。第 51 轮按序做 **#229 ＋ #233 同域批**
   （同一缺陷家族：框架外持仓进入引擎判据；一次改动一次重启）。
2. **#233 根因本轮已定位（新增证据，不改判据）**：不是"桶没算对"，而是**喂桶的数据被另一条规则刻意掐断**——
   `risk/p7_4_adoption.py:72-80` 对豁免表内手动仓走 `skipped_manual`（#116 D5：不补 `sync` 占位行），
   而 `risk/margin_attribution.py` 的 `framework_external_margin` **只从 `sync` 占位行取保证金** ⇒ 该仓的保证金
   既不在策略桶也不在外部桶 ⇒ `delta = -used_margin` ⇒ 272 条/日 fail-closed（今日实测三元组分布：
   `used=29.14 ledger=0.00 external=0.00` 84 次，`used≈49.8–49.9` 各 3–5 次，窗内首条 02:36:04、末条 17:47:06）。
   修法方向＝给外部桶换一个不依赖 `sync` 行的数据源（P7-4 循环里已经拿到的交易所 `pos.margin`），
   保持 #113 口径"只从对账差里剔除、不从 `total_used` 里剔除"，并在快照缺失/过期时**继续 fail-closed**。
3. KillSwitch 现处于**操作者命令的解除态**，我不再自行上膛；若第 51 轮改动需要重启，重启本身不改变这一状态
   （`core/kill_switch.py` 重启保持的是 `enabled` 值，当前值是 `false`）。

## 六十六、第 51 轮：#229 武装 L0 前问归属 ＋ #233 手动保证金快照进框架外桶（授权重启批 `ba93052`，窗至 23:18:59）

命令链：用户「按序自主执行，解除引擎 03:14:36 自武装的 L0」＋「以后需要重启验证，直接重启」。解除已于 21:55:09 兑现并留痕（§六十五），本轮做同一队列的**代码轮**：把「同类事故不会再犯」变成判据，而不是变成我的承诺。

### 66.1 口径（决策⑨结案：拦武装，不拦判据）

**#229**（`core/risk_exposure_ownership.py` 新判据正门 ＋ `core/risk_mitigation.py` 接线）：

- 评分与告警**一律不动**——框架外名义继续进 direction/concentration/correlation 打分、继续报 CRITICAL。把它们从评分里摘掉等于让账户真实风险从看板与账本上一起消失，而 `strategy_name == ""` 并不能证明仓不是引擎开的（#86）⇒ 那是系统性少保护。
- 只在**唯一正门**（持仓驱动的 `enable_kill_switch`）前加归属前提：引擎自有名义占比 < 15% 就不武装。15% 沿用 `_check_direction_risk` 里「名义 < 权益×15% 不算实质风险」的同一把尺子，不新造量纲。
- 作用域**只限名义占比族**（`NOTIONAL_SHARE_DIMENSIONS`＝direction/concentration/correlation）：margin/drawdown/liquidity 量的是账户级资金状态，volatility/leverage 取的是持仓 max，都与「这笔名义谁开的」无关——把它们一起拦下等于凭空削掉一条防线，方向比 03:14:36 更坏。
- **正面证据优先**：仓在豁免表内但账本 `strategy_name` 非占位值 ⇒ 算自有（#170/#224：豁免粒度是 symbol，同合约可同时存在手动仓与引擎仓）；`sync` 占位行不算正面证据（#116 D5）；持仓读不到/未注入 ⇒ fail-open 照旧武装（少做一次保护比误动更危险）；空簿返回「允许」，门禁不得反向变成永不冻结的死开关。
- 拦下来必须可见：诚实回执 `skipped:foreign_only_exposure` **不计入 #180 小时预算**（没做过的事不能花预算），WARNING 带绝对数 `own=/foreign=/share=`，按语境 300 s 限频（否则饱和簿上每 60 s 一条 ⇒ 第二个 #232）。阈值**刻意不做成配置键**：`SystemConfig` 未声明的键会被 `model_dump` 静默吞掉（#158/#197 家族），改常量＋注释把代价写清。

**#233**（`risk/manual_margin_snapshot.py` 新共享契约 ＋ `p7_4_adoption`/`margin_attribution`/`_adaptive_health_monitor`/`_adaptive_capital_utilization` 四点接线）：第 50 轮已把根因从「桶算错」改判为「喂桶的数据被刻意掐断」——豁免表内手动仓走 `skipped_manual`、不造 `sync` 行，而外部桶只认 `sync` 行 ⇒ 该仓保证金两边都不在 ⇒ `delta = -used_margin` 恒失败。本轮给外部桶换数据源：P7-4 循环里**已经拿到**的交易所 `pos.margin`，经新鲜度契约（`STALE_CYCLES=3`、`MIN_AGE_SEC=120`、`{}`＝本轮确认无外部占用 ≠ `None`＝从没看过）投给归因函数；保持 #113 口径「只从对账差里剔除、不从 `total_used` 里剔除」；快照缺失/过期**继续 fail-closed**。生产侧不新增 REST 调用（复用同一次持仓同步的返回值）。

### 66.2 改前红证与门禁背书

红证（先红后绿，非事后补写）：#229 套件「7 failed, 6 passed」；#233 套件「6 failed, 3 passed」。改后：本轮 2 个新文件 24 例全绿 → 相关子集 388 passed → 复杂度用例 13 passed。

| 门禁 | 结果 |
|---|---|
| 语法/导入 | `compileall` ＋ 模块导入通过 |
| 全量回归（BelowNormal） | **6516 passed, 1 xfailed, 50 warnings in 412.57 s**（背书取汇总行；= 第 50 轮 6492 ＋ 本轮 24） |
| 复杂度冻结 | 首跑 [A]/[B] 报增长（+329 行＝门禁要求的新模块 249 ＋ 接线 80）⇒ `--update` 并**披露**：文件 444→**446**、生产 LOC 229359→**229688**、超长函数 **68** 不变；[C] 由注释折叠清掉（`_check_position_consistency` 150→148） |
| 架构指标 | PASS（19 包 0 环） |
| 动单审计 | PASS（62 条有结论 / 0 条无守卫；新代码不下单不撤单） |
| 台账行结构 | PASS（`ledger_row_gate.py`） |
| config.yaml | 仅加 5 行注释，`auto_mitigation` 解析值逐项复核未变 |

提交：`ba93052`（11 文件 +870/−15，commit-msg 守卫 PASS），其前一条 `6b884a1` 是 §六十五的解除留痕。

### 66.3 重启链与代码装载证明

备份 `pre_restart_r51_20261121_225221` **VERIFY OK**（trading.db 87.3 MB integrity=ok / orders.db 10.8 MB ok / json 45）。停栈前按 #203 读栈得 6 个 PID（create_time 1795264409 ⇒ 上一栈 boot 20:33:33，uptime ≈2h21m）；`stop.py` → 端口 8080 已释放 → `rotate_contaminated_ledgers.py` **rotated=2**（risk_events / notification_log 归档 `ledger_pre_rotate_20261121_225501`）→ `start.py < /dev/null`（干净环境，未导出 `OKQUANT_LOG_DIR`/`OKQUANT_TEST_SESSION`，#208/#209；#216 维持 6 个滞留窗口）。总耗时 13 s，新栈 boot **22:55:06/22:55:07**（watchdog 59600/64244、engine 21008/44532、dashboard 47632/50192）。

装载证明用两条**独立**证据，不靠 `start.py` 回显：① `git diff --stat HEAD -- . ':!docs' ':!tests'` 为空 ⇒ 在跑的字节与 `ba93052` 一致；② `core/risk_exposure_ownership.py` 是 `core/risk_mitigation.py` 的**模块级硬导入**，引擎能起即导入成功。运行期锚点：22:55:14 `#126-b mitigation policy: emergency_stop->kill_switch (min_hits=2, window=600s)` ⇒ 门禁所在的那条缓解链确实接线并注册了回调。

### 66.4 观察窗：22:55:06 → 23:18:59（23.9 min，4841 条带时间戳行）

级别：INFO 1873 / DEBUG 2448 / WARNING 346 / **CRITICAL 158** / **ERROR 16**；Traceback 0；续行 0（闭区间谓词把非时间戳行排除在窗口之外，见 66.7）。

CRITICAL 158 逐位归因：**131** 条 = `EMERGENCY REGIME DETECTED symbol=BTC-USDT-SWAP`（#232，窗内 ~11 s 一条）；**27** 条 = `#129 正解A`（26 个 symbol 各 1 条放行 + 1 条汇总）——第 50 轮预测的代价兑现：平簿 + liveness 上膛 ⇒ 34 条登记里的 26 个身份经交易所连续 2 次确认无持仓，全部放行。豁免表文件 mtime 仍 **16:26:03** ⇒ 放行只改内存与告警，**登记未删**。

ERROR 16 全部可归因且**全部带异常类型名**（#169/#63/#157 生效）：巡检族 12 行（`patrol I/O timed out` / `pull timed out` / `ALERT [order_api_patrol_failed]` / `Alert [...]` 各 3）＋ `Failed to sync positions: TimeoutError:` 3 ＋ `Failed to update pending orders: TimeoutError:` 1。空消息异常 **0**。WARNING 里 `trading gate CLOSED: patrol_api_failed` 2 次（#62 家族，23.9 min 内 2 次关闸，资金面未受影响）。

资金面（谓词按各列自身类型：`orders.create_time` REAL epoch、`trade_records.create_time` TEXT ISO 空格分隔）：**窗内下单 0 / 成交记录 0 / 在管 open 行 0**。`kill_switch_state.json` 仍 `enabled=false enabled_by=ops`、mtime **21:55:09**＝解除后未被任何进程改过；`risk_events.jsonl` 与 `notification_log.jsonl` 在 158 条 CRITICAL 下仍 **0 字节** ⇒ #148「生产侧无投递通道」在新栈原样复现（本轮是真栈，不含测试伪造）。

利用率侧：43 个周期全部跑完（~33 s 一拍），`Capital utilization reconciliation failed` **0 条**、`禁止进攻性资金调配` **0 条**、`告警无投递通道` **0 条**；只读诊断 `margin_attribution_check.py` 给出账户侧 `used_margin=0.0000`、账本 open 行 0、现货部署 0 U、`ok=True`。

### 66.5 本轮**未观测**的四件事（窗口局限，不得记为成功）

1. **#229 门禁分支 `skipped:foreign_only_exposure` 窗内 0 次**——平簿上没有任何方向 emergency 可被拦。已证的只是「代码在跑、链接线在、判据有 24 例单测（含 03:14:36 那笔 144 张 UP 多单的重放）」。
2. **#233 的收益链未受压**——今天外部保证金为 0 ⇒ 对账平凡通过，`manual snapshot=` 与 fail-closed 分支都没进人。等价于「今天没有能触发它的输入」。
3. **#224 的正面收益（豁免表内引擎自有仓重新拿到 SL/TP）**依旧不可观测：簿是平的，本就不存在这种仓（第 50 轮同结论）。
4. **`no current event loop` 0 次**只是 23.9 min 的样本，#218 的恢复通道在窗内被触发 0 次（`recovered` 3 条来自别的通道），不足以推翻也不足以确认 #221。

### 66.6 本轮取证得到的新认知（都不改判据）

- **第 50 轮那条「候选写入者 #172」是误挂，现予更正**：`禁止进攻性资金调配` 的写入者是 `orchestration/quant_agi_orchestrator/_diagnosis.py:214`，其判据 `perception.capital_reconciliation.margin_reconciliation_ok` 来自 `risk/_adaptive_capital_utilization.py:140 → :164`——**与 #233 同一条链的另一面**（#172 讲的是 `account_history.margin_rate` 极性，是另一件事）。据此，#233 一旦在有外部保证金的日子里生效，同时消掉的是「消费侧 fail-closed ＋ AGI 的 P0 资金调配禁令」两处，而不只一处。
- 该禁令今日 64 行（首 02:36:28、**末 17:45:22**）与 #233 的 272 行 fail-closed（**末 17:47:06**）在同 2 分钟一起停 ⇒ 二者同源；停因是簿面平掉、外部保证金归零，**不是**任何修复（修复在 5 小时之后才提交）。这也解释了为什么窗内两项都是 0。
- **#232 的窗内速率不能当日均**：131 行 / 23.9 min 折算 ≈7900 行/日，而今日累计只有 3828 行 ⇒ 发射节奏随行情状态起伏（BTC 此刻 `extreme_volatility`）。第 50 轮的「≈3080/日」同样只是当时的窗折算。
- **第 52 轮（#230）的调用点清单已备齐**：`risk/global_risk.py` 里 `_close_position()` 在 `:915-916` 遇豁免**裸 `return`**（无返回值、无留痕），而它的调用方 `:613/:622/:639/:806/:811/:844-:849` 之前已在 `:608` 打过 WARNING「exceeds threshold」、`:612` 打过 ERROR「exceeds full close threshold」⇒ 告警承诺了一个不会发生的动作。`_reduce_position()` 在 `:986-987` `return False`，签名**已经**能表达「已跳过」，但 `:646/:680/:814` 三个调用点不消费返回值，只有 `:888 acted = await ...` 消费 ⇒ 修法是把「跳过」当成必须上报的处置结论，而不是再发明一套判据。

### 66.7 谓词纪律新增（第 6 条）

**窗尾读数时刻必须晚于窗尾，且要复读一次。** 本轮同一闭区间 `[22:55:06, 23:18:59]` 三次取到 4659 / 4775 / 4841：前两读都发生在 cutoff 之前或刚到 cutoff（窗口尚未写完），cutoff 之后 ≥60 s 的两次读数逐字节相同（4841）。我顺手证了「乱序补写」不存在——整份 11-21 日志按时间戳严格有序（乱序行 **0**），所以差值全部来自读取时机。判据固化在 `scripts/ops/_verify_r51_window.py`（只读、不导入 app 模块 ⇒ 不注册任何 loguru sink，避开 #209）。

### 66.8 队列与须您定

下一步按序：**#230 处置回执**（基线 287 行/日，调用点见 66.6）→ **#231** 文案量纲（判据无误）→ **#232** 并入 #149 一起做级别/去重 → **#234** 幽灵平仓终止态（12 次/日，已因 #206 可归因）→ #211/#210/#197/#219/#212 读侧 → `patrol_api_failed`（#62，窗内 2 次关闸）。

仍须您定：**③** #204/#218/#220/#221 的「成功」语义表（本轮又添一例：`recovered` 计数与 Future 取回无关）；**⑤** #216 是否为 `start.py` 破复杂度规则 [C]；**⑦** as-of/`create_time` 统一口径。**⑧⑨ 本轮结案**（解除已执行、口径已实现并激活）。KillSwitch 保持您 21:55:09 的解除态，我不再自行上膛。
