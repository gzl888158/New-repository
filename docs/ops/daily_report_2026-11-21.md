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
