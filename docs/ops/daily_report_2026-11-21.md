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

---

## 六十七、第 52 轮：#230 处置回执——跳过必报，不再空承诺（授权重启批 `aa386dd`，窗跨午夜）

### 67.1 本轮口径：491 行承诺 = 287 次处置尝试

第 50 轮把 #230 记成「287 行/日」，本轮对 **11-21 整日**（普查跑在 23:53:58，即重启前）复测后**更正这个量纲**：287 是**次数**，不是行数。
`scripts/ops/_measure_r52_promise_baseline.py`（只读，谓词用生产代码里的完整短语）数出今日：

| 承诺短语（源码行） | 行数 |
|---|---|
| `Position loss … exceeds threshold for`（`:642` → `_handle_position_loss`） | 204 |
| `Reducing position by 50% for`（`:847`，内层） | 121 |
| `Full close threshold reached for`（`:844`，内层） | 83 |
| `Position loss … exceeds full close threshold for`（`:646` → 直接 `_close_position`） | 83 |
| **合计** | **491** |

算术闭合：204 次尝试走「外层 `:642` + 内层 `:844/:847`」**双层承诺** ⇒ 121+83=204 行内层正好等于外层行数；
再加 `:646` 的 83 次单层 ⇒ **尝试 287 次、承诺 491 行**。所以修复后的预期是**回执 ≈287 行/日、承诺 491 行/日**，
两者本就不该相等——这正是单测判据写成「每一行承诺后面 3 行内必须有同 symbol 回执」而**不是**
「行数相等」的原因（`test_close_announcement_and_receipt_are_one_to_one` 的 docstring 已记这条）。

- 491 行**全部**落在豁免表内的两个币种上：HUMA-USDT-SWAP 448 行、UP-USDT-SWAP 43 行；非豁免 0 行。
- 全日处置回执行 `DISPOSITION[` = **0**（修复当时尚未装载，符合预期）。
- 能对齐的只有豁免守卫自身的 CRITICAL：全日 **23** 行 ⇒ 对 491 行承诺是 **21:1** 的限频噪声，结构上不可能逐条对齐。

### 67.2 改前红证（含一次红证作废重做）

新测 `tests/unit/test_r52_disposition_receipt_230.py` 15 例，全 mock（`MagicMock` okx_client +
`AsyncMock` executor），不触网、不下单。首跑 12 failed——但**红得没有价值**：全部是
`KeyError: 'circuit_breakers'`（`_config()` 漏了 `risk.circuit_breakers` 块 ⇒ 构造函数就炸，
根本没走到被测出口）。补齐夹具后的有效红证是 **11 failed / 1 passed**。
纪律：**红证必须红在正确的因上**，夹具报错的 12 连红只能证明我会写夹具。

### 67.3 实现与两条刻意保留的契约

- 封闭词汇表 `VERDICT_PREFIXES = ("submitted:", "skipped:", "rejected:", "failed:")`——只有
  `submitted:` 算真动作（与 #180 缓解预算、#142 拒单归因同一把尺子）；`_disposition()` 遇到词汇表外
  前缀直接 `ValueError`，宁可炸也不再多一种「成功」的说法（这是 ③ 口径的执行侧，不需要等您那张表）。
- 每个出口一行 `DISPOSITION[动作] symbol verdict=… ratio=…`，级别按结论分：
  `submitted:` INFO、`skipped:` WARNING、`rejected:/failed:` ERROR（#149 级别族：成功与失败不共用一个级别）。
  回执自带绝对数（ratio 百分比、拒单 sCode），否则该行不可证伪（#210）。
- `_close_position()` 现在**返回 verdict 字符串**；`_reduce_position()` **刻意保持 bool**。
  后者若改成字符串，`_reduce_all_positions.reduce_one:923` 的 `verdict = "reduced" if acted else …`
  会对非空字符串恒真 ⇒ 把「已跳过」报成「已减仓」（#221 同族语义反转）。这条以测形式锁死
  （`test_reduce_skip_leaves_receipt_but_keeps_bool_contract`）。
- 拒单出口把 sCode 带进回执（`rejected:sCode=51008` 这类可归因，#142 家族）；三次限频耗尽
  记 `failed:after_3_attempts` 而不是原先那条无痕的 `break`。
- 既有词汇不倒写：`reduce_one` 自己的 `"reduced" / "SKIPPED(manual_override guard)"` 行原样保留，
  回执是**叠加**而非替换。已知残留：它把 skipped 记成 INFO——与 #149 同族，并入 #232 批处理。

### 67.4 门禁、背书，以及本轮新踩的运维陷阱（登记为 #236）

| 门禁 | 结果 |
|---|---|
| 复杂度冻结 | [A] 总 LOC 229737→**229738（+1）**、[B] `global_risk.py` 1676→1677 —— 披露性 `--update`，基线 446 文件 / 68 超长函数不变 |
| 架构指标 | PASS 19 包 0 环 |
| 台账列结构 | PASS 65 结构行 |
| 动单出口审计 | PASS 有结论 62 / 待处置 0（新代码只写日志，未新增动单出口） |
| 全量回归 | **`6531 passed, 1 xfailed in 451.12s`**（6516 + 本轮 15 例），`docs/ops/regression_r52_clean.txt` |

**#236（本轮自证的操作缺陷）**：第一次全量回归的背书是 `2 failed, 6529 passed`——
`test_complexity_freeze`（+1 LOC）与 `test_reduce_units_202[GlobalRiskControl-_close_position]`
（`inspect.getsource` 拿到的竟是 `reduce_one` 的函数体）。两个红都是**同一只脏手**：
我在 23:39:13 启动回归，又在 **23:39:23** 保存了 `risk/global_risk.py`（最后那次 docstring 修订），
于是同一次运行里「已编译的代码对象」与「磁盘上的源码/基线」不是同一份。
判据固化：**回归一旦启动，任何 `.py` 与 `complexity_baseline.json` 的保存都使该份背书作废**，
必须复跑，不能靠「这两个红显然与本轮无关」放行——这次它们恰恰与本轮有关。
复跑（`regression_r52_clean.txt`）后两个红都消失，且我没有再碰过任何 `.py`。
（与 #146 同族但不是同一件事：#146 是读不到汇总行，这次是读到了**不该读到的**汇总行。）

### 67.5 重启链与代码装载证明

`backup_state.py --label pre_restart_r52` → `backup/pre_restart_r52_20261121_235820`（trading.db / orders.db
integrity=ok、45 个 json，**VERIFY OK**）→ 停栈前重读 `stack_pids_to_kill()` = 6 个 PID
（watchdog/main/dashboard 各 2 层，全部 22:55 出生，无 pytest/探针混入，#203 修复后首次在这个链路上正常工作）
→ `stop.py`（端口 8080 已释放）→ `rotate_contaminated_ledgers.py` **rotated=2** →
`data/archive/ledger_pre_rotate_20261121_235844/` → 清环境变量后 `start.py < /dev/null`。

- **代码装载证明**：启动器回显 `Git 提交: aa386dd` ＝ HEAD；停机 23:58:40→23:59:01 ≈ **21 s**。
- 本轮新增的防护：`start.py` 用 `< /dev/null` 起（#216 那 6 个滞留进程的成因），
  且启动前 `env | grep -i okquant` 为空（#208 的继承面预检）。
- 启动健康：`startup sync: local=0 exchange=0 dirty=0 ok=True` → `trading gate OPENED` →
  `OrderPatrolService started`；心跳 age 1 s；`orders.db` init/pending=0、窗内新增订单 0；
  `trade_records` 窗内 0、open 0。

### 67.6 观察窗（23:59:01 → 00:30:00，31.0 min，跨午夜）

**两次读数一致（纪律第 6 条）**：`docs/ops/_r52_window_read1.txt`（读取 00:31:31）与
`read2.txt`（读取 00:34:16）逐字段 diff 只有三处不同——读取时刻、`risk_status.json`
（1423B 00:31:30 → 1420B 00:34:10）、`position_state.json`（429B 00:31:08 → 430B 00:34:08）。
后两者是实盘引擎自身的周期写主，每 30/60 s 推进一次 mtime，属于预期；**行数、级别、签名、
状态文件哈希面（大小）、资金面全部相同 ⇒ 窗内数字已定稿**（`_r52_window_validate.txt`
是轮转修复前的中间读数，行数 0，保留不倒写，见 67.7 的 #238）。

| 项 | 窗内实测 |
|---|---|
| 来源分片 | `system_2026-11-21.log.zip` **5443** ＋ `system_2026-11-22.log` **1177**（轮转把窗切成两半） |
| 行数 | **6620**（续行/非时间戳 **0** = 0%；闭区间谓词生效，无第 51 轮那种虚报） |
| 级别 | DEBUG 3472 / INFO 2453 / WARNING 481 / **CRITICAL 198** / **ERROR 16** |
| `DISPOSITION[` 回执 | **0**（`submitted/skipped/rejected/failed` 各 0） |
| 承诺行（7 个 `ann_*` 短语合计） | **0** |
| 其余签名 | `regime_critical_232` **171**、`exemption_release` 1、`liveness_receipt` 4；`arm_suppressed_229`／`mitigation_not_executed`／`recon_failed_233`／`capital_ban`／`no_delivery_channel_148`／`no_current_event_loop_218` 全 **0** |
| 资金面 | `orders` since boot **0**、`trade_records` since boot **0**、`status='open'` **0** |
| KillSwitch | `enabled=False enabled_by=ops`，mtime **11-21 21:55:09**（本轮窗内未被引擎写过） |

**CRITICAL 198 行 100% 归因（`docs/ops/_r52_window_levels.py` → `_r52_window_levels.txt`，28 种骨架）**：
171 行是 **#232** 的 `EMERGENCY REGIME DETECTED symbol=BTC-USDT-SWAP regime=extreme_volatility ->
SCALPING ONLY`（23:59:32→00:29:51，无限频、无持仓前提），27 行是 00:01:04 那一次
**#129 正解A 状态跃迁必报**（26 个 symbol 逐条 ＋ 1 条聚合）。**#230 新增的回执在这些骨架里 0 命中**，
即本轮没有把 CRITICAL 通道加噪。171/31 min ＝ **5.5 行/分**，若这个节拍持续是 **≈7,900 行/日**，
比第 51 轮记的 ≈3,080 行/日更高——原因是本窗内 BTC 恰好稳定处在 `extreme_volatility`，
所以这两个数是「regime 期间的上界」与「全天平均」的差别，不是口径冲突，#232 的量级按上界算更严重。

**ERROR 16 行 100% 归因（7 种骨架，全是同一个因）**：`[order_persistence] patrol I/O timed out:
operation=fetch_open_orders timeout=10.0s` 3 ＋ `patrol pull timed out after 10.0s` 3 ＋
`ALERT [order_api_patrol_failed]: 巡检拉取挂单超时` 3 ＋ `Alert [order_api_patrol_failed]` 2 ＋
`Error in full sync orders: TimeoutError` 2 ＋ `Failed to sync positions: TimeoutError` 2 ＋
`Account risk check error: TimeoutError` 1 ＝ 16 ⇒ **全部是 #62 巡检超时家族**（首次 00:02:09、
末次 00:27:37，≈8 min 一次），与 #230 无关；同一次超时在 4 个层级各写一行，是 #149 的
「一次故障多层重复告警」形状。**#230 相关 ERROR 0 命中。**

**性质检验结论（不能写成通过）**：平簿 ⇒ 0 承诺 0 回执 ⇒
**「每一行处置承诺都有同 symbol 回执」这条性质本轮未被实盘压测**，只有单测背书
（`test_close_announcement_and_receipt_are_one_to_one`，15 例）。窗内 0 单、0 持仓意味着
`_handle_position_loss` / `_reduce_all_positions` 这些正门根本没被调用，
所以窗内读数只能证「装载后没有产生噪声/没有崩溃」，不能证「跳过必报」。
要拿到实盘证据需要**真发生一次处置**（当前只有 ③/⑤/⑦ 之外的运营条件能满足：
持仓 + 阈值触发，或 #237 那 16 处站点里任意一处的动作），我不为此造仓。

**#148 第四次实机复现（新构建）**：23:58:44 轮转归零后，实跑 31 min、
**6620 行日志含 198 条 CRITICAL**，`data/risk_events.jsonl` 与 `data/notification_log.jsonl`
仍是 **0 B**、mtime 停在 23:58:44 ⇒ 生产侧告警投递通道依旧不存在。
这是本轮窗内**唯一直接关乎资金安全**的负面证据：171 条 regime CRITICAL、16 条巡检超时 CRITICAL/ERROR
在实盘**没有任何送达路径**。#148 的优先级因此高于本轮队列里的 #231/#232——
告警不可达时，把告警级别修对只是把噪声修成更安静的噪声。已把这条判据写进下面的队列排序。

### 67.7 本轮取证得到的新认知（都不改判据）

- **豁免表的「文件」与「内存」按设计不一致**：`data/manual_override_positions.json` 仍是 34 条、
  mtime 停在 11-21 16:26:03，而内存侧每个发布周期 `released=26`（00:01:04 重启后第一周期一次性
  放行 26 个 symbol，`#129 正解A` 聚合行 1 条、`kernel.manual_override_liveness:observe:144`
  逐 symbol 行 26 条进 error sink）。**这是状态跃迁必报（#181），不是 #226 的去重回归**——
  去重管的是每周期重复通告，跃迁那一条本来就该留痕。后果要记着：文件里那 34 条在内存中已不代表保护，
  除非重新登记；因此「文件有 HUMA 条目」不能再被读成「HUMA 现在受保护」。
- 我差点用错这把尺子：脚本第一版按 `list`/`positions` 读这份**以 `SYMBOL:side` 为键的 dict**，
  得到空集 ⇒ 491 行全被判成「非豁免」，与第 50 轮结论正相反。已改成按键集并加**空集即自报谓词坏了**
  的显式提示（谓词坏掉时报告反而更像结论，这条纪律本轮第 N 次复发）。
- **午夜改名的认知曾写反，本轮更正并登记为 #238（P1 取证缺陷）**。草稿写的是「跨午夜后新时间戳
  仍写进 `system_2026-11-21.log`，日志文件名不随日期翻转」——前半句对（11-21 的明文确实一直写到
  11-22 00:23），后半句**错**：轮转任务每天 **≈00:23** 把前一日 `system_YYYY-MM-DD.log` 压成
  `.log.zip` 并开当天新文件（实测 zip mtime：11-20→00:23:44、11-21→00:23:46、11-22→00:23:47）。
  后果不是「读到空窗」这么简单，而是**任何只扫 `system_*.log` 明文的窗谓词会静默漏掉整段**：
  第 52 轮的 23:59:01→00:30:00 在修复前读出 **0 行**（`_r52_window_validate.txt` 原样保留，不倒写），
  修复后 6620 行（`read1/read2`）。**0 行看起来完全像「这个窗里什么都没发生」，而真因是文件被压缩走了**。
  已把「明文＋zip 一起读、按名字日期 ≥ 窗首日筛、区间交给时间戳谓词、并把 `来源分片` 打进输出」
  写进 `scripts/ops/_verify_r52_window.py`（第 4 条口径）与 `scripts/ops/_r52_health.py`。
  **凡历轮用「只扫明文」谓词得出的窗内计数都要按这个缺陷重估**——受影响最大的是「窗内 0 条 X」型结论，
  它们里有相当一部分其实是「窗跨了 00:23」。
- 轮转的第二个陷阱：zip 内的行**超出其文件名日期**（`system_2026-11-21.log.zip` 里有 11-22 00:23 的行），
  所以日期筛选只能按「名字日期 ≥ 窗首日」取，**不能**按「名字日期 == 窗首日」取，否则窗尾那一段又丢了。
- **#148 第三次实机复现**：`risk_events.jsonl` 与 `notification_log.jsonl` 在 23:58:44 轮转后归零，
  实跑 3.5 min、窗内 46 条 CRITICAL（含 19 条 `EMERGENCY REGIME DETECTED`）之后仍各是 **0 B** ⇒
  生产侧告警投递通道依然不存在，`notifications_enabled` 仍是空头开关。
  （**更正**：这一条的「46 条 / 19 条」是 #238 修复前的中间读数，只覆盖了轮转之后那几分钟；
  定稿口径见 67.6 的 **198 条 CRITICAL / 171 条 regime**，结论方向不变、量级更小。）

### 67.8 队列与须您定

下一步按序（**按 67.6 的实测重排：告警不可达排在文案与级别之前**）：
**#148 生产投递通道**（0 B 送达账本 ×198 条 CRITICAL，是「保护动作发不出去」而非「发得出去但写得不好听」）→
**#232** 并入 #149 做级别/去重（顺带收掉 67.3 末尾那条 `reduce_one` 的 INFO/skipped 混级残留）→
**#231** 日亏熔断文案量纲（判据无误，只修表述）→ **#234** 幽灵平仓终止态 →
#211/#210/#197/#219/#212 读侧 → `patrol_api_failed`（#62，窗内 16 条 ERROR 已再次实盘确认）。

本轮新增登记：**#236**（回归启动后再存盘 ⇒ 背书作废，已固化为纪律，见 67.4）；
**#237** `#230 只覆盖 global_risk 二原语，另有 16 处豁免守卫出口同样没有逐条回执`；
**#238**（P1 取证缺陷，见 67.7）轮转把跨 00:23 的窗切成两半，只扫明文的谓词**静默漏读整段**且伪装成「无事发生」
——修复已进 `_verify_r52_window.py` / `_r52_health.py`，但**历轮「窗内 0 条 X」型结论需按此重估**；
**#239** 选边能力判定缺 β 剥离：67.6 之后接的随机符号基准（同 symbol 同方向同持有时长的随机置换），
才能把 live 期 67.5% 命中率里的「市场抬升」与「选股」分开（策略核心证伪文档 §4 的测量边界）；
**#240** `equity_curve.realized_pnl` **非单调**（26 个自然日出现「笔数未减而金额减」的回拨，
最大 −6.966 USDT（11-05→11-06），另有 1 次整段重置 10-11→10-12）⇒ 该计数器会被事后改写
（#138/#58 的 bill_backfill/重算家族），**不可当日频审计轨迹用**；日频 PnL 序列必须从账本 `trades/trades_archive` 聚合。
它的**末值**仍是有效的独立第二测量（与账本逐位一致，见证伪文档 §2），只是**中间过程**不能作证据链。
清点口径＝**grep 两道正门谓词的实盘调用点**（不按包名猜，与「动单审计从 REST 出口反查」同法）：
`is_protected_symbol(` 14 处 ＋ `is_unowned_risk_order(` 3 处 ＝ **17 处守卫出口**，本轮收口 1 处（`risk/global_risk.py:143`，
它同时护住 `_close_position`/`_reduce_position` 两个原语），**剩 16 处**：
`core/account_manager.py:347`（账户总杠杆超限减仓）、`core/conditional_order_manager.py:431`（条件单交易所侧同步认领）、
`core/conditional_order_manager.py:2024`（心跳补挂止损/止盈）、`core/position_manager.py:1064`（回撤逐档减仓，**列表推导式里的静默排除**）、
`core/trading_session.py:850`（会话排空 close_session/drain）、`execution/order_executor/_signal_handling.py:292`（孤儿持仓止损/止盈循环）、
`orchestration/scheduler/_risk_gate_sync.py:235`（黑名单强制平仓）、`orchestration/scheduler/_signal_pipeline.py:260`（合约风险缩仓 30%）、
`orchestration/scheduler/_task_infra.py:100`（L5 紧急全平 close_all）、`risk/black_swan_protection.py:362`（黑天鹅紧急全平）、
`risk/correlation_risk.py:370`（相关性超限减仓）、`risk/_adaptive_orphan_positions.py:249/:506`（孤儿持仓止损／触发后兜底平仓）、
外加下单出口那三道 `execution/order_executor/_executor.py:1972`、`services/trading_recovery.py:398/:599`（#124 的「决策到提交隔着队列」复问）。
（**草稿曾记 10 处，是清点不全，本轮按上述口径复数后更正**；漏掉的 `position_manager:1064` 形状还不一样——它是「从候选里少一个」，
比「动作被跳过」更难从日志反推。）
**这 16 处并非全静默，缺口要写准**：`kernel/manual_override_scope.py:56-70` 的 `is_protected_symbol(symbol, context)`
在命中时自己会发一条 CRITICAL `[manual-override-scope] {context} 已跳过 {symbol}`，但**按 symbol 300 s 限频**
（`_NOTICE_INTERVAL_SEC=300.0`）⇒ 与 67.1 里 global_risk 同一条 21:1 的对不齐。所以 #237 的缺陷是
**「限频通告 ≠ 逐条回执」**：没有动作名、没有 `VERDICT_PREFIXES` 词汇表、没有绝对数（ratio/sCode），
限频窗内被吞掉的那些次处置在账面上等于没发生过。修法＝先把词汇表与发射器从 `GlobalRiskControl._disposition`
提到共享层（与 `manual_override_scope` 同层的 `kernel/` 模块，`risk/core/orchestration/execution` 都能引而不破架构 0 环门禁），
`global_risk` 改薄封装、既有 15 例单测判据不动，再逐站点叠加回执（限频通告保留，二者分工＝跃迁可见 vs 逐条可审），
不另起口径，工作量比本轮大，建议单独一轮，并逐站点先做可达性取证，避免改死代码。

仍须您定：**③** 「成功」语义表（本轮的封闭词汇表已把 #230 这一格填死，其余站点仍缺）；
**⑤** #216 是否为 `start.py` 破复杂度规则 [C]；**⑦** as-of/`create_time` 统一口径。
KillSwitch 保持您 21:55:09 的 `enabled_by=ops` 解除态（本轮窗内 mtime 未动），我不再自行上膛。

### 67.9 本轮第二条主线：交易策略核心证伪（只读，零生产改动）

命令原文「交易策略核心证伪，自主推进深化」。工具 `scripts/ops/_strategy_core_falsification.py`
（不导入 app 模块 ⇒ 不注册 sink），全档读数 `docs/ops/_strategy_falsification_all.txt`（00:39，exit=0），
裁决文档 **`docs/ops/strategy_core_falsification_2026-11-22.md`**。样本 1614 笔往返（`trades` 209 ＋ `trades_archive` 1405），
去重 0，恒等式 `pnl = gross − fees` 在 ±2% 内 76% 成立，`equity_curve.realized_pnl` 末值与账本逐位一致（+20.655757926282153／209 笔）。

**读数（三条独立可证伪命题）**

| 命题 | 读数 | 判定 |
|---|---|---|
| ① 选边有技能 | 毛/笔 +0.00510，95%CI[−0.01514,+0.02534]，命中率 48.8%，符号 p 0.4107 | **「与随机选边无差异」不能被拒绝** |
| ② 扣全成本后赚钱 | 经济净/笔 −0.01243，CI[−0.03051,+0.00605] | **无法证明赚钱**（点估计为负） |
| ③ 账本净（只扣硬费）为正 | 总毛 +8.24 / 总硬费 12.56 / 总派生 15.97 ⇒ 净 −4.10；成本＝毛边际的 **3.46 倍** | **换手吃掉毛边际** |
| ④ live 期赚钱了 | N=209 账本净 +20.66（CI 不含 0），命中率 67.5%，PF 1.742；经济净 +12.15 但 CI 含 0 | **未证伪也未证实，缺 β 剥离（#239）** |

**未被证伪的部分**：`trend` 分量（n=127，毛与经济净 CI 全正）、出场腿 `live|tp_tp1`（N=61，净 +0.5295/笔，胜率 95.1%）、
`>24h` 桶（成本/毛 0.15）、现货资金费 carry（其 funding 是模型派生、非账单实测，不受本报告影响）。
**已被证伪的功能假设**：`confidence` 不承载方向信息（Pearson r **+0.0028**，三分位**非单调**：低段 CI 全负、中段最好、高段 CI 含 0）
⇒ 以 confidence 加权的仓位/优先级（#13 Enh1、ProfitOptimizer）目前等价于随机加权；
月度面板 07+/08≈0/09−/10+/11− 反复变号 ⇒ **「策略平均赚 X」这类聚合断言无效**。

**后果（按章程优先级）**：证据方向一致指向「限制开仓、降换手、保长持」，
因此 #45/#46/#47 与长线持仓深化计划**继续**，零成交日仍是可接受结果；**不支持**为「收益未证实」而放宽任何保护门。
账本上最明确的两个负项是 `manual_override`（N=3，净 −12.60/笔）与 `sync`（N=44，经济净 CI 全负），
它们把 #71/#111/#231 的归属口径问题从「收益讨论」升级为「资金面首要项」。
新登记 **#240**：`equity_curve.realized_pnl` 非单调（26 天回拨、最大 −6.966、1 次重置）⇒ 末值可作自证、中间轨迹不可作日频审计轨迹。
