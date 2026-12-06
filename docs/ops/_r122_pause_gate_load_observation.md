# r122 #511/#512 装载与观察（2026-12-07 00:23:23 boot，含并行 #510 上线与 #513 更正）

状态：**#511、#512 已装载**（boot commit `6dd6236`⊇`a5779c0`），15 分钟观察窗（30×30s）判据通过。
本文件全部数值为现场只读取证，未改任何阈值／资金／委托。

## 1. 本轮改了什么（已提交）

| 项 | 提交 | 内容 | 测试/红证 |
|---|---|---|---|
| #511 暂停门覆盖信号主链 | `a5779c0`（23:23:33） | `services/signal_processor.py::_run_risk_check` 在 adjudicator/gate 主链之前加 `global_risk.can_trade()` 门：暂停/未初始化时**开仓**信号一律拒绝（平仓放行；`_global_risk` 未注入保持原行为；异常 fail-open 降级原链）。落死信 `trading_paused:global_risk:<reason>`，layer=`risk_gate` | `tests/unit/test_r122_pause_open_gate_511.py` 6 用例；红证 `docs/ops/_r122_pause_open_gate_511_red_proof.txt`：worktree `_r122red`@718d144 **2F/4P**（paused 仍放行、主链从不问 can_trade）→ 主树 **6P** |
| #512 stack_supervisor 认相对路径 watchdog | `6dd6236`（23:23:42） | `scripts/ops/stack_supervisor.ps1`：`$wd.Count -eq 0` 且本项目 heartbeat ≤120s 新鲜时，接受任意 `watchdog.py` 进程为 fallback（消除每 5 分钟重复拉起） | PARSE_OK；ASCII-only |
| 复杂度基线 | 随 `a5779c0` | scoped 手工补丁 `scripts/complexity_baseline.json`：total_loc 263417→263436、signal_processor 2321→2340（含并行 r118/r121 WIP 已落盘增量；未跑 `--update`） | complexity_freeze PASS（548 文件／LOC 263436） |

生产现场（#511 的被告）：12-05 22:37:40 暂停（drawdown 27.71% 紧急熔断）→ 22:38:55 日志
`Signal allowed` → 22:39:24 成交。改前主链只问 adjudicator/gate，`can_trade()` 只存在于三条
legacy 降级分支。

## 2. 装载正证（#511 随并行会话 00:23:23 引擎重启装载）

- 重启链：00:22:4x 引擎被并行会话 kill → watchdog `00:23:20 Restarting trading system (attempt 2/10)`
  → `00:23:23 Trading system started, PID=4276`（venv stub）→ base-python worker **pid 28508**。
- `data/boot_fingerprint.json`：`recorded_at=2026-12-07T00:23:27`、`commit=6dd6236`、`pid=28508`、
  `tree_digest=sha256:76ce7188d621821438d3b558ed19962d`、`dirty_count=325`、
  `config_dirty=['config.yaml']`、dirty_py 含并行 #510 文件（`risk/global_risk.py`、
  `kernel/external_flow.py`、`core/account_manager.py`、`core/conditional_order_manager.py`、
  `configs/settings.py` 等）。
- `git merge-base --is-ancestor a5779c0 6dd6236` ⇒ **true**；`signal_processor.py` 不在 dirty_py
  （已提交）⇒ 实盘装载字节＝HEAD blob＝我的修复。
- 被测树＝被装载树：终轮回归（§3）的变异守卫窗口 00:04:51→00:24 覆盖 00:23:23 boot 时刻，
  guard CLEAN（零 .py/基线保存；boot 不写 .py）⇒ 回归所测字节与 boot 装载字节一致。

## 3. 回归证据

| 运行 | 起点/commit | 结果 | 判读 |
|---|---|---|---|
| 并行会话复核跑 | 23:34:43 / `6dd6236` | 8350P/4F，guard CLEAN（`docs/ops/_regression_20261206_2334_chunked_final.txt`） | 4 红中 3 条为并行 WIP 自身问题（r486 宽限、test_28 实盘条件单污染、learning）——随后 23:57–23:59 修复 |
| 本会话跑 #1（**作废**） | 23:37:20 / `6dd6236` | 8374P/3F/1E，guard **rc=1 MUTATED**（`_regression_20261206_233720_chunked_final.txt`） | 并行 23:57:08 保存 `global_risk.py` 落在窗口内 ⇒ 不可作门禁用；另含 pid 复用假红（见 §6） |
| 本会话跑 #3（**门禁跑**） | 00:04:51 / `6dd6236` | **8376P/1F/0E，guard CLEAN**（`docs/ops/_regression_20261207_000450_chunked_final.txt`） | 唯一红＝**#498**（`test_r85_killswitch_disk_proof_375::test_only_the_kill_switch_class_writes_the_state_file`，qbot 第二写点，P2 未签，既有） |
| 并行会话复核跑 #3（跨 boot 后） | 00:24:20 / `6dd6236` | **8353P/1F/0E，guard CLEAN**（`docs/ops/_regression_20261207_0024_chunked_final.txt`） | 唯一红同为 **#498**；与被测树／boot 树均一致，作本会话门禁跑的正交佐证 |
| 本会话跑 #2 | — | 未启动（等树静止） | — |

定向门（树静止后、boot 前）：`risk/global_risk.py`、`kernel/external_flow.py`、
`core/account_manager.py`、`core/conditional_order_manager.py`、`configs/settings.py` 全部
py_compile 通过；并行 18 用例＋我的 6 用例 **24 passed**（2.67s）。

## 4. Boot 后健康与预期 CRITICAL 分类（00:23:27–00:40）

| 事件 | 判读 |
|---|---|
| `#368 engine 装载的是脏工作树 commit=6dd6236 dirty=325` | **预期**（WIP 装载指纹警告） |
| `Startup drawdown 32.76% >= tier2 15% (peak=909.50) → Effective peak reset to current equity`（00:23:35） | **预期**：account_history 陈旧峰值 909.50 的 death-spiral 保护；EquityMonitor peak=611.49，PositionManager peak=611.56 |
| `#486 权益未可信（611.54 是 config 种子）本 tick 跳过回撤/亏损处置`（00:23:35） | **预期**（首 tick 等真实同步） |
| `trading_recovery 00:23:51 detected ['drawdown_exceeded','no_trade_activity','low_equity']` → `reset_drawdown` + `reduce_positions`（**BTC 白名单跳过**）+ `reset_strategy_states` | 一次执行；其后每分钟 `no_trade_activity` 探测均被 **cooldown 拦截**（0.2–0.3h < 1h）⇒ #506 冷却仍在生效 |
| `[manual-override-scope] 全局风控减仓/平仓 已跳过 BTC-USDT-SWAP`（CRITICAL，窗内 3 次） | **预期**：手动白名单保护（#117 系） |
| `#129 liveness 15 个 symbol 摘除保护`（00:25:35，窗口前） | **预期**（经交易所确认无持仓） |
| `EMERGENCY REGIME extreme_volatility -> SCALPING ONLY`（00:24:08） | 行情状态告警（BTC 极端波动），无处置动作 |

## 5. 交易所侧与持仓对账（00:26:07 只读探针）

- `totalEq=611.0143`；`BTC-USDT-SWAP long 0.02 @46549.2`（upl +0.0458、margin 1.86、liq 37405）。
  **注意**：与 23:15 快照（0.02 @45919）不同——23:48:57–23:49:11 有**外部手动重进/重挂**：
  avgPx 45919→46549.2，条件单由 SL 44653.6 + TP 48865.7/50333.6 换为
  **SL 45289.4×0.02（23:49:11）、TP 48920.2×0.01（23:49:11）、TP 47971.8×0.01（23:48:57）**，
  3 条全部 `state=live`、`ordType=conditional`、`reduceOnly=true`。引擎未参与（见下）。
- 普通挂单 0；`trading.db order_attempts` 自 23:00 只有 REGIME_SWITCH 与 signal_rejected
  （ETH stress_gate、XRP grid regime），**无引擎成交/下单**；`orders.db` 23:00 后 0 条。
- 结论：该 BTC 仓为手动白名单仓，引擎侧正确未撤/未改/未补（#190 跳过回执）。

## 6. 15 分钟观察窗（00:26:20–00:41:18，30×30s）

判据（全部通过）：
- `paused`：**30/30 = False**；`kill_switch.enabled=False`（全程）；`tier_triggered` 全 False。
- 心跳 pid 单值 **28508**（hb_age 8.7–9.0s）；risk_status age 4–19s（周期内正常）。
- `engine_equity` 611.48116–611.48661（极差 0.0055 ≈ **0.0009%**）；`engine_peak_equity`
  611.4822–611.4866（只随新高上抬）；`current_drawdown` 最大 3.8e-5。
- 零 EMERGENCY 动作／零强平／零暂停／零 tier／零减仓执行；recovery 仅 boot 一次执行，
  其后探测全部 cooldown 拦截。
- 窗内 ERROR/CRITICAL 族（逐条分类，共 21 条）：
  - 13× `TimeoutError`（position_manager `_check_account_risk`/`_sync_positions`、
    order_synchronizer `_perform_reconciliation`/`_full_sync_orders`、account_manager
    `_update_pending_orders`）＝**#397 族外部 REST 延迟**，无状态变化；
  - 2× `scalping TP/SL validation failed（SL too close to entry）`＝信号被安全拒绝；
  - 3× 白名单减仓跳过 CRITICAL（§4）；3× 其它（含 EMA 类）。
  - 采样器关键词计数（EMERGENCY=4/liquidation=7/maxdd=7/paused=9 等）是宽正则的假阳性：
    逐条回读后实际命中均为 `AlertRegistry … (EMERGENCY: 0, CRITICAL: 0…)`、“reduceOnly”、
    “4-tier”、“0 paused” 等文本；**以本节逐条分类为准**（采样器 `docs/ops/_r122_pause_gate_window_samples.jsonl`）。
- **#511 行为刺激缺席**（如实记录）：窗内未出现暂停态，故“暂停时开仓被拒”只有单测红绿证＋
  装载正证，没有实盘行为证据（与 r119 #507 同口径）。

## 7. 并行会话 #510（提现回放）与本轮交叉

- 并行会话 23:26–23:57 代码级实现 #510：`ExternalTransferTracker` 水位落盘
  （`data/external_flow_state.json`，已现场生成，`last_bill_ts` 水位在册）、净流出按额下移
  三峰值（floor 到当前权益）、boot 90s 划转回放宽限（`_defer_drawdown_actions`）。
  `config.yaml` 已含 `risk.external_flow.state_path/boot_grace_seconds=90`、
  `adaptive_tp_sl.min_tp_cost_mult=3.0`。其 18 用例与我的 6 用例全绿。
- 该 WIP **未提交**，随 23:36 与 00:23:23 两次 boot 实盘运行；本次装载未改其字节。
- 窗内无 `[r122]` 宽限/回放日志 ⇒ 首次轮询即就绪（无新划转账单需回放），符合设计。
- **#513 更正**：23:02:26/23:04:54 两次“静默 exit_code=1”＝并行会话自己的 engine-only
  受控重启（其 `docs/ops/_r121_tpsl_deepening.md` §6 明述），**不是外部杀手**；登记撤回。
- 新登记候选 **#514（P3，环境 flake）**：`tests/conftest.py` 告警投递账本 teardown 按
  `pid == 本测试进程` 归因，Windows pid 复用（死进程 23072 的旧行留在 tail-400 窗口）会把
  历史行判成本测试所写（本会话 23:37 跑 c11 `test_process_scope` 1 error 实证）。修法：
  归因加时间窗（行 `ts` ≥ 测试开始时间）。

## 8. 边界与未做项

- 未改阈值／资金／杠杆；未撤改任何非 okxqt 委托；未手补保护单；未碰并行 r118/r121/r122 WIP
  字节；未做 `data/trading.db` 历史污染两笔 +9.64 手术（须签字）；未执行扩容（须 A/B/C 签字）。
- #498 仍为唯一常驻红（P2 未签）；#509（P3 环境 flake）本次未复现；#514 为本次新证据。
- 证据：回归终跑 `docs/ops/_regression_20261207_000450_chunked_final.txt`（含 c16 唯一红）、
  作废跑 `docs/ops/_regression_20261206_233720_chunked_final.txt`（guard MUTATED）、跨会话跑
  `docs/ops/_regression_20261206_2334_chunked_final.txt` 与
  `docs/ops/_regression_20261207_0024_chunked_final.txt`（8353P/1F CLEAN 正交佐证）、红证
  `docs/ops/_r122_pause_open_gate_511_red_proof.txt`、窗采样
  `docs/ops/_r122_pause_gate_window_samples.jsonl`、boot 指纹 `data/boot_fingerprint.json`。
