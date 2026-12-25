# 2026-12-24 运维日报

## 09:09 启动与每日巡检（r233b 99bd8a2 已装载；P1 私网鉴权仍阻断）

### 【每日巡检日报】2026-12-24

#### 一、结论摘要
系统已于 09:03:23 启动，09:03:35 报告 Dashboard 就绪（耗时 14 秒），进程、心跳、Dashboard HTTP 均正常；但实盘**不能判定为安全可用**：启动初期本地代理拒绝连接，随后代理被外部重新拉起，OKX 私有 REST/WS 仍因出口 IP 不在 API key 白名单而 401/50110，7 把 key 在出站上全部被拒。账户权益基线取不到，引擎自 09:03:44 起 fail-closed 暂停开仓，L0 kill switch 保持 armed；交易所真实持仓、挂单和保护单状态仍无法确认，不能宣称 flat，也不能断言最后已知三张保护单仍有效。需运营者先给当前代理出口加白，或把代理钉在已加白的稳定出口。

#### 二、运行状态（状态快照截至 09:08:58–09:09:18；日志统计窗 09:03:27–09:09:18）
- **启动/就绪**：09:03:35 的 `startup_status.json`：phase=running、main_ready=true、dashboard_ready=true、dashboard_port=8080、startup_elapsed_seconds=14、launcher_pid=14072、parent_pid=12092。09:08:28 该文件被重写为另一套 schema：phase=running、pid=13996、restart_count=0、uptime_seconds=305，**不再带 main_ready/dashboard_ready 字段**；实际就绪改由 HTTP 直接确认。
- **HTTP/健康**：09:08:58 `GET /api/health` → HTTP 200，status=ok、dashboard=running、trading_engine=healthy、watchdog_phase=running、heartbeat_age_seconds=7、restart_count=0；`/api/health/readiness`、`/api/health/startup` 在 09:04:58 均为 200/healthy。该 healthy 只代表进程/心跳，**不代表私有 API、账户或交易可用**。
- **进程**：09:08:58 tasklist 中应用相关 python 共 6 个：watchdog 包装 6656→实际 1568；main 包装 13996→实际 engine **12988**；dashboard 包装 16844→实际 17128。启动初期还看到 launcher 14072/12092，随后退出，`startup_status.json` 仍保留其 PID。8080 由 17128 LISTENING；代理恢复后 7897 由 verge-mihomo 18440 LISTENING。巡检命令自身短暂产生的 DSH runtime python 不计入交易进程。
- **boot 指纹**：`boot_fingerprint.json` commit=**99bd8a2**、role=engine、pid=12988、recorded_at=09:03:27、python=3.12.4；tree_clean=false、dirty_count=7、dirty_py=[]、config_dirty=[]。7 项全部是未跟踪的 r233 docs/证据，不是运行时源码改动；仍触发启动日志 [#368] CRITICAL“脏工作树”。
- **代理/网络**：本机配置 `okx.proxy=http://127.0.0.1:7897`（无凭证）。启动后日志共有 **278 条 `WinError 10061`（代理积极拒绝连接）**，首 09:03:32.062、末 09:05:23.780；期间 REST、公共/私有 WS、账户、行情均出现失败。09:05:10–09:05:23 出现 Clash Verge 安装/服务安装及新的 clash-verge、verge-mihomo 进程（**非本助手操作**）；09:05:22/23 新进程启动，7897 恢复监听并保持到截点。09:05:32 经该代理请求 OKX 公共 time 返回 HTTP 200/code=0；**代理出口已通，失败点转为 OKX 私有鉴权白名单**。
- **心跳/数据新鲜度**：09:08:50 heartbeat pid=12988、status=running、uptime=321s、threads=19、last_update=09:08:50；09:08:58 health heartbeat_age=7s、restart=0。risk_status 09:08:53、health_status 09:08:54、position_state 09:08:46、equity_monitor_state 09:08:43、risk_gate_status/manual_protection_status 09:08:36 都在刷新。但 `conditional_orders.json` 仍是 2026-12-23T20:23:36 的旧内容、`kill_switch_state.json` 仍是 20:01:36 的状态；position_state 的刷新是失败后保留旧快照，不能当作最新交易所行情/权益。
- **交易活动（本地 DB 只读）**：滚动 24h orders 共 27 笔：filled 19、rejected 8（reject_reason 均仅记 `failed`）；最后一笔订单 2026-12-23 16:01:04。trades 共 8 笔已平仓：3 盈 5 亏，pnl_usdt 合计 **+0.030796U**，全部 strategy=trend；pnl=0 或 ghost_close 均为 **0/8**。最后成交 2026-12-23 16:01:18。自本次 boot 起新增 orders=0、fills=0、trades=0；未发生人工下单/撤单/划转。
- **配置一致性**：`ConfigConsistencyGuard.validate(config.yaml, .config_guard_baseline.json)` → valid=true、errors=[]、warnings=[]。trading 六项 allocation：trend 0.30 + grid 0.70，其余 0，合计 **1.0000**；资本比 0.85+0.15=1.00；风控阈值 max_drawdown 0.10、daily 0.02、hourly 0.007、weekly 0.05、max_total_leverage 2.0。16 个策略中启用：grid/trend=auto、ema_trend=true、donchian_breakout=true、funding_rate_enhancer=true、volatility_breakout_filter=true；high_leverage_scalp=false（mode live 但未启用），其余 false。本次启动未改 config。
- **资源/append 体量**：E: 可用约 459.2GB，系统内存 31.7GB/可用 21.6GB，无即时磁盘压力。data 下 append 文件最大：metrics_pipeline.jsonl≈97.1MB、alert_delivery.jsonl≈17.3MB、control_audit.jsonl≈5.06MB、allocation_decisions.jsonl≈4.25MB、trigger_distance_snapshots.jsonl≈3.59MB；未见本轮阈值口径，不能判定是否超阈，需持续做有界性专项。trading 日志 09:09:18 为 60.83MB（包含当日 00:xx 旧 boot 历史，**不是本轮生成 60MB**）；本轮窗口新增约 1.05MB/4534 行，详见异常清单。

#### 三、风控与资金
- **L0 kill switch**：`kill_switch_state.json` enabled=true、enabled_by=risk_monitor:margin、triggered_at=2026-12-23T20:01:36.652116、arm_class=unknown；原因是 `risk_margin value=1.0000 [UNKNOWN: 数据不可达、按上限保守处理，非实测值] threshold=0.7000 level=emergency`。按设计保护性冻结新开仓；但私有 REST 当前不可用，本机实际也无法发撤单/平仓/补挂请求，保护单是否仍在交易所侧未知。本轮未解除、未改写该文件。
- **全局风险 fail-closed**：`risk_status.json` 09:08:53：is_paused=true、pause_time=2026-12-24T09:03:44.635611、pause_owner=engine:equity_baseline、pause_reason=`Equity baseline unavailable; trading remains paused`、resume_receipt_if_requested=rejected:baseline_unavailable。current_equity=0.0、effective_peak=0、engine_equity=0.0、current_drawdown=0 都是“未取得基线”的占位，**不能读成账户权益为 0 或回撤为 0**。external_pnl_exclusion：realized_since_boot=0、fills_since_boot=0、poll_count=12、last_error=null，但整体账户基线仍未取到。09:03:44 日志 CRITICAL：`Global risk equity baseline unavailable; trading is fail-closed`。
- **最后缓存资金口径（非实时）**：position_state/equity_monitor 最后保留的 account_risk：total_equity≈221.537417U、available_balance≈220.004632U、used_margin≈1.514800U、unrealized_pnl≈−0.035200U、peak_equity≈221.743892U；最后已知值，不能作为当前账户事实，也不是最新风控判据。
- **本地仓位/保护登记**：position_state 09:08:46 仍 active `XRP-USDT-SWAP:long`，qty=**0.04**、avg_cost=0.775、mark=0.7662（缓存）、upl≈−0.0352U、strategy_name=trend。`conditional_orders.json` saved_at=2026-12-23T20:23:36：active=0、pending=0、failed=1（旧 SUI stop_loss 失败记录）。trade_records 仍有 1 条 open：id 4211431936948416513、XRP long、quantity≈**4.0**、strategy=trend、create_time 2026-12-23 16:01:01；trades 表没有 exit_time 为空的行。**本地两套账（0.04 vs 4.0）不一致仍未闭合**，且 0.04/4.0 都不能当作交易所真实张数。
- **交易所侧最后已知证据**：仍是 2026-12-23 19:54:01 full sync 1 个持仓；18:54 验收时 OKX 原生保护单为 SL qty4@0.7501、TP qty2@0.7797、TP qty2@0.7855（共 3 张）。此后全部私有查询失败；本轮**没有新的交易所真值**，不宣称 flat、不宣称保护单已撤或仍 live、不宣告风险已解除。
- **状态口径冲突**：risk_status 为 paused=true、L0 enabled=true；但 risk_gate_status 09:08:36 写 trading_paused=false、pause_source=none、global.is_paused=false。manual_protection_status 09:08:36：ownership_check_ok=true，coverage_check_ok=false 且 gaps=[]。两处均需核对，不能据单一 green 字段放行。

#### 四、异常与问题清单（按 P0→P3）
- **P0：本轮未取得新增已证实 P0 证据。** 交易所真值不可得，不能把“未证实”当作“没有”；最后已知风险敞口是小仓 XRP，但杠杆、保证金、保护状态均未实时确认。
- **P1（未解除，外部阻塞）OKX 私有鉴权全阻断**：恢复代理后的日志，`API密钥切换` 25 次、`HTTP 401 from` 25 条（09:05:09.615–09:09:10.890），含 `50110 Your IP ... is not included in your API key's IP whitelist`；实际私网请求被拒。09:05:33.087 CRITICAL：7 把密钥在出口 13.231.164.196 全部无可用白名单，整条签名通道不可用。鉴权相关行出现三个当前出口：18.181.231.57、13.231.164.196、18.178.204.202。私有 WS 2 次登录（09:05:48、09:07:44）均 error 50110 → closed 4001，成功 0；WS 登录退避已生效但认证未恢复。影响：无法确认/管理真实持仓与三张最后已知保护单、无法取得权益/保证金、无法在本机平仓或撤单；当前由 pause + 多条 hardlock fail-closed，未发现新开仓。
- **P1 伴随性保护阻断（同一根因的后果）**：16 条 CRITICAL 包含 baseline unavailable、account_unreachable、持仓同步连续 3 次失败降级、order_api_hardlock、OKX API down、account_risk_blind（账户权益从未取到）、启动同步未通过暂停新委托、Alert [agi_alert_action] 开仓链路不可用保持 fail-closed；部分告警投递三通道失败仅写 fallback。交易状态虽保守安全，但不能依赖告警触达运营者。**运营者动作：把当前出口（至少上述 3 个，且代理可能继续切换）加入 7 把 API key 白名单，或钉死一个已加白的稳定出口。**
- **P2（r234 候选，未修）熔断已生效但调用方仍高频报错/告警**：r233b 门闩 09:05:33.090 开启后持续生效；出口从 13.231.164.196 换到 18.178.204.202、18.181.231.57 时闩锁未重置，退避从 30s 观察到 95.3s、再到约 230s。但截至 09:09:18 窗口：trading 日志 4534 行/新增约 1.05MB，INFO 986、WARNING 425、**ERROR 1060、CRITICAL 16**、DEBUG 2047；其中 659 条 DEBUG 为 `[OKX-auth-circuit] skip signed request`，751 条含 auth_circuit_open，调用方 top 为 get_positions_checked 214、get_account_info 130、get_positions_async 93，order_persistence patrol+alert 各 48。09:08 单分钟 626 行/229 ERROR/139KB；09:09:17 新增 CRITICAL AGI 告警。实际网络重试已被门闩限频，但错误日志和告警噪声仍可掩蔽真实信号、拖累可观测性；应把 auth-circuit/数据新鲜度接入健康位并抑制调用方重复告警。
- **P2（存量，未修）本地账/状态口径不一致**：position_state 0.04 vs trade_records open 4.0；conditional active=0 是 20:23 旧快照，与最后已知交易所 3 张保护单不可比；risk_status paused/L0 与 risk_gate_status trading_paused=false 并存；`/api/health`=healthy 但交易实际 paused；`/api/system_status` 09:04:58 仍 ws_connected=false、redis available=false/degraded_to_memory=true、last_update=2026-12-23 19:55:32。认证恢复后须先只读对账，不能直接改 truth DB。
- **P2（工程闭环未完成）r233b 全量回归被截断、证据文档未收口**：`_r233_implementation.out` 仍写 FULL_RESULT_TBD、RESULT_TBD；`_r233_main_final_regression.txt` 头部 stamp commit=99bd8a2，但 09:08:51 只读解析仅 294 行、在测试 41% 处结束，无 pytest 汇总、无 rc 文件；没有存活的 pytest 进程。可确认的只有记录中的 compile、复杂度/架构/guard 与定向 140 passed（以及 r233a 的全量 9558 passed/仅既有 r85 failed）。**不能宣称 99bd8a2 已全量转绿**；且该代码已经随本轮启动被装载，需尽快补齐可复现的全量证据并提交剩余 r233 docs。
- **P3：** `git status` 7 个未跟踪 r233 docs/证据导致每次启动 #368 CRITICAL；boot_fingerprint 已明确 dirty_py=[]、config_dirty=[]。属证据归档/工作树卫生，不是未提交源码。另 `metrics_pipeline.jsonl` 已约 97MB，append 有界性专项继续跟踪。

#### 五、昨日改动与验证结果（跨夜 r233／r233b）
- **r233a 88c6611（00:50:12）**：`kernel/ip_rejection_recovery.py` 增全池拒绝闩锁与私有路径熔断（公共行情豁免）；`core/okx_client.py` 接入 gate，取消 WS TCP 连通即清零 retry、改为仅私有 WS `event=login code=0` 清零。r233a 实盘观察 00:51–08:45：WS 登录尝试由旧代码 1332 次/4h54m 降至 101 次（退避有效但登录成功 0），REST 仍 32,664 次 API 密钥切换、14,675 次 HTTP401 debug、5,728 条 50110，根因是代理每换出口就把全拒绝闩锁重置。证据 `docs/ops/_r233_auth_storm_evidence.out`。r233a 主树全量记录 `_r233_main_final_regression_88c6611.txt`：1 failed（既有 r85）、9558 passed、1 skipped；不能把 r233a 当成最终修复。
- **r233b 99bd8a2（08:53:45）**：去掉按 rejected_ip 更换就重置闩锁的分支；全池拒绝后闩锁跨出口保持，冷却探针若仍被拒则继续递增退避 30/60/120/240/300s，只有真实私网签名 code=0 才清零。`_r233_implementation.out` 记录新增/更新 r233 测试 9 例通过、相关 140 passed、compile/复杂度/架构/blocking_rest/order_mutation/dependency/init guards PASS。**本轮 09:03:27 启动指纹确认运行 engine 已是 99bd8a2**（不再是旧进程 88c6611）；小窗实测门闩跨出口保持、退避增至约 230s，说明 r233b 的限频机制在该场景生效；但鉴权从未成功、WS 成功 0，不能宣称恢复。
- **本轮动作边界**：只读启动检查/日志与 DB 只读查询，未执行 stop/start/重启、未改 .venv/config.yaml/.env/密钥/代理节点、未人工下单撤单划转补挂、未改 data 交易状态/truth DB、未 push。代理重新拉起是外部进程行为，非本助手；本轮新增内容仅为日报/台账文档。

#### 六、今日计划（自主闭环项／待运营者动作）
1. **待运营者（最高优先，外部阻塞）**：给 7 把 OKX API key 白名单加入当前代理出口，或把代理钉在已加白且稳定的节点（日本自动轮换出口会再次触发）。在看到真实私网 code=0 前不要解除 L0、不要把 paused 强行置 false、不要重试式重启交易栈。
2. **恢复后的第一件事（只读）**：复核 `/api/health`、boot、heartbeat；用既有只读 probe 查 OKX positions/pending/algo/balance，核对 XRP 实际仓位、杠杆、三张最后已知保护单是否仍在；再对账 position_state 0.04、trade_records 4.0、conditional_orders 旧快照。r233b 应在冷却探针取得签名 code=0 后自行清闩锁；若仍失败，保留证据升级运营者。只有在真实权益/回撤基线恢复且风险门确认后才讨论解除 pause/L0。
3. **自主离线深化 r234**：把 auth_circuit_open 状态接入健康位/数据新鲜度门和自适应循环暂停；抑制调用方（okx_client getters、order_persistence alerts、AGI 等）在门闩已开时的重复 ERROR/ALERT；统一 health 语义与 risk_gate status，降低日志与状态漂移。改前备份/提交、compile、定向/全量回归、验证后按流程装载并观察，失败回滚；本轮未直接热改生产。
4. **补齐 r233b 验证闭环**：重跑并保存 commit=99bd8a2 的完整全量回归与 rc，完成 `_r233_implementation.out` 两处 TBD；把 7 个未跟踪 docs/证据归档提交，消除“dirty=7”的启动 CRITICAL。确认没有并发写入后执行并留痕。append 有界性（metrics_pipeline 97MB）纳入后续专项。

---
**证据索引（只读）**：`docs/ops/_r233_implementation.out`（r233/r233b 实施与 TBD）、`docs/ops/_r233_auth_storm_evidence.out`（00:42–08:56 取证）、`docs/ops/_r233_main_final_regression.txt`（99bd8a2 全量截断日志）、`docs/ops/_r233_main_final_regression_88c6611.txt`（r233a 全量）、`data/boot_fingerprint.json`、`data/startup_status.json`、`data/risk_status.json`、`data/kill_switch_state.json`、`data/position_state.json`、`data/conditional_orders.json`、`data/risk_gate_status.json`、`data/manual_protection_status.json`、`logs/trading_2026-12-24.log`。DB 查询均 `mode=ro`；探针仅输出脱敏后的配置/长度，未打印或落盘任何密钥值。

---

## 10:38 r234 深化优化：认证恢复、实时健康口径、装载与新 L0 陈旧解除（续接任务）

### 一、结论摘要（阶段更新）
私有 API 已由外部恢复白名单，r233b 闩锁在 **10:03:12.470 真实签名 code=0** 时自动清零，WS 10:03:40.923 登录成功，旧 XRP open 经 ghost 账单回填 closed；独立 OKX 只读 probe 确认真实 **flat、零挂单、零算法单**。随后完成 r234 离线修复（认证门闩降噪、本地短路不污染网络健康、risk_gate 真实导出全局暂停、health 明确 degraded/ready 口径）、主树权威全量 **9568 passed/仅既有 r85 failed/1 skipped**，并按备份→stop→复核→start→观察装载 **2bf6a13 / engine pid9752**（就绪10s）。装载后新引擎真实权益约241.7656U、risk is_paused=false、flat；唯一阻止交易的旧日 L0 已按运营者令牌解除（第1次因新发现的控制面启动幂等竞态被 duplicate_skipped，定位后用新 rid 重试成功，磁盘 enabled=false、health 转 ok/trading_ready=true），释放后240s+12样本稳定，无新成交/新仓。

### 二、运行状态
- **认证/账户恢复（外部环境变化）**：r233b 门闩自09:05:33保持到10:03:12，在 `/api/v5/account/positions` 私有成功时写“私网签名通道恢复…清零全拒熔断状态”；故障窗09:03:27–10:03:12.469共38,951行（ERROR13,009/WARNING3,189/CRITICAL41/DEBUG19,007），实际仅40次密钥切换、40条HTTP401，门闩短路DEBUG10,766；恢复后至10:14:31无任一鉴权拒绝。权益读取此前连续失败236次后恢复；XRP本地旧open由账单回填：pnl_usdt约−0.0547U recovered_close、qty4、ghost ledger delta−0.05472340/fee0.00152340；10:03:16仓位同步恢复并清掉1条本地仓位。完整 `docs/ops/_r234_recovery_evidence.out`。
- **恢复后、装载前真值**：10:14:10/10:29:09只读OKX probe：positions0、pending0、conditional0、move_order_stop0；USDT eq/avail/cashBal≈241.747435U、frozen0，totalEq≈241.4756U。旧进程risk_status已真实current_equity≈241.7656U但is_paused仍true（#354基准备用仍须显式global_resume sticky），旧risk_gate_status却false，旧health ok但kill仍true——r234修复目标被现场再次确认。
- **r234装载**：代码 `2bf6a13`；备份 `backups/trading_pre_r234_apply_20261224_102915.db` 136,237,056B quick_check=ok/35表、orders备份28,078,080B quick_check=ok。stop 10:29:20在途0/6进程退出/端口8080释放；Start-Process hidden10:29:32，boot10:29:39 commit2bf6a13/pid**9752**/dirty_py[]/config_dirty[]；ready10:29:43 **elapsed10s**，进程树 start14796→16488；watchdog16488→10420→10024；main16488→3308→**9752**；dashboard16488→8968→22736。
- **新引擎实测**：启动初health HTTP200/status=degraded/trading_ready=false/trading_paused=false/pause_source=none/kill_switch_enabled=true/trading_engine=healthy/restart0（旧L0是唯一未就绪项）；新engine真实同步后risk eq≈241.765632U/effective_peak241.76563249U/is_paused=false/reason null/writerpid9752；WS 10:29:53.234 login successful；新boot至10:30:23 ERROR0、所有auth拒绝标记0，PRIVATE_AUTH_BLOCKED=False。
- **L0释放与观察**：第1次10:30:27 rid `r234-load-release-fa875d6ac29a` API返回success但engine 10:31:01记duplicate_skipped（根因与修复建议见问题清单）；第2次10:32:16新rid `r234-load-release-1bd57c53ed8b`，10:33:22审计 `applied:proof_verified`、磁盘enabled=false/enabled_by=ops_agent_r234:sha256:306ca828/authorization.receipt=applied:proof_verified。随后`/api/health` HTTP200：**status=ok、trading_ready=true、trading_paused=false、pause_source=none、kill_switch_enabled=false、risk_state_updated_at=10:33:22.260789、heartbeat_age1–7s、restart0**。释放后10:33:32–10:37:13 12样本×20s+10:37:36复核全绿；当前risk eq≈241.76562U、peak241.76563249U、pausedfalse；position_state count0/positions[]、conditional active0、ext fills0/realized0。
- **日志/DB**：r234新boot截至10:37:36共 **2,075行/约0.415MB**（INFO906/WARNING142/ERROR2/CRITICAL16/DEBUG1009）；无auth_circuit_open/401/50110/WinError10061/位置同步失败/网络降级。ERROR2仅①10:32:01 deferred_signals_waiting（L0尚待执行，1条待授权）②10:37:01 position_manager账户检查单次TimeoutError（后无重复）。CRIT16均为已知启动/豁免/解L0事件（脏docs#368 1、#486种子1、manual_override豁免11币+发布1、L0解除1+告警1），无新增auth/风控异常。DB 10:37:51只读：orders仍18563/maxrowid18563/maxcreate12-23 16:01:04，新boot后新orders0；trades363最新exit10:03:14.867（ghost回填）；trade_records closed861/pending_fill3历史占位、无open；ledger records_synced5。释放后尚无新成交/新仓，自然开平仓链路待后续真实样本验证。

### 三、风控与资金
- 恢复后 risk_sticky pause 已由新boot正常清掉（boot不继承旧pause，真实私网可用→新engine paused=false）。旧L0为2026-12-23T20:01 risk_margin=1.0000 UNKNOWN（API不可达保守值）自武装，现真实used_margin0/flat/权益真实，触发原因失效；在风险未暂停、真实基线>0、本地flat无活跃条件单前提下，按 `KILLSWITCH_DISABLE_TOKEN`运营者确认接口解除并留审计/告警，未手写state JSON。旧pause若仍需解除应走 operator global_resume而非此L0门；本次新boot后无需额外global_resume。
- 当前 kill_switch enabled=false、authorization=applied:proof_verified、rid `r234-load-release-1bd57c53ed8b`、actor_token_fp sha256:306ca828；risk_status is_paused=false、current/effective>0、current_drawdown约0、daily≈−0.000005U、consecutive_losses0；risk_gate_status trading_paused=false/pause_source none/last_update10:33:22+，global块为真实get_status输出；health trading_readytrue。未改阈值/资金分配/仓位模型/密钥/代理，未人工下单/撤单/划转。
- 最后本地账已收口：交易恢复前XRP由OKX账单回填close（10:03），position_state清空、conditional orders空、无open record；pending_fill3为10月历史占位。释放L0后未有新仓/新单/成交，也无保护单需求（flat）。

### 四、异常与问题清单（P0→P3）
- **P0：无新增。** 恢复/装载/释放窗口均未发现资金损失或错误方向开仓。
- **P1（已解除）私有API白名单阻断 → 已恢复**：外部恢复白名单；r233b在真实code0清闩，账户/WS正常。独立probe与引擎都确认flat/0挂单/0algo；不再宣称风险未知。r233b在线验证完成，r233a“换出口重置”已由r233b修正。
- **P2（新发现，待r235）控制面启动早期L0解除幂等竞态**：CommandDispatcher/ControlCommandGate在首次自动恢复轮询(约start+60s)才惰性构造；_replay读control_audit.jsonl所有request_id，包括dashboard HTTP层先写的queued/applied:operator_token回执，于是同rid被误判已处理→engine记duplicate_skipped，API却回success/immediatefalse。本次发生于boot后47s；闸门初始化前。第2次新rid已成功，资金安全未受损（此间更保守L0仍启用），但运营者可能被假成功误导。建议r235：replay只计消费者已执行(control_channel/source dashboard结果applied)才入seen，或启动即初始化gate/控制通道，并加“启动60s内解除L0”回归。
- **P2（既有/部分r234a）**：r234a已完成门闩日志节流、调用方ERROR副本过滤、本地短路不污染网络计数、health语义与risk_gate导出修复；全量/定向/装载验收通过。未做所有调用方通用告警/自适应循环硬暂停（r234b候选）；认证恢复后未触发，不夸大已完成。窗口仅单次TimeoutError，不阻断；自然开仓/保护单/退出链路待真实成交样本验证（当前flat无新orders）。
- **P3**：r234装载时启动#368只报dirty docs13；本轮已归档提交，boot指纹为装载时快照tree_cleanfalse但dirty_py[]/config_dirty[]，不代表源码未签收。开发worktree全量13failed已查明全是缺.env/data手动覆盖夹具的环境假红，权威主树结果仅r85；后续全量仍应带主树夹具或构造等价测试环境。

### 五、本轮改动与验证结果
- `2bf6a13` fix(r234)：新`kernel/auth_noise_filter.py`43行（仅丢ERROR级且含结构化auth_circuit_open的调用方副本，真实错误与门闩自身告警保留）；`kernel/ip_rejection_recovery.py`+40（30s汇总warning替代每次DEBUG、suppressed计数、is_auth_circuit_response/private_auth_blocked）；`core/okx_client.py`+8（async positions本地短路立即break，不睡/不重试/不记网络失败）；`core/account_manager.py`等行数（门闩时不再重复None warning）；`risk/global_risk.py`+19（真实get_status供exporter）；新`dashboard/trading_health_view.py`48行（health HTTP200=liveness，status degraded除非risk_gate存在且未暂停且kill已知false；缺文件unknown/not ready）。不改交易决策/阈值/config/密钥。
- 新测试10例；定向88 passed（含r233/r169/r49/r74）；compile、complexity PASS599文件/277940LOC（显式+165：新模块91+存量挂钩74，理由在commit message）、architecture PASS包21/环1、blocking_rest PASS9/41、order_mutation PASS65/65、dependency PASS0、init PASS0。
- 权威全量主树 `_r234_main_final_regression.txt`：**1 failed(existing r85),9568 passed,1 skipped,114 warnings,458.53s**；mutation marker10:20:58 commit2bf6a13 files1449 check CLEAN（启动后零.py/基线保存）。r233b全量收口：`_r233b_full_regression_rerun.txt`初次8failed（6 r49因_r233证据untracked、1 r74基线277775≠277773、既有r85）；`1726e8f`提交证据并把主树复杂度基线显式刷到277773后，失败78项中77 passed仅r85仍红；随后主树加入r234重跑仅r85。`_r233_implementation.out`两处TBD已据实改写；7个r233证据/基线已入库。
- 装载证据：`_r234_implementation.out`、`_r234_recovery_evidence.out`、`_r234_backup.out`、`_r234_pre_load_probe.out`、`_r234_stop.out`、`_r234_poststop_check.out`、`_r234_start.out`、`_r234_l0_release_attempt1.out`、`_r234_l0_release_attempt2.out`、`_r234_load_observation.out`、`_r234_post_load_probe.out`、`_r234_db_post.out`、`_r234_load_acceptance.out`。未push；提交后若仍dirty仅本轮新增docs待归档。

### 六、今日后续（自主闭环／观察）
1. 保持 r234/pid9752运行，不额外重启；继续观察自然开仓→保护单→退出链路与实时health/risk_gate/权益一致性；有新成交核对交易所/本地账。
2. r235优先修控制面启动幂等竞态（上述P2），加boot60s内解除回归；再补r234b通用自适应/告警门及append有界性专项。
3. 当前已解除旧L0并恢复trading_ready；若认证/权益再度异常，按r234 health degraded及既有fail-closed立即保护，不强行恢复。

---

## 10:42 r235 深化优化：修复控制面 queued 审计回执被误当已处理，导致首笔 L0 解除被 duplicate_skipped

### 【每日巡检日报】2026-12-24（r235 阶段，10:39–10:42 只读快照）

#### 一、结论摘要
实盘已恢复健康可用：白名单恢复后 r233b 闩锁由真实私网 code=0 清除，10:03 ghost 账单把最后 XRP 旧仓回填平仓（净−0.0547U，recovered_close），独立只读 OKX 确认 flat、零挂单、零 algo；r234 已于10:29装载并10:33:22按运营者令牌解除陈旧 L0，`/api/health` 10:39:36 已 `status=ok/trading_ready=true/kill_switch_enabled=false`。本轮发现并离线修复 r234 验收中新暴露的控制面 P2：dashboard 先写的 `queued:` 入队回执被引擎惰性重建的 `ControlCommandGate` 误当已处理，使第一笔 L0 解除被 `duplicate_skipped`（L0 仍 armed 更保守，无资金损失，但 API 回 success 却不生效）；r235 提交 ad1cf1c 已 ff 主树并验证，**尚未重启装载**，当前运行仍为 r234/pid9752。

#### 二、运行状态（10:39 只读；本轮未重启）
- `/api/health` 10:39:36：HTTP200、status=ok、trading_engine=healthy、dashboard=running、watchdog=running、heartbeat_age=5s、restart_count=0、trading_ready=true、trading_paused=false、pause_source=none、kill_switch_enabled=false、risk_state_updated_at=10:38:45。
- boot_fingerprint：commit=**2bf6a13**、engine pid**9752**、recorded10:29:39、tree_dirty=13全部为装载时未跟踪r234 docs、dirty_py=[]、config_dirty=[]。当前 master HEAD 已是 **ad1cf1c**（r235代码），但进程未重启仍在 r234，故 r235 未生效。
- 本地状态：position_state 10:38:52 positions={}（flat）；conditional_orders active=0 saved10:39:34；orders total/maxrowid=18563、max create_time仍2026-12-23 16:01:04，r234 boot后新订单0；trades363、最新exit_time=10:03:14（恢复时ghost账单回填）；trade_records 仅3条10月历史 pending_fill，无 open。交易所10:14独立只读 probe flat/0挂单/0 algo；10:37复验一致。恢复后尚无自然新开仓/成交样本。

#### 三、风控与资金
- risk_status 10:38：current_equity≈241.76562U、effective_peak≈241.76563249U、is_paused=false、pause_reason=null、restart0；external realized/fills=0。
- kill_switch_state：enabled=false、enabled_by=ops_agent_r234:sha256:306ca828、receipt=applied:proof_verified、request_id=`r234-load-release-1bd57c53ed8b`、actor token fp sha256:306ca828；10:33:22按运营者 token 经控制通道成功解除，未直接改 JSON。
- 第一笔解除请求 `r234-load-release-fa875d6ac29a`（10:30:27）未生效的审计证据见 `_r235_control_audit_replay.out`：offset从命令末尾越过，engine 首次 poll 记 duplicate_skipped；第二笔新 rid 于10:33:22 applied。期间 L0 保持 enabled=true（更保守），无资金风险。

#### 四、异常与问题清单（P0→P3）
- **P0：无新增。** 恢复、认证、独立probe、r234装载及 L0 释放窗口未发现资金损失/错误方向开仓。
- **P1（已解除）私网白名单阻断**：外部恢复白名单，r233b在线证实真实签名成功清闩；r234装载后 WS login code=0；新boot无401/50110/rotate/auth_circuit_open，当前 flat、健康。
- **P2 r235 已离线修复：控制面 queued 回执污染幂等门**：`ControlCommandGate._replay` 将所有带 request_id 的审计行视为已处理，包括 dashboard 在命令入队后立即写下的 `queued:control_channel...` 非终态通知；gate 首次在 auto_recovery 第一次轮询（启动约60s后）惰性构造时回放该行→ should_process=false → dispatcher 记 duplicate_skipped 并前移 offset，唯一命令永久跳过。r235 修复为仅跳过 `result.startswith("queued:")` 的回放记录，实际 applied/enabled/duplicate 仍跨重启去重；不改变交易决策/阈值/令牌门。
- **P2 既有/后续**：r234a 的通用告警/自适应循环硬暂停未做（认证恢复后未触发）；append 型 metrics_pipeline ~97MB 有界性、其他调用方噪声后续专项；交易恢复后的自然开仓→保护单→退出链路仍需等真实成交样本。
- P3：无新增源码风险；boot指纹13条dirty是归档前docs，已由r234文档提交清理；r235装载时预计仅新增本轮docs。

#### 五、本轮改动与验证结果
- `ad1cf1c` fix(r235)：`core/control_audit.py::_replay` 只忽略 queued 通知，保留真实处理结果幂等；新增 `tests/unit/test_r235_control_audit_queued_replay.py` 2例。红证2failed→绿2passed；定向 r235/control_audit/control_channel/r80/r84/r85/r49 共 **82 passed (14.94s)**；compile、complexity PASS（599文件/277939 LOC<=基线277940）、architecture PASS、blocking_rest PASS、order_mutation PASS65/65、dependency/init PASS。
- 全量主树提交前首跑（默认环境，marker `_r235_mutation_marker_precommit.json` stamp10:39:32 commit ad1cf1c）：**8 failed / 9563 passed / 1 skipped / 624.39s**。除既有r85外=6条r49（ledger证据`_r235_*`未git add）+1条r74 census（实际LOC277939 vs 暂存基线277940等值；complexity本身PASS）。显式刷新基线为277939、归档证据后中间一次仍7failed（6条r49因最终回归日志/marker尚未git add，7b07782已归档）；最终干净主树重跑（默认环境，marker `_r235_mutation_marker.json` 起点11:00:17 commit7b07782）：**1 failed（既有r85）, 9570 passed, 1 skipped, 90 warnings in 522.96s (0:08:42)**；零新增红，py_mutation_guard CLEAN（rc=0）。
- 证据：`docs/ops/_r235_control_audit_replay.out`、`_r235_implementation.out`、`_r235_main_final_regression.txt`。本轮未 stop/start/重启、未改.env/密钥/代理/config/data交易状态/truth、未人工下单撤单划转、未push；运行仍 r234/pid9752。

#### 六、下一步
1. 待用户明确确认维护窗口后装载 r235（当前 r234/pid9752 健康、flat、可继续自然运行，不紧急重启），装载后复核一次 queued→applied 的控制面顺序或单元回归对应线上版本，观察 health/risk/日志无回归。
2. 继续观察 r234/r235 下自然交易开平仓与保护单链路，确认实际成交。
3. 后续 r236 候选：把 auth-circuit/数据陈旧硬门接入自适应循环和通用告警、append 文件有界性专项。

---

## 11:16 r235 装载验收通过：控制面 queued 回执误判修复已上线

### 一、结论摘要
r235 离线修复完成权威全量 **9570 passed、1 skipped、仅既有 r85 failed**（522.96s）、mutation CLEAN；11:10按完整流程备份→停栈→独立复核→启动，**boot `682c030`（含r235代码`ad1cf1c`）/ engine pid23112 / ready10s**。新boot无认证失败、health始终 `ok/trading_ready=true`、risk真实权益约241.76559U、pausedfalse、killfalse、flat零挂单，240s+观察稳定。r235代码已在运行进程生效（控制面重放正确性由2例单测+干净全量佐证；未人工发测试控制命令）。**实盘自然开仓/保护单/退出仍未出现真实成交样本，不能宣称已实测。**

### 二、运行状态
- 装载前r234/pid9752 health ok/ready、risk eq241.76558806U/pausedfalse、positions[]、orders新0，确认flat可维护。在线备份 `trading_pre_r235_apply_20261224_111007.db` 136,294,400B quick_check ok/35表、`orders_pre...`28,078,080B ok。预装载独立OKX只读probe11:10:09：USDT eq/avail/cashBal241.74743504U、frozen0，positions0/pending0/conditional0/move_order_stop0，PRIVATE_AUTH_BLOCKED=False。
- stop.py 11:10:15 rc0：在途单0、清理launcher壳后6进程全退、app.lock/heartbeat/startup清理、8080释放；独立复核零okx进程、无8080 LISTENING。11:10:26 hidden启动，boot指纹11:10:33 **682c030/pid23112**/dirty4仅本轮_r235证据文件/dirty_py[]/config_dirty[]；11:10:38就绪10s。进程树：start22940→8896；watchdog8896→21512→16440；main8896→10024→**23112**；dashboard8896→10420→14876。
- 观察窗11:10:48–11:14:29共12样本×20s+11:14:44/11:15:17/11:15:59复核：heartbeat pid23112始终running、age3–4s、restart0、uptime至320s+；每次HTTP200 statusok/trading_readytrue/trading_pausedfalse/pause_source none/kill_switch_enabledfalse/restart0；risk_gate自11:11:54后持续刷新；WS11:10:48.991登录成功。新boot日志至11:15:59共1776行（INFO828/CRIT14/DEBUG832/WARN99/ERROR3）；auth_circuit_open/HTTP401/50110/rotate/WinError10061/position_sync_aborted/network_degraded全0。
- 新boot risk writer23112；样本0（11:10:48）risk current_equity0为种子过渡、effective_peak241.76558446U、pausedfalse，11:11:08起真实current≈241.76558456U→11:15:54 eq241.76558748U/effective_peak241.76559437U/pausedfalse/reasonnull。position_state11:15:48刷新positions=[]；conditional saved11:15:50 active0；post-load独立probe11:14:43仍flat/0挂单/0algo/PRIVATE_AUTH_BLOCKEDFalse。DB11:15:16只读：orders maxrowid18563/maxcreate12-23 16:01:04，r235 boot后orders0；trades363/maxexit10:03:14.867、records closed861/pending_fill3历史/无open、ledger records_synced5。释放L0后至本轮约42分钟仍无自然新开仓/成交，待真实样本。

### 三、风控与资金
- r235重启未触发新暂停：kill_switch保持enabled=false、risk is_paused=false、当日PnL微负、drawdown≈0、consecutive_losses0、ext realized/fills0/poll至12/last_error None；无人工解除动作或令牌调用。position_state account used_margin0/unrealized0/available241.747435U；真实权益与外部只读probe一致（引擎USDT口径）。
- ERROR3均为**偶发API TimeoutError**且每条单次不同路径：11:12:05 order_synchronizer full_sync_positions；11:12:47 position_manager sync positions(streak1/3)；11:14:35 account_manager update_pending_orders。无连续重试风暴、无同点复发；position_state于11:13:48/11:15:48成功刷新且flat，risk/账户持续更新，heartbeat/WS正常。伴随slow patrol I/O 0.58–7.17s等延迟告警，与r234新boot已见偶发超时同类，不阻断。CRIT14全为启动已知事件：脏docs#368 1、同步前#486种子1、manual_override liveness豁免11symbol各1+发布摘除1=12（观察窗内；后无新增）。无auth/风控新故障。
- **新发现P2（r236候选，不阻断）** boot极早期health可能读到上一进程遗留的risk_gate/kill文件：11:10:38–11:10:48 health已ok/readytrue，而新risk仍种子0/尚未真实同步，risk_gate还是旧进程11:09:59快照；11:11:08 risk真实、11:11:54 gate新写后才是真ready。期间引擎初始化未实际发单，无资金损失；建议health readiness校验risk_gate/risk_status的boot-writer或新鲜度，启动期返回degraded/starting，不能只看旧文件布尔。

### 四、异常与问题清单（P0→P3）
- P0：无新增，无资金损失/错误方向开仓。
- P1：无新增；私有鉴权持续正常（WS成功、零401/50110/auth噪声），flat权益可读，L0false/risk未暂停。
- P2 r235已修复并上线：控制面启动早期queued非终态回执污染幂等门。`core/control_audit.py::_replay`忽略result以`queued:`开头行，真实applied/enabled/duplicate仍跨重启去重；2例新测红转绿，定向82passed，主树最终9570passed仅r85。首次全量8failed（6 r49证据未add+1 r74 census基线差1+r85）及中间7failed（6 r49最终日志未add+r85）均证据/基线收口，最终干净重跑2026-12-24T11:00:17 marker commit7b07782为1failed/9570passed/1skipped/90warnings/522.96s，mutation CLEAN。
- P2新发现：r234a health readiness极早期读旧快照的短暂假阳性（见三），需r236加freshness/boot-writer门。
- P2/P3既有：r234b通用调用方/自适应循环硬门、append文件有界（metrics_pipeline~97MB）、自然交易长于42min零开单原因与偶发API超时slow I/O观察；本轮未解决，不夸大。
- P3：启动#368 dirty4仅本轮证据docs未提交；归档后git clean，boot指纹是装载时快照仍显示dirty4/dirty_py[]/config_dirty[]，不代表源码未提交。

### 五、本轮改动与验证结果
- 代码 `ad1cf1c`（在r234 2bf6a13之上）只改`ControlCommandGate._replay`一行逻辑+docstring+新测72行；最终文档/基线/证据提交 d6134e5、7b07782、682c030。complexity基线刷新至277939（原277940，-1）、599文件；架构包21/环1、blocking REST9/41、order_mutation65/65、dependency0、init0 全PASS；主树权威全量 `_r235_main_final_regression.txt` 见上。
- 验证/归档证据：`_r235_pre_load.out`、`_r235_stop.out`、`_r235_poststop_check.out`、`_r235_start.out`、`_r235_load_observation.out`、`_r235_post_load_probe.out`、`_r235_db_post.out`、`_r235_load_acceptance.out`。当前git HEAD在本段落盘提交后更新，运行代码/进程仍682c030/ad1cf1c、engine23112。
- 本轮执行范围：只做r235计划内重启和只读监控/备份/独立probe/DB只读；未人工下单撤单划转、未改.env/密钥/代理/config/阈值/truth，未push。非计划外重启。

### 六、今日后续
1. 保持r235/pid23112运行，继续观察偶发API超时与slow I/O是否收敛、真实自然成交开平仓与保护单链路；出现新成交核对OKX/本地journal/ledger。
2. r236优先：health启动期快照新鲜度/boot-writer校验，避免旧risk_gate让新boot短暂假ready；继续r234b自适应硬门与append有界性专项。
3. 若认证/权益异常，沿用r233b/r234的fail-closed、health degraded与运营者令牌处置，不擅改阈值/密钥。

---

## 12:12 r236 深化优化：health 就绪增加当前 boot 身份与 risk_gate 新鲜度门

### 【每日巡检日报】2026-12-24（r236 阶段，12:12 快照）

#### 一、结论摘要
r235 已装载运行（boot 682c030 / pid23112），实盘当前健康、flat。本轮修复 r235 装载验收暴露的 P2 可观测性漏洞：新 boot 极早期 `/api/health` 可能读上一进程遗留的 risk_gate_status 而短暂误报 `ok/trading_ready=true`。r236 新增当前 boot 身份校验 + 时间新鲜度门（timestamp缺失/坏、boot pid不匹配、boot前快照、未来时间、超过180s均 degraded），保留 r234 既有暂停/kill语义与纯函数契约。提交 **0bbf9a0** 已 ff 主树、干净全量 **9579 passed / 1 skipped / 仅既有 r85 failed**、mutation CLEAN；**尚未重启装载，运行仍 r235/pid23112**。

#### 二、运行状态（12:11:58 只读）
- `/api/health`：HTTP200、status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、kill_switch_enabled=false、pause_source=none、heartbeat_age=5s、restart_count=0、risk_state_updated_at=12:11:34。
- boot：commit=682c030、engine pid23112、recorded_at=11:10:33；heartbeat pid23112、status=running。master HEAD=0bbf9a0（r236代码+测试），未装载。
- 本地状态：position_state 12:11:44 positions={}；conditional active=0 saved12:11:46。orders 18570 条，r235 boot后新增7笔（均 trend 买入，**全部 rejected**：11:24/11:29/11:38/11:41×2/11:49 六笔 `rejected_by_cost`，12:00:10 一笔 `failed`，无 exchange_order_id）；trades 仍363，最新 exit_time=10:03:14回填，无新开/平仓成交；trade_records 无 open。
- 11:56–12:00 实盘经历短时代理/网络抖动（HTTP401/Timeout/网络恢复撤单0，auto_recovery各步骤延迟）；12:00:11 risk_gate恢复刷新后，12:11 health重新一致。该窗口 auto_recovery 输出间隔一度约3分29秒（risk_gate 11:56:42→12:00:11），flat 无新仓，无资金损失；说明快照新鲜度门确有必要。

#### 三、风控与资金
- kill_switch_state：enabled=false（10:33:22运营者token解除，保持）；risk_status 12:11:46：current_equity≈241.76554U、is_paused=false、pause_reason=null。无新成交，无浮盈浮亏持仓；账户/权益真实可读。
- 7笔 trend 尝试中6笔被成本门拒绝、1笔网络失败；未形成挂单/成交或风险敞口。未人工下单、撤单、划转或改仓。

#### 四、异常与问题清单（P0→P3）
- **P0：无新增。**
- **P1：无新增；私有鉴权在11:56–57短暂401抖动后自动恢复，r233b门闩在真实code0时清零，后续正常。**
- **P2（r236 已离线修复）启动期假 ready**：r235装载时 11:10:38–48 health 已 ok/ready，却读旧 pid9752 的 risk_gate.last_update=11:09:59，新 pid23112 的gate直到11:11:54才写出。另11:59:54实测 gate已192s未刷新而旧 health仍ok/ready，12:00:11才刷新。r236要求gate时间戳可解析、boot_fingerprint.recorded_at/heartbeat.start_time pid一致、gate不早于本次boot开始（2s容差）、不未来>5s、年龄≤180s；否则 trading_ready=false 且 reason明确，/api/health自动degraded。kill_switch_state是持久状态不做年龄门。derive_trading_health两参返回保持原契约。
- **P2/P3既有**：r234b通用自适应硬暂停、调用方通用告警抑制、append文件有界性、自然成交样本（当前0新成交）仍待后续；无新增资金风险。r235运行中的网络抖动/偶发API超时继续观察。
- P3：无新增。

#### 五、本轮改动与验证结果
- `0bbf9a0` fix(r236)：新 `dashboard/health_freshness.py`（72行纯函数状态机）；`dashboard/trading_health_view.py` assess 加 boot/heartbeat读取与 freshness字段/ready降级（derive纯函数不动）；新 `tests/unit/test_r236_health_boot_freshness.py` 9例（pre_boot实际时间戳回放、fresh、stale_age、future、pid/metadata fail-closed、timestamp缺失/坏、暂停语义保持）。红9failed→绿9passed；r234+r236 19passed；扩展 health/dashboard/r99/r234共 **129 passed（16.46s）**。
- 门禁：compile PASS；complexity显式刷新 **600文件/278022 LOC**（+83：新模块72+view接线11，无超长函数增长）；architecture/blocking_rest/dependency/init/order_mutation 全PASS。
- 主树干净全量（先ff 0bbf9a0、后写本证据，未预引用：`_r236_main_final_regression.txt`）：**1 failed（既有r85多写者）, 9579 passed, 1 skipped, 90 warnings in 547.77s (0:09:07)**；py_mutation_guard marker起点12:02:27 commit0bbf9a0 **CLEAN**。真实快照正演11:59:23 age≈160.97s→freshTrue；>180s将degraded，与上述191s窗口吻合。
- 证据：`docs/ops/_r236_health_freshness_evidence.out`、`_r236_implementation.out`、`_r236_main_final_regression.txt`。本轮未 stop/start/重启、未改.env/密钥/代理/config/data/truth、未人工动单、未push；运行仍 r235/pid23112，r236未生效。

#### 六、下一步
1. 保持 r235/pid23112 运行，继续等待自然成交并核对；不紧急重启。
2. 待用户明确确认维护窗口后装载 r236（0bbf9a0），启动早期核对 `/api/health` 的 risk_state_reason/ready 变化：新gate前 degraded，gate写出后ok；若auto_recovery>180s未刷新则degraded、刷新恢复。
3. 后续 r237 候选：r234b自适应循环硬门/调用方通用告警去重、append文件有界性专项；持续观察 proxy/API 抖动是否形成新模式。

---

## 12:37 r237 深化优化：risk_gate 导出独立轻量循环，避免重恢复循环拖旧导致健康抖动

### 【每日巡检日报】2026-12-24（r237 阶段，12:37 快照）

#### 一、结论摘要
r237 修复 r236 新鲜度门与现有长恢复循环之间的耦合：将 `risk_gate_status` 导出从重恢复循环尾部解耦为独立轻量任务（启动等多60s初始化，其后每30s），防止网络/对账等正常耗时把唯一风控状态文件拖到>180s而误触发 degraded。提交 **82be03f** 已 ff 主树；干净主树全量 **9583 passed、1 skipped、仅既有 r85 failed**，mutation CLEAN；**未重启装载，运行仍 r235/pid23112**。
**实盘告警（P1，外部代理/出口问题复发）**：12:28:33 L0 因 `risk_margin value=1.0000 [UNKNOWN:数据不可达、按上限保守处理，非实测值]` 自动重申 armed；12:37 health=degraded/trading_ready=false/kill_switch_enabled=true（risk_paused=false，eq≈241.76555U）。12:37日志仍见出口176.34.33.65等返回50110并数次恢复/超时，属代理节点轮换到未加白出口的间歇白名单/网络不稳定；当前无持仓、无新成交，更保守安全。**不应急于强制解除L0；需先稳定代理出口/加白，再只读确认真实保证金和flat后按运营者流程处理。**

#### 二、运行状态（12:37:27 只读）
- health：HTTP200、status=**degraded**、trading_engine=healthy、trading_ready=false、trading_paused=false、kill_switch_enabled=true、pause_source=none、heartbeat_age=3s、restart_count=0、risk_state_updated_at=12:36:44；boot 仍682c030/pid23112。
- kill_switch_state：enabled=true、triggered_at=12:28:33.514、reason 明示 risk_margin UNKNOWN=1.0(阈值0.7) emergency；enabler=risk_monitor:margin。risk_status：paused=false、equity≈241.765551U；L0是独立更保守冻结。
- 仓位：position_state 12:36:34 positions={}；conditional active=0 saved12:37:19；orders 18570（无新于12:00:10的订单，先前7笔均rejected），trades363（无新成交），trade_records无open。12:37 auth日志多个出口50110/HTTP401与note_success交替，REST超时/持仓同步降级仍在；未人工平仓/改仓。

#### 三、风控与资金
- L0 armed（12:28:33，自动保护，非本轮新代码装载）；risk paused=false但health因L0为degraded/trading_ready=false，没有假ok。无持仓，故无裸仓/资金损失；但私有API间歇不可用，当前不能宣称风控读数实时完整。
- 真实/缓存权益约241.76555U（risk_status 12:37:07）；无新成交/资金划转。原L0历史10:33解除已于12:28自动重新武装，原因和审计已写入kill_switch_state/告警。
- 本轮未人工调整L0、未重试式重启、未改密钥/代理节点；只有文档/代码。

#### 四、异常与问题清单（P0→P3）
- **P0：无新增。** 无持仓、无错误方向开仓、无资金损失。
- **P1（当前生效，外部代理/白名单间歇复发）**：12:28:33 L0因margin UNKNOWN自动armed；12:37出口176.34.33.65/其他日本自动IP间歇50110/HTTP401/Timeout，部分请求成功后又失败；health degraded/trading_ready=false。它与r228/r234相同的代理运行模式有关：日本自动每次建连出口变化，白名单并非所有出口覆盖。**需运营者把代理钉在稳定已加白出口，或将当前出口全部加白；在此之前L0保持armed是有意保护，不解除、不重启式重试。**
- **P2（r237 已离线修复）风险快照导出节拍受重恢复循环拖累**：11:56:42→12:00:11 risk_gate 209s未刷新（auto_recovery后半段各网络/对账等待），r236会正确判stale degraded但健康引擎会抖动。r237新增独立risk_gate_export任务：初始60s、稳态30s，轻量只写内存快照，不调交易所；auto_recovery原导出保留兼容。r236+r237一起装载后正常稳定时age≤30-60s，若独立循环自身死亡则r236仍fail-closed degraded。
- **P2/P3 既有**：r234b通用自适应硬暂停/告警抑制、append有界性、自然成交样本（当前无新成交）仍待后续；本轮r237不触及这些。

#### 五、本轮改动与验证结果
- `82be03f` fix(r237)：`orchestration/scheduler/_monitoring.py` 注册独立 `risk_gate_export` 任务并新增 `_risk_gate_export_loop`（initial60s→每30s调用既有导出，异常不杀循环）；新 `tests/unit/test_r237_risk_export_loop.py` 4例（独立多轮导出、异常继续、接线/default30、旧调用兼容）。红3failed→绿4passed；联合 r97/r169/r234/r236/clock_skew **128 passed (11.65s)**。
- 门禁：compile PASS；complexity显式刷新 **600文件/278044 LOC**（+22：_monitoring注册+新方法；无冻结函数增长）复核 PASS；architecture/blocking_rest/dependency/init/order_mutation全部PASS。
- 主树干净全量（先ff82be03f、后写证据，默认环境，marker起点12:28:11 commit82be03f）：**1 failed（既有r85多写者）, 9583 passed, 1 skipped, 90 warnings in 537.41s (0:08:57)**；mutation CLEAN 启动后零.py/基线保存。证据 `_r237_risk_export_loop_evidence.out`、`_r237_implementation.out`、`_r237_main_final_regression.txt`。
- 未stop/start/重启，未改.env/密钥/代理/config/data/truth，未人工下单/撤单/划转，未push；运行仍r235/pid23112，r236/r237未装载。

#### 六、下一步
1. **运营者/系统稳定性最高优先**：处理代理自动轮换到未加白出口的问题（钉稳定出口或覆盖当前出口白名单）。L0当前armed是保护，不强行解除；当前flat无仓。
2. 恢复稳定后只读probe核对真实保证金/权益/positions/algo；确认无UNKNOWN再按运营者授权流程解除12:28的L0并观察。
3. 不紧急重启；待用户确认维护窗口后一并装载 r236（0bbf9a0）+r237（82be03f），观察启动期gate新鲜度、health degraded→ok与L0/暂停一致性；失败回滚到682c030。
4. 后续 r238 候选：复核代理出口固定策略与白名单探测、通用自适应硬门、append专项；持续核对新成交样本。

---

## 12:42 r238 预检：只读OKX probe成功且flat，但引擎路径仍间歇50110/超时，暂缓解除L0与维护装载

### 【每日巡检日报】2026-12-24（r238 预检阶段，12:42 快照）

#### 一、结论摘要
按用户给定条件执行第一步只读确认：**独立 OKX probe 成功，账户 flat、零挂单、零算法单、USDT可用241.747435U、frozen0、保证金占用0**。但**不满足“出口稳定后”**：同一时间引擎日志仍持续出现出口176.34.33.65 的50110/HTTP401、TimeoutError、网络恢复交替（12:38–12:41命中170行）。因此**未解除12:28:33的L0 KillSwitch、未重启、未装载r236/r237**；当前保持L0 armed保护、health degraded、无持仓无资金损失。需要运营者把代理钉稳定并覆盖白名单后再复核。

#### 二、只读探针结果（12:41:04）
- 独立 OKXClient（仅GET account/positions/pending/algo，无写接口）：PRIVATE_AUTH_BLOCKED=False；ACCOUNT_OK=True。
- 账户：totalEq=241.4706100115；USDT eq/cashBal/availBal=241.7474350383、frozenBal=0、upl=0、eqUsd=241.4525031675；eq−avail≈0 表示未占用USDT保证金。
- 仓位/订单：POSITIONS_OK count=0；PENDING_OK count=0；ALGO conditional count=0；ALGO move_order_stop count=0。该次探针角度确认真实flat、无保护单历史遗留。

#### 三、运行与稳定性证据（12:41:11）
- health：HTTP200/status=degraded/trading_engine=healthy/trading_ready=false/trading_paused=false/kill_switch_enabled=true/heartbeat_age=9s/restart0/risk_state_updated_at=12:40:39；boot仍682c030/pid23112。
- L0：12:28:33 armed（risk_monitor:margin，margin=1.0 UNKNOWN），保持；risk_status equity≈241.76554U、pausedfalse。
- 引擎实际路径（与探针不同连接/出口）：12:40:54 HTTP401 account/balance；12:40:56/57短时note_success；12:40:59/41:04/41:06 TimeoutError；12:41:01再次50110 positions（出口176.34.33.65不在key指纹d11e65c0白名单）；12:41:07再次短时恢复。12:38:00–12:41:11 trading日志665行中鉴权/网络相关170行。说明日本自动代理轮换到未加白出口，仅部分请求偶发成功，不能把一次probe成功当持续稳定。
- 无新成交/无新订单：orders18570、trades363、position_state positions={}；无资金损失。

#### 四、处置与问题清单
- **未执行的动作**：未调用 `/api/kill_switch/toggle`、未使用/改运营者token、未直接改kill JSON；未stop/start/重启、未装载r236/r237；未人工动单/划转、未改.env/密钥/代理/config/data/truth；未push。
- **P1（仍生效，外部代理/白名单间歇）**：引擎路径间歇50110/Timeout，L0因UNKNOWN margin保持armed；health degraded。探测面单次成功不等于引擎观测面稳定。**运营者需固定代理到稳定已加白出口，或将所有轮换出口加入7把key白名单。**
- **P2/P3（既有）**：r236（就绪新鲜度）、r237（独立gate导出）已在主树验证未装载；r234b通用自适应硬门、append专项、自然成交样本后置。无新增代码。

#### 五、验证与留痕
- 只读脚本输出与日志证据落盘：`docs/ops/_r238_preflight_probe.out`（包含账户/仓位/algo值与引擎间歇错误时间线）。
- 本轮为条件式预检，无代码/配置变更、无需重跑全量；主树代码仍为r237后状态（HEAD=b0617b6+本轮docs提交），运行未动。
- 解除L0前复验建议：连续≥5分钟日志无HTTP401/50110/Timeout/网络降级，且gate刷新稳定；再连续两次probe均为ACCOUNT_OK/POSITIONS_OK/flat/margin0；之后按运营者token流程解除并观察health→ok。否则保持L0。

#### 六、下一步
1. **运营者**：稳定代理出口/补齐白名单（重点：176.34.33.65及其他自动轮换出口）；这是恢复交易的前提。
2. 稳定性达标后再次只读probe与日志窗口复核；再按运营者授权令牌解除12:28的L0，观察health从degraded→ok。
3. 用户明确确认维护窗口后，再走完整停栈/备份/启动装载r236+r237并观察；当前不紧急重启。
4. 后续候选：代理固定出口/白名单探测、通用自适应硬门、append有界性与自然成交验证。

---

## 13:10 r238 执行闭环：固定稳定出口→两次probe确认→解除L0→维护装载r236+r237→观察PASS

### 【每日巡检日报】2026-12-24（r238 执行闭环，13:10 快照）

#### 一、结论摘要
已按给定顺序完成：**①固定代理到稳定出口 118.166.5.177（Taiwan2）→②连续5分钟引擎日志0鉴权/网络错误 + 两次独立只读probe均flat/保证金0→③按运营者token流程成功解除12:28 L0，health degraded→ok→④在维护窗口备份/停栈/独立复核/启动，一次性装载r236（0bbf9a0）+r237（82be03f），boot 2125f5d/engine pid18492/tree_clean；r236在首gate写出前正确degraded(pre_boot_snapshot)，13:06:35新gate后自动ok；r237独立导出约每30s，观察16/16样本ok。当前运行健康、flat、L0 false、可交易，未触发回滚。**

#### 二、稳定性前提与代理固定（非API密钥变更）
- 原GLOBAL=“2x专线-日本-2”出口在176.34.33.65与16.76.137.47间轮换，前者不在白名单导致反复50110/UNKNOWN；故之前一次probe成功仍拒绝解除L0。
- 通过运行中mihomo named-pipe read-only/逐节点验证（每候选3次egress+7把key各一次只读 GET account/balance，无写交易接口、无打印凭据）：日本-1/3、香港1–3、新加坡1–3、台湾1等均非全7成功；日本cdn1仅2/7且SSL抖动；**台湾2|5倍率|勿跑大流量：3/3 egress=118.166.5.177、7/7 keys code0**。
- 12:57:02将运行中GLOBAL固定为“台湾2|5倍率|勿跑大流量”；固定前选择“2x专线-日本-2”已留档可回退。该节点有5倍率/勿跑大流量提示，仅作临时稳定出口；长期可把118.166.5.177加白/选更合适节点后由运营者决定。未改订阅/端口/系统代理/密钥。
- 12:57:20–13:02:28带时间戳日志640行：HTTP401/50110/TimeoutError/NETWORK-DOWN/私网通道恢复日志均**0**；13:02:34与13:02:53两次独立只读probe：ACCOUNT_OK、USDT eq/avail=241.7474350383、frozen0、margin占用0、positions/pending/algo全0。满足“出口稳定后”条件。

#### 三、12:28 L0解除与health恢复
- 13:03:25调用运营者授权端点 `/api/kill_switch/toggle` enable=false，使用环境KILLSWITCH_DISABLE_TOKEN/ DASHBOARD_TOKEN（不打印不落盘），request_id=`r238-l0-release-9479541b28d0`，by=ops_agent_r238；API回success/immediate=false，命令入队。
- 13:04:06 engine消费：control_audit同rid `source=dashboard result=applied:proof_verified`；13:04:07轮询kill_switch_state确认enabled=false，slept42s。未直接改JSON，未手动动仓。
- 解除后health连续3次：status=ok/ready=true/paused=false/kill=false/restart0。**health实测由degraded→ok**。

#### 四、维护装载（备份→停栈→复核→启动）与实验验收
- 备份（SQLite online backup API）：`trading_pre_r236_r237_apply_20261224_130432.db` 136,404,992B quick_check ok35表；`orders_pre_r236_r237_apply_...db` 28,106,752B ok1表；附conditional_orders/kill_switch_state状态副本。回滚目标上一稳定代码682c030+本轮备份。
- 13:04:49 stop.py rc0：停前在途单0；6进程全部退出；清app.lock/heartbeat/startup；8080释放；独立Get-CimInstance应用python0/端口无LISTEN。13:05:06 Start-Process Hidden启动launcher23476。就绪约8s（13:05:17 startup=running/mainTrue/dashTrue）。
- 新boot指纹：**commit=2125f5d（r236+r237代码）、engine pid=18492、recorded_at=13:05:12、tree_clean=true/dirty_count0/dirty_py[]/config_dirty[]**；无dirty docs启动CRITICAL。核心进程 watchdog6412→17956，main1900→18492，dashboard11832→2156。
- **r236实测**：13:05:17–13:06:29 health=degraded/readyfalse/freshfalse/reason=pre_boot_snapshot（risk_state_age70s→142s，旧gate13:04:06来自r235）；13:06:35.262新boot首次写出risk_gate；13:06:49 health=**ok/readytrue/pausedfalse/killfalse/fresh=true/reason=fresh/readyReason=null/restart0**。证明首gate前不再假ready、新gate后自动恢复。
- **r237实测**：13:05:34.927日志 RiskGate export loop started；新boot gate时间戳：13:06:35.262→13:07:05.270→13:07:35.270→13:07:45.142(auto兼容额外写)→13:08:05.306→13:08:35.328→13:08:47.546→13:09:05.334→13:09:35.338→13:10:05.326；独立任务每约30s稳定写，相邻最大间隔≤30s，gate age观察窗8.27–29.59s，远小于180s。
- 观察窗13:07:33–13:10:04共16样本×10s：16/16 HTTP status=ok/trading_engine=healthy/readytrue/killfalse/fresh=true/restart0/hb age0–10s；risk_eq≈241.76552U恒稳、risk_paused=false；pos_count0、cond_active0、orders仍18570且max_create=12:00:10（新boot后0订单）、trades363无新成交。13:10:08/23复核同健康；uptime≈300s。
- 新boot13:05:06–13:10:02日志：RiskGate export loop started1、TimeoutError5（孤立偶发，未持续、未使health降级）；HTTP401/50110/auth_circuit_open/NETWORK-DOWN均0。装载验收PASS，未回滚。
- **延长观察13:12:54–13:15:56（13样本×15s，`_r238_load_observation_ext.out`）**：13/13 http=ok/ready=true/paused=false/kill=false/fresh=true/restart0，hb_age1–7s，risk_eq≈241.7655355–241.7655420U，pos0/cond0，orders仍18570 maxcreate12:00:10，boot2125f5d/pid18492/dirty0；gate约每30s持续推进（13:12:35→13:13:05→…→13:15:35），全程HTTP401/50110/auth_circuit_open/NETWORK-DOWN仍0，TimeoutError累计5未新增。新boot至13:15:56约10分44秒稳定；一次独立采样恰逢gate原子替换短暂读空但health同刻仍fresh true，下一拍恢复，不影响公开健康输出。

#### 五、改动/证据
- 环境操作：mihomo GLOBAL由2x日本-2改为台湾2；12:28 L0按token解除；执行维护停启装载r236+r237。代码/文档HEAD=2125f5d启动时clean；未改业务阈值/策略/config/密钥。
- 新增证据：`_r238_proxy_pin_and_l0_release.out`、`_r238_load_acceptance.out`、`_r238_proxy_candidate_trial.out`、`_r238_probe_stable1/2.out`、`_r238_release_l0.out`、`_r238_backup.out`、`_r238_stop.out`、`_r238_start.out`、`_r238_startup_health.out`、`_r238_load_observation.out`（后述文件提交在本段文档同批）。
- r236/r237代码全量证据分别见`_r236_main_final_regression.txt`（9579 passed/仅既有r85）与`_r237_main_final_regression.txt`（9583 passed/仅既有r85）；本轮装载为完整维护流程，备份/门禁齐全。

#### 六、下一步观察
1. 保持r236+r237/pid18492运行，继续观察≥10–15分钟健康、gate每30s刷新、L0/paused一致性与自然交易；当前flat无新成交。
2. 运营者决定长期出口策略（建议把118.166.5.177加白或钉稳定节点；注意台湾2节点5倍率提示），若切回原节点需重新验证稳定性；如认证/权益再次异常则L0应自动保护、health degraded，按既有token流程处置。
3. 后续r239候选：自然开仓→保护单→退出实证、通用自适应硬门、append有界性专项；当前不额外重启。

---

## 14:16 r239 自然交易实证：ARB真实全周期完成，暴露陈旧手动豁免捕获引擎仓与退出记账隔离

### 【每日巡检日报】2026-12-24（r239 自然交易实证，14:16 快照）

#### 一、结论摘要
装载r236+r237后出现**首个真实自然trend全周期**：13:39 ARB long开仓→自动SL/TP→13:41策略TP1部分退出→13:45 algo TP再减→14:07策略动态止损全退，交易所最终flat。实证发现并立即处置两项缺陷：**（1）P1 陈旧`manual_override ARB:short`登记在引擎自己开多后被liveness重新当成手动仓，20分钟579次跳过保护同步，交易所旧SL/TP仍按初始5.2张而实际已减到1.1张**；14:02先挂正确1.1张新SL并撤旧超量SL，14:07仓位由引擎动态止损自然全退，当前交易所algos已空。**（2）退出后暴露独立P1/P2记账缺陷：ghost回填三次`journal_snapshot_missing`、ledger_quarantine id2未解决，ledger只有两笔partial fills缺最后1.1张退出，trades与trade_records同trade_id的qty/pnl/fees/exit_reason不一致**。已提交r239代码修复第一条根因（2fdcfe1，未装载），全量9590 passed/仅既有r85；记账缺陷待r240。原列“通用自适应硬门/append有界性”优先级低于本轮实盘P1，尚未开工，顺延。

#### 二、自然样本证据（详细见 `_r239_natural_trade_audit.out`）
- 开仓：13:39 trend ARB-USDT-SWAP long，订单4214046094093168641 buy限价成交**52 coins=5.2张@0.10681**（日志fill_px0.1068，sizing原56.158742 coins掩码到52），TradeJournal qty52 margin2.78U；真实交易所成交。
- 初始保护：SL algo4214046535099068418 **5.2张@0.1034**；TP algo4214046671430725633 2.0张@0.1075、4214047122804944897 2.6张@0.1083、4214047561025826817 0.6张@0.1092；均reduceOnly live，量合计5.2张=初始仓位，说明初始保护完整。
- 第一段退出：13:41策略TP1订单4214050069555163137 sell market成交**2.1张/21coins@0.10695**，ledger claim`okx_fill:4214050069555163137:410797269` records_synced，gross0.00294/fee0.001122975；剩余31coins=3.1张。
- 第二段退出：13:45 algo TP成交**2.0张/20coins@0.10749**，order4214057955651989505/tradeId410798463，ledger claim`okx_fill:4214057955651989505:410798463` records_synced，gross0.0136/fee0.0010749；剩余11coins=1.1张。trades曾新增closed行qty41、exit_price0.10749、pnl_usdt+0.014342125、fees0.002197875、exit_reason take_profit。
- 最终退出：14:06:58日志`Dynamic stop triggered: ARB ... initial stop=0.1069 price=0.1069`；14:07:02订单**4214101882899771393** sell ARB成交@0.1069（策略自身动态止损，不是14:02手工rescue SL）。14:07:04日志`Position fully closed gross0.0008 fee0.0006 netPnL -0.0009 winTrue reason:stop_loss`。14:11只读probe：OKX positions=[]、ARB algos=[]；本地positions={}、conditional active={}，当前无仓无残留保护单。
- Journal口径注意：中间记录pnl_usdt为扣退出费后已实现、不扣开仓费；开仓费在trade_records累计fees字段。最终两表不一致见下，切勿直接引用任一pnl当最终净收益。

#### 三、P1 实盘缺陷与保护性处置
- 根因：`data/manual_override_positions.json`仍有2026-12-20登记的`ARB-USDT-SWAP:short` qty-22.4（手动仓早已不在，但文件保留）。13:39:57 liveness日志`ARB-USDT-SWAP 交易所侧重新出现持仓 ⇒ 回到保护集合`——只按instId在场，把引擎自开ARB long当成该手动short的在场证据。
- 后果：13:39–13:59日志共**579次** guard跳过：条件单交易所侧同步346、SL上移同步200、心跳补挂31、止盈后SL上移1、孤儿保护循环1。仓位从5.2→3.1→1.1张时，交易所旧SL仍5.2张、TPs2.6+0.6张，本地conditional map同样记旧量；r231正常对账被manual_override guard整条挡住，自动跟踪/保护实际失效风险。
- **立即处置（14:02:32–36）**：备份conditional_orders.json；独立probe确认真实long1.1张后，**先成功挂新的reduceOnly SL 1.1张@0.1034，algoId4214092895580041217、algoClOrdId `r239SLrescueARBlong01034`、live已验证**，再撤旧超量SL4214046535099068418（sCode0）。最终交易所新SL1.1 +旧TP2.6+0.6 live；未人工开/平仓或改仓位方向，旧TP暂未改。14:07引擎自然全退后新SL/旧TP均已不在live，当前安全。
- 14:02–14:13期间health持续ok/readytrue/pausedfalse/killfalse/freshtrue；无L0/暂停。风险equity最终约**241.77735U**，无仓位。

#### 四、退出后的独立记账异常（未修，r240首要）
- 14:07:19/40、14:08:00 ghost回填分别pnl0.0008/0.0122/0.0043；每次`r228 GHOST QUARANTINE [journal_snapshot_missing] ARB-USDT-SWAP 4214046094093168641: ARB-USDT-SWAP no snapshot`，ledger_quarantine新增**id2 ARB journal_snapshot_missing resolved=0**；日志称未写任何金额。14:08:11 ghost_close清理本地open1个。
- `authoritative_fill_ledger`仍只有两笔partial fills（TP1卖出2.1张、algo TP卖出2.0张）records_synced，**没有14:07最后1.1张动态止损退出fill**；7条ledger全records_synced不代表整笔交易完整入账。
- `trades`表同trade_id最终行：quantity52.0、entry0.10681、exit0.10688、pnl_usdt0.013466866U、fees0.002785715U、exit_reason stop_loss、exit_time14:07:04.671640（覆盖/合并先前的qty41/pnl0.014342125行）；`trade_records`同id：status closed、quantity11.0、pnl0.014342125、fees0.004974935、exit_reason **ghost_close**、close_time14:08:11.818926。两表qty/pnl/fees/exit_reason/close_time明显不一致。
- 当前flat故不影响即时仓位/资金安全，但破坏收益归因/账本真实性；应作为r240首要修复，禁止把0.013466866或0.014342125或隔离金额当最终已核实净收益。已保留所有日志/DB只读证据。

#### 五、本轮改动与验证
- 代码提交 **2fdcfe1**（基于ac807a7；已ff主树，未重启装载）：`kernel/manual_override_liveness.py`新增纯函数`filter_positions_for_manual_liveness`；`orchestration/scheduler/_override_liveness.py`新增`positions_for_liveness`并在liveness_loop的to_thread持仓查询后过滤。规则：仅当引擎账本engine_book_symbols明确持有该symbol且交易所行方向不匹配任何已登记手动方向，才从手动在场口径剔除该行；同向真实手动仓/双向仓/方向未知/结构异常/engine book不可用均原样保留fail-closed；symbol级处置豁免本身不变。残留边界：同向陈旧登记无法区分，仍保守保护。
- 新`tests/unit/test_r239_override_engine_owned_liveness.py`7例（陈旧反向行忽略、真实手动still present、同向保留、未知/异常fail-closed、scheduler读取侧、loop端到端释放、engine book缺失保守）；红ImportError→绿r2397+既有r38 16=**23 passed**。更广相关13文件157 passed/1 skipped/仅3failed因worktree缺被忽略live whitelist文件的环境问题。
- py_compile PASS；complexity显式刷新**600文件/278124 LOC(+80)**复核PASS；architecture/blocking_rest/dependency/init_residue/order_mutation全PASS。
- 主树先ff2fdcfe1后干净全量（默认环境、marker起点14:05:04 commit2fdcfe1）：**1 failed（既有r85多写者）, 9590 passed, 1 skipped, 91 warnings in644.88s(0:10:44)**；零新增红；py_mutation_guard **CLEAN**。
- 证据：`_r239_natural_trade_audit.out`、`_r239_implementation.out`、`_r239_rescue_sl.out`、`_r239_probe_live.out`、`_r239_main_final_regression.txt`、`_r239_mutation_marker.json`。

#### 六、异常清单与下一步
- **P0：无。** 当前flat、L0false、readytrue、无新增资金损失。
- **P1 已缓解/离线修复未装载**：陈旧手动反向登记自我捕获，r239 2fdcfe1待重启装载验证。当前无仓，不需要紧急接管保护；加载后将观察liveness两轮内ARB released、r231保护同步恢复（对空仓仅验证不再被保护；若有新仓则按真实quantity对账）。暂未获维护窗口重启确认，**未重启**；未改whitelist/密钥/代理/阈值，未push。
- **P1/P2 待修**：退出ghost记账隔离未解决（见四），列r240首要；修前任何PnL汇总应标注账本不完整。
- **P2/P3 顺延**：通用自适应硬门、append日志有界性尚未开工；自然交易实证已完成并发现上述问题，优先级让位于真钱安全与账本完整性。

---

## 16:49 r241 交易量恢复深化：解除粘性自锁→真实XRP自然开仓/TP1；启动基准有界重试＋候选池补齐ema_trend主流币，已装载验收PASS

### 【每日巡检日报】2026-12-24（r241 交易量恢复深化与装载，16:49 快照）

#### 一、结论摘要
用户指令「量化核心交易量不足，深化」。只读审计先定位两个可证的量能断点：**① 15:13 外部重启后，单次启动基准读取被代理握手超时打断（15:14:42），随后 15:15:19 已重试成功，但 #354 设计把暂停留成需显式 global_resume 的粘性自锁，至 16:25 已压掉 107 条开仓信号（15 时 53、16 时 54），15:14:42–16:24:52 零新委托**；**② 解锁后旧候选池 `{XRP,SUI,ARB}` 与 auto 聚焦实际选中的 `ema_trend`（只做 BTC/ETH）冲突：16:25:31–16:42:39 共 24 条 ema_trend BTC/ETH 信号（各 12）被 `symbol_not_focused`，未能进入 EV/成本门，而 7d/14d/30d 账本中 ema_trend 是近期仍正期望的少数线之一**。按运营者常驻授权，16:25:31 经 dashboard intervention 通道显式 `global_resume`（receipt `applied:equity_self_lock`），**旧进程在暂停解除后 8 分钟即产生真实 XRP-USDT-SWAP trend 开多并自动 TP1 部分止盈，说明解锁直接恢复了真实成交**；同时提交并装载 **e302496**：启动基准改为持久自锁前的 3 次有界重试（约 1s/3s；一旦仍失败，粘性自锁与显式恢复契约不变），并把 **BTC/ETH 加入候选池 symbol 白名单**，其余策略/仓位/EV/成本/风险阈值一律未动。**r241 已 ff 主树并完成备份→停栈→独立启动→观察：boot e302496 / engine pid 8020 / tree_clean=true，启动约 12s，31 样本中前 8 个为设计内 pre_boot_snapshot degraded，gate 首写后 23/23 ok、0 paused、0 kill；全量 9596 passed、仅既有 r85 failed、mutation CLEAN**。当前**不是 flat**：XRP 多仓 1 笔仍在，交易所独立 probe 两次均见 SL 与 TP live，资金与仓位安全覆盖；r241 候选池效果已在分配层观测到（旧阻断 `symbol_not_focused` 消失，转为正常的 `single_position_limit`/`strategy_not_focused`），但单仓名额被现有 XRP 仓占用，**尚未出现由 r241 新开放 BTC/ETH 直接带来的新成交，不能提前记功**。

#### 二、运行状态（16:48:50–16:49:02 实测）
- **进程/就绪**：新 boot 指纹 commit **e302496**、engine pid **8020**（wrapper 22096、launcher 6412、watchdog 19224、dashboard 9316），recorded_at 2026-12-24T16:43:04，tree_clean=true、dirty_count=0。startup_status phase=running、main_ready/dashboard_ready=true、startup_elapsed=9s，launcher 从 16:42:58 起约 12s 就绪。`/api/health`（16:49:02）HTTP200：status=**ok**、trading_engine=healthy、trading_ready=true、trading_paused=false、pause_source=none、kill_switch_enabled=false、risk_state_fresh=true、risk_state_age≈28s、pause_reason=null、restart_count=0、heartbeat_age≈7s。
- **就绪门实测**：16:43:21–16:44:33 共 8 样本因 r236 要求当前 boot 新 gate 而正确 degraded（reason=pre_boot_snapshot，首 2 样本 risk_eq 仍为占位 0，第 3 起为真实约241.7667U，**trading_paused 始终 false**）；r237 独立导出首写 16:44:33.913，16:44:43 样本转 ok/ready=true/fresh=true；**16:43:21–16:48:25 共31样本：8 degraded（全在首gate前）、23 ok、0 样本 paused=true、0 kill、0 dirty**。新 gate 连续推进：16:44:33.913→16:45:03.908→16:45:34.274→16:46:03.066→(auto 16:46:04.294)→16:46:34.293→16:47:04.316→(auto 16:47:06.124)→16:47:34.307→16:48:04.292→16:48:12.804，稳态相邻最大约30.4s，远小于180s。期间日志仅3条孤立 TimeoutError，无 HTTP401/50110/NETWORK-DOWN/auth_circuit_open、无 fail-closed 自锁。
- **权益/回撤**：risk_status 16:48:47：current_equity≈**241.762690U**、initial_capital≈241.766696U、effective_peak≈241.766696U、current_drawdown≈**0.00166%**、daily/hourly/weekly_pnl≈−0.004005U（**仅运行口径，r240账本隔离未修不得当最终审计净收益**）、consecutive_losses=0、is_paused=false、pause_owner=unknown:no_reason。独立 probe 16:48:46：ACCOUNT_OK/POSITIONS_OK/PENDING_OK、PRIVATE_AUTH_BLOCKED=false；totalEq=241.482269、USDT eq=241.7443136、cashBal/avail=239.7745636、frozen=1.96975、upl≈−0.0125、估算占用保证金≈1.96975U。
- **仓位与保护（当前有仓，非flat）**：交易所 probe 16:44:48 与 16:48:46 两次均见 **POSITIONS_OK count=1：XRP-USDT-SWAP long，pos=0.05、avgPx=0.7929、upl≈−0.009→−0.0125、margin≈1.98225、isolated**；PENDING_OK count=0；conditional count=2 同ID live：**SL algo 4214406818799792133，sz=0.05、slTriggerPx=0.7815**；**TP algo 4214400507378905089，sz=0.03、tpTriggerPx=0.8249**；move_order_stop=0。本地 position_state 16:48:21 同方向/均价，strategy_name=trend、quantity=0.05、mark≈0.7905、unrealized≈−0.012、margin≈1.98225；conditional_orders saved16:48:59 active=2（TP quantity3.0@0.8249 / SL quantity5.0@0.7815，均status=live）、pending=0、failed=0。**注意本地与 OKX 数量字段口径不同（本地订单/持仓曾记7、5；exchange pos/sz记0.05、0.05/0.03），本报告按原值分别引用，不混加换算。** 新 boot 日志 16:43:40 `Recovered stop loss registration for XRP-USDT-SWAP long qty=5.0000 entry=0.7929 strategy=trend`，16:44:48/16:48:46 两次独立探针确认算法单仍在交易所 live；未人工开/平/撤/改任何仓单。
- **成交/量能**：16:48:31 本地 orders 总18587（boot后新增0）、trades总365（boot后新增0）。今日自然交易新增为 r241 装载前（旧 pid8608）暂停解除后产生：见下节；r241 装载后约5.5分钟尚在保护性单仓持有，无新开平仓成交。

#### 三、量能不足的只读证据与处置
1. **P1 粘性自锁直接归因（已解除）**：r238 后 pid18492 在15:13被外部重启/替换；新 pid8608 的 `risk.start()` 仅调用一次 `_initialize_equity()`，15:14:00.8开始、15:14:42.917 `get_account_info` 报 ProxyError(SSL handshake timeout)，15:14:42.920 exchange account info unavailable → CRITICAL fail-closed，写入 `pause_journal` site=start。**15:14:44.08 同进程日志 `Proxy health restored`、15:15:19.665 `#354 权益基准重试成功，暂停保持…须运营者显式 global_resume`；说明只是首调瞬时失败，不是权益缺失或持续断网**。自锁一直保留到16:25:31.934；窗口内仅 `signal_rejected` 109 条，其中107条 reason 完全等于 `trading_paused:global_risk:Equity baseline unavailable; trading remains paused`（最早可见15:16:57、最晚16:24:52），0 order_placed/filled。L0 仍 false，故不是 KillSwitch。
2. **显式恢复（已执行，真实成交正证）**：16:25:17独立只读 probe：ACCOUNT_OK/POSITIONS_OK count0/PENDING_OK count0/conditional0/move_stop0、USDT eq=avail=241.759182U、frozen0；intervention status 显示 owner=engine:equity_baseline、resume_receipt_if_requested=applied:equity_self_lock。16:25:31 POST `/api/intervention/global_resume`（DASHBOARD_TOKEN只读.env使用，未打印/落盘）→ 16:25:31.934 pause_journal `resume` receipt=applied:equity_self_lock、解除前原因即为上述自锁、pid8608、source=dashboard_web；随后 health degraded→**ok/readytrue/pausedfalse/killfalse**、risk_gate paused=false。**`_r241_resume.out` 末行的 `APPLIED False` 只是该探针30s轮询没等到 gate 文件刷新（旧导出节拍30s），不是恢复失败；pause_journal事件、risk_gate最终false和health ok三证闭合。**
3. **恢复后的真实自然交易（属旧 pid8608，r241装载前）**：16:33:16.614 FUNNEL pass XRP-USDT-SWAP/trend/long；16:33:26.432 Order executed 订单**4214396625298894849 buy XRP-USDT-SWAP @0.7932**；16:33:35.040 Position opened long @**0.7929**, qty **7.0000**, margin **2.78U**, fee **0.0028**, strategy=trend；orders.db 该单filled、quantity=filled_quantity=7。16:38:03.232 Take-profit action tp1（日志qty=1.60、price≈0.7933），16:38:12.070 Order executed 订单**4214406210155950081 sell**，orders.db requested quantity1.6、filled_quantity2.0、status filled；16:38:32.128 Order filled @**0.7935**；trades 新增该trade_id的tp_tp1部分行：entry0.7929/exit0.7935/qty2.0/pnl_usdt≈**+0.0004065**/exit_time16:38:14.94（本地journal口径），trade_records仍open、剩余quantity5.0；交易所实际剩余pos=0.05。**这是一次真实的引擎自然开多+自动部分止盈；但利润仅约0.0004U、当前浮亏约−0.0125U，不能宣称收益已改善，且该笔不是e302496装载后新开的。**
4. **更深层的量能断点：候选池与auto聚焦策略错配（r241配置已解）**：旧配置 `candidate_pool={XRP,SUI,ARB}`，priority `[grid,ema_trend,trend,…]`，auto按动态权重/生产性轮换会选中 `ema_trend`；而 `ema_trend` 实际只产 BTC/ETH 信号，二者不在旧池→`_evaluate_open_core` 在池外直接 `symbol_not_focused`（r241前8分钟仍复现）。`_r241_evidence_summary.out`：旧pid解锁后16:25:31–16:42:46共28条 allocation_decisions，其中**ema_trend BTC-USDT-SWAP 12条、ETH-USDT-SWAP 12条全部 allowed=false/symbol_not_focused/allocation0**；只有1条grid XRP allow（随即EV veto）和1条trend XRP allow（就是上述真实成交）。独立EV只读复算 `_r241_ev_audit.out`：当前14d EV门对grid XRP/SUI/ARB均reject（edge −1/−5.16/−5bp、ratio −0.04/−0.14/−0.27），对ema_trend BTC/ETH为pass（样本不足/prior，未触发拒单）；近7/14/30d账本ema_trend BTC/ETH均正（7d BTC+0.1402/4笔、ETH+0.0060/1笔；14d +0.0774/+0.0060；30d +0.1865/+0.3961）。因此选择**只补 symbol 白名单**而非放松EV/成本/仓位门，让被错配压制的ema_trend高置信信号能继续走既有下游闸门。
5. **r241上线后的分配层验证（尚待仓位空出后看实际fill）**：新boot 16:43:48起首3条ema allocation（BTC 2、ETH 1，另16:45:11 ETH）已是 `allocation=1.0`、allowed=false reason=**single_position_limit**，表明symbol门与聚焦匹配已通过，只因XRP单仓占用被合法限额挡住；随后正常轮换出现 strategy_not_focused（也在symbol之后）。截至16:48:31，boot后 allocation 9条：single_position_limit 5（ema 4+grid1）、strategy_not_focused 4（均ema）、**symbol_not_focused 0**；orders新增0/成交0。此为配置已装载生效的机制正证；不能把它说成已新增成交量。
6. **仍未放松/未解决的量能因素**：① grid SUI/ARB 的 `negative_net_expectancy` 策略级veto与 grid XRP 的 EV/成本veto仍生效（日志r241观察窗 GRID_COST_VETO 6条），属负期望保护，本轮未动；② `single_position=true` 保留，现持仓合法占位，不能为凑成交放宽；③ 代理偶发TimeoutError（5分钟窗3条）仍存在但未使health降级、无401/50110；④ r240账面退出隔离仍未解决，影响收益归因不是当前仓位执行；完整成交闭环需续做。

#### 四、r241 改动与验证
- **提交 e302496**（基于master `77b3642`，已ff主树）：① `risk/global_risk.py` 新增类常量 `_BOOT_EQUITY_INIT_ATTEMPTS=3`、`_BOOT_EQUITY_RETRY_DELAYS=(1.0,3.0)` 与 `_initialize_equity_for_boot()`；`start()` 改用该helper，仅在持久 `_is_paused` 建立之前对瞬时False/异常重试最多3次；耗尽后仍按原逻辑一次性写 `EQUITY_SELF_PAUSE_REASON` 和 pause_journal，`_monitor_iteration` 重试仍只提示资格、**没有任何新增自动解除点，#354契约保持**。② `config.yaml` 的 `focused_allocation.candidate_pool` 追加 `ETH/BTC`（成 XRP/SUI/ARB/BTC/ETH）；`candidate_pool_mode:true`、`focus_strategy:auto`、`single_position:true`、所有策略开关/权重/阈值/EV/成本/风控/杠杆/配额不动。③ `scripts/complexity_baseline.json` 显式刷新：600文件、总LOC **278124→278159（+35，全部来自global_risk启动期重试）**、`risk/global_risk.py` 2676→2711；无冻结函数扩长。回滚=回退e302496（或只从池删BTC/ETH再重启）。
- **测试**：新 `tests/unit/test_r241_boot_equity_baseline_retry.py` 5例（False后成功、异常后成功、3次耗尽只写一次自锁journal、已有运营者暂停不被成功基准清除、耗尽后基准恢复仍保持暂停）；实现前红证**3 failed/2 passed**（两瞬时失败只调1次、缺常量），实现后**5 passed**。新 `tests/unit/test_r241_volume_recovery_config.py` 1例钉住生产candidate_pool含BTC/ETH且保留原3币/single_position/auto。第一定向 risk/r80/r136/r175/r486/test_risk：**67 passed**；第二定向 r241两文件+focus/candidate pool/r183/r216/config consistency：**109 passed**。py_compile PASS；config consistency guard：**errors0/warnings0**。
- **全量回归（主树干净提交 e302496，marker起点16:32:14，mutation guard全程）**：**9596 passed、1 failed（唯一既有 tests/unit/test_r85_killswitch_disk_proof_375::test_only_the_kill_switch_class_writes_the_state_file）、1 skipped、90 warnings in603.22s（10:03）**；此前r239基线9590 passed，本轮+6新例无新增红。`_r241_main_full_regression.txt/.rc.txt`、`_r241_mutation_marker.json`、`_r241_mutation_stamp.txt`、`_r241_mutation_check.txt`；**py_mutation_guard CLEAN（启动后零.py/基线保存）**。
- **门禁**：complexity初检FAIL（[A]+35、[B]global_risk +35），按过程约束显式说明后 `--update`，复检PASS 600/278159；architecture PASS 包21/环1与基线同；blocking_rest PASS 存量9(基线9)/敏感41；dependency PASS 反边0；init_residue PASS 0；order_mutation_audit --check PASS 65个调用点全部登记有结论。证据 `_r241_gates.txt`、`_r241_complexity_pre.txt`、`_r241_complexity_update.txt`、`_r241_arch.txt`、`_r241_red.txt`、`_r241_green.txt`、`_r241_targeted.txt`、`_r241_targeted2.txt`、`_r241_config_guard_check.out`。

#### 五、维护装载、备份与观察
- **备份 16:42:40**：SQLite online backup `backups/trading_pre_r241_apply_20261224_164240.db`（136,753,152B，quick_check ok，35表）与 `orders_pre_r241_apply_...db`（28,168,192B，ok，1表）；conditional_orders/kill_switch/risk_status/risk_gate/position_state/manual_override/pause_journal与config快照同tag。证据 `_r241_backup.out`。
- **停栈 16:42:46**：`stop.py` rc0；6进程全部退出（4服务×venv/system镜像）；在途挂单0；独立核验本项目python进程0、8080无LISTENING；清app.lock/heartbeat/startup。**停栈前有1笔已保护的真实持仓，未人工动单；交易所SL/TP在停机期间仍live，16:44:48独立probe核实无裸露。**
- **启动 16:42:58**：Start-Process Hidden `.venv\Scripts\python.exe start.py`，launcher6412；约12s就绪；boot e302496/pid8020/recorded16:43:04/tree_clean=true；`stop.py`从未启动替代旧进程，无重复engine。
- **r241实装验收**：16:43:18 `_initialize_equity` 日志 `Initial equity: 241.77, Peak equity: 909.50, Effective: 241.77`，本次首调成功，启动未自锁；16:43:33 `RiskGate export loop started`；16:43:40恢复XRP SL登记；新boot无pause_journal site=start、无`trading is fail-closed`；r236/r237新鲜度门按设计先degraded后ok；全程flat? **否，1笔受保护XRP多仓**，无裸仓、无L0、无暂停、restart0。**限制：单元测试覆盖了瞬时失败重试路径；实盘本次首调即成功，未人为打断以做在线故障注入。**
- **证据索引**：巡检/审计 `_r241_probe_pre.out`、`_r241_resume.out`、`_r241_funnel.out`、`_r241_activity.out`、`_r241_evidence_summary.out`、`_r241_volume_audit.out`、`_r241_orders_audit.out`、`_r241_ev_audit.out`、`_r241_hourly.out`；装载 `_r241_preload_probe.out`、`_r241_postload_probe.out`、`_r241_postload_probe2.out`、`_r241_stop.out`、`_r241_start.out`、`_r241_load_observation.out`、`_r241_postload_audit.out`、`_r241_final_health.out`。**核查边界：所有改动在本地，未git push；未改.env/API密钥/代理节点/手动白名单，未人工下单/撤单/划转；运行中XRP多仓与两只算法保护单仍在，不能宣称flat。**

#### 六、异常清单与下一步
- **P0：无新增。** 账户可认证、引擎 healthy、可交易；现有1笔XRP多仓有两张交易所live保护单，无裸仓；无暂停/无L0/无资金划转。
- **P1 已恢复/在线验证**：启动瞬时基准失败导致粘性自锁→显式解除后立即有真实自然开多+TP1；r241启动前有界重试代码已装载，防止同类瞬时失败再次把首调打成永久自锁（耗尽仍fail-closed）。观察窗持续跑满31样本，无复发。
- **P1/P2 待修（r240顺延，不得忽略）**：r239 ARB全平的 `ledger_quarantine id2 journal_snapshot_missing unresolved=0` 仍存在；trade_records/trades/authoritative ledger三方退出账仍不完整（r240开发分支仅有前轮未提交草案与测试，本会话未触碰、未装载、未改账本金额）。**今日任何净PnL/胜率仍应标“账本不完整”；本轮不把0.0004065U或日亏−0.004005U当最终审计收益。**
- **P2 量能下一步（真实改善仍需成交证明）**：保持当前r241运行，先观察XRP仓位按交易所TP/SL自然退出（或引擎退出）；空仓后用 `_r241_postload_audit.py` 跟踪 `ema_trend` BTC/ETH 是否从 allocation=1.0 继续穿透EV/成本门形成真实开仓，并记录开仓/退出滑点、费用、账本闭环。若成交量仍不足，优先处理已证实的聚焦策略瞬时轮换、成本/EV门对高期望信号的错杀（须A/B/回放证据），**不先放宽single_position或负期望grid门**。
- **P2/P3 既有顺延**：代理偶发TimeoutError（不降级）；append大文件（metrics约100MB）与r240账本完整性仍是后续候选项；通用自适应硬门未开工。
- **回滚**：若后续30分钟健康/仓位/保护异常，回退到 `77b3642`（r241前）并用 `backups/*_pre_r241_apply_20261224_164240.*` 恢复数据/状态后重启；当前未触发回滚。

---

## 17:12 r242 交易量恢复续作：auto焦点优先切到当前正期望的ema_trend（后被r243证明不足：瞬时stale可触发轮换，见17:41 r243节）

### 【每日巡检日报】2026-12-24（r242 装载与观察，17:11 快照）

#### 一、结论摘要
用户「继续」。r241装载后继续观察发现残留断点：**r241确实让ema_trend的BTC/ETH过了symbol门，但静态优先级仍让grid（当前14d EV门全部reject）在双方都有近期信号时占据auto焦点，ema_trend反复被`strategy_not_focused`拒绝**。r241运行窗16:43:04–17:05:57共42条allocation_decisions：ema_trend 38条中 **22条被strategy_not_focused（allocation=0）**，grid XRP 4条反获allocation=1.0（虽也被single_position_limit拦）；r241运行窗结束仍**0新订单/0新trades**。按授权做 **r242配置级策略优先级修正**：`focused_allocation.strategy_priority` 由 `grid→ema_trend→…` 改为 **`ema_trend→grid→…`**，未改任何杠杆、名义、仓位、EV、成本、风险阈值。提交 **1f08477** 已ff主树、门禁/全量通过并装载；新boot **1f08477 / engine pid 540 / tree_clean=true**，31观察样本前6个设计内preboot degraded，后25/25 ok、0 paused、0 kill；r242后截至17:11:35共11条allocation：**ema_trend 10/10全部allocation=1.0，仅single_position_limit挡；grid XRP 1条strategy_not_focused/allocation0**。**当时判断：焦点错配在分配层已修复并有对照数据；但现有XRP多仓仍占唯一名额，r242上线后至观察窗末没有新成交，不能提前宣称成交量/收益已提升。** **【后续更正】17:14:49起r242出现反转：两次瞬时`market regime data stale`被计入regime_gate结构拒绝，触发`ema_trend regime_gate rejections +2 → out of focus 300s`，grid重新获焦；17:11:47–17:31:55二十分钟watch仍0新单，证明单靠r242优先级不足，最终由r243修复，见下节。**

#### 二、运行状态（17:11:30–17:11:39）
- **新boot**：commit **1f08477**、engine pid **540**、recorded_at 17:06:03、tree_clean=true、dirty_count=0；wrapper21460、launcher20552/子13148、watchdog1140、dashboard18816。main HEAD=1f08477（此时尚未加本报告/证据的文档提交）。启动17:05:57起约12s就绪。
- **health**：17:11:39 HTTP200：status=**ok**、trading_engine=healthy、trading_ready=true、trading_paused=false、pause_source=none、kill_switch_enabled=false、risk_state_fresh=true、risk_state_age≈15s、pause_reason=null、restart_count=0、heartbeat_age≈4s。
- **观察窗**：17:06:25–17:11:30共 **31样本：6 degraded（全部为首gate写出前的r236 pre_boot_snapshot）、25 ok、0 paused、0 kill、0 dirty**；首risk_eq占位0只出现在最早期，17:07:24.878新risk_gate首写后17:07:25样本转ok/ready=true/fresh=true，之后持续ok。日志自17:06:03起共2075行：**TimeoutError 1、HTTP401 0、50110 0、NETWORK-DOWN 0、auth_circuit_open 0、trading is fail-closed 0、Traceback未见**；无FOCUS-ROTATE/EVGATE/TradeCostAnalyzer BLOCKED（因当前请求先被single_position_limit合法挡住）。
- **权益**：risk_status最新读数约 **241.766682U**（17:11:30样本；17:11:35审计为241.76668左右）、pause=false、有效峰值约241.78、回撤仍极小；r240账本隔离未修，净收益仍不可作最终审计数。
- **仓位与保护（仍非flat）**：独立只读probe 17:05:39（停栈前）与 **17:11:36（r242装载后）** 两次：ACCOUNT_OK/POSITIONS_OK count=1/PENDING_OK count=0/conditional count=2/move_order_stop0/PRIVATE_AUTH_BLOCKED=false。
  - XRP-USDT-SWAP long：pos=**0.05**、avgPx=**0.7929**、margin≈**1.98225**、isolated、upl 17:11:36≈**−0.006**（17:05:39≈−0.011）；本地17:11:35 mark≈0.7911、未实现≈−0.009、strategy=trend。
  - SL algo **4214406818799792133**：sz=0.05、触发 **0.7815**、state=live；TP algo **4214400507378905089**：sz=0.03、触发 **0.8249**、state=live。本地conditional_orders saved17:11:34 active=2、pending=0、failed=0。新boot日志17:06:34再次 `Recovered stop loss registration for XRP-USDT-SWAP long qty=5.0000 entry=0.7929 strategy=trend`。17:11:36账户totalEq=241.49358985、USDT eq=241.75081361、cashBal/avail=239.77456361、frozen=1.97625。**交易所SL/TP与本地登记两次独立吻合，无裸仓；未人工开/平/撤/改任何仓单。**
- **量能**：17:11:35本地 orders总18587、trades总365（r242 boot后orders新增0、trades新增0）；订单表最新create仍为16:38:03.982120（旧pid8608的XRP TP1单），没有r242新成交。

#### 三、r241残留断点（r242改动依据，只读对照）
- **r241旧进程pid8020（16:43:04–17:05:57）**：`_r242_evidence_summary.out`显示allocation共42条：
  - ema_trend BTC 11条 `strategy_not_focused`/allocation0；ETH同11条；合计**22条allocation0**（等于r241旧窗口 `order_attempts` 的 `capital_focus_strategy_not_focused` 22条）。
  - ema_trend BTC 6条 `single_position_limit`/allocation1.0、ETH6条同；另ema_trend BTC2条、ETH2条 `single_position_limit`/allocation0（记录时焦点已经变化）；grid XRP4条 `single_position_limit`/allocation1.0。
  - `order_attempts`非regime：strategy_not_focused **22**、single_position_limit **20**、signal_conflict1；**0 order_placed/filled**。说明r241虽把BTC/ETH纳入候选池，但auto焦点在grid与ema_trend之间摇摆，grid凭静态优先级在“双方都有近期信号”时压住ema；ema对很多高置信信号只得到allocation=0，连EV/成本门都没资格进入。这是配置策略排序的残留错配，不是symbol门仍没修（r241后`symbol_not_focused`为0）。
- **独立EV/账本证据（r241时点，见`_r241_ev_audit.out`）**：14d EV门对grid XRP/SUI/ARB均reject（edge −1/−5.16/−5bp）；ema_trend BTC/ETH `pass`（样本不足/prior）；7/14/30d已实现ema_trend BTC+ETH与grid 7d对照见r241节。**故把当前正期望且能过EV门的ema_trend置首；grid保留enabled:auto及第二顺位、不删策略，ema超窗无信号时仍可自动轮换。**
- **r242新boot pid540（17:06:03–17:11:35）**：allocation共11条 → **ema_trend BTC 5/5、ETH5/5均为 `single_position_limit`、allocation=1.0**；grid XRP仅1条 `strategy_not_focused`、allocation0。`order_attempts`非regime：single_position_limit **10**、strategy_not_focused1、signal_conflict1，**0 order_placed/filled**。**对照结论：ema_trend的聚集合规份额由r241的12条allocation1.0（共38条ema rows）/大量0提升为r242的10/10全为1.0；grid不再抢占。**目前所有ema请求都因单仓已被XRP占用而正常被限，非symbol/策略错配、非暂停/非EV门。等XRP退出后是否出现r242首笔ema真实fill仍需后续实测；**不把分配改善写成已成交，也不放宽single_position凑数**。

#### 四、r242 改动、红证与全量验证
- **提交1f08477**（基于master `22302e1`，已ff主树）：仅 `config.yaml` 与 `tests/unit/test_small_account_growth_gate.py` 两文件（+15/−3）。
  - `focused_allocation.strategy_priority` 从 `[grid, ema_trend, trend, scalping, arbitrage]` 改为 **`[ema_trend, grid, trend, scalping, arbitrage]`**；新增r242注释说明当前EV/收益与焦点抢占实据；`focus_strategy:auto`、`focus_symbol:XRP`、`candidate_pool_mode:true`、`candidate_pool`五币、`single_position:true`、全部策略enabled/仓位/EV/成本/风险阈值及代码均未动。
  - 成长门禁测试中原“priority[0]==grid（grid必须首焦）”改为 **`priority[:2]==["ema_trend","grid"]`**，并记录r242证据；其它成长门禁断言（杠杆≤2、单笔名义≤6U、日/时/周亏损/回撤上限、负EV策略关停、仓位并发等）全部保持且通过。这是对策略偏好证据更新的显式变更，**没有下调任何风险边界**。
- **红/绿证**：先改测试期望后运行 `test_small_account_growth_gate.py`：**1 failed、6 passed**（failure=`['grid','ema_trend'] != ['ema_trend','grid']`，红在正确因）；改config后同文件7 passed。扩展定向（growth gate + focus_blacklist + r177 candidate pool + r216 EV rotation + r183 focus utilization + config consistency + r241 volume config）：**111 passed in5.72s**。`py_compile` PASS；config consistency guard对生产baseline复算：**errors0/warnings0**。
- **静态门禁**：r242配置/测试改动不增生产LOC，刷新后的复杂度基线复检 **PASS 600文件/278159 LOC（基线278159）**；architecture **PASS 包21/环1（同基线）**。r241刚通过且r242未改生产代码的blocking_rest/dependency/init_residue/order_mutation沿用r241结果；未更新基线数值。
- **主树干净全量（1f08477，marker起点16:54:30，mutation guard全程）**：**9596 passed、1 failed（唯一既有r85 killswitch disk proof）、1 skipped、90 warnings in659.13s（10:59）**。r241基线同为9596 passed/仅r85，本轮零新增红；`_r242_main_full_regression.txt/.rc.txt`、`_r242_mutation_*.{json,txt}`，**py_mutation_guard CLEAN**。

#### 五、维护装载与观察（17:05:44–17:12）
- **备份17:05:44**：trading_pre_r242_apply_20261224_170544.db 136,777,728B、quick_check ok、35表；orders_pre_r242_apply_...db 28,168,192B、ok、1表；同tag快照risk/gate/position/conditional/kill/manual/pause与config。证据 `_r242_backup.out`。
- **停栈**：`stop.py` rc0，通知6进程全部退出；本项目python残留0、127.0.0.1:8080 LISTENING 0；清app.lock/heartbeat/startup。**停前与重启后均保持XRP交易所SL/TP live。** 随后17:05:57 Hidden启动`start.py`（launcher20552），约12s ready；engine pid540/boot1f08477/17:06:03/tree_clean true。
- **r242就绪**：17:06:16 `Initial equity: 241.77, Peak equity: 909.50, Effective: 241.77`首调成功；17:06:24独立RiskGate export loop started；17:06:34恢复XRP SL登记；无故态自锁、无pause_journal site=start。
- **观察**：`_r242_load_observation.out` 31样本见上；`_r242_postload_audit.out`（17:11:35）和`_r242_evidence_summary.out`为alerts/gates/焦点对照；`_r242_postload_probe.out`（17:11:36）为独立OKX复核。r242观察窗末仍1仓2保护单，未出现新fill；另启动只读watch等待自然退出或新成交。

#### 六、异常与下一步
- **P0：无新增。** 账户/引擎健康、可交易；XRP仓受SL+TP两张交易所live单保护；无L0/暂停/自动重启。
- **P2 已装载并验证到分配层**：r242焦点优先修正解决了r241残留的ema_trend `strategy_not_focused` 0聚集合规；剩最后一道 `single_position_limit` 是真实XRP持有所致。当前所有ema_trend高置信信号正排队等仓位，不放宽单仓上限；待XRP按既定SL/TP/策略退出后，立即核对是否继续穿透EV/成本/churn/风险门成为真实order/fill，及后续记账闭环。
- **P1/P2 r240仍顺延未修**：`ledger_quarantine id2`/ARB终态三方账不一致仍未解决；今日PnL与胜率仍须标“账本不完整”；不得将r242分配层改善当作收益改善。
- **下一步（自主闭环）**：继续只读watch现有仓与R242新fill；若自然成交仍不足且焦点/单仓均非原因，再按证据处理具体下一层门（EV、成本、churn），**不盲目放宽风险/负期望策略**。回滚：若r242后续异常，回退`22302e1`（r242前，保留r241）或删r242 config block；本轮未触发回滚。

---

## 17:41 r243 交易量恢复续作纠偏：瞬时regime数据陈旧/网关异常不再轮换焦点；r242“已修复”被后续实盘推翻并已修根因、装载验收PASS，真实fill仍候XRP退出

### 【每日巡检日报】2026-12-24（r243 纠偏与装载，17:40 快照）

#### 一、结论摘要
继续只读watch推翻了r242的阶段性乐观结论：**17:13:27、17:13:39两条ema_trend信号因代理抖动只得到 `market regime data stale; reject open signal`，r242分配器把瞬时regime_gate拒绝计入结构计数；17:14:49日志 `[FOCUS-ROTATE] ema_trend regime_gate rejections +2 → out of focus for 300s`，grid重新拿到焦点，ema_trend又出现strategy_not_focused**。所以r242静态优先序只在“ema仍被记为productive”时有效；瞬时数据故障/网关异常并不代表策略与行情结构性不匹配，却把ema踢出焦点，导致r242新窗16条allocation中4条ema又alloc0、grid重获1条alloc1.0，20分钟watch(17:11:47–17:31:55)仍0新orders/0新trades。**r243修复根因**：仅把结构性regime拒绝计入轮换，系统从 `by_strategy_reason` 的瞬时原因计数（`market regime data stale…`、`gate_error:…`）从原始regime_gate层总数中扣除；持续结构冲突仍按原阈值轮换，无任何阈值/交易逻辑放松。提交 **55c2610** 已ff主树、全量/门禁通过并装载；最终干净boot **501ff34（仅比55c2610多r242 watch证据文档）/ engine pid 6940 / tree_clean=true**。31观察样本：7个首gate前设计内degraded、24/24后段ok、0 paused/0 kill/0 dirty；r243后17:36:09–17:40:29四条allocation全部 `ema_trend/ETH/single_position_limit/allocation=1.0`，**FOCUS-ROTATE=0**，即使窗口内17:39:25出现1条regime stale（命中grid）也未触发轮换。**但XRP多仓（16:33开）至17:40:51仍由两张交易所live保护单持有，r243上线后0新单，真实新增fill与收益改善仍未被证明。** 另：r243观察窗代理明显恶化（5分钟TimeoutError 71、NETWORK-DOWN2），但健康持续ok、独立probe成功，列为P2需持续盯。

#### 二、r242反转证据（独立于事后推断）
- r242旧pid540（17:06:03–17:33停栈前）：关键日志 **17:14:49.194** `core.capital_adaptive_allocator:_rotate_regime_blocked_strategy:399 - [FOCUS-ROTATE] ema_trend regime_gate rejections +2 → out of focus for 300s`；此前17:13:27.405 BTC ema_trend、17:13:39.218 ETH ema_trend均为 `gate=regime_gate reason=market regime data stale; reject open signal`。同一时段代理日志有ProxyError(10053)、TimeoutError、get_orders_checked失败；17:13–17:17 health后段仍ok但请求抖动。
- r242窗（17:06:03起，`_r242_evidence_summary_latest.out`截至17:21只读快照）：allocation累计16条＝ema_trend single_position_limit/allocation1.0共10条（BTC5+ETH5）、ema_trend strategy_not_focused/allocation0共4条（BTC1+ETH3）、grid XRP strategy_not_focused/allocation0 1条、grid XRP single_position_limit/allocation1.0 1条；order_attempts single_position_limit11、strategy_not_focused5、regime stale3、signal_conflict1；orders/trades新增0。**即r242在17:14:49轮换后从10/10 alloc1.0退化为ema又被strategy_not_focused，grid重新有alloc1.0；`_r242_watch.out`显示17:11:47–17:31:55约20min内持仓/订单/成交无变化（18587 orders/365 trades，最新仍16:38:03旧单），满窗自动结束。**
- 根因在`core/capital_adaptive_allocator.py::_rotate_regime_blocked_strategy`：旧代码取 `rejections.by_strategy[strategy]['regime_gate']` 总增量，不区分结构性拒绝（如regime_gate:ema_trend@reversal…）与瞬时stale/gate_error。r242优先级正确但无法阻止瞬时错误把焦点移走；因此r243修判定口径本身，r242配置保留。

#### 三、r243 修复与测试（提交55c2610，基于d49cc99）
- `core/capital_adaptive_allocator.py`（756→772行，+16生产LOC）：新增 `_is_transient_regime_reject(reason)`（仅前缀 `market regime data stale`、`gate_error:` 归瞬时）；`_rotate_regime_blocked_strategy` 读 `by_strategy_reason[strategy]`，将瞬时原因累计从原始 `regime_gate` 层总数扣除并clamp≥0作为结构计数；基线/差分/300s窗口/阈值不改，**持续结构性regime拒绝仍照旧触发轮换**；缺失/异常统计沿用旧fallback不锁死焦点。仅改焦点轮换计数来源，不改任何开平仓、EV/成本、风控、杠杆、仓位、保证金、config参数。
- 新`tests/unit/test_r243_regime_rotation_ignores_transient.py` **4例**：①只增长 `market regime data stale` 10次不得把ema轮换给grid；②纯结构 `regime_gate:ema_trend@reversal…` +2仍轮换到grid；③mixed：瞬时+10不轮换、结构+2才轮换；④`gate_error:proxy timeout`视同瞬时不轮换。**先红：3 failed、1 passed**（旧码把stale/gate_error当结构，错误轮换到grid；纯结构用例按设计通过）→实现后 **4 passed**。扩展定向r243+r216+r183+focus_blacklist+r177+r241 config+growth gate+r84+r140：**132 passed in12.00s**；py_compile PASS。
- **全量（主树55c2610干净、marker17:21:08、mutation guard全程）**：**1 failed（唯一既有r85 killswitch disk proof）、9600 passed、1 skipped、90 warnings in790.89s（13:10）**；r242基线9596 passed，本轮+4新测=9600，零新增红。`_r243_main_full_regression.txt/.rc.txt`、`_r243_mutation_*.{json,txt}`，**py_mutation_guard CLEAN**。
- **门禁**：complexity初检[A]生产LOC +16（278159→278175）、[B]allocator膨胀16；显式理由（启动/焦点修复必需过滤+回归测试）后`--update`，复核**PASS 600文件/278175 LOC**；architecture PASS包21/环1；blocking_rest PASS存量9(基线9)/敏感41；dependency PASS反边0；init_residue PASS0；order_mutation_audit --check PASS65调用点全部登记有结论。证据`_r243_red.txt`、`_r243_green.txt`、`_r243_targeted.txt`、`_r243_gates.txt`、`_r243_complexity_pre.txt`、`_r243_complexity_update.txt`。

#### 四、维护装载与卫生自纠（17:34:35–17:40:53）
- **备份17:34:35**：trading_pre_r243_apply_20261224_173435.db 136,863,744B/quick_check ok/35表；orders_pre_r243_apply_...db 28,168,192B/ok/1表；同tag状态与config快照。`_r243_backup.out`。
- **停栈**：`stop.py` rc0，6进程退出、本项目python残留0、8080释放；停前独立probe 17:34:31 ACCOUNT_OK、XRP long pos0.05/avg0.7929/upl−0.0045、PENDING0、conditional2均live、PRIVATE_AUTH_BLOCKED=false（`_r243_preload_probe.out`）。
- **首次启动与自纠**：17:34:47启动后读startup_status发现 `dirty_tree.clean=false, dirty_count=1, dirty_files=['docs/ops/_r242_watch.out']`（仅r242运行后新产生的证据文件未入库；dirty_py=[]、config_dirty=[]），boot指纹 tree_clean=false/pid11772/55c2610。**没有把dirty首启当验收通过**：立即提交该文档证据（`501ff34 docs(r242): archive twenty-minute post-load watch with no new fill`），再stop（rc0）并于17:35:20重新Hidden启动；当前干净boot commit **501ff34 / pid6940 / recorded17:35:26 / tree_clean=true / dirty_count0 / dirty_py[] / config_dirty[]**，运行代码与通过全量的55c2610一致仅含文档。首启仅短时存在，后续所有观察取pid6940。
- **r243实际启动**：17:35:38 `Initial equity: 241.77...`（pid6940）；17:35:48 `RiskGate export loop started`；17:35:59日志`Recovered stop loss registration for XRP-USDT-SWAP long qty=5.0000 entry=0.7929 strategy=trend`；无fail-closed、无pause_journal site=start。`_r243_start.out`、`_r243_stop.out`、`_r243_stop_clean.out`。
- **观察窗17:35:38–17:40:44（`_r243_load_observation.out`）**：31样本＝**7 degraded（全部17:36:48.615首gate写出前，pre_boot_snapshot；前3样本risk_eq占位0）→24 ok、0后段degraded、0 paused、0 kill、0 dirty/restart**。首gate17:36:48.615后17:36:50样本ready/ok/fresh；最终17:40:53 health=ok/healthy/readytrue/pausedfalse/killfalse/freshtrue/age4.86s/restart0。17:40:44样本risk_eq≈241.76367495U、risk_paused=false，极小回撤（r240账本隔离未修，净值仍非最终审计口径）。
- **r243量能观测（17:35:26–17:40:49）**：allocation 4条均 `ema_trend / ETH-USDT-SWAP / allowed=false / single_position_limit / allocation=1.0`，时间17:36:09、17:37:22、17:39:10、17:40:29；order_attempts非regime：single_position_limit4、**market regime data stale 1（17:39:25 XRP-USDT-SWAP grid）**、signal_conflict1；日志FOCUS-ROTATE=0、FOCUS-STARVE=0、symbol_not_focused=0、strategy_not_focused=0，EVGATE/TradeCostAnalyzer BLOCKED/Order executed均0。**r243后即使遇到1条瞬时stale也没有任何焦点旋转；ema_trend仍被记为焦点、4次进入allocation=1.0（仍被XRP单仓合法挡住）。** 注：本窗stale落在grid信号而非ema信号，r243对ema瞬时stale的精确路径由新单测覆盖；实盘未人为制造stale故障。
- **网络/健康**：本窗日志TimeoutError **71**、NETWORK-DOWN **2**、HTTP401/50110/auth_circuit_open/fail-closed/Traceback均0；与r242前5分钟仅1 Timeout形成对比，代理抖动/超时显著回升，但风险快照持续刷新、31样本后段全ok，17:40:51独立probe仍成功，未降级、未自锁、未L0。连续观测，若risk状态陈旧/L0触发则按既有保护链走；本轮不改代理/密钥/阈值。

#### 五、仓位与保护（r243当前仍非flat）
- 独立probe **17:40:51**（`_r243_postload_probe.out`）与17:34:31停前：ACCOUNT_OK、POSITIONS_OK count1、PENDING_OK0；XRP-USDT-SWAP long **pos0.05、avgPx0.7929、margin≈1.98225、isolated、upl≈−0.009**；conditional2、move_order_stop0：**SL4214406818799792133 sz0.05 trigger0.7815 live；TP4214400507378905089 sz0.03 trigger0.8249 live**；PRIVATE_AUTH_BLOCKED=false。账户17:40:51 totalEq=241.50025474、USDT eq=241.74781361、cashBal/avail=239.77456361、frozen=1.97325。
- 本地17:40:49 position_state：1仓 XRP long，mark≈0.7905、unrealized≈−0.012、strategy=trend；conditional_orders saved17:40:40 active=2、pending/failed=0。**与停前同一仓同一SL/TP两算法单，交易所保护未掉；未人工开/平/撤/改仓单。**
- orders总18587、trades总365，r243 boot后新增0；最新orders仍16:38:03旧pid8608 TP1。真实新增成交量/收益仍未证明，不将分配层改善或浮盈波动当已实现收益。

#### 六、异常与下一步
- **P0：无新增。** 账户/引擎健康，当前1笔XRP多仓仍受两张交易所live保护单；无L0/暂停/重启；未改密钥/代理/白名单，未push。
- **P2 已装载修复待自然成交检验**：r243已解决“瞬时stale/gate_error把正期望ema轮换走”的根因；r241候选池、r242优先级、r243结构/瞬时区分构成三层修复。**目前唯一直接挡住ema_trend的是真实XRP仓占single_position，非策略错配、非暂停、非EV门**；等自然退出后观察是否形成r243首笔ema真实fill及是否继续穿透EV/成本/churn/风险门；不放宽single_position凑数。
- **P2 网络反复**：r243 window TimeoutError71/NETWORK-DOWN2高于r242，虽健康持续ok/独立probe成功，仍需盯；若出现风险状态陈旧/L0自动保护，按既有流程而非手工绕门。
- **P1/P2 r240仍顺延未修**：ledger_quarantine id2/trades vs trade_records ARB终态不一致仍未解决，今日净PnL/胜率仍标“账本不完整”。下一步在等待仓位自然退出的同时，若空仓后r243仍无fill，则沿实际被拒层取证（EV/成本/churn），不先改风险边界。
- **回滚**：若r243异常，回退r242的`d49cc99`/`1f08477`或直接回退r243提交55c2610；本轮未触发回滚。

---

## 17:55 r244 异常处置与任务续接：代理超时突发验证已回落、r243持续稳定；10min只读watch仓位未退、0新成交，r240草案仍不足未装载

### 【每日巡检日报】2026-12-24（异常处置与续接巡检，17:55 快照）

#### 一、结论摘要
按「处理异常与下一步任务续接」续作。**①代理/超时异常**：r243观察窗17:37–17:38出现超时突发（分钟超时日志17:37=27、17:38=49，17:38:43代理fail_count3被暂禁60s、17:38:44两次NETWORK-DOWN），17:39:07恢复；17:43:40之后至17:55:09同pid6940日志仅再8条timeout-like（17:46三、17:47一、17:48一、17:49二、17:50一，最后17:50:15），无ProxyError/NETWORK-DOWN/FOCUS-ROTATE/regime stale/fail-closed。17:43:54–17:44:16独立代理探针6/6 OKX HTTP200 code0，耗时902–1181ms，出口稳定118.166.5.177；mihomo GLOBAL仍固定“台湾2|5倍率|勿跑大流量”节点alive，**未切换节点/改代理/密钥/阈值或重启**。health在17:43:36–17:55:08持续ok，最终risk_state_age≈18.8s fresh，判断超时突发已回落为偶发，P2保持观察。**②量能续观**：17:44:25–17:54:20只读watch 11个采样全部ok/ready、risk_paused=false、持仓仍XRP-USDT多仓、orders18587(+0)、trades365(+0)；r243至17:55:08累计allocation：ema_trend ETH 16/16 `single_position_limit`且`allocation=1.0`，grid XRP 2条`strategy_not_focused`；FOCUS-ROTATE=0，**焦点保持ema_trend，但XRP未退出所以仍0新增真实成交**。**③r240账本异常仍后置未修**：复查前轮r240开发分支未提交草案（仅final nonauth时同步trade_records）其自带测试可通过，但没有保存可恢复终态snapshot、仍无authoritative ledger最后一段、也不解quarantine id2；该草案不是完整修法，本会话未提交/未装载、未动任何账本金额，r240仍列P1/P2待专项，今日PnL不可当最终审计。**当前无P0新增、有受保护XRP仓非flat、0暂停0 L0、无需人工操作。**

#### 二、运行与异常时间线
- **当前进程**：仍r243 pid6940，boot指纹commit501ff34 recorded17:35:26 tree_clean=true dirty0，HEAD cd2d1a0（docs）；health 17:55:08：ok、trading_engine=healthy、ready=true、paused=false、kill=false、fresh=true、risk_state_age18.78s、heartbeat_age7s、restart_count0。risk_status 17:55:09：current_equity≈241.75769777U、current_drawdown≈0.004335%、is_paused=false。未重启、L0 false。
- **超时突发（17:37–17:39）**：r243观察窗内日志按分钟timeout-like：17:35=2、17:37=27、17:38=49、17:39=7、17:40=5、17:41=2、17:42=6、17:43=2；期间17:38:43.258 `Proxy ... disabled for 60.0s(fail_count=3)`、17:38:44.179两次NETWORK-DOWN、17:39:07.808 `Proxy health restored`。该突发仅造成17:39:25 XRP grid信号一条`market regime data stale`（已在r243被过滤，无轮换）；风险/健康/交易闸门未降级，XRP仓位保护未受影响。
- **突发后验证（17:43:40–17:55:09）**：同pid6940 timeout-like **8条**（最后17:50:15），ProxyError0、NETWORK-DOWN0、FOCUS-ROTATE0、regime stale0、fail-closed0、Order executed0；health样本全ok。**独立只读代理探测6次**（17:43:54/58、17:44:02/06/11/16，`_r244_proxy_probe.out`）：每次OKX `/api/v5/public/time` HTTP200/code0，延迟902/984/1181/1001/960/960ms（首条960），出口ipify全部118.166.5.177，ipify耗时1202–2521ms。mihomo只读控制器 `_r244_proxy_state.out`：GLOBAL Selector now `台湾2|5倍率|勿跑大流量` alive=true，未改该选择。以上为临时出口，r238已记录5倍率/勿跑大流量提醒，长期由运营者决定钉更合适白名单出口；本轮无运营者授权新节点证据，未切换。
- **17:44:25–17:54:20只读watch（`_r244_watch.out`）**：base orders18587、trades365、positions1；11个变化/周期采样全部http=ok/readyTrue/pausedFalse/killFalse/freshTrue，risk_pausedFalse，pos=['XRP-USDT-SWAP:long']，cond2，orders18587(+0)、trades365(+0)，max_exit仍16:38:14.941593、max_create仍16:38:03旧单；11/11样本仓位未退、订单/成交无变化。watch按计划在17:54:20结束采集，未留后台监控任务。
- **17:55:08最终status**：orders/trades未新增，`order_attempts`自boot：single_position_limit16、strategy_not_focused2（均grid XRP：17:43:54、17:49:22）、market regime data stale1（17:39:25 grid）、signal_conflict1、REGIME_SWITCH20；allocation：ema_trend ETH16条全部`False/single_position_limit/allocation1.0`（17:36:09…17:54:27），grid XRP2条`False/strategy_not_focused/allocation0`；**ema焦点稳定，symbol_not_focused0、FOCUS-ROTATE0**。r241/r242/r243累计改善仍首先应在XRP自然退出后验证真实fill。

#### 三、风控与资金（当前有仓）
- 17:55:04独立只读probe（`_r244_final_probe.out`）：ACCOUNT_OK、POSITIONS_OK count=1、PENDING_OK0、conditional2、move_order_stop0、PRIVATE_AUTH_BLOCKED=false。XRP-USDT-SWAP long **pos=0.05、avgPx=0.7929、margin≈1.98225、isolated、upl≈−0.018**。
- 保护单同前live：**SL algo4214406818799792133，sz0.05，trigger0.7815**；**TP algo4214400507378905089，sz0.03，trigger0.8249**。本地conditional saved17:55:07 active2/failed0；position_state saved17:53:48：1仓 XRP long qty0.05、mark≈0.7898、unrealized≈−0.0155、strategy=trend，risk_level=normal。账户USDT eq241.73881361、avail/cash239.77456361、frozen1.96425、upl−0.018。
- 仍无L0、无暂停、无自动重启；r240账本隔离未修，risk/PNL仅运行口径。当前仓位离交易所SL0.7815尚有距离，按既定保护自然等待，不人工干预/不撤保护/不提前平。

#### 四、异常清单与处置
- **P0：无新增。** 当前健康/可交易、仓位受SL+TP双live保护。
- **P2 代理超时突发（已回落，继续观察）**：17:37–17:38突增→代理暂禁/恢复→17:43:40后8条→6/6独立探针成功。未自行切节点/不动.env/密钥/代理配置；若再次持续或触发风控UNKNOWN自锁，沿用既有保护链并上报运营者选择稳定长期节点。r243过滤已避免瞬时stale把ema焦点踢走；本轮同一pid无FOCUS-ROTATE。
- **P1/P2 r240账本异常（未修，仍后置）**：前轮r240草案仅加 `authoritative_fill or remaining_qty<=0` 时trade_records同步、其自带测试1 passed，但仅覆盖终态记录对齐，**未保留终态snapshot供ghost校验、未补authoritative_fill_ledger最后1.1张出口、未消解ledger_quarantine id2**，可能把order_tracking估算当最终真相而掩盖缺账。本轮未采用该草案、未提交/未装载/未动任何金额；应另立完整r244或后续专项，覆盖终态快照/幂等重放/账单对账/隔离恢复后再上线。今日净PnL/胜率仍标“账本不完整”。
- **P2量能瓶颈**：当前直接挡住ema_trend的是真实XRP持仓占single_position（16条ema alloc1.0全被此合法限额拦），不是焦点/暂停/EV。仍不放松single_position；空仓后如果仍无fill，继续按实际被拒层取证。

#### 五、本轮动作与证据
- 本轮只读诊断+监控，无代码/配置/密钥/代理/数据写入更改，无重启（运行仍r243/pid6940）。
- 证据：`_r244_audit_initial.out`、`_r244_proxy_state.out`、`_r244_proxy_probe.out`、`_r244_watch.out`、`_r244_final_probe.out`、`_r244_postload_audit.out`、`_r244_final_health.out`。前轮r240草案评审仅在r240 worktree内运行其自带1测试作评估，主树未引用该分支。

#### 六、下一步
1. 继续等待XRP按TP/SL自然退出（不人工干预）；空仓后立即核对r243的ema_trend订单是否从allocation1.0继续穿透EV/成本/churn/风险门并形成真实成交，记录滑点/费用/账本完整性。
2. 代理保持当前稳定出口观察，超时是否再突发；不再新增工具变更。
3. r240账本完整闭环仍待专项：不要上线仅补records同步的半成品；对账金额仍以权威账单/未解决隔离为准。

---

## 18:45 r245 突发P1处置：代理超时致L0以margin UNKNOWN自锁；独立实测保证金占用约0.81%远低于70%，按运营者常驻授权释放并恢复ok；XRP仍持有，空仓后EMA全链路跟踪进行中

### 【每日巡检日报】2026-12-24（r245 异常处置与空仓跟踪进行中，18:45 快照）

#### 一、结论摘要
18:20:27代理握手超时使risk_monitor拿不到保证金数据，以 **UNKNOWN占位值margin=1.0000≥0.70** 自动武装L0 KillSwitch（`enabled_by=risk_monitor:margin, arm_class=unknown`），health转degraded/ready=false；实际不是保证金风险：独立只读OKX账户probe显示USDT eq241.73931U、可用239.77456U、占用约1.96475U，**实测占用/权益≈0.81%，远低于70%阈值**，风险状态fresh、全局risk_paused=false、L4/L5未触发，XRP多仓两张交易所保护单live。经持续观察及18:24六次独立OKX连通性探针6/6成功（出口稳定118.166.5.177）后，按运营者常驻授权于18:34:45通过token控制面禁用**陈旧UNKNOWN自锁**，18:34:47 applied:proof_verified，health立即恢复 **ok/readytrue/pausedfalse/killfalse**。**这是解除误报L0，不是绕过真实亏损/回撤保护。** XRP多仓至18:44:52仍持有（mark≈0.7895、浮亏约−0.017），空仓尚未发生；自18:34:58重启的只读watch在18:34:58–18:44:52样本全部ok/ready/fresh/killfalse、risk_pausedfalse、pos仍XRP long、orders18587(+0)/trades365(+0)，期间ema_trend ETH信号继续在allocation=1.0后被single_position_limit合法挡住。**空仓后经EV/成本/churn/风控门到真实新单与费用/账本闭环的逐笔跟踪仍在进行，本报告不是任务终点。**

#### 二、P1 L0事件与处置时间线
- **触发前**：r243 pid6940继续运行；17:55后偶发代理/OKX超时，18:19日志开始增多、18:20达到27条网络类日志。18:20:02.327 get_positions_checked握手超时、18:20:23.197账户风险检查TimeoutError。
- **触发18:20:27.695950**：risk_events `risk_margin` emergency、value=1.0、threshold0.7、`details.margin_ratio:null, unknown:true, total_margin:1.98225`；18:20:27.700 KillSwitch enable日志“新开仓已禁止，平仓照常”，reason=`realtime_risk risk_margin value=1.0000 [UNKNOWN:数据不可达、按上限保守处理，非实测值/not measured] threshold=0.7000 level=emergency`。health转degraded/trading_ready=false、kill_switch_enabled=true，**trading_paused=false、risk_state_fresh=true、restart_count=0**；仓位保护未受影响（L0不禁止平仓/保护）。
- **只读确认**：18:23:49与18:33:35独立OKX probe（`_r245_l0_probe.out`/`_r245_l0_probe2.out`）均ACCOUNT_OK/POSITIONS_OK1/PENDING0/conditional2均live/PRIVATE_AUTH_BLOCKED=false；18:24:02–18:24:29六次代理探针（`_r245_proxy_probe_postl0.out`）全部 OKX HTTP200 code0、约1.2–2.0s、ipify出口均118.166.5.177。实际保证金比例=used≈1.96475/USDT eq241.73931≈0.81%，不是70%+；仅L0 UNKNOWN锁住新开仓。
- **授权释放18:34:45**：`_r245_release_l0.out`，停止 `_r245_release_l0.py` 进入前再次核对kill state enabled=true/by=risk_monitor:margin与health fresh/pausedfalse；POST `/api/kill_switch/toggle` enable=false，request_id=`r245-l0-release-d14d9a58201b`，18:34:47 state applied、authorization receipt=`applied:proof_verified`，history by `ops_agent_r245:sha256:306ca828`；随后health输出ok/healthy/readytrue/pausedfalse/killfalse/freshtrue4次。**未人工下单/撤单/平仓，未改仓位/保证金/阈值/密钥/代理/白名单。**

#### 三、运行与仓位（18:44:52–18:45:02）
- health18:45:02：status=**ok**、trading_engine=healthy、trading_ready=true、trading_paused=false、pause_source=none、kill_switch_enabled=**false**、risk_state_fresh=true、risk_state_age≈9.8s、heartbeat_age6s、restart_count0。risk_status仍is_paused=false。
- 独立probe18:33:35（释放前1分钟）及18:23:49：XRP-USDT-SWAP long **pos0.05、avgPx0.7929、margin1.98225、isolated**；upl约−0.0175→−0.0255；PENDING0。**SL4214406818799792133 sz0.05@0.7815 live；TP4214400507378905089 sz0.03@0.8249 live**。账户USDT eq241.73931、cash/avail239.77456、frozen1.96475、totalEq241.50872（18:33:35）。保护保持完整。
- 仓位状态saved18:31:55仍count1：XRP long qty0.05、mark≈0.7895、unpl≈−0.017、risk_level=normal；r245 watch至18:44:52持仓采样仍['XRP-USDT-SWAP:long']、cond2。没有证据显示XRP退出或达到SL/TP。
- 无L4/L5、无risk global pause、无自动重启；L0释放仅恢复新开仓资格，现有XRP仓按原SL/TP与策略退出，不人为干预。

#### 四、空仓后EMA全链路跟踪（进行中，尚无终态）
- r245第一段watch（18:03:23–18:33:28，`_r245_watch.out`）：30分钟11+周期样本，前18:03–18:20 ok，18:20:31起degraded/killtrue直至watch结束；全程持仓未退、订单18587/trades365未变。
- L0释放后第二段watch从18:34:57开始（采样18:34:58–18:44:52已见11个周期样本）：全部 http=ok、readytrue、pausedfalse、killfalse、freshtrue、risk_pausedfalse、pos=['XRP-USDT-SWAP:long']、cond2、orders18587(+0)、trades365(+0)。日志18:35–18:44 EMA各种信号仍为 `capital_focus_single_position_limit`，无Order executed/Position opened；r243焦点/候选池稳定，当前唯一天然 blocker仍是已有单仓（真实占用唯一名额），不是L0（已false）或策略焦点。
- **用户要求的空仓后跟踪清单（自动继续，不提前记完成）**：①交易日志出现Position fully closed/交易所pos0且本地position_state count0；②后续ema_trend BTC/ETH信号逐条记录allocation_decisions.allowed/ allocation=1.0→EVGATE是否veto→TradeCostAnalyzer/veto或expected_profit_pct→churn_budget/decision_validation→risk_gate/L1/L2/L4/L5→OrderExecutor下单与exchange order id/filled_quantity；③对任何真实新fill核对orders.db、trades、trade_records、authoritative_fill_ledger、ledger_quarantine及journal累计费用/PnL，确认是否闭环及任何隔离/缺腿。**当前未出现空仓，也未出现r243后首笔真实新fill，不能宣称通过全部后续门。**

#### 五、当前异常列表
- **P0：无资金损失/无裸仓证据。** XRP仓两张交易所live保护单在；L0已释放，health恢复ok。
- **P1（本轮已处置，根因仍在观察）**：代理/OKX间歇超时导致risk_monitor保证金UNKNOWN→L0误报自锁。已通过独立真实账户读数证明保证金占用≈0.81%并授权解除；此后网络仍有零星TimeoutError，继续watch health/risk freshness与是否再次UNKNOWN自锁。若真实保证金/回撤/亏损触发则不得按本次理由解除。
- **r240账本**：仍未修，继续P1/P2后置，草案未装载；今日PnL仍非最终审计口径。
- **待完成目标**：空仓后立即跟踪EMA全链路与费用/账本闭环（goal active；不得把等待中当完成）。

#### 六、证据与下一步
- 本轮证据：`_r245_audit_now.out`、`_r245_l0_probe.out`、`_r245_proxy_probe_postl0.out`、`_r245_l0_probe2.out`、`_r245_release_l0.out`、`_r245_watch.out`；实时数据risk_events/kill_switch_state/risk_status/position_state/conditional_orders与trading日志。
- 下一步：持续只读watch持仓自然退出；一旦空仓按第四节清单逐门跟踪首条ema_trend并写日报/台账；期间不人工动仓、不放宽single_position、不重启；如真实风险触发按保护优先。

---

## 18:08 r245 完整账本修复专项立项：终态快照／权威成交缺腿／重复重放／隔离恢复四域闭合前不上线

### 【每日巡检日报】2026-12-24（专项立项，18:08 快照）

#### 一、立项结论与边界
- 用户指令「立完整账本修复专项，覆盖终态快照、权威成交缺腿、重复重放与隔离恢复后再上线」。本轮**仅立项（docs-only）并固化只读基线**：未改代码/配置/数据金额/隔离状态，未调用交易所写接口，未执行stop/start、未重启（运行仍r243 pid6940），未采用r240半成品草案。正式立项书：`docs/ops/_r245_ledger_complete_remediation_project.md`；基线：`docs/ops/_r245_ledger_complete_baseline.out`。
- **“修好”的四条件**：①全平前持久化按record id可恢复的终态快照；②所有影响生命周期的权威成交（含最后1.1张动态止损、同ordId多笔fill）被ledger覆盖，金额只取OKX fills/bills；③重复/并发/崩溃重放恰一次，不把同ordId不同fill误去重；④隔离id2只在权威证据齐全、候选副本三账对平、备份/白名单事务/独立复核通过后关闭。四域全过且W5门禁全绿前，**上线门禁保持HOLD**；运行口径PnL/胜率继续标“账本不完整”。

#### 二、只读基线（18:05:28，trading.db `mode=ro`；quick_check=ok）
- `authoritative_fill_ledger`合计8行全为`records_synced`；未解决隔离仅`ledger_quarantine id=2`（ARB ghost_bill，`ghost:4214046094093168641:journal_snapshot_missing`，claim_key为空，resolved=0）；id1为历史已解决。
- ARB生命周期`4214046094093168641`：`trade_records`仍status=closed/exit_reason=ghost_close但quantity=11、pnl=0.014342125、fees=0.004974935（前两腿累计＋剩余量中间口径）；`trades`为quantity=52、pnl_usdt=0.013466866、fees=0.002785715、exit_reason=stop_loss（带估算最后腿，不能当权威）；ledger仅两条ARB出口：ord`4214050069555163137` 21币（gross0.00294/fee0.001122975）＋ord`4214057955651989505` 20币（gross0.0136/fee0.0010749），合计41币、gross0.01654、fee0.002197875。最后动态止损ord`4214101882899771393`在orders.db为filled 11币，但ledger对应行=0。41+records余11=52与trades.quantity对上，证实是“终态快照被删＋最后出口未入权威账本”，不能将11当最终平仓量。
- 事故时点（日志）：14:07:04.675普通估算路径先`Position fully closed`并删`_open_positions[ARB]`；14:07:09.187 order_tracking才处理filled并报no matching position；14:07:19/14:07:40/14:08:00 ghost三次因`journal_snapshot_missing`隔离且未写金额。最后腿权威金额**未据本地估算或trades差额反推**，须W4重新拉取交易所fills/bills固化。

#### 三、专项覆盖（详见立项书 W1–W5）
- **W1终态快照**：新增持久化lifecycle snapshot（按record/trade id，含closed qty/剩余0/entry fee/exit fees/realized net/exit price/reason/revision/hash），全平先快照后投影再删内存；ghost按id读终态，已覆盖账单仅零增量，不按symbol猜、不让新生命周期复用旧快照。
- **W2权威成交完整性**：统一algo/order_tracking/ghost入口，以交易所tradeId/billId等事实作为identity，**取消仅凭symbol+ordId判重**；区分聚合事实与明细并做等价覆盖，不做加总；加订单/生命周期完整性对账器，把交易所累计成交 vs ledger vs 两表缺口显式暴露并补账/隔离；入仓费用一并校验只计一次。
- **W3重复重放**：明确pending→journal_applied→records_synced/quarantined状态机；DB CAS/lease与attempts；ghost组级持久化plan（总delta、before/expected、revision），恢复时按DB实际状态证明已应用/未应用/歧义，禁止60s后无脑orphan隔离或半组重复；quarantine仅显式恢复器可关并留证据。
- **W4隔离恢复**：对id2只做白名单case；先备份+冻结、只读取OKX权威三腿账单/成交并脱敏固化；在候选副本重建完整终态与三腿账，逐项对平且二次干跑零diff；expected-state CAS单事务应用后独立verifier；缺证据/前提变化即拒绝并保持unresolved；含中断续跑和回滚演练。禁止直接改resolved、删除隔离、只跑r240 records同步。
- **W5上线门禁**：W1–W4各自独立提交/测试/门禁；全量回归零新增红；候选恢复双干跑通过+生产备份hash/integrity；停栈维护窗内才执行迁移/恢复，加载后核boot/tree_clean/health/保护单，至少30min观察；新自然成交须逐腿三方对平、outbox多次零增量；任一异常自动回退代码+DB备份。

#### 四、排期与验收
- 实施顺序：W0立项（本轮）→W1快照→W2权威事实/缺腿→W3幂等/组计划→W4 ARB白名单恢复干跑→W5恢复验收后上线观察。各批独立提交和回滚点；若W2范围膨胀可拆W2a/W2b，但缺腿未闭环不得宣称完整账本修复完成。
- 测试矩阵已写入立项书第5节：终态快照（重启/同symbol新周期/旧closed无快照fail-closed）、事故三腿及同ordId多fill/聚合明细等价、重复10次+并发8+各提交边界崩溃重启、隔离恢复缺证据/状态篡改/中断/回滚。金额仅容差校验，不容许用容差掩盖缺腿。
- 当前状态：**已立项、待W1开工；上线门禁HOLD**。本轮只读巡检/文档动作，无代码/配置/金额/重启变更；r245 watch文件由既有监控继续只读采集，不属于本轮修改。

---

## 18:49 r245 W1–W4 完整账本修复实施通过：终态快照/权威缺腿/幂等重放/ARB候选恢复；全量9624 passed仅既有r85；W5待装载

### 【每日巡检日报】2026-12-24（r245实施阶段，18:49快照，尚未重启/未恢复生产）

#### 一、结论
- 按r245立项书依序完成并本地提交：**W1 d9676ae终态快照 → W2 e7664c4权威成交缺腿 → W3 7425ca0组级幂等重放 → W4 e886fc7 ARB隔离恢复候选 → 35eb463清理测试桩兼容修正**。已ff到master；当前运行仍r243 pid6940，**本阶段尚未生产装载/未写生产金额**；W5将在门禁后另执行并留痕。
- **正式主树全量回归**（main@35eb463，18:41:00–18:48:40）：**1 failed（仅既有r85 killswitch disk proof）/9624 passed/1 skipped/89 warnings/457.72s**；比r243基线9600 passed +24新增测试全过，**零新增红**。证据 `docs/ops/_r245_main_full_regression.txt/.rc.txt`。静态六门禁PASS（complexity 602文件/279650 LOC、架构21/环1、blocking-rest9/41、dependency0、init0、order mutation65）；`docs/ops/_r245_gates_final.txt`。完整实施验收 `docs/ops/_r245_w1_w4_implementation_acceptance.out`。
- 说明：首次在无.env/data的r245开发worktree副跑全量15failed/9607passed；其中2个reconciliation_drift由本次清理路径对轻量测试桩直call缺失引起，已在35eb463 getattr兜底修复并定向3passed；其余13为worktree缺token/实盘data fixtures，正式主树全量已全过。未以副跑冒充验收。

#### 二、W1–W4实现摘要
- **W1终态快照**：新`data/ledger_snapshots.py` additive表`trade_lifecycle_snapshots`按record_id不可变保存；全平前先快照→投影→删内存；`record_external_close`/强制清理/无快照fallback留closed_unsettled不冒称terminal；ghost按record_id读取，仅closed且qty/pnl/fees/reason一致时zero-increment covered，不再二次减仓；新symbol周期不劫持旧快照。新测7例。
- **W2权威缺腿**：新`data/fill_completeness.py`归一OKX fills→审计启动前15min closing fills；同claim/outbox补缺腿，无snapshot只隔离不写金额。`fill_ledger`区分aggregate(order_tracking/algo)与detail(fills/ghost_bill)，允许同ord多tradeId fill；aggregate与details做qty/gross/fee等价覆盖，不对平则coverage_conflict不落账。`TradeJournal._reduce_position`对有runtime的纯估算平仓拒绝，事故中最后11币估算被挡，随后authoritative ord4214101882899771393/trade410818590入outbox并records_synced，终态qty52、net0.014524285、total fees0.005562775。新测6例。
- **W3幂等重放**：`ledger_apply_plans`组级持久化before/expected/总delta/status/revision/attempts+`ledger_runtime_leases`跨进程租约；quarantine增resolution_code/ref/by/evidence_json（旧库ALTER）。ghost组在Journal副作用前落plan，prepared→journal_applied→records_synced CAS；recover按DB实际状态(expected/partial/before/歧义)续跑/补record/隔离，不再60s后无脑orphan。新测7例覆盖10次重放/重启零增量、三类提交点崩溃、缺plan、状态篡改、lease/CAS/resolution。
- **W4隔离恢复**：只读OKX fills+bills固化5 fills/5 bills（`docs/ops/_r245_w4_arb_authoritative_*.json`）。权威truth：入仓52币fee.00277706；出口52币(21+20+11) gross.01731 exit fee.002785715；total fees.005562775；net(不含entry fee).014524285；bills sumBalChg .011747225互证。原ledger两出口aggregate经明细等价核对（20币=.0136/.0010749=18币+.2币两fill），仅最后11币单缺。纠正此前首出口ord号笔误：正确为`4214050069555163137`（非...65137），文档与测试已修正，金额未变。
- **W4脚本/候选**：`scripts/ops/r245_recover_arb_4214046094093168641.py`默认只读；--apply先backup+schema，精确校验唯一基线后单事务新增final ledger(records_synced)/link/terminal snapshot，修trades/record终态并解除id2（W4_AUTHORITATIVE_RECOVERY+ref+evidence）；提交后全表fingerprint仅6允许表按白名单变化（31非相关表hash不变、无删除行），二次apply already_recovered且整库sha不变。候选副本`backups/trading_r245_w4_candidate_20261224_1833.db` before sha cb76822b... → after 4f1d4cc3...，replay同after；quick_check ok；snapshot_hash647672...可被LedgerSnapshotStore.load；ledger records_synced9/quarantine0、unresolved0。候选证据 `_r245_w4_arb_candidate_dry/apply/replay.out`与proof.out；新测4例（bills互证/原子apply/哈希roundtrip/备份restore/篡改与缺证据拒绝）。

#### 三、当前运行与下一步W5
- 当前仍r243 pid6940运行；18:20:27曾因代理SSL/超时使risk_margin=UNKNOWN→L0 kill switch，18:34:45经独立授权操作清除，health已恢复ok/trading_ready=true/risk_state_fresh=true；与本专项代码/金额无关（本阶段未装载），W5前再复核。期间XRP多仓两张交易所条件保护单保持live，ARB隔离仍未在生产恢复。
- W5门禁：正式全量已过、静态门禁全过、W4候选双干跑/重放零diff已过。下一步必须在维护窗先只读pre-probe→备份trading/orders/state/config→stop.py确认进程/8080释放→用同一脚本应用生产（report/evidence_ref在已提交docs，避免启动时脏树）→独立verifier（quick_check、ledger3行qty52/gross.01731/fee.002785715、record/trade/snapshot、unresolved0）→启动新commit隐藏启动、验证boot/tree_clean/health/保护单→至少30min只读观察（含outbox/quarantine/新fill逐腿、recover_all多轮零增量）；任何异常自动回退代码+DB备份。**W5结果见后续W5报告；在此之前生产金额仍未改，净PnL/胜率继续标“账本不完整”。**

---

## 19:25 r245 W5生产恢复/装载/30min观察PASS：ARB三腿对平净+.014524285、unresolved=0；boot20a5354/tree_clean/pid21716；保留代理网络抖动P2

### 【每日巡检日报】2026-12-24（r245 W5完成，19:25快照）

#### 一、W5执行结果
- 入口门禁全部通过后，18:50:22独立只读pre-probe：health ok/readytrue/killfalse；OKX ACCOUNT_OK、XRP长仓0.05、SL+TP两张条件单live、PENDING0；随后18:50:38在线备份trading（sha718c6ba3…）/orders/state/config，18:50:44 stop.py rc0（在途0、6进程全退、8080释放），**维护窗开始**。
- 18:50:57用W4同一白名单脚本对生产停栈DB `--apply`（自动备份trading_pre_r245_w4_recovery_20261224_185057.db，sha与停前一致）：**APPLY_RC=0/status=recovered/changed=true/quick_check ok**；变更仅6个允许表、31非相关表hash不变。
- 生产独立只读复核：ledger出口聚合 **n=3/qty=52/gross=.01731/fee=.002785715**（原2行41币）；records closed/qty52/pnl**.014524285**/pnl_percent**.5227157726**/fees**.005562775**/exit_reason stop_loss/filled_price.10688/close_time14:07:04.671640；trades pnl_usdt**.014524285**/pnl.0026150470/fees.002785715/gross.01731/slippage=funding=spread0；terminal snapshot_hash64767273…；id2 resolved1/W4_AUTHORITATIVE_RECOVERY/ref `docs/ops/_r245_w4_arb_candidate_apply.out`；**unresolved_quarantine=0、nonterminal_ledger=0**。
- 再次`--apply --no-backup`：already_recovered/changed=false；生产DB停栈恢复后sha **658200e5…e833ac** 前后不变（整库零字节diff）。apply证据 `_r245_w5_recovery_apply.out`、replay `_r245_w5_recovery_replay.out`。

#### 二、新代码装载与观察
- 18:51:25 Hidden启动新栈（OKXQT_SHADOW_MIRROR=off）；boot fingerprint **commit20a5354/pid21716/18:51:34/tree_clean=true/dirty0/config_dirty[]**；启动首gate前degraded/pre_boot_snapshot为预期，**18:53:09首新鲜risk快照后 health=ok/engine healthy/readytrue/pausedfalse/killfalse/riskfreshtrue/restart0**。启动约104s到完全ready。
- **30min只读观察18:53:13–19:23:16（1803s，179样本）**：179/179 http=ok/engine healthy/trading_ready=True/trading_paused=False/kill=false/risk_state_fresh=True/restart=0；179/179 pos1(XRP long)、cond2、orders18587(+0)、trades365(+0)；ledger始终records_synced9、unresolved0、ARB终态始终正确；boot20a5354/pid21716/dirty0。**无新成交/订单/隔离/非终态/重启/新L0**；无新代码Traceback/loop error，未触发回退。
- **残余代理网络P2（既有基础设施，不是本次恢复/代码）**：18:54–18:55代理超时突发（18:54超时类132条、18:55 21条，窗口累计TimeoutError173/NETWORK-DOWN1/ERROR149/CRITICAL5、实际时间戳Traceback0）；期间account_risk_blind/okx_api_down/position_sync_degraded告警，18:55:09–15自动恢复；之后偶发timeout至19:21:06。健康样本仍全ok/ready/fresh/killfalse，未重新武装L0；未改代理/密钥/风控掩盖样本。
- 19:23:36最终独立probe：health ok/ready/pausedfalse/killfalse/fresh/restart0；ACCOUNT_OK USDT eq241.72481361/avail239.77456361/frozen1.95025；POSITIONS_OK1 XRP long0.05 avg.7929 margin1.98225 upl-.032；PENDING0；conditional2均live（SL4214406818799792133 sz.05@.7815；TP4214400507378905089 sz.03@.8249）；quick_check ok；ledger records_synced9/unresolved0/trades365；boot clean。证据 `_r245_w5_load_observation.out`、`_r245_w5_final_probe.out`、`_r245_w5_live_recovery_acceptance.out`。

#### 三、结论、残余与回滚
- **W5 PASS（专项范围内生产闭环）**：生产ARB生命周期已由权威3腿/等价聚合对平，trades/trade_records/terminal snapshot三方一致，ledger_quarantine id2按证据恢复，无未解决隔离；新代码独立运行30min无新增账本异常。净额0.014524285为退出gross0.01731减exit fees0.002785715（不含另计entry fee0.00277706；总费用0.005562775）；不将“专项闭环”夸大为对历史365笔的全量重结算审计。
- 残余：①既有代理超时突发仍可出现account_risk_blind/position_sync_degraded瞬时告警，本次自动恢复且未L0；建议基础设施侧另续观/治理，非r245代码可解决；②XRP多仓未退，继续由交易所SL/TP管理，不人工干预；③W5运行boot为20a5354（代码/初始证据），后续W5文档提交bf76bbe之后若watchdog重启会boot新docs commit但代码不变。
- 回滚目标：停栈后恢复`backups/trading_pre_r245_apply_20261224_185038.db`（trading sha718c…，同orders/state/config备份）与旧代码（W5前运行501ff34/r243）；当前W5证据已保留，回滚需重新评估。未push远端。

---

## 19:35 r248 空仓后EMA全链路跟踪：连续3个goal rounds仓位均未自然退出，任务转入blocked等待外部行情；未触发下游门，未新增成交

### 【每日巡检日报】2026-12-24（被动等待空仓，19:35 快照）

- **目标状态**：goal `goal-cc37ad9d-f664-4807-bbed-c76d4341bcbf` 连续Round1/2/3（18:46、19:25、19:35快照）观察，同一笔 **XRP-USDT-SWAP long** 始终存在，未发生自然退出/空仓；按goal政策已达“同一阻塞条件连续3个rounds”，标记 **blocked**，具体阻塞=`XRP多仓尚未由交易所TP/SL或策略自然退出，空仓与后续EMA成交跟踪无法发生`。不是技术故障或风险阻断；可人工恢复目标继续轮询。
- **19:35:39最终health**：status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、kill_switch_enabled=false、risk_state_fresh=true、risk_state_age≈30s、pause_reason=null、restart_count=0。
- **仓位**：position_state saved19:35:04 count1：XRP long qty0.05、avg_cost0.7929、mark0.7879、unrealized≈−0.025U、strategy=trend、risk_level=normal；conditional saved19:35:31 active2、pending0、failed0（SL4214406818799792133 sz0.05@0.7815 live、TP4214400507378905089 sz0.03@0.8249 live）。自16:33开仓至今仍非flat。当前运行boot20a5354/pid21716（r245 W5装载，非本轮改动）。
- **订单/成交/门**：orders仍18587、trades仍365（新boot后+0/+0，当前r243+r245整段无新单无新fill）；新boot后至19:35 allocation ema_trend ETH **37条全部False/single_position_limit/allocation1.0**，grid XRP7条False/strategy_not_focused/alloc0；order_attempts capital_focus_single_position_limit37、strategy_not_focused7、signal_conflict1等；无order_placed/fill。因未空仓，**EVGATE、TradeCostAnalyzer、churn、L0真实下单链、费用与新增账本闭环均未到达，无法给终态验证**。
- **已完成的异常处置**：18:20 UNKNOWN margin误报L0已于18:34:47按授权释放并恢复ok，详见18:45节；并行r245 W5已恢复历史ARB隔离账并使当前unresolved quarantine=0（`ledger_quarantine unresolved=0`，DB只读核验19:35），为后续新成交核对准备就绪。网络监控中无新L0；r245 W5测试/观察由并行工作负责，本报告不冒充。
- **监控收尾**：19:35:19启动的只读watch在确认第3轮仍持仓后按blocked停止并收集（`_r248_watch_partial.out`仅起始基线，无新增事件）；未留后台任务。audit证据`_r248_audit.out`、`_r248_final_health.out`。
- **下一步（需恢复目标或用户继续指令）**：待XRP自然退出（SL0.7815/TP0.8249或策略退出），立即核对空仓后首条ema_trend信号：allocation=1.0→EV verdict→TradeCostAnalyzer→churn/decision validation→risk_gate→order placed/filled；然后核对orders/trades/trade_records/authoritative_fill_ledger/ledger_quarantine及真实费用PnL。不人工干涉、不放宽风险阈值；本轮未push。

---

## 20:45 r249 空仓后EMA链路恢复真实成交：r245代码6次自拒定位为取整后名义<5U；修复并装载6d26a12后首条ETH信号全门通过，真实成交0.04张@1561.36、手续费0.00312272U；账本闭环待该仓终端退出后终验

### 【每日巡检日报】2026-12-24（r249 修复/装载/首笔真实成交已证，终端账本仍待退出）

#### 一、结论摘要
用户20:11报告已手动平仓；只读确认 `position_state count=0`、conditional0，独立probe20:22:18 ACCOUNT_OK/POSITIONS_OK count0/PENDING0/conditional0，USDT eq=241.73484136/avail=cash241.73484136/frozen=0/upl=0，确为flat。r245旧代码pid21716在20:11–20:20连续6笔ema_trend ETH信号均获allocation1.0且通过前置门，却在`_post_reduction_recheck`以“取整后0.003币=4.69U<5U”自拒；根因是r487的抬回最小名义逻辑误用未取整的6.00U判据。r249 `6d26a12`按lot取整后的实际币数/名义判断并仅抬回至最小可成交lot；4新测红→绿，全量9628passed仅既有r85/1skipped、mutation CLEAN、门禁PASS；20:22:44装载boot6d26a12/pid17780/tree_clean。**修复后首条EMA信号evt-my1j8xza-00001于20:23:25生成，20:23:41.922真实提交成功，交易所最终filled 0.04张@1561.36，两笔Taker成交合计0.04张，手续费−0.00312272U；本地trade_records新增open记录、orders.db filled、独立OKX账户/仓位/4张SL/TP保护均已核对。** 该仓至20:44仍在，**trades/authoritative_fill_ledger/trade_lifecycle_snapshots的终端退出闭环尚待TP/SL退出后核对；本报告不把开仓凭证冒充已结算闭环。**

#### 二、空仓→r245六次自拒→r249根因修复
- **空仓后旧代码六次真实拒绝**（pid21716 boot20a5354，orders rowid18588–18593全rejected、filled0、exchange_order_id=NULL；trades仍365）：
  - trace `evt-my1iswyd-00080`@20:11:10.783；`evt-my1iua8q-00081`@20:12:10.683；`evt-my1ivpl8-00084`@20:13:24.286；`evt-my1ix11b-00086`@20:14:29.262；`evt-my1j2qgq-00088`@20:18:51.574；`evt-my1j4j4q-00089`@20:20:28.788。全部同一WARNING：`Post-reduction recheck rejected ETH-USDT-SWAP: qty=0.003000 contracts=0.03 notional=4.69(or4.68) min_notional=5.00 (strategy=ema_trend)`。未提交交易所、无成交、无费用，不是风险阈值拒绝；此前allocation已allowed=true/1.0 allow_pool（例如首条20:11:00.871），首条TradeCostAnalyzer PASSED cost0.1100%、breakeven1564.9344、P30 Min profit ok。
- **根因**：`execution/order_executor/_executor.py::_post_reduction_recheck`旧r487先以未取整`quantity*price`（0.00384263×1562.98≈6.00U）判断是否跌破min_notional；实际向下取整为0.03张=0.003币后名义4.69U<5U，才复查并拒绝自己的结果。原意抬回最小可成交量但判据时机错误。
- **修复6d26a12**：先由 `_round_quantity_to_lot_checked` 得整手张数并转币数，按**实际将提交的`new_quantity*price`**比较min_notional；低于阈值才向上取整到满足5U的最小lot，再算最终币数；若抬回后仍<5U照旧拒绝/落库/报错（fail-closed）。不放宽5U下限、不增加仓位、不改门槛。
- **测试证据**：新`tests/unit/test_r249_post_reduction_rounded_notional.py`4例；修复前1failed/3passed（实际实盘0.00384263@1562.98 → old返回None并复现4.69<5告警），修复后4passed；覆盖真实ETH案例/原始低于阈值/无需膨胀不抬回/抬回仍低必须拒绝。相关定向101passed；`test_r146_latency...`一次计时抖动失败15ms>1ms，单测重跑passed，与改动关系仅时间波动。全量**9628passed,1failed仅既有r85 killswitch disk proof,1skipped,90warnings,468.32s**；mutation CLEAN。静态门禁 complexity 602files/279652LOC PASS（基线显式+2）、architecture21包环1、blocking-rest9/敏感41、dependency0、init-residue0、order-mutation65均PASS。证据`_r249_targeted.txt`、`_r249_main_full_regression.txt`、`_r249_mutation_check.txt`、`_r249_gates.txt`。

#### 三、r249装载与观察
- 20:22:18 flat pre-probe如上；20:22:23备份 trading137269248B quick_check ok tables38、orders28192768B ok、state/config备份齐全（`_r249_backup.out`）。
- stop.py rc0、确认无栈进程/8080释放；20:22:36启动，READY_AFTER12s，boot指纹**commit6d26a12/pid17780/recorded20:22:44/tree_clean=true/dirty_count0/dirty_py[]/config_dirty[]**。20:22:56 Initial equity241.75/effective241.75；20:23:08 RiskGate export loop started，首个新risk快照后health于20:24:14样本已ok/readytrue。
- r249 5分钟观察`_r249_load_observation.out`共31样本：前7个pre_boot_snapshot degraded/readyfalse（20:23:03–20:24:04），之后24个ok/healthy/readytrue/fresh、paused0/kill0/dirty0；risk_pausedfalse全程。`new_orders=1`即成交单，trades仍365、pos_count1、cond_active4至20:28:08。后续20:28–20:44 watch持续ok/ready/killfalse/fresh，持仓未退。

#### 四、首条r249 EMA信号逐门证据（trace evt-my1j8xza-00001）
- **产生/分配**：20:23:25.698 `[ema_trend] ETH-USDT-SWAP base_position 296.20 capped to 3.0 USDT (total_capital241.73, allocation0.4805)`；20:23:25.703 signal long @1563.20 qty0.003 conf0.82；allocation_decisions记录`allowed=true, allocation=1.0, layer=focused_allocation, mode=focused, open_position_count=0, reason=allow_pool, strategy=ema_trend, symbol=ETH-USDT-SWAP`；risk `_compute_unified_position_size`20:23:27.664 boost1.00 qty0.003843 notional6.00 margin3.00；signal_sizing_gate把qty0.003→0.003838。
- **EV/成本/churn/风控**：该trace无EVGATE veto/风险门/churn或decision-validation拒绝记录，FUNNEL于20:23:29.924 pass并进入订单队列（ORD00000000 priority3）。执行器TradeCostAnalyzer20:23:32.084 **PASSED cost0.1100%, breakeven1563.7325**；P30 Min profit ok notional5.9954 expected_profit0.119909 min_required0.023982(fee0.005995×4)；AntiDebounce volatility1.0→multiplier1.50；成本/审核未缩单，FingerprintMasker qty保持0.003838，price1562.0142→1562.2100。EV/成本等部分门的详细数值未单独落全量JSON，本报告只陈述日志可见的PASSED/无拒绝及实际放行，不夸大为逐项公式重算。
- **提交与取整**：20:23:38.172 OKX place_order body `instId ETH-USDT-SWAP, side buy, ordType limit, sz 0.04张, tdMode isolated, lever2, clOrdId okxqtematETHSWA1798115015752emat, px1562.21`；20:23:41.922 `Order executed:4214860188836671491, long ETH-USDT-SWAP @1562.2100`。r249修复后0.04张=0.004币名义约6.25U≥5U，复检通过并真实提交（与旧6次拒单对照）。
- **OKX权威最终结果（20:24:10/29独立私有REST只读get_order/get_fills/get_bills/probe）**：订单`4214860188836671491` state=filled、ordType=limit、side=buy、posSide=net、px=1562.21、sz=0.04、**accFillSz=0.04、avgPx=1561.36**；两笔Taker成交execType=T：0.03张@1561.36 fee**−0.00234204U** tradeId4773585266 billId4214860188870225923；0.01张@1561.36 fee**−0.00078068U** tradeId4773585265 billId4214860188870225922。合计**0.04张=0.004ETH、avgPx1561.36、fee−0.00312272USDT**，名义6.24544U、实际费率0.05%。get_order顶层fillSz仅显示最后一笔0.03、accFillSz0.04，已以accFillSz+两条fills+bills互证。交易无rebate、pnl0（开仓）。
- **持仓/保护（20:24:10 probe + local）**：OKX POSITIONS_OK count1 `ETH-USDT-SWAP long pos0.04张 avgPx1561.36 upl+0.00212 margin3.12272 isolated`；本地position_state首次saved20:23:59 count1 qty0.04 avg1561.36 mark1561.7 upl+0.00136 margin3.12272；到20:44:07 qty0.04 mark1566.91 upl+0.0222；USDT eq241.73387864/avail/cash238.60899864/frozen3.12488/isoEq3.12169262；无pending。4张条件单全live：TP1 algo4214860538440298497 sz0.01@1570.72(40%)、TP2 4214860669235474433 sz0.02@1582.4384(50%)、TP3 4214860761778597889 sz0.01@1595.7099(10%)、SL4214860607025557505 sz0.04@1550.42；local cond saved20:24:33 active4/pending0/failed0。保护完整、风险normal，无人工下单/撤单/平仓。

#### 五、账本/费用核对（开仓阶段，终态未到）
- **交易所实际**：0.04张@1561.36，两笔fee合计0.00312272U。**本地orders.db**：rowid18594 trace evt-my1j8xza-00001 exchange_order_id4214860188836671491 status=filled quantity0.004币 filled_quantity0.004币 reject_reasonNULL；price列1563.20是信号参考价，不是提交价；订单日志/交易所px1562.21与trade_records.price1562.21一致。**trade_records**唯一新增open：id4214860188836671491 ETH-USDT-SWAP ema_trend long limit quantity0.004币 price1562.21 filled_price1561.36 leverage2 margin3.12442 fees**0.00312442** statusopen create_time20:23:48.628497 exit_reason暂manual signal_typeema_trend_entry trace一致。日志20:23:44 `_open_position: Position opened long ETH… qty0.0040 margin3.12 fee0.0031`；数量与交易所0.04张×0.1=0.004币一致。
- **已发现小额估算差（须保留为残余）**：本地margin3.12442按提交限价1562.21×0.004/2算，交易所实际3.12272按成交均价1561.36算，差**0.00170U**；本地fees0.00312442按限价×0.004×0.05%估算，交易所两笔实际合计0.00312272，**本地多计0.00000170USDT**。是正向价格改善下用限价估算而非实际成交费的差异，不影响数量/真实仓位，但严格对账不能称分毫不差。r245 fill completeness对开仓费仅只读审计未自动回写；新开仓尚无terminal snapshot，待在退出时核对最终entry_fee使用哪个数及是否再次出现mismatch。
- **trades/authoritative ledger**：至20:44 `trades`仍365（新增0，开仓open尚未进closed trades表），authoritative_fill_ledger仍10行全records_synced，未出现新ord/两tradeId/billId条目；ledger_trade_links仍10。r245设计覆盖开仓费/生命周期，终态才写trade_lifecycle_snapshots；当前仅有旧XRP/ARB两条terminal快照，新增ETH open snapshot0，属未终结阶段，不伪称已闭环。ledger_quarantine unresolved0（id1/id2 resolved1），无新隔离；需等TP/SL部分及全平后确认每腿唯一覆盖、records/trades fees(entry+exit)、PnL、terminal hash。当前只确认开仓事实、保护与局部记录一致，**最终账本闭环PENDING_EXIT**。
- **其他观察项**：①首个新risk快照/health ok于20:24:14样本，而成交20:23:41.922，health在boot后短暂degraded/pre_boot_snapshot并不能证明内存risk未执行；记录为健康信标就绪时序P2，不当作成交已通过health evidence。②`_resolve_fill_info`20:23:42/48报警“fill_sz0.03<requested0.004币”，实际是仅读顶层最后一笔fillSz；它保留请求quantity0.004，交易终态accFillSz0.04+两笔fills0.03/0.01证实际全量，本地order filled0.004/记录正确。该告警原因及读取字段值得后续小修，不造成本次数量少计。③并行r245 W5历史隔离恢复属前序工作，不重复归功。

#### 六、证据与下一步
- 证据：`_r249_preload_probe.out`、`_r249_backup.out`、`_r249_start.out`、`_r249_load_observation.out`、`_r249_trace_first.out`、`_r249_trace_afterfill.out`、`_r249_exchange_verify.out`、`_r249_postfill_probe.out`、`_r249_fill_trace_log.out`、`_r249_ledger_check.out`、全量/门禁/定向测试输出。运行boot=6d26a12/pid17780，HEAD=6d26a12（报告提交前），主树代码clean。
- **下一步**：只读watch当前ETH多仓到TP1/TP2/TP3/SL自然退出，逐腿记录订单、fees、gross/PnL、authoritative ledger、records/trades/snapshot与quarantine；如新ema信号加仓或其它策略动作，按实际证据记录，不放宽单仓/风险阈值。到达terminal后补全费用/PnL闭环或报告差异，再判目标是否完成；当前“真实新订单与成交”已实现，**“终端账本闭环”未完成，goal保持active**。

---

## 21:07 r250 首笔r249 EMA交易完整闭环PASS：三腿退出0.004ETH、实际总费0.006266985U、经济净利0.036823015U与账户增量一致；期间第二次UNKNOWN-L0已授权释放、r231并发造成短时重复保护已自愈；随后第二笔EMA已真实成交

### 【每日巡检日报】2026-12-24（r250 最终闭环验收）

#### 一、最终结论（第一笔修复后EMA交易已完成全生命周期）
r249修复并装载后首笔`ema_trend` ETH多单`4214860188836671491`已由市场自然退出策略全部平完：开仓0.004ETH，三腿退出合计0.004ETH，**终端`trade_records`/`trades`/`authoritative_fill_ledger`/`ledger_trade_links`/`trade_lifecycle_snapshots`全部对上OKX真实成交与账单，未解决quarantine=0**。交易所实际毛PnL**+0.04309U**、退出费**0.003144265U**、入场费**0.00312272U**、总费**0.006266985U**；经济净利=0.04309−0.006266985=**0.036823015U**。独立OKX账户USDT eq从开仓前241.73484136326516增至全平后241.77166437826517，**实际增量+0.03682301500001U，与账本净利差仅9.4e-15U浮点噪声**。之前本地开仓费按限价估算0.00312442U的差异已由r245内部对账在三腿过程中改为真实0.00312272U，终态record fees与实际逐分吻合；无需再宣称开仓费残留差异，但限价估算字段margin3.12442与交易所初始margin3.12272的历史值仍保留在静态record字段（不影响成本/PnL闭环）。

#### 二、三腿退出与逐笔权威账单（OKX get_order/get_fills/get_bills，独立私有只读）
| 腿 | 机制/本地关联 | OKX exit order | 张数→币数 | 成交价 | fillTime/本地exit_time | tradeId/billId | OKX pnl(gross) | OKX fee | 本地exit_reason/ledger source |
|---|---|---|---|---|---|---|---|---|---|
| 开仓（不是退出） | ema_trend limit buy；r249修复首单 | 4214860188836671491 | 0.04张→0.004ETH | 1561.36 | 20:23:42.166附近（get_fills ts1798115022167） | 两fills trade4773585265/4773585266，bills4214860188870225922/5923 | 0 | **−0.00312272** | entry / 两笔合计fee |
| 退出1 | 原TP1 algo4214860538440298497触发；本地exit_reason=take_profit | 4214934754502094849 market sell | 0.01张→0.001ETH | **1570.82** | exchange fillTime1798117244396（21:00:44.396）；本地exit_time21:00:52.120668 | 4773673780 / 4214934754502094850 | **0.00946** | **−0.00078541** | ledger source=algo, records_synced |
| 退出2 | profit_lock部分止盈，order日志止盈触发；本地exit_reason=profit_lock_partial | 4214936957853872129 market sell(reduceOnly=true) | 0.02张→0.002ETH | **1574.16** | exchange fillTime1798117310061~62（21:01:50）；本地exit_time21:01:57.517005 | 4773707015 / 4214936957887426561 | **0.02560** | **−0.00157416** | ledger source=order_tracking, records_synced |
| 退出3/终态 | PROFIT_LOCK trailing full close（pnl=0.52%,retrace0.49%,trail0.37%）；本地exit_reason=profit_lock_trailing | 4214944924045127681 market sell(reduceOnly=true) | 0.01张→0.001ETH | **1569.39** | exchange fillTime1798117547473（21:05:47.473）；本地exit_time21:05:48.872970 | 4773731788 / 4214944924078682113 | **0.00803** | **−0.000784695** | ledger source=order_tracking, records_synced |

- 实际价格改善/滑点：开仓提交限价1562.21、成交均价1561.36；三次退出为市价/条件触发，fills均价如上行。Taker费实算：开仓6.24544×0.05%=0.00312272；退出1 15.7082×0.05%=0.00078541；退出2 31.4832×0.05%=0.00157416；退出3 15.6939×0.05%=0.000784695；均与OKX bills一致。无rebate；funding_cost=0及可见账单无资金费。
- **合计**：退出张数0.01+0.02+0.01=0.04张=0.004ETH，与开仓量一致；gross PnL 0.00946+0.02560+0.00803=**0.04309U**；exit fees=0.00078541+0.00157416+0.000784695=**0.003144265U**；gross−exit fees=**0.039945735U**；再扣实际入场费0.00312272=**经济净利0.036823015U**。

#### 三、DB账本最终核对（`_r250_final_reconcile.out`，Decimal）
- **authoritative_fill_ledger**：根trade_record_id `4214860188836671491`恰3行新退出，claim_key=`okx_fill:4214934754502094849:4773673780` / `okx_fill:4214936957853872129:4773707015` / `okx_fill:4214944924045127681:4773731788`；全部status=**records_synced**、applied_trade_id=root、attempts=0、quarantine_reason空；source分别algo/order_tracking/order_tracking；contracts0.01/0.02/0.01、coin_qty0.001/0.002/0.001、px1570.82/1574.16/1569.39、gross0.00946/0.0256/0.00803、fee与上表逐位一致。全库13行全records_synced（新增3）。
- **ledger_trade_links**：根trade_id恰3行，与claims一一对应，applied_qty合计0.004、applied_fee合计0.003144265、applied_gross合计0.04309、applied_pnl合计0.039945735；before/expect_json显示由open余量0.004→0.003→0.001→closed逐步幂等应用（第一腿后record.fees0.00390813已含实际entry0.00312272+exit0.00078541，证估算差被权威实费替换）。
- **trades**：该根新增1行（trade_id/root4214860188836671491），direction long、entry_price1561.36、exit_price1569.39、quantity0.004、entry_time20:23:44.045907、exit_time21:05:48.872970、exit_reason=profit_lock_trailing、fees(仅退出费)=0.0031442650000000003、pnl_usdt=0.0399457350000006、direction_gross_pnl_usdt=0.0430900000000006、win=1；trades总数366。`pnl_usdt`为毛利减退出费、不含entry fee；entry fee在trade_records.fees与终态snapshot另列。比较差值仅3e-19/6e-16浮点噪声，均<1e-9。
- **trade_records**：root id4214860188836671491 status=**closed**、quantity0.004、filled_price(终态最后腿)1569.39、exit_reasonprofit_lock_trailing、close_time21:05:48.878951、fees=**0.006266985**（actual entry0.00312272+exit0.003144265）、pnl=0.0399457350000006（同trades pnl_usdt）、pnl_percent1.2785008097503088%、margin静态3.12442、price1562.21；之前open唯一记录已关闭，无重复root。
- **trade_lifecycle_snapshots**：新增root terminal1条、state=terminal、revision1、closed_quantity0.004、remaining_quantity0、avg_cost1561.36、entry_fee**0.00312272**、exit_fees**0.003144265**、gross_pnl**0.0430900000000006**、realized_pnl**0.0399457350000006**、last_exit_price1569.39、last_exit_reasonprofit_lock_trailing、terminal_at21:05:48.873966、snapshot_hash=`2dabb3a1e1bc4e8d58df3a1be94ba828f7a8c6e3b07d7b2ae03ccb0a87f521bc`；全库3 snapshots（旧XRP/ARB+新EMA）。与records/trades/ledger/sum authority一致。
- **ledger_quarantine**：unresolved=**0**；无新增隔离，id1/id2仍resolved1。账实核对：USDT eq20:22:18起点241.73484136326516→21:05:59全平241.77166437826517，Δ**+0.03682301500001U**=经济净利0.036823015（误差9.4e-15）。**目标要求的实际新订单→成交→费用→四账/快照闭环已完整闭合。**

#### 四、期间两个安全事件与处置（不隐藏）
1. **20:56:56.325第二次代理超时导致margin UNKNOWN→L0误报**：risk_events前两次defer然后在unknown value1.0≥0.7时executed:kill_switch_frozen，kill state enabledtrue/by risk_monitor:margin/arm_classunknown；health degraded/readyfalse但risk_state freshtrue、trading_pausedfalse、restart0。此时ETH仍受4保护单保护。代理超时20:56约42条/20:57约15条，20:56:49/59等Proxy disabled60s。独立probe21:00:20与21:01:18 ACCOUNT_OK/POSITIONS1/PENDING0/conditional均live；21:01:18 USDT eq241.77735323、avail239.39835323、frozen2.379，实际占用/权益≈0.98%远低70%，随即TP1至少保留0.03张。21:00:27–21:00:58六次独立OKX/IP探针全HTTP200 code0、出口恒118.166.5.177。按常驻授权用token控制面`_r250_release_l0.py`请求`r250-l0-release-770d03ec65d3`，日志21:02:41.723 DISABLED（state观测21:02:43 applied:proof_verified/by ops_agent_r250:sha256:306ca828），随后health ok/readytrue/killfalse/freshtrue4次。**仅解除UNKNOWN自锁，不放宽真实阈值，不人工下单/撤单/平仓。** 第二次部分止盈在21:01:50先发生，证明L0未阻平仓。该L0根因仍是代理UNKNOWN反复武装，留P1基础设施/风控稳健性治理。
2. **r231保护单并发竞争瞬态重复，已自愈**：第二次部分止盈后实际净仓0.01张但旧SL0.03/TP占0.03；系统r231在约21:03:51–21:04:13并发心跳多次替换同一旧id，造成短时交易所实际4单：TP1582.43各0.01×2、SL1550.42各0.01×2（对0.01张净仓为2倍覆盖；均reduceOnly true）。下一轮串行结果：21:05:04.457取消多余TP4214941195845742593，21:05:13.192重置SL并取消旧2张；独立probe21:05:19终态保护**conditional count2**：TP4214940882413793281 sz0.01@1582.43 live、SL4214943538079313921 sz0.01@1550.42 live，local cond2一致，恰等于仓0.01张。未人工撤单，期间无因此成交/资金损失；21:05:47剩余0.001ETH由profit_lock_trailing正常全平，之后exchange probe21:05:59 POSITIONS0/PENDING0/conditional0/ALGO0、frozen0/upl0，USDT eq241.77166437826517。**记录为P1残余：r231 heartbeat_check缺并发互斥/替换幂等，短暂重复保护已实际发生并自愈；后续应做并发串行与回归，不建议只靠下一轮自愈。**

#### 五、完成后系统已恢复交易：第二笔独立EMA成交（仅作活性证据，非本目标终态）
第一笔全平后独立probe21:05:59确认flat，随后`ema_trend`再次满足条件：21:06:30.878 signal long ETH@1569.55 qty0.003，allocation_decisions21:06:34.682 allowedtrue/allocation1.0/allow_pool/open_position_count0 trace**evt-my1kscpq-00018**；统一sizing后qty≈0.003823；TradeCostAnalyzer21:06:41.324 PASSED cost0.1100%；新订单orders.db row18597 filled，exchange id**4214947077501464577**，实际avgPx**1569.64**、0.04张=0.004ETH，21:06:52.906 journal Position opened @1569.64 qty0.004 margin3.14 fee0.0031；21:07:37独立probe ETH long pos0.04 avg1569.64 margin3.13928 upl−0.00364，USDT eq241.76492510/avail238.62924510/frozen3.13568，4张保护均live：TP1 4214947638699339777 sz0.01@1579.05、TP2 4214948082993573889 sz0.02@1590.83、TP3 4214948593222266881 sz0.01@1604.17、SL4214947739396190209 sz0.04@1556.61，local cond active4。**证r249修复后可连续产生真实EMA成交；本笔第二交易尚未完成退出与终态账本核对，不属于第一笔闭环PASS证据，也不应把21:07仍持仓误称flat。** 健康21:07:33 ok/readytrue/pausedfalse/killfalse/freshtrue/restart0。local position_state在21:07:51尚滞后(saved21:06:17 count0)而交易所probe已1仓，仅记P2观测量；cond和orders已反映新单，实际以交易所probe为准。

#### 六、证据与目标归档
- 关键证据：`_r250_exit_verify.out`（TP/三腿与DB）、`_r250_profitlock_verify.out`（第二腿order4214936957853872129）、`_r250_finalexit_verify.out`（终腿4214944924045127681 avg1569.39 fee0.000784695 bills）、`_r250_final_reconcile.out`（Decimal+account delta）、`_r250_ledger_after_fullclose.out`（DB状态）、`_r250_final_reconcile.py`；L0：`_r250_l0_probe*.out`/`_r250_proxy_probe.out`/`_r250_release_l0.out`/`_r250_probe_post_selfheal.out`；第二笔：`_r250_second_entry_probe.out`。
- **目标完成依据**：第一笔修复后信号从allocation1.0全链至实际成交，再至三腿全平，账本四表+terminal snapshot与OKX权威fills/bills、账户余额变动一致，unresolved0；目标要求已实现，本轮在更新报告/台账后标记goal complete。不声称对所有历史交易重结算，不声称完全消除代理UNKNOWN或r231并发缺陷；这两项明确列为后续P1。

---

## 23:14 r251/r252 两项残余风险修复与装载：UNKNOWN保证金改自动恢复的临时禁新开仓守卫；heartbeat互斥并在慢同步后重验仓位，消除并发重复TP/SL与陈旧净仓错配；全量9637passed仅既有r85

### 【每日巡检日报】2026-12-24（r251/r252 专项修复与上线观察，进行中）

#### 一、r251 UNKNOWN保证金：由“可锁死L0”改为“失明即禁新开仓、有效安全测量自动恢复”
- **问题根因**：`RealTimeRiskMonitor._check_margin_risk`取不到margin时返回score1.0/EMERGENCY仅用于可见性；`RiskMitigationMixin._mitigate_emergency_stop`把它与实测emergency同路径，两次UNKNOWN(600s debounce)就武装持久L0，必须运营令牌解除。12-24两次真实误报(18:20、20:56)发生时实测占用仅约0.8%–1%，期间代理确有超时。不能继续将“没测到”冒充“测到100%风险”。
- **r251实现**：新增`core/margin_observation_guard.py`线程安全内存守卫。`_check_margin_risk`保持UNKNOWN分数1.0/EMERGENCY及`details.unknown=true`诚实告警，同时调用RiskGate的`note_margin_observation`。UNKNOWN→守卫立即使新开仓在`RiskGate.validate` L1返回`FREEZE`，reason明确“保证金/账户数据暂不可测…下一次有效测量自动解除，不需人工令牌”，details带`margin_observation_unknown`/守卫快照；平仓/止损/止盈等close信号穿透不受该守卫阻断。
- **自动恢复与真实风险红线**：下一次**有效且安全**测量(<配置emergency0.85)才`note_observation(measured=True)`自动清除守卫并写入last_recovery；若下一测量直接是高占用(≥0.85)，**不会清除**已有失明守卫，避免打开debounce窗口，正常实测风险仍走原两击去抖L0路径。`_mitigate_emergency_stop`若dim=margin且details.unknown走`transient_block:margin_unknown`：只确认/登记守卫，日志明确persistent L0 NOT armed，返回不消耗executed预算，不调用enable_kill_switch。若注入的是无守卫API的旧gate则fallback旧L0(fail-closed兼容)。守卫**从不调用disable_kill_switch**，运营者/真实风险已武装的L0不会被测量恢复悄悄解除。未改0.7/0.85阈值、入场/杠杆/仓位规则或配置YAML。
- **测试**：新`tests/unit/test_r251_margin_unknown_transient_guard.py`6例：守卫失明阻断/自动恢复；UNKNOWN→RiskGate L1禁开仓且close仍PASS；安全测量后自动可开仓；真/手工L0不被清除；UNKNOWN缓解不武装L0；实测margin emergency仍能武装L0；以及失明后首次测得0.9高占用时守卫不得凭该高危读数清除。原`test_336_failclosed_reason_honesty.py`中“UNKNOWN必武装L0”的旧契约按新安全设计改为transient guard断言，其它provenance诚实性保持。原`test_p2_defensive_regressions`仍断言UNKNOWN score1/EMERGENCY/unknown，未改弱。r251定向集170passed、修正测试隔离后复测20passed。

#### 二、r251+r252 条件保护对账：并发串行 + 慢同步后重取净仓真值
- **并发根因/修复**：15s `_heartbeat_loop`与scheduler monitoring都可调用`heartbeat_check`。r250实盘21:03:51–21:05:13两个周期拿同一旧TP/SL快照同时替换，短时生成重复reduceOnly TP/SL。r251新增`core/heartbeat_serialization.py::serialized_heartbeat`装饰器，每个manager一个`asyncio.Lock`，包住整个public `heartbeat_check`（取仓→algo同步→r231 rightsize→恢复检查）串行；对`__new__`测试/旧实例懒建锁。**红证**：把新增并发回归放到r250旧代码worktree HEAD7306873，`test_r251_concurrent_heartbeat_callers_are_serialized`确定性失败max_active=2；r251后同测通过max_active=1。
- **r251上线后发现同族残余（r252修复）**：r251已装载a4aa09f/pid23068运行；22:50:37、22:51:09 ETH连续两腿退出，22:51:24 r231用“同步前”的旧仓位net=0.003把SL从0.004降到0.003，但交易所实际已只剩0.001；虽**未再并发生成重复单**，仍出现一轮暂时保护过量(stale net)。下一轮22:52:27–35自动改为net=0.001，独立probe22:52:55确认exchange conditional恰2：SL4215159863703744513 sz0.01@1555.48 live、TP4215159628822720513 sz0.01@1590.6 live，对ETH long pos0.01，local cond2一致。根因是`heartbeat_check`第一次get_positions在可能很慢的`_sync_with_exchange`之前。**r252 9ca733c**在sync成功后立即再次`get_positions_checked`并以新真值覆盖positions再进r231；若刷新返回None则本周期跳过right-size/恢复（fail-closed），绝不用过期净仓改保护。新增两回归：慢sync期间仓位0.03→0.01时必须用0.01(1 coin)调reconcile；刷新None时不得reconcile/place。旧代worktree两测2failed，新代码与r231/r185/r251合计43passed。此刷新与r251锁共同覆盖“重复保护”和“陈旧快照过量”两路径；退出撮合与保护修改无法原子，下一次心跳仍会校对，但不再使用已知过期的同步前快照。

#### 三、提交/门禁/全量回归
- r251代码提交**4a8b7e6**：新margin guard、RiskMonitor/RiskGate/RiskMitigation接线、heartbeat lock、6新保证金测+1并发回归、更新旧336测试、刷新complexity基线279841/604文件。r251专项定向170passed。
- r251全量第一次9634passed但有2failed：既有r85 + 新增测试自身`test_live_ledger_isolation::test_no_test_source_points_at_the_live_data_dir`(新测试把`data_dir:"data"`指向实盘)。已改两处fixture用tmp_path，提交**a4aa09f**，重跑全量：**9635passed,1failed仅既有r85,1skipped,90warnings,485.51s**，mutation CLEAN，门禁全PASS。未把新增隔离失败掩盖/忽略。
- r252提交**9ca733c**：仅conditional_manager新增post-sync真值刷新9行+2测试/基线。全量**9637passed,1failed仅既有r85,1skipped,91warnings,816.81s**，mutation **CLEAN**。静态门禁(脚本返回码全0)：complexity PASS604files/279854LOC、architecture21包环1、blocking-rest9/敏感41、dependency0、init-residue0、order-mutation65。证据`_r251_targeted_final.txt`、`_r251b_main_full_regression.txt`、`_r252_targeted.txt`、`_r252_red_freshness.txt`、`_r252_main_full_regression.txt`、`_r252_mutation_check.txt`、`_r252_gates.txt`。

#### 四、生产装载与观察（截至23:14）
- **r251装载**：22:33:17独立probe当时ETH-long pos0.04张 avg1569.42 margin3.13884 upl−0.02828，4保护live；22:33:24备份trading137555968B/orders28209152B/state/config quick_check ok；stop rc0；22:33:37启动12s ready，boot **a4aa09f/pid23068/recorded22:33:45/tree_clean=true/dirty0**。10分钟只读观察61样本：前8个pre_boot_snapshot degraded（正常启动），后53个ok/healthy/readytrue/freshtrue，paused0/kill0/dirty0；期间risk_eq约241.75–241.76。
- **r251运行时r231实证**：22:51:24只出现一轮SL right-sized(old4215091610063187969→4215157555762802689)，非并发重复多新单；22:52:27–35下一轮again正确shrink至net0.001。独立22:51:41 probe曾见旧过量（因第二腿退出与同步竞态），22:52:55 probe确认完全纠正到1TP+1SL。该实证促成r252 post-sync重验。
- **r252装载**：r251运行期间系统继续正常交易；23:12:47 probe看到ETH平仓后下一BTC开仓单pending，按纪律**未在未保护的新仓上停栈**，等23:12:52 BTC EMA真实成交且23:13:06/13 TP/SL确认live。23:13:21独立probe：BTC-USDT-SWAP long **pos0.02张 avgPx49775.7 margin4.97757 upl+0.00484**，PENDING0，conditional2均live：TP4215201239204081665 sz0.02@50071.6、SL4215201500593106945 sz0.02@49072.9，USDT eq241.85077435/avail236.86818435/frozen4.98259；确认保护后23:13:26备份trading137654272B/orders28221440B/state/config ok，stop rc0，23:13:40启动12s ready。首启boot **9ca733c/pid20288/recorded23:13:48**但`tree_clean=false/dirty_count=18`且dirty全为本轮未入库docs证据、`dirty_py=[]/config_dirty=[]`；代码已装载但不满足干净boot最终验收。已提交报告/证据`d55b956`使工作树clean，于23:15:48再次正常停启（stop rc0、仅保留外部只读watch），**最终干净boot：commit d55b956（代码含r252 9ca733c）/engine pid20252/recorded_at23:15:55/tree_clean=true/tree_digest=clean/dirty_count=0/dirty_py=[]/config_dirty=[]**；READY约12s，首个新risk gate于23:17:24写入，health23:17:26样本转ok/healthy/readytrue/freshtrue。最终10min只读观察23:16:15–23:26:17共60样本：前7个为启动pre_boot_snapshot degraded（预期），后53/53全ok/healthy/readytrue/fresh/pausedfalse/killfalse/restart0，risk_pausedfalse、pos_count1、cond_active2、orders18603/trades369无异常变化，dirty0。BTC仓经停启全程由交易所TP/SL保护；恢复后pos1/cond2一直保持。23:26:33最终独立probe：ACCOUNT_OK USDT eq241.79615435/avail236.86818435/frozen4.92797/upl−0.0496，POSITIONS_OK1 BTC long0.02张 avg49775.7 margin4.97757 upl−0.04936，PENDING0，conditional2均live：TP4215201239204081665 sz0.02@50071.6、SL4215201500593106945 sz0.02@49072.9，PRIVATE_AUTH_BLOCKED=false。
- **r251风险1实盘触发验证状态**：装载a4aa09f后22:33–约23:13未再出现新risk_margin UNKNOWN事件（最近仍是旧代码22:09:53 deferred1of2；旧事件不改写）。因此已获得：生产代码相同boot、全量/定向/mutation红绿证据、10min稳定观察、真实r231并发事件验证；**自然UNKNOWN触发时“不武装L0且自动恢复”的实盘观察仍待发生**（不可伪造/不得人为断网，若继续到自然事件再补日志）。R252当前也不再新增任何阈值/风控放松。

#### 五、当前结论/后续
- 两项代码残余均已修复、提交、回归并装载；r231并发重复的风险已由确定性红证+实盘部分退出后唯一保护集验证。r252补丁处理同族陈旧同步竞态。当前生产BTC新仓有交易所TP/SL完整保护。
- **最终观察结论**：r251装载22:33:45至r252最终观察23:26:17，约53分钟跨两次正常维护，期间health.ok采样无kill、无风险事件新UNKNOWN（risk_margin仍221条，最后是22:09:53旧代码deferred1of2）；因此自然网络失明事件未在窗口内出现，不能宣称实盘已观察到`r251 margin observation UNKNOWN`。但同一风险路径已由6项新单测(UNKNOWN→守卫阻新开/close穿透/安全自动恢复/高危不清除/manual L0保持/实测emergency仍武装L0)、170定向+9637全量、部署boot a4aa09f与最终d55b956含9ca733c证实；代码装载后未出现新L0误报、未改阈值、未人工干预。自动恢复在实际下一次UNKNOWN时按上述单测路径执行，建议后续巡检自然命中日志作为运营确认，不将未发生事件伪称已验证；代码处置目标可签收，实盘观察事项透明留痕。
- 未人工下单/撤单/平仓，未改阈值/密钥/代理，未push。最终报告/证据提交后仅更新文档，不改变生产配置或保护单。

---

## 23:50 r253 自然UNKNOWN实盘命中并走r251临时守卫：`transient_block:margin_unknown`、L0保持关闭，约2分31秒后首条开仓成功证明自动恢复；次日巡检另发现3条新的未解决XRP账本隔离（独立P1）

### 【每日巡检日报】2026-12-24（r253 自然事件实盘验证完成）

#### 一、自然事件：由代理断连触发，不是实测高保证金
- 2026-12-24 **23:50:20.655–23:50:24.230** 多笔`get_account_info`/`get_positions_checked`等因ProxyError(ConnectionAbortedError10053/TimeoutError handshake)失败；23:50:24.235日志`[NETWORK-RECOVERED]`；23:50:24.239 risk alert margin=100.00%[emergency]来自score占位，事件details **`margin_ratio:null, unknown:true, total_margin:0`**，非实测100%。
- `risk_events.jsonl`最后（第222条）事件：`event_id=risk_margin_1798127424`, timestamp=**2026-12-24 23:50:24.2398667**, level=emergency, value=1.0, threshold0.7, mitigation=emergency_stop, **mitigation_result=`transient_block:margin_unknown`**。与前一旧代码事件22:09:53 deferred1of2不同。
- 旋转日志`trading_2026-12-24.log.zip`内23:50:24.240 pid20252真实记录：**`r251 margin observation UNKNOWN: transient new-entry block (auto-recovers on valid measurement; persistent L0 NOT armed)`**。全zip该r251 marker命中1次，无`Global KillSwitch ENABLED`。
- `kill_switch_state.json`：**enabled=false**、enabled_by仍ops_agent_r250、triggered_at为空、saved_at21:02:41.719590；history在21:02:41 disable之后**无任何新enable**。自然失明没有启用持久L0，未需运营令牌，未改阈值/仓位/密钥/代理。

#### 二、自动恢复证据
- 自然事件后`risk_events` risk_margin计数保持**222**未增，当前risk_state fresh、health ok。
- 首次事件后开仓恢复：**23:52:55.511** allocation_decisions trace`evt-my1qqc0n-00017`：ema_trend BTC-USDT-SWAP `allowed:true, reason:allow_pool, allocation:1.0, open_position_count:0`；23:52:56.149订单创建，TradeCostAnalyzer23:53:03.500 PASSED，23:53:14.443成功提交exchange order **4215282023344615425**，23:53:30.849本地filled（0.0002张、0.0002filled）；后续trade row entry_time23:53:18.610330、exit_time00:14:55.103531 recovered_close、pnl_usdt+0.05554511。事件后第一笔订单即通过统一RiskGate并成交，证明先前失明guard已在有效安全测量后自动解除；没有通过人工调用解除、没有改阈值。失败期间没有新开仓信号尝试，故未观察到L1拦截日志；阻断/安全恢复由6项确定性单测覆盖，本次只实证自然事件回执+L0保持0+随后放行成交。

#### 三、次日巡检实况
- 2026-12-25 **08:55:46**：boot仍`d55b956/pid20252/recorded_at2026-12-24T23:15:55/tree_clean=true`，**未隔夜重启**，health status=ok、engine healthy、readytrue、pausedfalse、killfalse、risk_statefreshtrue、restart_count0。
- 当前本地仓saved08:55:37：ETH-USDT-SWAP long qty0.04、avg1557.78、mark1559.82、upl+0.00816、strategyema_trend；cond active4/pending0/**failed1**（failed1为历史条件单记录，需另看；交易所实际四张保护单如下）。
- 08:56:53独立OKX probe：ACCOUNT_OK totalEq241.24940980，USDT eq241.37348466/avail238.25220466/frozen3.12128/upl0.00572；POSITIONS_OK1 ETH long pos0.04张 avg1557.78 margin3.11556 upl+0.00572；PENDING0；conditional4均live：TP4216266400354512897 0.01@1567.12、TP4216266849178595329 0.02@1578.81、TP4216267173951942657 0.01@1592.05、SL4216266489038876673 0.04@1542.72，PRIVATE_AUTH_BLOCKED=false。保护完整。

#### 四、本次r253范围结论与**新发现独立P1（未解决，不掩盖）**
- **r251/r252原残余风险验收完成**：UNKNOWN自然实盘命中已走transient阻断未武装L0，且随后实际开仓成功证实自动恢复；r231并发锁与r252新鲜仓位重查此前已测/已部署。无新L0误报、无人工干预。
- **新发现P1账本隔离（非本r253任务修复范围，不能宣称账本全清零）**：08:55审计发现`ledger_quarantine` unresolved从23:26的0增至**3**：id5 created06:57:09 XRP `no_journal_snapshot` claim `okx_fill:4216135350768873473:979443084:no_journal_snapshot`（order_tracking，buy XRP2 coin，ord4216135350768873473）；id6 created07:01:14 `bill_already_quarantined` key `ghost:4216134835305689089:bill_already_quarantined`（ghost_bill）；id7 created07:01:16 XRP `no_journal_snapshot` claim `okx_fill:4216143411214528513:979445171:no_journal_snapshot`（algo，buy XRP5 coin，ord4216143411214528513）。相应`authoritative_fill_ledger` status=quarantined 2行，全库见quarantined2/records_synced31；logs有r228 LEDGER QUARANTINE/GHOST QUARANTINE拒绝写、alert ledger_quarantine，符合既有fail-closed不静默写金额。时间在06:57/07:01，标的XRP `trend`多次反手/快速部分退出期间；未发现与r251 margin guard或r252 heartbeat reload直接因果，但不能排除长期存在竞态，需专项取证。当前交易所仅ETH仓且保护正常，但账务投影可能有缺口、**未解决且需后续P1调查/恢复**；不得宣称当前全库对账干净。本轮不改账/不伪造修复，不对未完成隔离做完成声明，建议下一专项审计XRP快照生命周期/反手与ghost bill去重。
- 证据：`_r253_overnight_audit.out/.py`、`_r253_recovery_trace.out/.py`、`_r253_overnight_health.out/.py`、`_r253_final_probe.out`。r253仅只读核验+文档，无交易/配置/代码变更。
