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

---

# 【每日巡检日报·续作】2026-12-21 13:09～16:24（r200＋r201＋r202 按计划执行与带保护仓滚动装载）

> 生成时间：2026-12-21 16:25（Asia/Shanghai）  
> 授权：「按计划执行」；r200 装载确认选「授权装载（推荐）」；带仓滚动重启选「批准带仓装载（推荐）」。  
> 代码提交：r200 `c793290`、r201 `0c7d8b0`、r202 `46045da`；装载前 HEAD/boot `fb4e9d3`（包含三者）；回退点 `39a3f56`（未触发）。  
> 证据：[总装载验收](/E:/新建文件夹/okx_quant_trading/docs/ops/_r200_r201_r202_bundle_load_acceptance.out)、[r199自然交易最终结算](/E:/新建文件夹/okx_quant_trading/docs/ops/_r199_natural_trade_verification.out)、[r200全量](/E:/新建文件夹/okx_quant_trading/docs/ops/_r200_ghost_close_inflight_guard_regression.txt)、[r201全量](/E:/新建文件夹/okx_quant_trading/docs/ops/_r201_strategy_exit_conflict_regression.txt)、[r202最终全量](/E:/新建文件夹/okx_quant_trading/docs/ops/_r202_external_fill_first_seen_regression_final.txt)、[装载前探测](/E:/新建文件夹/okx_quant_trading/docs/ops/_r202_bundle_pre_probe.txt)。

## 一、结论摘要

按计划执行期间，r199 的首笔自然实盘仓给出了正面与反证两类结果：条件单主链①与20x强平阈值③获自然实盘正面证明；实时归属②只在持仓/宽限窗内有效，宽限尾过期后旧条件单成交被 ExternalTradeTracker 重判 external，**15:39 把约0.58U引擎亏损排除在风控权益之外，engine_equity 虚高**。同一自然仓还暴露 r201：HLS `dynamic_stagnation_exit` 平仓信号被 `signal_conflict` 误当反向开仓，三次拒单。

本轮完成并提交三项修复：**r200** 在途平仓单延后 ghost_close、**r201** 策略动态退出冲突口径对齐、**r202** 外部成交首次观测定案＋宽限180→600s。最终全量 **1 failed（仅既存r85）/9448 passed/1 skipped/73 warnings，911.70s**，新增可归因失败0；六门禁通过。经用户明确授权，16:07 在新增 XRP 趋势仓有交易所1 SL＋3 TP完整保护下完成 `stop.py → start.py` **带保护仓滚动装载**：新 boot **fb4e9d3**、engine **pid27320**、tree_clean=true；15分钟31样本全部 ok/healthy/running/restart0。稳定30样本 raw==engine_equity 418.52924242～418.53399681、external realized=0/fills=0、无暂停；r200 与 r202 均获装载后自然实盘正面证据；r201 已装载并由10例单测/100相关测试验证，等待下一次策略主动动态退出的自然样本。**当前无人工紧急处置事项。**

## 二、运行状态

| 项目 | r199旧栈（pid7492，已停） | r200–r202新栈（当前） |
|---|---|---|
| 代码/boot | boot `e553474`（代码bcb147a）；运行至16:07，uptime≈3h27m | boot **fb4e9d3**（包含 r200 c793290、r201 0c7d8b0、r202 46045da）；engine **pid27320**；boot recorded `16:07:47`，`tree_clean=true / dirty_count=0 / config_dirty=[]` |
| 环境 | OKX实盘 `is_testnet=False`，数据只读探测不输出密钥 | 同上；未改 `.env`/密钥/资金口径/策略参数 |
| 停栈/启动 | 16:07:17 stop.py rc0：通知6进程全退、8080释放、app.lock/heartbeat/startup_status清理；停前在途普查捕获1笔**本地init** `evt-mxwzs09g-00258` XRP buy short qty2.8（无exchange_order_id/clOrdId，未到交易所）；停后独立复核 stack_python_count=0 / listeners=0 | 用户批准带仓后 WMI `Win32_Process.Create` 返回0、launched_pid7124；8个python成对：start7124→17532、watchdog2832→29744、main22360→**27320**、dashboard28528→10908；就绪 `phase=running/main_ready=true/dashboard_ready=true/elapsed=10s/dirty_tree.clean=true` |
| 健康/心跳 | 停前 health 200、pid7492 心跳正常，最后一刻仍有新XRP仓与在途init | HTTP200稳定；新pid heartbeat `status=running, uptime≈931s, thread_count=23`；15分钟观察31/31样本 HTTP status=ok、trading_engine=healthy、watchdog_phase=running、restart_count=0；稳定30样本 heartbeat_age 5～7s、pid恒27320 |
| 持仓 | 停前探测 positions=1 [XRP-USDT-SWAP]（16:05开的trend short0.07@0.7691，2x，margin≈2.69U），pending=0，algo_conditional=4；另有本地init未到交易所 | 新栈恢复并管理该XRP仓：16:08:56部分平仓3、remaining4、累计PnL0.0021；16:10:28三账单回填后全部平仓 net≈+0.0006 recovered_close；16:11:26起 positions=0；终止交易所只读 positions=0/pending=0/algo=0/PROBE_OK |
| 资金/外部流 | 15:39错误现场：raw current_equity≈418.52972、engine_equity≈419.10950、ext realized_since_boot=-0.579777/fills18；风险权益被虚增 | 稳定30样本 raw==engine_equity∈[418.52924242,418.53399681]；16:20:57 book=[]宽限尾过期后至16:23 ext仍 realized=0/fills=0/last_new_count=0/foreign_upl=0；最终risk raw=engine≈418.529244、effective_peak418.533997、drawdown≈1.14e-5、daily≈−0.001534U、is_paused=false、consecutive_losses=0；position_state positions{} count0/used_margin0/available≈418.510642 |
| 日志/自愈 | 旧pid7492后段误记external两条日志；r201三次signal_conflict | 新pid至16:23:02共3212行：INFO1149/DEBUG1770/WARNING271/CRITICAL16/ERROR6。ERROR6均既有TimeoutError（对账取orders、账户风控3、全量持仓同步、持仓同步）；CRIT16＝启动#486权益1＋停栈init残留dirty相关3＋#129手动豁免无持仓liveness11＋发布汇总1。停栈本地init按预期 fail-closed：16:17:23.924 `init→rejected`、16:17:28.585 `[order_persistence] trading gate OPENED` 自愈，未人工干预；之后新信号正常进入门槛。无 `NameError/tp_sl_error/LIQUIDATION误报/foreign skip/Traceback` |

## 三、风控与资金

- **权益口径恢复**：旧pid7492把 external 累计到−0.579777/18笔后，engine_equity=raw−(−0.579777)比raw高约0.58U，掩盖了引擎已实现亏损；新boot重算后 raw==engine≈418.529244，external realized/fills=0。自16:08:26首个稳定样本至16:22:55全部保持，即使16:20:57 `engine_book_symbols` 已由[XRP]变空（600s宽限尾过期）也未重判。
- **风控状态**：is_paused=false、pause_reason=null、daily/hourly/weekly pnl≈−0.001534U、consecutive_losses=0；kill_switch.enabled=false（本轮未触碰）；无人工下单/撤单/划转/补挂，未触碰手动仓。交易所最终 positions0/pending0/algo0，无孤儿保护单。
- **杠杆阈值/r199①③**：自然仓实际验证：SUI 20x short83@0.5826，挂SL0.5847＋3TP0.5791/0.5747/0.5698并获交易所active确认；自然liqDist≈4.40%，旧阈值必被L3/GlobalRisk误杀，新动态阈值保持持有，最终按策略SL正常退出（净−0.250389U），无20x误杀。条件单保护真实生效，但r201使时间/停滞止盈退出失效，仓最终靠SL退出；不将盘中浮盈当已实现收益。
- **残余真实结果**：旧boot后三笔HLS自然仓均亏损：short83 −0.250389U、long83 −0.173619U、short80 −0.241048U，合计约−0.665056U；账户权益约从419.18降至418.53U。该结果说明r199修复解决的是保护/误杀机制，并不保证策略盈利，HLS参数本身仍应继续做期望评估。

## 四、异常与问题清单（P0→P3）

### P1（已修复、已装载并获自然正面证据）r199修复②残留：旧引擎条件单成交在宽限尾后被重判为 external
- **证据**：ExternalTradeTracker每20s重读OKX最近成交页，r199只按当前book分类且只记external已见ID。r199自然SUI仓在13:49/14:41/15:35由交易所条件SL等退出，clOrdId为空；宽限180s过期后，旧成交仍在页内被重判：14:44:36新增external2笔累计−0.3805；15:38:13新增16笔累计−0.5798；15:39 ext=−0.579777/fills18，raw418.52972 vs engine419.10950。
- **影响**：引擎自身亏损被排除，engine_equity虚增，回撤/日亏/时亏判据被软化，属资金安全口径P1。
- **处置（r202 `46045da`）**：ExternalTradeTracker新增有界 `_observed_fill_ids/_observed_order`（默认5000，billId缺失退tradeId），每笔只在首次可见时交ledger定案并记住；engine/fail-safe旧成交永不追溯重判；真external仍由ledger去重统计；OrderExecutor归属宽限默认180→600s，提高API短时中断容忍。新增6例测试，相关合并61 passed、更广276 passed。
- **装载后自然验证**：16:07:58首个poll读到25笔boot前历史成交，日志口径“新增25笔，boot累计+0.0000”，统一记入observed，fills_since_boot=0；随后自然XRP平仓的新成交在book含XRP时归engine；16:20:57 book=[]后到16:23 ext realized/fills仍0、last_new_count0、foreign_upl0，**旧病未再出现**。

### P1（已修复、已装载，自然主动退出待后续）r201：HLS/共用趋势策略动态时间/停滞退出被 signal_conflict 误拒
- **证据**：13:31:47、14:07:57、15:22:44 三次HLS `dynamic_stagnation_exit`；信号direction为平仓动作（short→long/long→short），payload显式reduce_only=True/close_position=True；`_process_signal`已认作平仓，`_check_signal_conflict`仅认close/take_profit/stop_loss，漏exit/reduce_only，误报 `Signal conflict ... conflicts with existing position` 并拒单。策略发布成功即pop本地仓并设冷却，真实仓仍靠交易所SL/TP保护。
- **影响**：设计中的15分钟停滞/30分钟时间退出对HLS及共用_trend_base的策略失效，仓可能持有过久或延后离场；自然窗内三次被拒即实盘影响。
- **处置（r201 `0c7d8b0`）**：冲突闸门与`_process_signal`同口径：reduce_only=True或signal_type含close/stop_loss/take_profit/reduce/exit/liquidation或direction∈close/reduce/reduce_only即平仓早退；真实反向开仓仍拒、同向/grid豁免保持。新增10例（含真实HLS发布payload→真实冲突闸门），signal/HLS相关7文件100 passed。
- **装载后**：新pid27320至16:23 `Signal conflict`0、`平仓信号`0；窗口无自然动态退出，自然正面验证留待下一笔策略主动退出；代码与单测已验证，不冒充实盘自然已验证。

### P2（已修复、已装载并获自然正面证据）r200：在途平仓单被 ghost_close 抢跑的竞态
- **根因/证据**：旧11:50 XRP平仓单27.048成交、tracker30.614才处理，ghost清理28.6把记录写0；旧守卫只比开仓单rec_id与pending ID，忽略仍在`_active_orders`或交易所pending的reduce-only平仓单。
- **处置（r200 `c793290`）**：新增`kernel/ghost_close_guard.py`纯函数，从活跃单/挂单按(symbol,被平持仓方向)汇总目标，命中open记录本轮延后；平仓单终态后下一轮照常清理；方向未知wildcard保守；反向腿/纯开仓不受影响。`_ghost_cleanup.py`仅薄接线。新增16例，相关47、更广238 passed。
- **装载后自然验证**：16:08:54.479 新pid DEBUG `Ghost close deferred: in-flight closing order for XRP-USDT-SWAP side=short id=4205638834493042689`；16:08:56.799部分平仓3.0 remaining4.0 PnL0.0021正确入账；16:10:28三账单回填全仓 gross0.0033 fee0.0027 net+0.0006 reason=recovered_close，累计pnl0.0027/fees0.0049，trades与trade_records同id闭合。**没有在真实平仓前写0；交易所最终0仓。** 残余：最终仍由O3账单回填路径收口，非完全直连tracker；但金额/费用已真实回填，后续可继续观察是否统一。

### P2/P3（登记）
- **停栈瞬间本地init残留**：`evt-mxwzs09g-00258` XRP buy2.8在16:07:18恰好处于init，未到交易所；stop.py正确登记stop_inflight并fail-closed，新栈3条CRITICAL为预期保护，约608s内16:17:23自动rejected并16:17:28开闸，未形成实际挂单/成交。属正常兜底，不判故障；后续重要部署尽量避开信号处理窗。
- **r199条件单/阈值的残余实盘结果**：保护已生效，但HLS三笔自然仓合计亏约0.665U，建议下轮以新栈自然样本继续评估HLS止损/止盈/持仓与质量门，不因r199修复而放宽收益预期。
- **既有网络与监控债**：新pid ERROR6条TimeoutError；WARNING271含慢巡逻I/O等；`data/metrics_pipeline.jsonl`等append文件仍大；`startup_status`后续watchdog写不带上限就绪字段；均非本轮引入、不阻断放行。
- **既存r85测试**：仍唯一失败，来自`qbot/live_runner.py`额外写L0状态文件；本轮未触qbot，新增可归因失败0。

## 五、改动与验证结果

| 项 | r200 | r201 | r202 |
|---|---|---|---|
| 提交 | `c793290` | `0c7d8b0` | `46045da` |
| 改动 | 新`kernel/ghost_close_guard.py`117行；`_ghost_cleanup.py`接线12行 | `services/signal_processor.py`冲突判据+10 LOC | `kernel/external_trade_flow.py`+26 LOC；`_executor.py`宽限180→600；`global_risk.py`注释同步 |
| 新增测试 | 16例 | 10例 | 6例 |
| 定向 | 合并47 passed；更广 ghost/reconcile/tracking 238 passed | r201 10 passed；signal/HLS 7文件100 passed | r2026 passed；相关合并61 passed；更广 external/ownership276 passed |
| 全量 | 1 failed（仅既有r85）/9432 passed/1 skipped/779.76s | 1 failed（仅既有r85）/9442 passed/1 skipped/916.20s | 首跑7 failed（6条r49证据未入库，staged后28 passed；1条既有r85）/9442 passed；复核最终 **1 failed（仅既有r85）/9448 passed/1 skipped/73 warnings，911.70s** |
| 复杂度 | 592文件/275326 LOC；基线按授权刷新 | 592文件/275336 LOC；基线刷新 | 592文件/275362 LOC；基线刷新 |

- 全量命令按契约：`.venv\Scripts\python.exe -m pytest tests/ -q --ignore=tests/integration/test_capital_integration.py`。r200/r201/r202最终HEAD测试数逐轮精确增加16/10/6；唯一失败始终是既有r85（`writers=['core/kill_switch.py','qbot/live_runner.py']`），本轮无归因新增失败。
- 六项门禁最终均PASS：complexity_freeze（592/275362）、architecture_metrics（包21/环1）、blocking_rest_guard（存量9/敏感41）、dependency_guard（反向边0）、init_residue_guard（违规0）、order_mutation_audit --check（63调用点/unguarded0）；commit-msg-guard与ledger_row_gate结构/证据闭合均PASS。
- **部署实证**：`fb4e9d3` 为装载前最终文档提交，包含全部三代码提交。旧栈停前新增XRP保护仓及停栈init残留如第二节；因用户已明确批准并确认交易所SL＋3TP完整，执行带保护仓滚动重启。boot指纹 `commit=fb4e9d3 role=engine pid=27320 recorded_at=16:07:47 tree_clean=true dirty_count=0 config_dirty=[] stop_inflight_count=1`；观察31样本全绿，gate自愈，r200/r202自然确认，r201待续；回滚未触发、未push。

## 六、今日计划

1. **继续观察新栈 pid27320 / boot fb4e9d3**：下一笔自然开仓确认r199条件单保护持续正常；下一次策略动态时间/停滞退出核对是否不再出现`Signal conflict`且执行器收到reduce-only平仓并准确入账（r201自然验证）；每次条件SL/TP或本地平仓后核对 external realized/fills保持0，尤其book宽限尾过期后（r202）；若本地平仓单在途，核对`Ghost close deferred`与最终账务无0计（r200）。
2. **残余优化候选**：若r201下一次自然退出仍失败，按P1回退/修复；评估r200后的O3账单回填路径与`trades/trade_records`费用/PnL口径统一；继续评估HLS在修复后自然样本的盈亏期望与参数；排查既有API TimeoutError/慢I/O；评估append文件有界轮转、startup_status就绪字段保留、归属历史持久化以覆盖>600s首次可见前断流。
3. **人工决策**：无紧急事项；需要再改实盘环境、密钥或大额资金口径时单独告警确认。本轮未修改策略参数/config，仅执行已授权的软件开发、验证与带保护仓滚动装载。

---

# 【每日巡检日报·专项】2026-12-21 16:41～16:44 最近十笔自动开单深度审计（r203，只读）

> 口径：最近十笔**真实有成交的引擎自动开仓**（按OKX成交时间倒序）；排除外部/手动JELLYJELLY成交、reduce-only平仓/TP/SL/risk_l3、rejected/canceled零成交尝试。实际净盈亏=OKX全部开平仓 `fillPnl` 之和＋全部 `fee`（负数即成本）。  
> 权威数据：只读OKX `/api/v5/trade/fills` 273笔实际成交；对照本地 orders.db、trading.db 的 trades／trade_records。证据：[r203_last10_auto_opens_audit.out](/E:/新建文件夹/okx_quant_trading/docs/ops/_r203_last10_auto_opens_audit.out)。

## 一、结论摘要

1. **最近十笔实际全部亏损，实际净亏 −0.743532U，费后胜率0/10**。其中 HLS 6笔净亏 **−0.731620U（占98.4%）**，trend 4笔净亏 −0.011912U；SUI一个品种4笔净亏 −0.677360U（占91.1%）。
2. **HLS是主要失血源且入场前已亮红灯**：6笔全部在 `decision_context` 中为 `direction="neutral", direction_accepted=false`，理由含 `weak_adx:1H`／`timeframe_conflict`，风险标记 `path_evidence_insufficient`、校准 `insufficient_samples`、`net_ev_usdt=null`，仍被HLS本地门槛放行。6笔实际净亏、0胜，最大3笔持有27～48.5分钟后全部触及策略止损；前3笔仅存活8～24秒，手续费就吃掉净亏的72%。
3. **数据库收益账本与交易所实际不一致**：同一组10笔，交易所实际 −0.743532U；`trades.pnl_usdt` 合计 −0.770233U（多算亏损0.026701U），`trade_records.pnl−fees` 合计 −0.802329U（多算0.058797U）；`trades.win` 还把实际亏 −0.000467U 的 T1 标成唯一盈利。`trades.fees` 合计仅为实际费用的约一半，`trade_records.pnl` 有的存毛值、有的已扣平仓费，语义混用。**不能直接把这两张表当策略学习/参数优化的真值。**
4. **系统当前处于停机状态**：约16:36:12起 engine pid27320、watchdog、dashboard全部退出，app.lock/heartbeat/startup_status被清理、8080无监听；无崩溃Traceback，符合外部执行stop.py清理特征，日志不能确定操作者。交易所只读 positions=0/pending=0/algo=0，**无资金暴露**；本审计只读，未重启/改参数/下单。

## 二、当前运行与停栈状态

| 项目 | 事实 |
|---|---|
| 最后运行栈 | boot fb4e9d3，engine pid27320，r200–r202已装载；health最后可用至16:35左右 |
| 停机迹象 | 16:36:12 trading日志/main_stderr在同一秒截断，watchdog最后心跳日志16:32:48，dashboard最后访问16:35:46；全部python进程消失，app.lock／heartbeat.json／startup_status.json缺失，8080无监听 |
| 归因边界 | 无Python异常栈、无OOM/崩溃证据；watchdog若仅engine崩溃会重启，但watchdog/dashboard也同时消失，且清理文件是stop.py行为，**最可能是外部/操作者正常停栈**；无法确认谁执行。 |
| 资金/持仓 | 交易所只读 `is_testnet=False, positions=0, pending_orders=0, algo_conditional=0, totalEq≈418.17`；无持仓无挂单无孤儿条件单 |
| 最后本地风控快照 | 16:35:59 writer27320：raw=engine=418.529231U、effective_peak418.533997、daily_pnl −0.0015469U、is_paused=false、external realized0/fills0；停机后为陈旧静态文件，不能当作实时健康 |
| 操作 | 本轮只读核查，不自动重启、不修改策略/config/密钥、不人工下单；恢复实盘前建议先决定HLS处置与账本修复 |

## 三、最近十笔实际成交逐笔对账（OKX fills权威口径）

| # | 开仓成交时间 | 策略 | 标的/方向 | 开仓均价 | 平仓均价 | 数量(币) | 名义U | 保证金U | 持有 | 毛PnL U | 实际费用U | 实际净PnL U | 名义ROI | 退出/原因 |
|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 01 | 16:04:55 | trend | XRP 空 | 0.7691 | 0.76862857 | 7 | 5.3837 | 2.6919 | 311.4s | +0.003300 | −0.003767 | **−0.000467** | −0.0087% | recovered_close：新引擎恢复后分批TP＋余仓条件SL |
| 02 | 15:07:51 | HLS | SUI 空 | 0.5800 | 0.5822 | 80 | 46.4000 | 2.3200 | 1635.2s | −0.176000 | −0.046488 | **−0.222488** | −0.4795% | stop_loss：交易所条件SL |
| 03 | 13:52:57 | HLS | SUI 多 | 0.5854 | 0.5836 | 83 | 48.5882 | 2.4294 | 2910.5s | −0.149400 | −0.048514 | **−0.197914** | −0.4073% | recovered_close：交易所条件SL |
| 04 | 13:16:27 | HLS | SUI 空 | 0.5826 | 0.5848 | 83 | 48.3558 | 2.4178 | 1967.1s | −0.182600 | −0.048447 | **−0.231047** | −0.4778% | stop_loss：交易所条件SL |
| 05 | 12:29:47 | HLS | SUI 多 | 0.5853 | 0.5851 | 33 | 19.3149 | 0.9657 | 23.9s | −0.006600 | −0.019312 | **−0.025912** | −0.1342% | stop_loss：risk_l3强平（旧阈值） |
| 06 | 12:25:23 | HLS | ARB 多 | 0.10939 | 0.10932 | 176 | 19.2526 | 0.9626 | 15.6s | −0.012320 | −0.019246 | **−0.031566** | −0.1640% | stop_loss：risk_l3强平（旧阈值） |
| 07 | 12:01:23 | HLS | ARB 多 | 0.10895 | 0.10893 | 176 | 19.1752 | 0.9588 | 8.1s | −0.003520 | −0.019173 | **−0.022693** | −0.1183% | stop_loss：risk_l3强平（旧阈值） |
| 08 | 11:50:06 | trend | XRP 空 | 0.7648 | 0.7648 | 7 | 5.3536 | 2.6768 | 18.2s | 0.000000 | −0.003748 | **−0.003748** | −0.0700% | ghost_close：账本记0，但实际平仓fill/fee发生 |
| 09 | 11:30:57 | trend | XRP 空 | 0.7669 | 0.76655714 | 7 | 5.3683 | 2.6842 | 304.5s | +0.002400 | −0.005367 | **−0.002967** | −0.0553% | recovered_close：部分TP＋余仓条件SL |
| 10 | 07:31:15 | trend | XRP 空 | 0.7758 | 0.7757 | 7 | 5.4306 | 2.7153 | 27.5s | +0.000700 | −0.005430 | **−0.004730** | −0.0871% | dynamic_tp2_sl_uplift_stop |

> 说明：保本/保证金口径按标的合约面值换算（XRP 1张=100XRP、ARB 1张=10ARB、SUI 1张=1SUI）；trend为2x，HLS为20x。第10笔是交易所成交时间07:31:15的开仓order 4204607755418054657；更早07:20的开仓不属于这十笔，但其数据污染了下述本地trades表。

### 按策略/标的汇总（实际）

| 分组 | 笔数 | 毛PnL U | 实际费用U | 实际净PnL U | 实际胜率 | 说明 |
|---|---:|---:|---:|---:|---:|---|
| high_leverage_scalp | 6 | −0.530440 | −0.201180 | **−0.731620** | 0/6 | 占全部净亏98.4%；平均持有1093.4s |
| trend | 4 | +0.006400 | −0.018312 | **−0.011912** | 0/4 | 毛微正、费后转亏；平均持有165.4s |
| SUI | 4 | −0.514600 | −0.162760 | −0.677360 | 0/4 | 占全部净亏91.1%，全是HLS |
| ARB | 2 | −0.015840 | −0.038420 | −0.054260 | 0/2 | HLS、旧L3即时强平 |
| XRP | 4 | +0.006400 | −0.018312 | −0.011912 | 0/4 | trend，成本吞噬毛利 |
| **合计** | **10** | **−0.524040** | **−0.219492** | **−0.743532** | **0/10** | 费用占净亏29.5%，毛亏占70.5% |

## 四、深度发现与归因

### P1 资金/策略：HLS在未获方向确认的震荡环境中连续失血
- 六个HLS的AGI上下文：`requested_direction`与入场方向一致，但`direction="neutral", direction_accepted=false`；原因 `weak_adx:1H`、`weak_direction:1H` 或 `timeframe_conflict`，`regime="range_bound"`，`risk_flags=["path_evidence_insufficient"]`，`calibration_status="insufficient_samples"`、样本0、`net_ev_usdt=null`。策略本地`min_signal_quality`等放行，但独立方向层并未确认。
- 历史库近80笔描述性统计：HLS `direction_accepted=false` 21笔合计 `trades.pnl_usdt` −1.4551U、仅1胜；`true` 3笔 −0.0229U、0胜；旧`missing` 3笔+0.7187U为无决策上下文的更早样本。小样本、非随机对照，不能当因果证明，但“未确认方向”与当前亏损高度同向；trend不能直接类推（其false组仍微正）。
- 六个HLS中先3笔（07/06/05按时间：12:01、12:25、12:29）在旧L3阈值下8.1～23.9秒强平，价格只逆向约0.018%–0.064%，毛亏合计仅−0.02244U，但实际双边费用−0.057732U，**费用占这3笔净亏0.080172U的72.0%**。r199修正阈值后3笔（04/03/02：13:16、13:53、15:07）持有32.8、48.5、27.3分钟，均触及约0.31%–0.36%的策略止损，毛亏−0.1826/−0.1494/−0.1760，净亏−0.231047/−0.197914/−0.222488。**修掉风控误杀并没有让HLS转正，只是把亏损实现方式从“秒级风险强平”变为“分钟级策略止损”。**
- 后3笔引擎MFE约+0.064/+0.1328/+0.0996U，对应最大有利价格只约0.14%/0.27%/0.21%名义，连首档近端TP约0.6%的距离都没走到就全部回吐并打止损；1.6R保本/追踪阈值未武装。HLS双边费≈0.10%名义；20x下每笔净亏0.118%–0.480%名义，折算保证金约−2.37%～−9.59%，杠杆放大微小逆向波动。另三次HLS `dynamic_stagnation_exit`被r201缺陷误拒（已修复），不是这些止损亏损的直接原因，但拖长了持有并暴露更多逆向波动。

### P2 收益归因：三套PnL口径不一致，win标记已有假阳性
| 口径（同十笔） | 合计 | 与交易所实际差 | 主要问题 |
|---|---:|---:|---|
| OKX fills实际 `fillPnl+fee` | **−0.743532U** | 0 | 逐笔真实成交与费用，本报告基准 |
| `trades.pnl_usdt` | −0.770233U | −0.026701U | 含模型化slippage/funding/spread，各笔偏离混合；T1标win=1但实际亏；H2少算亏、H1/H3多算亏 |
| `trade_records.pnl−fees` | −0.802329U | −0.058797U | `pnl`字段语义混用：有的为毛值、有的已扣平仓费；fee多为双边而trades.fees仅约单边/一半；加总≠实际 |
| `trades.win` | 1/10 | 实际0/10 | T1实际−0.000467U却标win=1；T2 ghost_close记0漏掉真实费用−0.003748U；T3少报−0.002684U；T4 trades行qty9/entry0.776175混合了前一仓（07:20 entry）显示FIFO聚合污染 |
- `trades.fees`十笔合计0.109502U约为交易所实际0.219492U的一半；`trade_records.fees`0.219123U较接近实际但仍非精确。部分记录`pnl`正值实际为毛PnL，导致`win`判据错。直接拿这些字段训练在线学习/参数优化会学错方向，先重建归因再谈策略优化。

### P2 trend：毛边际微正但被成本抹平，小名义/高频小单不经济
- 4笔trend毛PnL合计+0.0064U，实际费用−0.018312U → 净−0.011912U。名义仅5.35–5.43U、2x，双边费约名义0.07%–0.10%。
- T1最大有利仅约0.0063U、T3约0.0084U，而完成一次往返成本约0.0054U，利润垫极薄；部分止盈（T3两笔退出）反而增加费用。趋势应减少低边距的碎片小单，优化净期望目标，不应以降费为由削弱止损/风控。

## 五、建议与下一步（按优先级）

1. **恢复前先处理HLS**：最高优先级是暂停HLS实盘，或对HLS加硬门控（至少`direction_accepted`必须为真且非`neutral`，并要求校准样本/净EV可用）；用dry-run/新样本证明费后正期望再恢复。不能因为r199/r201修复了风控误杀就照常重启HLS。
2. **先修PnL账再让策略学习**：建立以OKX fillPnl+fee为权威的日终/逐笔重算器，统一trades/trade_records的pnl、fees、win、quantity、exit_reason；对ghost_close、recovered_close和FIFO合并记录回填实际费用；暂停用当前失真字段做参数优化/归因。此次已见T1假盈利、T2零盈亏漏费、T4跨仓污染。
3. **系统当前已停机**：交易所0仓0挂单，无资金暴露。若停机是操作者有意，请保持并先决定HLS去留及账本修复；若并非有意，请确认后再按start.py恢复，不建议未经确认自动重启。
4. **降低HLS成本与换手**：若保留，重新测算TP/时间退出与可实现MFE匹配、提高入场选择性（弱ADX/区间震荡回避）、避免连续反向追单；当前双边费≈0.10%名义，对超短线20x是结构性负担。
5. **样本提示**：十笔为小样本、且跨旧pid/重启/阈值修复阶段，不构成统计显著性证明；但方向一致、逐笔可复算、与交易所对账闭合，足以作为暂停/整改HLS和修复账本的高优先级证据。
