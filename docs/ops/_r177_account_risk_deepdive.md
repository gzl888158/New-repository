# r177 深化：账户级监控——回撤/日亏判定与 EXTREME 熔断触发条件（含重大发现）

日期：2026-12-14 18:15　｜　阶段：2 第二子项 Phase 1 窗内深化（纯只读）
　｜　范围：`risk/global_risk.py`（`_check_account_risk` / `CircuitBreakers`）、
`risk/equity_flow_guard.py`、`core/equity_monitor.py`、`core/risk_gate.py`（L5）、
`orchestration/scheduler/_monitoring.py`（kill switch 联动）、根 `config.yaml` 实值。
　｜　证据：`docs/ops/_r177_account_risk_deepdive.out`（本批入库）。

**摘要**：机制侧全链已梳理（§二–§五）；实况核对发现**重大异常**——
`GlobalRiskControl._monitor_loop` 疑似自 **12:09:45 前后静默死亡**，
`data/risk_status.json` 与 `data/equity_ledger.json` 停更于 **12:08:35.9**（已 6 小时），
账户级阶梯/最大回撤/日时周亏/EXTREME 熔断（GlobalRisk 侧）自彼时起未再执行；
下游安全层（EquityMonitor、scheduler RealTimeRiskMonitor、risk_gate L1–L5、
kill switch 自动触发、交易所条件单）均仍正常。证据链与根因推定见 §七。
**未做任何运行态改动；是否提前重启由用户拍板（§八）。**

---

## 一、监控主循环执行结构（`_monitor_loop`，L534–598）

每轮（≈5s）顺序：

| # | 步骤 | 兜底 | 说明 |
|---|---|---|---|
| 0 | `_initialize_equity` 重试（未初始化时，30s 节流） | try/except → ERROR | 失败只记日志 |
| 1 | `_external_trade_tracker.maybe_poll`（#497 框架外台账，20s 节流） | try/except → ERROR | |
| 2 | `_check_account_risk()`（回撤/日时周亏/阶梯，见 §二/§三） | try/except → `Error in _check_account_risk` | |
| 3 | `_check_position_risk()`（逐仓风险/手动仓 D5 告警） | try/except | |
| 4 | `_check_consecutive_losses()`（4h 窗连亏） | try/except | |
| 5 | `_check_circuit_breakers()`（EXTREME 四族，见 §五） | try/except | |
| 6 | `wait_for(to_thread(_check_manual_controls), 5s)`（#366 磁盘指令通道） | **无兜底** | TimeoutError/线程内异常 → 杀死整条循环 |
| 7 | `wait_for(to_thread(_check_alert_intervention), 5s)`（告警→动作闭环） | **无兜底** | 同上 |
| 8 | `wait_for(to_thread(_export_risk_status), 5s)`（risk_status/equity_ledger 双写） | **无兜底** | 同上 |
| 9 | `sleep(5)` | — | |

- `self._file_io_timeout = 5.0`（L236）。步骤 6–8 的 TimeoutError 未捕获时，异常被
  `self._monitor_task` 持有（L425），任务终止且**不打印任何日志**（引用不释放，
  连 "Task exception was never retrieved" 都要等进程退出才会出现）。
- `start()`（L396–425）幂等 guard 是 `not task.done()`——任务死亡即 `done()==True`，
  但除 boot 外无任何监督者再调 `start()` ⇒ **死亡后直到进程重启都不会复活**。
- 结构性缺口：注释写「每个检查独立兜底」（L535），实际只有步骤 0–5 有兜底，6–8 裸奔。

## 二、回撤判定（`_check_account_risk`，L1085–1354）

### 2.1 分母与权益口径（r175/T1.1 后的最终态）

- 回撤公式（`equity_flow_guard.compute_drawdown_basis`，L44–71）：
  `drawdown = (effective_peak − engine_equity) / effective_peak`。
  - **effective_peak**：boot 经 tier2 死亡螺旋保护重置后的有效峰值（L1254–1256，
    权益新高时跟随）；r122 外部**净流出**会同步下移——即"同一把尺子"，不再拿
    旧账户规模（`peak_equity=909.50` 历史值 / `engine_peak=55.31` 诊断值）当分母。
  - **engine_equity** = AccountManager 权益 − 圈存跟单权益 − 框架外已实现 −
    框架外未实现（#231/#497/#500/#503 口径，L1154–1220）。
  - fail-safe：`engine_equity<=0` 返回 0（L59–61，不把"读数缺失"当"亏光"）。
- 抑制条件：#486 权益基准未经账户确认（config 种子）→ 本 tick 跳过
  （L1107–1115）；`equity<=0` → 破产保护分支（L1116–1136）；
  r122 启动划转宽限（`external_flow.boot_grace_seconds=90`）内暂缓回撤处置
  （`_defer_drawdown_actions`，L1265）。

### 2.2 阶梯与阈值（实值）

| 档位 | 回撤阈值 | 动作 | 恢复阈值 | 冷却 |
|---|---|---|---|---|
| tier1 | ≥10% | 全仓减 20% | <8% | 恢复后 1800s（单标的 300s） |
| tier2 | ≥15% | 全仓减 40% | <12% | 同上 |
| tier3 | ≥20% | 全仓减 60% | <17% | 同上 |
| max_drawdown | ≥10%（config `trading.max_drawdown=0.1`） | **全平 + 暂停**（`_handle_max_drawdown`） | 人工 reset_pause / 授权解除 | — |
| emergency | ≥20%（=2×max_drawdown，L1324） | **强制全平 + 暂停**（`Emergency drawdown protection`） | 人工解除 | — |

- 阶梯是 elif 链，一 tick 只升一档；`_is_paused` 时跳过阶梯。
- 注：L216 注释「阶梯4 回撤≥25%」是旧配置文案漂移——按现 config，10% 即触发
  max_drawdown 全平（阶梯减仓与全平同 tick 先后执行：先减仓、后全平）。
- 暂停后**风险类暂停不自动恢复**（r137/E2 谓词，L1963–1967 只允许 minor/major
  熔断自身暂停自动恢复），回撤类必须运营者 `reset_pause`/`global_resume`。

## 三、日/时/周亏判定（L1244–1249、L1326–1338）

- `_roll_period_baselines`（L1542）按自然日 / 整点 / ISO 周翻篇重建
  `daily/hourly/weekly_start_equity`，并解除**对应周期**的损失暂停；
  外部划转（充值/提现）经 `PeriodBaselineReanchor`（阈值 `transfer_detect_pct=5%`）
  平移基线，避免划转误触发。
- `daily_loss_ratio = daily_pnl / daily_start_equity`（同理 hourly/weekly）。
- 实值阈值：**日 −2% → 全平+暂停；时 −0.7% → 暂停；周 −5% → 暂停**
  （config `daily_max_loss=0.02 / hourly_max_loss=0.007 / weekly_max_loss=0.05`）。
  三者均为资金级硬约束：**禁止 60s 自动复活**，须人工 reset 或进入下一周期。
- 连亏：`_check_consecutive_losses` 4h 窗内 ≥3 笔（`max_consecutive_losses=3`）
  → 暂停（同属风险类，人工解除）。

## 四、EXTREME 熔断触发条件全景

### 4.1 CircuitBreakers 四族（`risk/global_risk.py` L2053–2516）

配置实值（config.yaml `risk.circuit_breakers`）：`rapid_drawdown_threshold=0.03`、
`drawdown_acceleration_threshold=0.01`、`btc_movement_threshold=0.05`（窗口 60s）、
`liquidation_volume_threshold=1,000,000`（窗口 300s）、`api_timeout=30s`、
预热 `warmup_seconds=300`。

| 族 | minor（仅暂停，≥1×） | major（暂停+减仓30%，≥1.5×） | **extreme（全平+人工 reset，≥2×）** |
|---|---|---|---|
| rapid_drawdown（多窗，L2177） | 300s×1.5 / 900s×1.2 / 3600s×1.0 / 14400s×0.8 × **3%** × 波动率乘数 0.7–1.5 | 阈值 ×1.5 | **阈值 ×2**（如 5min 窗 extreme ≈ 3%×1.5×2=9%） |
| drawdown_acceleration（L2362） | 1% | 2% | —（最高 major） |
| btc_movement（L2408） | BTC 60s 内振幅 ≥5% | ≥7.5% | **≥10%** |
| liquidation_volume（L2455） | 300s 均量 ≥1M | ≥2M | **≥3M** |

- 冷却：minor 600s / major 1800s / extreme 3600s（L2091–2095）；V 形反弹（1.5%）
  可清除"待触发记忆"（L2216–2225）；波动率高（≥3%）时阈值放宽 1.5×、低（<1%）收紧 0.7×。
- EXTREME 处置（L1948–1955）：**强制全平 + `EXTREME Circuit breaker: {name}
  (manual reset required)` + escalate 台账**，不自动恢复；minor/major 自身暂停
  60s/300s 后经 2/3 次确认自动恢复（且谓词排除风险类暂停）。
- 触发即向策略协调层 `CircuitBreakerLinker` 同步阻断（L1942）。

### 4.2 L5 EmergencyCircuitBreaker（`core/risk_gate.py` L997+，逐信号路径，独立于 GlobalRisk）

- 闪崩/插针：`black_swan.emergency_full_close_pct=0.12` / 300s 窗——BTC 触发→
  全局全平；非 BTC 币→单币冻结 600s；≥3 币冻结→升级全局。冷却 300s，
  连续触发按 2^n 升级（至 ×8）。平仓信号穿透冷却。
- 网络：行情数据龄 >300s（警告 150s）且有活跃持仓 → 全局熔断。
- 状态落 `data/risk_gate_status.json`（本批核对时 18:11:55 鲜活：`l5.emergency_triggered=false`，
  `last_data_age=7s`，`global.is_paused=false`）。

### 4.3 EquityMonitor → L0 联动（10% 生命线）

- `EquityMonitor`（`core/equity_monitor.py`）：从**自身峰值**回撤
  `emergency_drop_pct=0.10` → mode=EMERGENCY（恢复线 5%）；
  `is_new_position_allowed()` = mode≠EMERGENCY（L1075–1077）。
- scheduler `_kill_switch_auto_trip_check`（`_monitoring.py` L551–585）：
  EquityMonitor EMERGENCY 或 L5 emergency → **自动 enable kill switch（L0）**，
  fail-closed、人工解除。L0 在 risk_gate 逐信号检查（L1713）挡开仓、放行平仓。
- 另：EquityMonitor 分档守卫 5%/8%/12% → 仓位乘数 0.85/0.5/0.25
  （max_positions 10→7/5/3）；速度守卫 10 bar 内 3% → 乘数 0.5。

## 五、实况对照（12:08 死快照 + 18:12 活状态）

| 指标 | 快照/现值 | 触发线换算（以快照口径） |
|---|---|---|
| engine_equity | 30.68（12:08）；30.35（18:12，EM 状态） | — |
| effective_peak | 30.7079 | — |
| 当前回撤 | 0.02%（12:08）；≈1.15%（18:12 按 30.35 估） | tier1/max_drawdown 10% → **27.64**（再亏 ≈3.07U）；tier2 15% → 26.10；tier3/紧急 20% → **24.57** |
| daily_pnl | −0.0203 | daily_start≈30.7217 → 日 −2% 线 **30.11**（再亏 ≈0.61U） |
| hourly_pnl / weekly_pnl | −0.0203 / −0.0203 | 时 −0.7% 线 ≈30.51；周 −5% 线 ≈29.19 |
| tier_triggered | 全 false；consecutive_losses=0 | — |
| circuit_breakers.has_data | **false**（快照时连一根权益样本都没有） | — |
| EquityMonitor | peak 30.8422（11:02）、mode normal、乘数 1.0、18:12 鲜活 | EMERGENCY 10% → **27.76**（禁开新仓 + 自动 L0） |
| L5 | emergency=false、数据龄 7s、18:11:55 鲜活 | 闪崩 12%/300s；断数 300s |
| kill switch | enabled=false（12-11 状态文件） | dashboard 一键停手通道（scheduler 命令环活） |

## 六、重大发现：`_monitor_loop` 自 ~12:09:45 起静默死亡

### 6.1 证据链（已固化于 `_r177_account_risk_deepdive.out`）

1. **进程仍活**：pid 20872（18:12:12 在跑）；但 `data/risk_status.json` 与
   `data/equity_ledger.json` 双停更于 **12:08:35.918/921**，`last_update=12:08:35.9`。
   两个文件都写明 writer=pid 20872（role=engine）——同进程内其他循环鲜活，
   唯独这两个 GlobalRisk 导出停摆。
2. **日志半衰**：最后一条 `risk.global_risk` 日志 12:09:33.907
   （`_check_liquidation_volume` 网络拉取失败，属 §一 步骤 5 已兜底异常）。
3. **DEBUG 全开反证**：今日日志 DEBUG 行 55,631 条（管道可见）。`_export_risk_status`
   内部任何异常都会写 `Failed to export risk status`（L1051–1052，DEBUG 级）——
   全日志 0 条 ⇒ **导出函数从未被再次调用**（不是"导出失败"，是循环没跑到）。
   四个主检查的兜底日志 `Error in _check_*` 也为 0 ⇒ 死亡点在步骤 6–8。
4. **无 stderr 痕迹**：`Task exception was never retrieved` 0 条——与
   `self._monitor_task` 持引用、异常静默的机制一致。
5. **时间窗吻合**：12:09:32–44 为代理风暴峰（持仓同步连败 3 次、同步降级
   CRITICAL、对账 TimeoutError、`slow patrol I/O: run=35.235s` 证明线程池内
   有长阻塞调用）。12:09:33.9 的爆仓量检查失败后，下一轮（~12:09:39–45）
   走到步骤 6–8 任一裸 `wait_for(5s)` 即可能超时。
6. **非必发性**：上一进程（10:39–11:14 会话）的导出持续更新到 engine_equity
   30.8529（11:14 boot 从 risk_status 读到），说明并非每个 boot 必死，
   属事件触发（结构性缺陷 + 环境压力）。

### 6.2 根因推定（排序）

1. **裸 `wait_for(5s)` + 线程池饥饿（最可能）**：步骤 6–8 用默认执行器
   （`asyncio.to_thread`）；风暴期大量网络调用占满执行器（`run=35.235s` 实证），
   三个轻量调用排队超 5s → `TimeoutError` 未捕获 → 任务死亡。
   `wait_for` 只取消 await，不取消线程内工作。
2. 三个函数线程内抛出未处理异常（业务上概率低：risk_control.json 当前不存在、
   `_check_alert_intervention` 体内已有 try；但结构上同样致命）。

共同点：**无论 1 还是 2，缺口都是步骤 6–8 无兜底**——四个主风险检查反而没事。

### 6.3 影响面

**已失效（GlobalRisk 侧，自 ~12:09:45）**：阶梯减仓（10/15/20%）、max_drawdown
全平+暂停、日/时/周亏暂停、连亏统计、EXTREME 四族熔断（含强制全平）、
#366 磁盘手动指令通道（risk_control.json）、告警干预闭环、risk_status/
equity_ledger 导出（dashboard 风控面板读的是 6h 前死快照）。

**仍正常运行（多重复核均为鲜活）**：EquityMonitor 状态机（10% EMERGENCY →
禁开仓 → 自动 L0 kill switch）；scheduler RealTimeRiskMonitor 与
risk_gate_status（18:11:55）；risk_gate L1–L5 逐信号链（含 L5 闪崩 12%/300s、
断数 300s，影子窗 23/23 verdict 即其产物）；持仓/TP/SL 监控环（trading 日志
18:12 仍在滚动）；kill switch 命令环（dashboard 一键停手）；交易所侧条件单
（XRP SL 0.07@0.7938 / 0.01@0.7953）。

**窗口判读**：Phase 1 影子期内该故障**不产生真实资金风险**（零委托）；但
Phase 2 实盘前必须修复，否则 10% 全平/日 −2% 等资金级防线形同不存在。
另：本故障与 r177/r177.1 代码无因果（循环代码本批未动），属存量结构性缺陷被
代理风暴触发暴露。

**运营注意（故障未修期间）**：紧急停手请走 **dashboard kill switch**（命令环活、
L0 强制）；**不要依赖** `data/risk_control.json` 通道（消费方已死）。

## 七、修复建议（r177.2 候选，窗口外代码批，未实施）

1. `_monitor_loop` 外层加**监督壳**：每轮主体包 `try/except Exception` →
   `logger.error` + `sleep(5)` 续跑——任何未捕获异常都不得杀死账户级监控
   （对三个裸 wait_for 而言这是最小且完备的兜底；也可顺带把 6–8 各自包一层
   以便区分超时/异常来源并记 `TimeoutError` WARNING）。
2. 存活看门狗：dashboard/告警侧检测 `risk_status.last_update` 超过 120s →
   CRITICAL 告警（只告警，不自动重启引擎）。
3. 单测：monkeypatch 步骤 6–8 之一 `sleep(>5)`，断言循环下一轮仍存活、
   且导出恢复；再补一条"导出持续运行"心跳断言。
4. 装载时机：建议与 r177.1 **同一停机窗**装载（窗末 12-15 12:07 后），
   避免两次打断影子窗。

## 八、待用户拍板

| 选项 | 内容 | 代价 | 收益 |
|---|---|---|---|
| **A（建议）** | 维持影子窗至 12-15 12:07；窗末一次性装载 r177.1 + r177.2（本修复） | 窗口剩余 ~18h 内 GlobalRisk 账户阶梯继续离线（影子零委托 + EquityMonitor/L5/交易所 SL 仍在，实际资金暴露有限） | 影子窗 24h 数据完整、验收对照不被破坏；单次停机窗 |
| B | 立即最短停机窗重启（重注入 shadow env、窗口重新计时） | 打断当前影子窗（重放对照作废重来）；停机窗内条件单仍由交易所托管 | 账户级阶梯立即恢复 |

（默认按 A 执行继续观察；B 需用户明确发令。无论 A/B，r177.2 修复代码均按批先行
红绿门禁后备装载。）

## 九、证据与复现

- 主证据：`docs/ops/_r177_account_risk_deepdive.out`（进程/mtime/risk_status 全文/
  日志尾与计数/stderr 尾/equity_ledger 尾）。
- 复现命令（只读）：`stat -c '%y %n' data/risk_status.json data/equity_ledger.json`；
  `grep -c "Failed to export risk status" logs/trading_2026-12-14.log`（=0）；
  `grep -c "| DEBUG" logs/trading_2026-12-14.log`（>55k，证明 DEBUG 可见性）。
- 窗口既有证据：`_r177_phase1_first_suppression.md/.out`、
  `_r177_phase1_observation_2.md/.out`、`_r177_1_*` 三件套。
