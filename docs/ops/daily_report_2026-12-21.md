# 【每日巡检日报】2026-12-21

> 生成时间：2026-12-21 12:53（Asia/Shanghai）  
> 轮次：r199 深度巡检 → 自主修复 → 验证 → 用户明确授权装载 → 观察期验收  
> 代码提交：`bcb147a`（fix(r199)）；装载前 HEAD：`e553474`（包含 r199 代码及验证证据）；回退点：`5190be2`（未触发）  
> 主要证据：`docs/ops/_r199_execution_protection_risk_calibration_plan.out`、`docs/ops/_r199_execution_protection_risk_calibration_regression.txt`、`docs/ops/_r199_execution_protection_risk_calibration_regression_final.txt`、`docs/ops/_r199_execution_protection_risk_calibration_pre_probe.txt`、`docs/ops/_r199_execution_protection_risk_calibration_load_acceptance.out`

## 一、结论摘要

巡检开始时系统“外表健康”（HTTP 200、心跳正常、无持仓、无暂停），但深度核对日志、源码和数据库后发现 **1 个 P0 级条件单主链回归和 2 个 P1 级风控边界缺陷**：r197 的 `NameError` 使旧进程 11:31～12:29 的 5 次引擎开仓全部没有通过主链挂出 TP/SL；新开引擎仓因台账落盘/缓存延迟被误判为跟单外部仓，导致该减仓时不减、引擎自身亏损被记入外部；20x 高杠杆仓的天然强平距离约 4.3%，却被固定的 5%/6% 阈值一开仓就判为危急并强平。

已完成 r199 三修、19 例新增测试、全量回归（1 个既存无关失败，其余 9416 passed）、门禁和用户授权的实盘 `stop.py → start.py` 装载。新 engine **pid 7492**、boot **e553474**、tree_clean=true；12:40:21～12:50:21 共 **21 个观察样本全部 HTTP ok / trading_engine=healthy / watchdog=running / restart_count=0**，无暂停、无持仓、权益稳定、无 r199 目标回归错误或 Traceback。**当前无人工紧急处置事项**；观察窗内没有自然成交，三条目标路径的实盘自然触发证据留待后续巡检；既存网络超时/延迟、`ghost_close` 快平账竞态等非阻断项列在第六节。

## 二、运行状态

### 2.1 环境、进程、就绪与心跳

| 项目 | 巡检前旧栈（已停止） | r199 装载后新栈（当前） |
|---|---|---|
| 环境 | OKX 实盘 `is_testnet=False`；只读探测，不输出密钥 | 同上；未改 `.env`/密钥/资金口径 |
| 代码/boot | boot `5190be2`（r198 docs，实际已带 r198 config 0.35）；engine pid 33508 | boot `e553474`，包含 r199 代码 `bcb147a`；engine **pid 7492**，recorded `12:40:09`，`tree_clean=true / dirty_count=0 / config_dirty=[]` |
| 进程 | 6 个 python 进程成对：watchdog 35120↔31044、main 5052↔33508、dashboard 9824↔27916 | 12:47 观测 8 个 python 进程成对：start 29832↔19128、watchdog 27372↔24180、main 29248↔**7492(engine)**、dashboard 25076↔27492 |
| 启动/就绪 | 外部/操作者于 11:27:37 启动（早于本轮；r198 台账只写“未装载”，实测已加载 0.35），health 200 | 用户明确选“授权装载（推荐）”后，`stop.py` 12:39:46 停旧栈 → WMI `Win32_Process.Create` 返回 0、launched_pid 29832 → `startup_status` 启动完成快照：`phase=running, main_ready=true, dashboard_ready=true, startup_elapsed_seconds=10, dirty_tree.clean=true` |
| 心跳 | pid 33508，status=running，LastWrite 与观察一致 | `heartbeat.json`：pid **7492**、status=running、uptime≈700.9s、thread_count=23、last_update `12:51:52`；观察稳定 20 样本 heartbeat_age 0～9s |
| 本地健康端点 | HTTP 200：`status=ok, trading_engine=healthy, watchdog_phase=running, restart_count=0`，heartbeat_age 约 5～9s | `12:51:54` HTTP 200：`status=ok, trading_engine=healthy, watchdog_phase=running, restart_count=0, heartbeat_age_seconds=2, dashboard=running`；观察 21/21 样本同口径 |

> 可观测性备注：观察窗前 10 个样本（12:40:21～12:45:21）`startup_status` 仍有 `main_ready=true/dashboard_ready=true`；随后 watchdog 周期覆盖写只保留 `phase=running, restart_count=0, dirty_tree.clean=true` 等字段，不再带两个就绪布尔字段（既有行为，非本轮引入；不影响 health/运行，列为 P3）。

### 2.2 资金、持仓与交易活动

| 项目 | 巡检前/今日截至停栈前 | r199 装载后观察窗 |
|---|---|---|
| 权益（风控口径） | `risk_status` 12:39:12：current_equity≈419.181200，engine_equity≈419.181533，effective_peak 419.269758，is_paused=false，日/周累计 −0.086443U（旧 boot 基线） | `risk_status` 12:51:35：current_equity=**419.18120954**，engine_equity 同值，effective_peak 419.18122397，current_drawdown≈3.44e-8（≈0），daily/hourly/weekly PnL≈+0.00000043U；is_paused=false |
| 可用/保证金 | 交易所只读探测 `12:39:04`：positions=0、pending=0、algo=0，totalEq≈418.85（原始账户读数，随市价波动） | `position_state` 12:51:30：positions={}，position_count=0，total_equity≈419.181210，available_balance≈419.162557，used_margin=0，unrealized_pnl=0，risk_level=normal；装载后交易所只读探测仍 positions=0/pending=0/algo=0，`is_testnet=False`，totalEq≈418.850084，PROBE_OK |
| 交易统计（今日 `trades` 表） | 截至 12:43 快照共 **15 笔**：grid 4 笔净 −0.039275U；high_leverage_scalp 6 笔净 +0.513042U；trend 5 笔净 +0.042112U；合计表内净 **+0.515879U**，费用合计 0.105682U，盈利5笔/胜率33.3%；`pnl_usdt=0` 1笔（6.7%）；`ghost_close` 1笔（6.7%） | 新 boot 后 `trades`=0、`trade_records`=0；窗口内自然信号均被上游门槛拦截，**无新开平仓**。窗口结束后 12:51:47 出现1笔 trend/XRP 卖开信号被 `rejected_by_agent`（orders.db 记 rejected，无 exchange_order_id、无成交），属正常拦截 |
| 订单/拒单证据 | orders.db 今日截至停栈前：filled 34、rejected 39；旧 pid 开仓订单11:31/11:50/12:01/12:25/12:29 共5次均出现条件单异常日志 | 新 pid 观察窗至 12:51:01：orders.db=0；窗口后仅1笔 signal rejection。新 pid 观察期 `[FUNNEL] reject` 主因：ema_trend `capital_focus_symbol_not_focused`，另有低波动/网格质量门拒单 |

> 说明：`trades` 与 `trade_records` 两表对同一日 PnL/费用口径仍不完全一致（例如今日 trade_records 合计与 trades 合计差异明显，且 11:50 XRP 的 trades 为 `ghost_close` 0/费用0）；本报告交易统计以 `trades` 策略归因表为准，不把表内合计当作账户权益变动，账户权益以 `risk_status`/交易所探测为准。

## 三、风控与资金

- **回撤/熔断**：新栈稳定后 `effective_peak` 419.18122397 与当前权益 419.18120954 基本重合，`current_drawdown≈0`；`tier_triggered` 1/2/3 全 false，`consecutive_losses=0`。`circuit_breakers`：5min/15min/1hour/4hour 窗口回撤全0，volatility=0，last_drawdown_level_pct=0，minor/major/extreme 冷却全 inactive，warmup_remaining=0。旧栈 effective_peak 419.269758 / 当前419.1812，回撤约0.021%，未触发暂停。历史 `engine_peak_equity=426.104847` 与 account 峰值909.497只作审计保留，不用于当前阶段的假回撤触发。
- **暂停/紧急模式**：新旧进程 `risk_status.is_paused=false`，`pause_reason=null`；`data/kill_switch_state.json.enabled=false` 自 r187 用户授权解除以来未变，本轮未发送 L0/资金/人工下单指令。
- **手动仓/外部流隔离**：`manual_protection.protected_symbols=[] / count=0`（旧 boot 于 11:28:52 经 #129 正解A 将11个已确认无持仓的旧手动豁免从发布集合摘除，属既有自愈）；`external_pnl_exclusion.enabled=true / account_engine_includes_external=true`。旧 boot 曾因归属误判把引擎自己 11:36 XRP 平仓记成 `realized_since_boot=-0.000333, fills=1`；新 boot 后稳定20样本 `realized_since_boot=0, fills_since_boot=0, foreign_unrealized_pnl=0.0, engine_book_symbols=[]（空仓）`，`last_error=null`。r199 将归属数据源扩展为实时引擎证据（见第四节 P1-2），目标是不再把引擎仓/引擎成交当外部。
- **杠杆感知强平阈值（r199 P1 修复）**：

| 检查器 | 普通杠杆/原基线 | 20x 新阈值（名义缓冲≈4%，实际liqDist 4.26%～4.31%） | 边界 |
|---|---|---|---|
| L3 `PositionRiskChecker` | 强平距离 <5% 全平；<10% 减仓50% | **<1.6% 全平；<2.4% 减仓50%** | 1.98% 仅 REDUCE，1.51% 仍 CLOSE_ALL |
| GlobalRisk `_check_position_risk` | <3% 全平；<6% 减仓50%；<10% 告警 | **<1.6% 全平；<2.4% 减仓50%；<3.2% 告警** | 4.31% 不动作；1.98% REDUCE；1.51% 全平 |
| 普通/低杠杆 | — | — | ≤5x、非法/缺失杠杆逐值沿用原阈值，不放松；阈值=min(原基线, 名义缓冲×40%/60%/80%)，且保留最小临界下限 |

## 四、异常与问题清单（按 P0→P3）

### P0-1（已修复/已装载，观察期无回归）条件单 TP/SL 主链 `NameError`，新仓无保护

- **证据**：`execution/order_executor/_order_placement.py::_place_conditional_orders` r197 新增 `strategy_name=strategy_name`，但函数内没有该局部变量。r197 装载后 `trade` 日志 ERROR 行累计 **27 行**（12-20压缩日志10行：pid24336九＋pid36840一；12-21共17行：旧pid24336十二＋旧pid33508五）。旧 pid33508 五次命中：11:31:01 XRP/trend、11:50:10 XRP/trend、12:01:32 ARB/high_leverage_scalp、12:25:25 ARB/HLS、12:29:57 SUI/HLS；每次仅 `tp_sl_error` WARNING 后返回，未启动原重试/紧急止损。
- **影响**：新开仓当时无交易所 SL/TP；11:31 XRP 由后续恢复逻辑延迟补保护，11:50 XRP 动态止损触发时 `tighten_stop_loss: no active SL`，11:50:28 被 `ghost_close` 记0盈亏；12:25 ARB 最终 −0.03751U、12:29 SUI −0.03364U（两笔开仓数十秒内被风控强平）。市况快速反向时可能扩大为真实资金损失。
- **处置**：`bcb147a` 修为唯一真源 `str(order_data.get("strategy_name") or "")`；`_post_order_ops.py::_place_conditional_orders_async` 的 `except` 路径也走紧急止损＋后台指数退避重试（不再只告警返回）。新增测试覆盖3个策略名透传、缺省名、主路径/调整回退两入口、异常恢复；19 passed。
- **实盘验证**：新 pid7492 观察窗日志 `name 'strategy_name' is not defined / tp_sl_error / Unexpected error in _place_conditional / Background retry / Traceback` 均 **0**；但窗口无自然成交，新开仓的条件单真实挂单成功路径待下一次自然开仓确认（单测已覆盖失败复现，不是“已实盘自然验证”）。

### P1-2（已修复/已装载）引擎归属滞后导致误判 `foreign_position`、误扣引擎亏损

- **证据**：`EngineBookReader` 只读 `position_state.json`，PositionManager 每60s落盘、reader TTL30s；OrderExecutor 受理开仓单/成交记账更早。旧 pid33508：11:31:13 对引擎新 XRP 仓打 `[#497] 框架外持仓识别`；12:01:26 对 ARB 仓 `LIQUIDATION WARNING ... reducing 50%` 后 `DISPOSITION[reduce] ... verdict=skipped:foreign_position`；旧 pid 全窗口 `skipped:foreign_position` 4次；11:38:06 ExternalTracker 把引擎自己 11:36 的 XRP 平仓（净约−0.0003U）记 external，boot 累计 realized_since_boot=-0.000333/fills_since_boot=1。相关 COM 心跳补挂在 11:50:12 也因引擎台账暂缺被 guard-disposition 拒绝。
- **影响**：该减的风险不减、该补的 SL/TP 不补；引擎自身亏损被从风控权益剔除，可能延迟亏损/回撤识别，破坏风控与归因。
- **处置**：新增 `OrderExecutor.engine_ownership_symbols(now=None)`：非 reduce-only 活跃引擎单（已受理即归属）＋TradeJournal 非外部策略未平仓（成交即归属）＋180s 宽限尾（覆盖20s成交轮询/空 clOrdId 条件单成交延迟）。`GlobalRisk.engine_book_symbols` 合并实时集合，AccountManager、ConditionalOrderManager、ExternalTradeTracker 共用动态读法（reader 不可读仍返回 None，fail-safe 不回归）。测试覆盖活跃单、reduce-only 排除、成交快照、宽限边界、非引擎策略过滤、reader不可读、provider异常降级与 tracker 绑定。
- **实盘验证**：新 boot 后 external realized/fills 恒0且无 foreign skip；窗口空仓，`engine_book_symbols=[]` 符合预期。归属集合在有自然开仓时的实时表现待后续巡检确认。

### P1-3（已修复/已装载，残余实盘观察）20x 高杠杆与固定强平距离阈值结构性冲突，开仓即被 L3 强平

- **证据**：ARB-USDT-SWAP 20x isolated 实际 `liqPx≈0.1042 / mark≈0.1089 → distance 4.31%`；旧 L3 固定 `<5% → CLOSE_ALL`，GlobalRisk `<6% → reduce50%`。历史日志（12-19压缩）L3 `closing ARB` 7次，12-20压缩8次；12-21旧 pid33508 `L3 critical: closing` 3次（12:01:29 ARB、12:25:32 ARB、12:30:04 SUI），`LIQUIDATION WARNING` 4次、`skipped:foreign_position` 4次。trades 中相关高杠杆仓 `exit_reason=stop_loss` 实为 `risk_l3` 市价强平；12:25 ARB 28秒、12:30 SUI 23秒即被强平，名义策略 SL/TP（0.35%～0.9%）没有机会按设计工作。
- **影响**：高杠杆 lane 被通用风控当成“一开仓就危急”，正常市场噪声即被强平并支付手续费/滑点；策略统计把 L3 强平误归 stop_loss，优化信号失真。HLS 当日表内净+0.513U主要来自早盘两笔 SUI 空单合计+0.64776U（trades 记录 leverage=2），其余四笔标为 leverage=20 的仓合计约−0.13472U，不能据当日正数证明20x lane健康。
- **处置**：新增 `kernel/leverage_risk.py::leverage_liquidation_thresholds`（纯函数、无交易IO）：按名义缓冲（`1/leverage−维持保证金率`，默认1%）的40%/60%/80%生成动态阈值并与原基线取min；20x得到1.6%/2.4%/3.2%；L3与GlobalRisk同时接入。对普通杠杆≤5x及非法杠杆逐值不变，20x仍有更早于交易所强平线的主动全平/减仓，不取消保护。测试覆盖实盘4.31%不动作、1.98%减仓、1.51%全平、低杠杆原阈值不变。
- **实盘验证/残余**：观察窗无 HLS 自然开仓，故此路径尚未有装载后的自然成交正面样本；请在下一笔 HLS 仓出现时核对：自然 liqDist≈4.3% 不应出现 L3 closing/LIQUIDATION WARNING，只有跌入对应阈值（20x约1.6%/2.4%）才处置。若出现提前强平或未保护，立即回滚 `5190be2`。

### P2/P3（未在本轮扩大改动，登记后续）

- **P2 `ghost_close` 与平仓单成交回执竞态**：11:50 XRP 的平仓单 11:50:27 已执行，但 11:50:28 本地先按“交易所无持仓”清成 `ghost_close` PnL0/费用0，11:50:30 订单跟踪又报 `Position closed (no open record)`；`trades`/`trade_records` 对同一笔的退出原因、费用、PnL 不一致。r199 去掉触发源后仍需独立修复，否则快速 SL 场景可能继续污染策略学习与日报统计。
- **P2 r198 网格质量门 0.35 的收益效果未证实**：本轮开始时旧进程实际已 boot `5190be2` 并加载 `min_signal_quality=0.35`（比 r198 台账“未装载”更早由外部生效）；但旧 pid 新窗口及新 pid 观察窗内均无 grid 成交，日志仍高频 `Grid ... rejected quality=... < 0.45/0.55`，且低波动/趋势就绪/缓存新鲜度等门槛占主导。降低门槛的收益证据不足，建议下轮用成交数 vs 净PnL做A/B，不继续盲目降门槛；本轮未改该配置。
- **P2 网络/API 延迟抖动**：新 pid 观察窗 ERROR 3条均 `TimeoutError`（12:45:42 fetch positions、12:50:16 account risk、12:50:46 sync positions），WARNING中 `order_persistence slow patrol I/O` 71次；`monitor_status` API均值约2.85～3.07s，12:50:55单次10.75s，随后12:51:09单次1.07s（CPU/内存8核、系统内存49%、引擎工作集约350MB，非资源耗尽）。与旧 pid 同类，本轮无相关性证据为r199引入；会抬高延迟/错过价位，建议下一轮专项看代理/OKX网络与 patrol 超时退避。
- **P3 既有监控/代码债**：① watchdog 周期覆盖 `startup_status` 后丢失 `main_ready/dashboard_ready`（观察前10样本仍在，之后只读health仍正常）；②新pid启动有既有 WARNING `QuantAGIOrchestrator assembly failed (degraded): ... unexpected keyword argument 'okx_client'`（旧pid同日也有，非本轮引入）；③ `data/metrics_pipeline.jsonl` 78.22MB、`alert_delivery.jsonl`15.19MB等append文件持续增长，需下轮评估有界轮转；④全量既存 r85 测试失败见第五节；⑤ r198 台账与实际 boot 状态短暂不一致，本报告已按实测纠正。

## 五、昨日改动与验证结果

- **前置版本核实**：r197 代码提交 `9ef3ade`（trend/ema_trend 专属分段止盈）在 12-20 已实际装载，其 `by_strategy` 接线缺陷是本轮 P0 的直接根因；r198 提交 `7efa51c`（grid 最小信号质量0.45→0.35）与 docs `5190be2` 在 12-21 11:27 前完成，11:27:37 由外部启动的旧栈 boot=5190be2、pid33508，证明配置已加载；本轮未改 `config.yaml`、未改 .env/密钥。
- **r199 代码改动（提交 `bcb147a`）**：修改 `execution/order_executor/_order_placement.py`（策略名局部变量）、`_post_order_ops.py`（异常恢复）、`_executor.py`（实时归属方法＋grace 状态）、`risk/global_risk.py`（归属合并＋阈值）、`core/risk_gate.py`（L3阈值）；新增 `kernel/leverage_risk.py` 与 `tests/unit/test_r199_execution_protection_and_risk_calibration.py`（19例）。
- **静态与定向验证**：py_compile 全通过；r199 19 passed；相关既有175＋r199合计194 passed；更广风险/执行选择集335 passed。
- **门禁**：complexity_freeze PASS（按授权刷新：591文件/275197 LOC，较5190be2 +146＝新kernel模块58行＋冻结文件内防护/归属/阈值钩子；测试不计生产，理由与净增见提交）；architecture_metrics PASS（包21/环1）；blocking_rest_guard PASS（存量9/敏感41）；dependency_guard PASS（反向边0）；init_residue_guard PASS（违规0）；order_mutation_audit --check PASS（63调用点/unguarded 0）；commit-msg-guard PASS。
- **全量回归**：按契约 `.venv\Scripts\python.exe -m pytest tests/ -q --ignore=tests/integration/test_capital_integration.py`。首跑 **7 failed/9410 passed/1 skipped/73 warnings，478.44s**：6条全部为 `test_r49_ledger_row_gate_217` 检查“台账引用了未入库的新证据文件”（r199证据当时尚未git add），另有1条r85；证据入库后 r49 单文件28 passed。复核全量（最终证据文件）：**1 failed / 9416 passed / 1 skipped / 73 warnings，492.46s**；唯一失败 `test_r85_killswitch_disk_proof_375.py::test_only_the_kill_switch_class_writes_the_state_file`，原因 `writers=['core/kill_switch.py','qbot/live_runner.py']`，单跑同样失败，且本轮未修改 `qbot/live_runner.py`，属既有无关基线；**新增可归因失败0**。
- **装载与观察验收**：旧栈 exchange positions0/pending0/algo0、在途普查0、stop通知6进程全部退出、8080释放、独立复核zero；WMI启动成功，新栈ready10s/health200；10分钟21样本全部 ok/healthy/running/restart0，稳定样本权益419.181208～419.181222、无暂停/无持仓/无外部误计；新pid目标错误关键词全0，ERROR仅3条网络TimeoutError、CRIT13条均既有启动/liveness噪音；无人工下单/撤单/划转/补挂、未触碰手动仓、未push。验收结论 **PASS（稳定装载）**，回滚未触发；窗口无自然成交是唯一目标证据缺口。

## 六、今日计划

1. **已完成并生效**：r199 三项 P0/P1 修复已装载至 boot `e553474`/engine pid **7492**，进入日常巡检。后续每轮优先查新 pid 日志：`strategy_name`/`tp_sl_error` 应为0；若自然开仓，核对交易所条件单确实挂出并检查 `risk_status.engine_book_symbols` 在持仓期间包含该品种、`external_pnl_exclusion` 不把引擎平仓成交计入 external；若 HLS 20x 开仓，核对自然4.3%距离不触发 L3/GlobalRisk，进入约2.4%/1.6%才减/平。发现回归立即回退 `5190be2` 并 stop→start。
2. **下轮自主闭环候选（按收益/风险）**：优先 `ghost_close`/平仓成交回执竞态（P2，影响策略学习与PnL统计）；复核 r198 grid 0.35 门槛是否真能带来正期望成交，必要时回退0.45；专项跟踪 API 延迟/TimeoutError/slow patrol；评估 append 文件有界轮转与 `startup_status` 字段保留。
3. **待人工决策**：无紧急事项；实盘/密钥/资金划转口径本轮未变更，如后续需要调整实盘环境或密钥，另行单独告警并请求确认。
