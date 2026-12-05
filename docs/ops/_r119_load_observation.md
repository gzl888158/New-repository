# r119 装载与 35 分钟观察窗（2026-12-06 07:14–07:52）

装载提交：`284ba83`（含修复 `f19e02d`／夹具 `c5ff2e9`／留痕 `28287bd`）。运营者 2026-12-06 签字：L0 解除＋重启装载＋35 分钟观察窗。

## 1. 装载链

- 备份：`scripts/ops/backup_state.py --label pre_restart_r119` → `backup/pre_restart_r119_20261206_071346`；trading.db / orders.db integrity=ok，52 个 JSON。
- 停栈：`stop.py` [0/4] 在途 0 笔（落 `data/stop_inflight.json`），6 个栈 PID 全退（watchdog/main.py/dashboard_api，无第三方混入），8080 释放。
- 轮转：`rotate_contaminated_ledgers.py` → `SUMMARY: ok rotated=2`（`data/archive/ledger_pre_rotate_20261206_071401`），装载后 `risk_events.jsonl` 每一行可唯一归因新构建。
- 启动：`start.py` 回显 `Git 提交: 284ba83`；boot 07:14:11，engine pid 29472（watchdog 13016 / dashboard 23072），11 s 完成。
- 指纹：commit=284ba83 tree_digest=sha256:ed50fb3f5c8b5feae77a8d2c5f5d25db dirty=60 config_dirty=['config.yaml']——dirty 全部为未提交的 r118 WIP，本轮未碰。
- 装载正证：`git merge-base --is-ancestor f19e02d 284ba83` = true。

## 2. L0 与暂停

- boot 07:14:15 `KillSwitch restored as ENABLED from disk (fail-closed)`（按磁盘状态，符合预期）。
- 07:15:37 经令牌通道解除：rid `r119_l0_release_6d8f19af`，`data/control_audit.jsonl` 结果 `applied:proof_verified`；`kill_switch_state.json` enabled=false；history 无 post-boot enable 行。
- EXTREME rapid_drawdown 暂停按 #286 不跨 boot：`risk_status.provenance` 记 `boot_does_not_restore_pause_286`，disk_value true／2026-12-05T23:28:35 被丢弃 ⇒ paused=False。

## 3. 观察判据（70×30s，07:16:12–07:50:42，最大采样间隔 30.0 s）

| 判据 | 结果 |
|---|---|
| paused 全 False | 70/70 False，pause_reason 全空 |
| 零 L0／暂停／EMERGENCY | kill switch 70/70 False；窗口内 enable_kill_switch / EXTREME Circuit breaker / force liquidation / reduce_all_positions / equity_monitor_emergency / risk_l3 计数均为 0 |
| 冷却后 recovery ≤1 次/h | 仅 1 次执行（07:14:37）；此后 4 次尝试全部被 cooldown 拦下 |
| engine_equity 稳定 | 788.6668–788.6772（极差 0.0104 USDT）；engine_peak 789.673124 恒定 |
| 存活 | hb pid 单值 29472，无崩溃/重启 |

## 4. 窗口事件

- 成交：engine 1 笔——ETH-USDT-SWAP ema_trend long 0.004 @1327.58（margin 1.06，07:16:39 开→07:48:01 平，pnl +0.0149；交易所侧成交后 ghost bill 回填 pnl=0.0176）。外部（#497）新增 1 笔，累计 +0.0149。持仓 0→1→0，窗口末空仓。
- 恢复：#506 修复生效的活体证据——`_verify_recovery` 读到回撤 0.13%（引擎口径 engine_peak/engine_equity），< 6% 门限通过；旧口径 risk_status 写侧仍是 10.73%（effective_peak 883.48）。cooldown 自适应从 15 min（boot 时 idle 550 min）切到 1 h（07:16:39 成交后 idle=0），07:15:38／07:16:38／07:47:38／07:48:38 均 `Recovery cooldown active`。
- 闸门：1 次巡逻超时关闸 07:26:05→07:26:27（22 s，patrol_api_failed，基线噪声）。
- ERROR 26 行（全部已知族）：TimeoutError 9（代理尾延迟 #62 族）、scalping TP/SL 过近 13、patrol 20 s 超时 2＋告警 1、其他 1；无新失败类。
- CRITICAL 33 行按源分族（设计内噪声）：#129 豁免发布 `manual_override_liveness:144` ×16、白名单 guard 收据 `manual_override_scope:75`×6＋`_override_liveness:64`×3、#486 权益种子 ×1、解除回执 ×1、告警桥 ×1。

## 5. 口径缺口（窗口发现，未修，归 #504/#505 同族）

07:40:59–07:42:30 `Capital utilization reconciliation failed: account used=197.95, strategy ledger=1.06`——跟单外部保证金（连同 pending margin=1920.9）混入账户 used 口径，`capital_utilization_state` 一度写 total_used=197.95／utilization 25.1%／status=reconciliation_failed；07:43:06 账户 margin 回 1.06 自愈。处置方向正确（拒绝对账、未把外部保证金计入资金计划，fail-closed），但“账户 used 含外部保证金”的对账口径缺口仍在。

## 6. 诚实边界

- #507 OR 判据本窗无决定性活体刺激：外部（跟单）ETH 保证金峰值 197.95 ≈ 权益 25.1%，低于 concentration 0.5 门限；22:33 那种“交易所按 instId 聚合被整本署名 ⇒ 100%”的刺激缺席 ⇒ 本窗只能证明“未回归误武装”，不能当 OR 判据的活体证明。判据证据 = 单测 8 项（红证 8/8→23/23 绿）＋装载正证。
- writer 仍写 `current_drawdown=10.73%`（effective_peak 883.48 分母）——#502 候选；recovery 已不消费它，但 risk_l3 12% 门等其余消费者仍在旧口径。
- 成交记录 `exit_reason='recovered_close'` 系 ghost bill 回填路径写入（与 #58 族 `manual` 同类的字段口径dirt），不是 recovery 服务又执行了减仓；窗口内 `Starting trading recovery process` 计数 = 1。

## 7. 证据

- `docs/ops/_r119_observe_20261206.tsv`（70 样本原始）
- 本文件
