# r175 阶段 1（P0 资金安全）：回撤分母统一 + 外部流自动重锚 + 手动仓风险告警

## 0. 授权与边界

- 任务：用户计划「实现行情→策略→资金全自主自适应调度」阶段 1（T1.1/T1.2/T1.3），
  装载/重启已获全权授权，按既有变更/装载规程执行。
- 本批只改资金安全判据，不碰策略参数、不改 `.env`/config、不下单/撤单/划转、
  不碰手动仓（只告警）、不改变暂停/L0/shadow 的当前语义（重启后由既有
  `boot_does_not_restore_pause_286` 决定是否恢复暂停）。
- 开发前按最小停机窗执行 `python stop.py`（09:26，停栈前在途单 0 笔；8080 释放、
  `data/app.lock` 移除）。

## 1. 现场与根因（2026-12-14 09:03，只读日志）

- 引擎 PID 29840（09:02 启动），子账户权益 ~30.665 USDT；`effective_peak=30.616`、
  `engine_peak_equity=55.312`、`OKXQT_SHADOW_MIRROR=off`。
- 09:03:01 启动回撤 96.63% → `_initialize_equity` 把 effective_peak 重置为 30.62；
  09:03:25 `_check_account_risk` 在 `external_pnl_exclusion.enabled=true` 分支仍用
  `engine_peak_equity=55.31` 当分母 → **44.65% 假回撤** → `_handle_max_drawdown`
  自暂停。09:03:34 “Peak equity reset while flat: 55.30 → 30.62” 只改 raw peak，
  没有修正回撤分母。
- 同窗口 `risk_status.json`：`current_drawdown=-0.0016`（effective 口径 0%），
  证明两套峰值口径分叉是唯一矛盾点。
- 用户口径「未暂停」与磁盘 `is_paused=true` 冲突；该暂停是引擎自锁（D6），
  不是运营者动作，重启不会恢复（`PROVENANCE_DROP_BOOT`）。

## 2. 修复

### T1.1 回撤分母统一（`risk/equity_flow_guard.py::compute_drawdown_basis`）

- `_check_account_risk` 不再内联 engine_peak 分母，统一调用
  `self._compute_drawdown_basis(equity, engine_equity)`：
  - 隔离开启：分母 = `effective_peak`（boot 已按 tier2 重置、外部净流出会同步下移），
    引擎权益创新高时 effective 跟随；
  - 隔离关闭：维持原 raw `effective_peak` 口径；
  - `engine_equity<=0` 返回 0（缺数据不得按 100% 回撤强平）；
  - 真实亏损仍如实触发（effective 100 → engine 85 = 15%）。
- `engine_peak_equity` 保留为诊断/审计指标，不再作为处置分母。
- 消费端同步（`services/trading_recovery.py::_get_current_drawdown`）：恢复服务
  原用 `external_pnl_exclusion.engine_peak_equity` 独立重算回撤，09:43 首轮装载
  即以 44.66% 假回撤真实执行 `reduce_positions(50%)/clear_pending_orders/
  close_all_positions`（详见 §5）。分母同样收口到 `effective_peak`；隔离开启且
  引擎权益缺失（<=0）时返回**不可用（None）**，不回退文件 `current_drawdown`
  （boot 首写瞬态该字段为 1.0，会触发 100% 假回撤处置，见 §5 二次装载现场）。
- **第三处消费端（low_equity，三次装载发现）**：`_detect_problems` 的
  `current_equity<=0`（boot 首同步前瞬态）跳过 low_equity 处置，不再据此
  `close_all_positions`；真实低权益（0<eq<门限）仍按原语义触发。

### T1.2 外部流/停机窗峰值自动重锚（`risk/equity_flow_guard.py`）

- **运行时**：`EquityMonitor.set_external_flow_callback` 注册
  `GlobalRiskControl.reanchor_peaks_from_external_flow`；`feed()` 识别充值/提现/
  划转并重锚自身基准后回调。净流出按额下移三峰（floor=当前权益）；净流入把
  effective/engine 抬到当前权益（raw peak 保留历史审计）。
- **防双计**：与 `PeriodBaselineReanchor` 用 `_note_peak_flow/_peak_flow_seen`
  单次标记（30s、0.5%/0.05U 容差）握手；同一笔划转只生效一次。
- **停机窗**：`prepare_boot_reanchor` 在 boot 读取上一进程 `risk_status.engine_equity`
  与退出时持仓事实（`position_state.json`）；仅当“上进程无引擎持仓、当前引擎台账
  可读且为空、权益差 ≥ transfer 阈值”时一次性重锚。任一来源显示有持仓、当前台账
  不可读/非空 ⇒ 放弃（真实亏损不得掩盖）。签字 `peak_repair` 优先，二者不叠加。

### T1.3 手动白名单持仓独立告警（`risk/manual_position_alerts.py`）

- `_check_position_risk` 对 `manual_override` 持仓在原有减仓/全平分支（命中豁免后
  只留 `skipped` 回执）之外，补一条独立通道：
  - 触发：浮亏/保证金 ≥25%，或距强平价 <10%；
  - 动作：`logger.critical` + `AlertManager.send_alert("MANUAL_POSITION_RISK",
    severity="CRITICAL")`，文案明确“豁免自动减仓/平仓，请人工处置（风险自担）”；
  - **不产生任何下单动作**；同一 symbol 300s 限频；无 AlertManager/告警异常不外溢
    到 5s 持仓环。

## 3. 红证 → 绿证

新增 `tests/unit/test_r175_adaptive_phase1.py`（16 项）。首轮修复前 15 项全红：

```text
AttributeError: 'GlobalRiskControl' object has no attribute '_compute_drawdown_basis'
AttributeError: ... '_maybe_reanchor_boot_gap' / 'reanchor_peaks_from_external_flow'
AttributeError: 'EquityMonitor' object has no attribute 'set_external_flow_callback'
AssertionError: set_external_flow_callback 未注册
15 failed
```

修复后：

```text
tests/unit/test_r175_adaptive_phase1.py ............... 15 passed
```

hotfix 追加第 16 项（恢复服务分母）先行红证：

```text
assert 0.4465399283657446 == 0.0 ± 1.0e-09
即 (55.3117-30.6128)/55.3117 —— 与 09:43:35 触发 reduce/close_all 的假回撤一致
```

修复后 **16 passed**。r119 两项旧夹具按 r175 口径更新（保留“10.73% 遗留值
不得触发恢复”的原意：effective_peak 已重置时回撤 0，过 6% 验证门）。

三次装载再追加第 17 项（low_equity=0 瞬态）先行红证：

```text
Left contains one more item: [{'type': 'low_equity', 'severity': 'critical',
  'value': 0.0, 'threshold': 10.0, ...}]
Detected 1 problems: ['low_equity']
```

修复后 **17 passed**（恢复域定向 9 文件 128 passed）。

定向回归（r175 + equity_monitor/external_transfer/r122/r139/r116/r117/r117d/
manual_override/r231/flat_drawdown/max_drawdown/r136/account_basis/r135/
framework_external/adaptive_controller_drawdown/342/r119/r124/r137/r138/r72/r106/
r486/margin_attribution/drawdown_duration/account_risk_blind + 231/52 等）：
首轮 **363 passed，0 failed**；hotfix 后恢复域定向 9 文件 **118 passed，0 failed**
（r175/r41/r132/recovery_safety/237/recovery_cancel_scope/r116/r119/r115）。

期间修复一个**与实现无关的日期炸弹测试**：`test_r116_external_pnl_exclusion.py::
test_tracker_throttles_polls_and_dedupes_across_pages` 的 `boot_ts` 固定为
2026-12-05，而台账按墙钟保留 8 天，12-14 起成交被裁掉 → 永久红。改为
`boot = time.time() - 3600`，恢复原语义。

## 4. 门禁

- 复杂度（第三处 hotfix 后重跑，`_regression_20261214_r175_complexity3.out`）：
  exit 1（已知红）。`[A]` 总 LOC 264597→270688（+6091，全部为既有未提交批次累计）；
  `[B] global_risk.py 2265→2516`、`[B] equity_monitor.py 1184→1223`、
  `[B] external_flow.py 247→658`、`[B] trading_recovery.py 799→876`
  （两次分母/瞬态修复累计 +77 行）、`[C] _check_account_risk 255→270`（较 r174
  的 275 缩小 5 行）。违规条目集合逐条归一化 diff 前后一致：**63/63（含 [A]
  汇总行计 64/64），新增 0、消失 0**（仅 `[A]` 总量与 `[B] trading_recovery`
  行数两项数值随 hotfix 更新）。
- 架构：`architecture_metrics.py` **PASS**（包 21、环 1，基线环 1）。
- 完整回归数字与装载验收见 §5/§6。

## 5. 装载验收（09:43 首轮）与同批 hotfix

- 09:43:10 `python start.py` 装载成功：watchdog 22140 → `.venv\Scripts\python.exe`
  转壳 22948 → 实际引擎 27224（`data/app.lock`、`heartbeat.json.pid`、日志
  `pid=` 均为 27224；父子链 `22140→22948→27224` 核实，**不是 watchdog 重启**，
  22948 只是 venv exe 转壳）。Dashboard 22224，8080 可访问；boot fingerprint
  commit `0bd0198`、dirty=9、config_dirty=[]、`OKXQT_SHADOW_MIRROR=off`。
- 启动即证 T1.1/T1.2 接线：
  - `09:43:23 [r175] EquityMonitor external-flow callback registered`；
  - `09:43:25 [r175] 停机窗重锚待执行：上进程引擎权益 30.6748，退出时无引擎持仓`
    （权益差 <5%，首 tick 校验后不位移，符合阈值语义）；
  - `risk_status.json`（writer pid 27224）：`current_equity=30.6128`、
    `effective_peak=30.6128`、`current_drawdown=0.0`、
    `drawdown_basis.engine_denominator='effective_peak'`、`is_paused=False`、
    `pause_reason=None`、tiers 全 false。**44.65% 假回撤自暂停未复现。**
  - `engine_peak_equity` 仍 55.3117：属诊断遗留，不再参与回撤；本批无清理通道，
    仅作残余登记。
- **验收发现第二处 D6 消费端（同批 hotfix）**：09:43:35–41
  `TradingRecoveryService._get_current_drawdown` 仍以
  `external_pnl_exclusion.engine_peak_equity=55.31` 为分母 → 44.66%，恢复服务
  在 boot 同拍真实执行 `reduce_positions(50%)` → `clear_pending_orders` →
  `close_all_positions`（本次无引擎持仓，`No positions to reduce/close`，零下单）。
  风险：若 boot 时有引擎持仓，会被假回撤 50% 市价减仓/全平；监控环每 60s 一拍，
  1h 冷却后循环。修复：分母统一为 `effective_peak`；`engine_equity<=0` 返回 None
  （见下条）；`test_r175_adaptive_phase1.py` 扩到 16 项（假回撤≈0、真实 15%、
  缺权益不按 100%），r119 两项旧夹具按新口径更新（保留“10.73% 遗留值不得触发
  恢复”原意）。
- **二次装载（09:56）再发现 boot 首写瞬态**：`_initialize_equity` 首次导出时
  `current_equity=0.0`、`current_drawdown=1.0`（账户 30s 同步尚未完成；API 延迟
  告警 10s）。恢复服务 60s 检测拍若读到“引擎权益缺失 → 回退 current_drawdown”，
  会把 100% 假回撤升级成真实减仓/全平。修复改为**不可用语义**：隔离开启且
  `engine_equity<=0` ⇒ `_get_current_drawdown` 返回 None（`_detect_problems`
  跳过回撤项；`_verify_recovery` 记 FAILED 但零动作）。该分支先红（返回 1.0）后绿
  （None）；恢复域定向 62 passed。为防该 60s 窗口在读旧代码时触发处置，二次装载
  在检测拍前主动停栈，third 回归后重新装载。
- hotfix 后全量回归 / 复杂度 / 架构与二次装载、交易所探针见 §6。

## 6. 二次/三次装载验收（hotfix 后）与残余风险

### 6.1 三次装载（10:21，第三处消费端 hotfix 前）发现 low_equity=0 瞬态

- 10:21:03 `python start.py`：watchdog 31200（父 12700，独立）、venv 转壳
  30028 → 实际引擎 34220（父子链 30028→34220 核实；`data/app.lock`、
  `heartbeat.json.pid`、日志 `pid=` 均为 34220）；Dashboard 32868，8080 可访问；
  boot fingerprint commit `0bd0198`、dirty=11、config_dirty=[]、shadow off。
- `[r175]` 两行接线在案（10:21:10 callback registered；10:21:14 停机窗重锚待执行：
  上进程引擎权益 30.6795、退出时无引擎持仓，差 0.2%<5% 不位移）。
- `risk_status.json`（writer 34220）：`current_equity=30.7322`、
  `effective_peak=30.7598`、`current_drawdown=0.0897%≈0`、`is_paused=False`、
  `drawdown_basis.engine_denominator='effective_peak'`。44.65% 假回撤未复现。
- **验收发现第三处 D6 同族消费端**：10:21:25.99 `_detect_problems` 报
  `['no_trade_activity','low_equity']`，low_equity 的 `value=0.00` 来自 boot
  首同步瞬态（`risk_status.current_equity` 尚未由账户同步写入）；10:21:28
  恢复批次实际执行 `clear_pending_orders`（0 单）→ `close_all_positions`。
  本次引擎台账为空（`position_state.positions={}`）、XRP 不在台账被 #527
  跳过 ⇒ 0 仓被平、零下单；但若 boot 时引擎有台账仓，会被 boot 即市价全平。
  修复：`equity<=0` 视为“权益未可信”（#486 同族）跳过低权益处置；真实低权益
  （0<eq<门限）仍触发。第 17 项测试先红（`Detected 1 problems: ['low_equity']`
  on 0.0）后绿（17 passed）；恢复域定向 9 文件 128 passed（见 §3/§4 更新）。
- **XRP 处置核验（never_touch 未被破坏）**：09:45:31 engine `grid` 开空
  7 张 @0.7852（trade_journal 在案）；10:21:53 既有 `profit_lock` 以
  `reduceOnly` 市价单平仓（先部分 1 张，再 6 张于 10:22:00 全平，
  PnL −0.0342），属盈利保护既有路径，非手动仓；SUI 手动卖限价全程未触碰。
- 交易所只读探针 10:22:56（exit 0）：总权益 30.7134、持仓 0、挂单 0；
  `equity_bridge` 残差 −0.0185（XRP 平仓 PnL/手续费落在窗口起点前）。
- 结论：第三次装载证明前两处修复生效、假回撤未复现；同时暴露并修复
  low_equity=0 第三处消费者。**第四次数装载验收与最终全量回归数字见 6.2。**

### 6.2 四次装载验收（low_equity hotfix 后，已提交 `06c74a9`）

- 10:39:03 `python start.py`；boot fingerprint（`data/boot_fingerprint.json`）：
  commit `06c74a9`、`tree_clean=true`、`dirty_count=0`、`config_dirty=[]`、
  python 3.12.4；venv 转壳 1764 → 实际引擎 12160（`data/app.lock`、
  `heartbeat.json.pid`、日志 `pid=` 一致；父子链 1764→12160）；Dashboard 35472，
  8080 可访问；`OKXQT_SHADOW_MIRROR=off`、`kill_switch_state.json.enabled=false`。
- 10:39:15 `[r175] EquityMonitor external-flow callback registered`；
  10:39:18 停机窗重锚待执行（上进程引擎权益 30.7320、退出无引擎持仓，
  差 0.18%<5% 不位移）。
- **hotfix 生效证据**：10:39:34 `[r175] 权益 0.00 属首同步瞬态（未可信），
  跳过低权益处置`；本拍仅 `no_trade_activity: 54 minutes` →
  check_strategy_status / reset_signal_generation / clear_pending_orders
  （Cleared 0），**无 `close_all_positions`、无 reduce、无下单、无暂停**。
- `risk_status.json` 同步后（10:41）：`current_equity=30.7866`、
  `effective_peak=30.7866`、`current_drawdown=0.0`、
  `engine_denominator='effective_peak'`、`is_paused=False`、`pause_reason=None`；
  `engine_peak_equity=55.3117` 仍为诊断遗留（不参与处置）。
- 只读探针 10:41:50（exit 0）：总权益 30.7849、持仓 0、挂单 0、
  `unexplained_residual=-0.0017`；SUI 手动单不存在于挂单（未触碰）。
- **四次全量回归（17 项后、停机窗内）**：**10 failed, 8921 passed / 792.65s**；
  4 条与 `_r146_base_known_reds.txt` 逐条一致，6 条为 r49 取证面“证据已暂存
  未提交”窗口连带红；提交 `06c74a9` 后复跑 r49+r175 **45 passed**（28+17），
  取证面闭合、无新增可归因红。复杂度 exit 1 已知红（条目集不变，仅
  `[A]` 270688 与 `[B] trading_recovery 876` 数值更新）；架构 **PASS**
  （包 21、环 1）。
- 结论：T1.1（含三处消费端）、T1.2、T1.3 全部生效；四次装载零假处置、
  零下单、无暂停。阶段 1 收口。

### 6.3 残余风险

1. `effective_peak` 仍是 raw-account 概念在 boot 被 tier2 重置一次；若 DB 峰值与
   权益差 <15%，且上进程有仓（不满足停机窗资格），外部划转只能靠运行时的
   EquityMonitor/账单通道修正，首 tick 可能短暂按旧峰值计算（有启动回放宽限兜底）。
2. 停机窗重锚依赖 `risk_status.json.engine_equity` 与 `position_state.json` 的
   退出快照；两文件缺一或不可读则放弃（保守失败，需人工 `peak_repair`）。
   三次装载现场发现 `position_state` 空但交易所仍有 XRP grid 仓（journal 在案、
   台账未记）——重锚资格判据依赖台账，若“台账缺失+真实亏损”叠加且权益差
   达 5% 阈值，可能被误判为外部流；需在后续批次补“journal/交易所双源交叉”
   或将 grid 仓纳入台账。
3. 手动仓告警只到 AlertManager；当前配置若无 provider，仍只有日志（`No alert
   providers configured` 是既有事实，不在本批扩渠道）。
4. 双通道去重为 30s 窗口 + 0.5%/0.05U 容差；若两通道对同一笔划转给出差异更大的
   金额（例如启发式把 PnL 混入），仍可能各生效一次（floor 保护下最多压到权益）。
5. `no_trade_activity`（默认 30 分钟无成交）在每次静默期后启动即触发
   `clear_pending_orders`（本次 0 单）——既有语义未改；阶段 3/4 评估参与率时
   需复核该动作对“刚启动待成交挂单”的影响。
