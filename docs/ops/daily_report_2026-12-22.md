# 【每日巡检日报】2026-12-22

> 生成时间：2026-12-22 09:05（Asia/Shanghai）  
> 任务：用户「继续」——承接 r203 最近十笔自动开单审计，执行最高优先级资金安全整改。  
> 本轮性质：配置/测试整改 + 只读资金核查；**未启动实盘栈、未下单/撤单/划转、未改密钥、未push**。  
> 证据：[r204整改计划与验证](/E:/新建文件夹/okx_quant_trading/docs/ops/_r204_hls_loss_guard_plan.out)、[最终全量回归](/E:/新建文件夹/okx_quant_trading/docs/ops/_r204_hls_loss_guard_regression.txt)、[隔夜外部ONDO损失取证](/E:/新建文件夹/okx_quant_trading/docs/ops/_r204_overnight_external_ondo_loss.out)、[r203十笔审计](/E:/新建文件夹/okx_quant_trading/docs/ops/_r203_last10_auto_opens_audit.out)、[运维台账](/E:/新建文件夹/okx_quant_trading/docs/ops_action_ledger.md)。

## 一、结论摘要

1. **最高优先级安全整改已完成代码/配置闭环，但尚未装载运行**：已暂停 `high_leverage_scalp`（HLS）实盘通道，并仅对 HLS 开启已有 AGI 逐策略严格闸门，作为“误把开关改回 true 也不会立刻放行”的第二层防线。提交 **6fb140d**，最终全量 **1 failed（仅既有r85）/9454 passed/1 skipped/72 warnings，463.84s**，六门禁PASS。
2. **🚨 隔夜发生重大外部资金异常，必须优先告知用户**：本机全栈自12-21约16:36:12停机至今；OKX账单显示停机期间有 **5笔无本系统clOrdId的ONDO-USDT-SWAP 30x交易**，两次买入开多后分三次减仓卖出，全部平仓，实际实现亏损 **−195.41U**＋费用 **−1.4168036U**＝**净亏196.8268036U**。USDT余额从 **418.5106415U降至221.6838379U（−47.0%）**；当前交易所0持仓/0挂单/0条件单，totalEq≈221.4556U。**不是本机r204修改或本地引擎所为；是否为用户手动/其他客户端操作待确认。**
3. **系统仍处于停机状态**：今日08:51及09:03独立检查均stack_python_count=0、8080无监听、heartbeat/startup_status/app.lock不存在，本地risk_status停留在12-21 16:35:59。配置修改在离线状态尚未生效，必须用户确认后才可启动。
4. **PnL账本重建尚未实施**：r203已证明本地trades/trade_records/fees/win与交易所fills不一致；本轮优先完成HLS资金保护和外部损失取证，未在未确认情况下改写历史交易库或大改记账代码。后续需以OKX fills建权威对账并回归。

## 二、运行状态与资金（只读实测）

| 项目 | 当前证据 |
|---|---|
| 本机栈 | engine pid27320/watchdog/dashboard从12-21约16:36:12起全部不在；08:51及09:03检查stack python=0、8080监听0；app.lock/heartbeat.json/startup_status.json缺失。日志硬截断无Traceback，符合外部stop.py正常停栈，无法确认操作者。 |
| 当前离线时长 | 约16.5小时（12-21 16:36→12-22 09:03）；此间没有本地引擎运行/心跳/风控更新。 |
| 本地陈旧快照 | risk_status最后writer27320，12-21 16:35:59：raw=engine418.529231U、paused=false、external0/0；**不能代表隔夜真实余额**。 |
| OKX持仓 | 09:03只读：is_testnet=False、positions=0、pending_orders=0、algo_conditional=0、algo_oco/trigger=0、PROBE_OK。无资金暴露、无孤儿挂单。 |
| OKX账户 | `/account/balance`：USDT eq=cashBal=availBal=221.68383792326517，frozenBal0、upl0；totalEq≈221.455595U（含极小额赠币）。 |
| 隔夜余额变化 | USDT 418.5106415233→221.6838379233，减少196.8268036U（−47.0%）；全部可由24条ONDO交易/费用账单解释。 |

## 三、重大异常清单（按资金影响）

### 🔴 CRITICAL/外部事件：隔夜离线期间ONDO 30x外部/手动交易净亏196.8268U

- **时间线（OKX orders-history，Asia/Shanghai）**：
  - 12-21 16:42:06 下单、16:55:23成交：**buy limit 1267张 @0.183**，30x，filled1267，fee−0.463722U；
  - 16:59:22下单、17:53:39成交：**buy limit 167张 @0.18**，30x，filled167，fee−0.06012U；
  - 21:51:14下单、21:51:34成交：sell reduceOnly 358张 @0.17，filled358，pnl−45.28924686U，fee−0.12172U；
  - 21:53:41下单、21:54:30成交：sell reduceOnly 1076张 @0.1696，部分成交268后canceled（cancelSource22），pnl−34.97568201U，fee−0.0909056U；
  - 21:55:50：sell reduceOnly 808张 @0.1684，filled808，pnl−115.14507113U，fee−0.680336U。
- **合计**：买入开多1267＋167＝1434张，卖出成交358＋268＋808＝1434张，全部平仓；实现Pnl **−195.41000000U**，手续费 **−1.4168036U**，净balChg **−196.8268036U**（另19条平仓fee−0.8929616、5条开仓fee−0.523842；无入出金/资金费差额）。
- **归属证据**：5单 `clOrdId=""`、`tag=""`、`source=""`、`posSide=net`、`lever=30.0`、`attachAlgoOrds`为空；本地orders.db/trading.db无任何ONDO记录，本机进程当时和现在都不存在。本引擎订单均带 `okxqt...` clOrdId 并写本地账；因此**不是本机引擎、也不是r204配置改动造成**。仅凭OKX字段无法确认具体是谁（用户本人手动、网页/手机、其他客户端或未授权访问均待确认）。
- **风险含义**：30x杠杆且未见附带保护单，从开仓到最终平仓跨约5小时；该亏损是r203本机最近十笔净亏0.743532U的约264.7倍，是当前最大资金事件。**本机暂停HLS不会约束其他客户端/手动交易**。
- **本轮采取**：只读取证、立即告警、不擅自追认或改动外部订单；当前已无持仓。请用户确认这几笔是否本人操作；若不知情，应立即检查OKX登录设备/授权应用/API密钥并考虑账户安全处置。未改密钥或资金。

### 🟠 P1（已配置修复，待启动生效）：HLS负期望实盘通道

- r203实际对账：最近6笔HLS全部亏损，实际净亏−0.731620U（占十笔98.4%），0/6胜；全部 `direction=neutral`、`direction_accepted=false`，含weak_adx/timeframe_conflict、path_evidence_insufficient、range_bound、校准样本0、净EV null。费用/震荡止损双重损耗，不是单靠修r199/r201即可转正。
- 本轮在config.yaml设置 `strategies.high_leverage_scalp.enabled: false`，保留mode=live和全部参数供审计/回测，但实盘策略不应启动；恢复需新样本证据与用户确认。
- 同步将 `agi_signal.mode: shadow→enforce`、`enforce_strategies: []→[high_leverage_scalp]`。这是仓库既有逐策略强制机制：只对HLS开仓要求方向接受、无risk flags、校准calibrated/概率有效、净EV>0；当前校准样本0<100必fail-closed。其他策略保持shadow不拦，HLS reduce-only平仓豁免。

### 🟡 P2（未完成，后续）：真实PnL账本仍未重建

- r203已经以OKX fills权威对账证明：同十笔实际−0.743532U，`trades.pnl_usdt`合计−0.770233U（多算亏损0.026701U）、`trade_records.pnl−fees`−0.802329U（多算0.058797U）、trades.fees仅为实际约一半，且trades.win把实际亏0.000467U的T1标为盈利；T2 ghost_close漏费、T4数量/价格混入前仓。
- 本轮未改写历史trading.db或两套记账生产逻辑。原因是修复须先设计逐fill/round-trip归属与费用/win口径，直接盲改风险高；已列后续，不宣称完成。

## 四、r204改动、备份与验证

| 项目 | 结果 |
|---|---|
| 备份 | `backups/config_pre_r204_hls_guard_20261222.yaml`（改前原样101448 bytes）。 |
| 提交 | **6fb140d** `fix(r204): 暂停HLS实盘并仅对HLS启用AGI严格闸门…` |
| 生产代码 | 仅config.yaml生效值变更；未改策略/执行器/风控源码。 |
| 新测试 | tests/unit/test_r204_hls_loss_guard.py 6例：配置范围/其他策略不误伤、无法future-proof绕过、close不受限等。 |
| 既有测试合同 | r186两条断言由enabled true更新为false，并保留mode live/参数/独立通道锁定；不删测试，不放松其他参数。 |
| 语法/加载 | py_compile PASS；生产load_config实测 `hls.enabled=False, mode=live, agi.mode=enforce, enforce=[high_leverage_scalp], dynamic_adjust=True`。 |
| 目标测试 | r2046+r18636=42 passed；另较早 r2046+AGI10+signal decision37+r20110=63 passed。 |
| 六门禁 | complexity_freeze PASS 592文件/275362 LOC；architecture_metrics PASS 21包/环1；blocking_rest_guard PASS 9/41；dependency_guard PASS0；init_residue_guard PASS0；order_mutation_audit --check PASS63调用点/unguarded0。 |
| 最终全量 | **1 failed（仅既有r85）/9454 passed/1 skipped/72 warnings，463.84s（7m43s）**；比r202 9448 passed精确+6（r204新例），唯一失败仍qbot/live_runner额外写L0的既有r85，新增可归因失败0。 |

> 过程注记：首次全量前发现r186旧配置合同断言硬编码HLS enabled=true，已更新为false/保留参数；中途起步任务主动取消，最终全量完整重跑覆盖证据，未把中断跑当验收。首次目标测试中trend.enabled是"auto"不是true，已按真实config修正测试断言。

## 五、装载状态、回退与下一步

- **尚未启动**：HLS暂停和AGI硬闸门只在配置/测试/提交层，当前没有新boot/新pid/实盘观察。按约定重启须用户确认，且现在存在隔夜外部巨额亏损待用户确认，绝不自动启动。
- **用户确认要点**：（1）隔夜ONDO 30x 5笔是否为本人/已知其他终端操作；若否则优先账户安全/API授权处置。（2）是否确认以当前约221.68 USDT的较小资金规模启动已暂停HLS的r204栈；启动前还需对资金比例/最小名义/风险阈值在新权益下做加载观察，不能假设仍适用旧418U规模。
- **启动后观察要点**：boot commit含6fb140d/tree_clean；日志显示HLS策略未启用/无HLS信号；若人为误开开关，AGI enforce对HLS的dead_letter/decision_context_error出现且无HLS委托；其他策略正常；health200、心跳稳定、新risk writer pid与权益≈221.68、external不误判；异常回退7cc8188并恢复备份config。
- **后续优先级**：①用户确认外部交易/账户安全，必要时暂停任何其他客户端交易；②确认后装载r204并观察；③再实施OKX fills权威PnL重建（r205候选）与HLS重校准/dry-run，未证明费后正期望前不恢复HLS。
- 本轮未人工下单/撤单/划转/改密钥/恢复HLS，未push；回退基线7cc8188（r204前）。

---

# 【同日后继·r205】以OKX fills为权威回填真实已实现PnL与归因（离线，实盘栈仍未启动）

> 执行时间：2026-12-22 09:06～09:22；用户「继续」/goal自动续轮；系统整段停机0栈进程。  
> 提交：**04e050f**（r205工具与测试）；证据：[计划与验证](/E:/新建文件夹/okx_quant_trading/docs/ops/_r205_pnl_truth_backfill_plan.out)、[首次正式回填输出](/E:/新建文件夹/okx_quant_trading/docs/ops/_r205_pnl_backfill_apply.out)、[归因修正应用输出](/E:/新建文件夹/okx_quant_trading/docs/ops/_r205_pnl_trace_attribution_apply.out)、[最终只读验证](/E:/新建文件夹/okx_quant_trading/docs/ops/_r205_pnl_backfill_verify.out)、[最终全量](/E:/新建文件夹/okx_quant_trading/docs/ops/_r205_pnl_fill_backfill_regression.txt)。

## 一、完成了什么

- r203证明最近十笔的本地trades/trade_records收益账与实际成交不符。本轮新增 [backfill_verified_pnl_from_fills.py](/E:/新建文件夹/okx_quant_trading/scripts/ops/backfill_verified_pnl_from_fills.py)：**只对r203人工核验的十个开仓order和显式平仓orders**汇总OKX真实 `fillPnl+fee`，不猜任意历史归属、不拉行情、不改生产策略/风控。
- **Fail-closed与可回滚**：任何entry/exit order缺失、symbol/方向错、数量不守恒或时间倒置即整批拒绝；默认只读AUDIT_ONLY；`--apply`必须指定尚不存在备份路径，先SQLite backup API一致性备份，再单事务只更新白名单10行，任一rowcount≠1回滚。非白名单行不动。
- **两次实际应用**：①原始备份`backups/trading_pre_r205_pnl_truth_20261222.db`（135667712 bytes），回填真实PnL/fees/win/价格/数量/时间；②检查发现T4 `trades.trace_id`仍指向平仓事件而非开仓事件，扩展工具ENTRY_TRACES并amend，二次备份`backups/trading_pre_r205_trace_fix_20261222.db`后幂等回填十笔开仓trace。三次DB（主库/两备份）`integrity_check=ok`。

## 二、回填后的真实结果（两表统一，与交易所闭合）

| 指标（同一组最近十笔） | 回填前trades | 回填前trade_records | **回填后两表一致** | OKX fills真值 |
|---|---:|---:|---:|---:|
| 净PnL U | −0.77023320 | pnl合计−0.58320639（毛/净混用） | **−0.74353193** | **−0.74353193** |
| 费用U | 0.10950155（约半） | 0.21912265 | **0.21949193** | **0.21949193** |
| 正PnL/胜标记 | 1（T1假盈利） | pnl>0 3行（口径混杂） | **0** | **0/10** |

- 典型逐笔修正：T1 `trades.pnl_usdt` +0.00060980→**−0.00046694**、win1→0，entry/exit改真实fill时刻16:04:55.629/16:10:07.056；T2 pnl0→**−0.00374752**、fees0.00107072→**0.00374752**（ghost_close实际有费用）；T3→**−0.00296710**；T4 quantity9→7、entry0.776175→0.7758、exit0.7756→0.7757、entry_time07:20:24→07:31:15.840、exit_time07:31:50→07:31:43.362、pnl→**−0.00473025**、win0，清除前一仓聚合污染。
- T4 `trades.trace_id` evt-mxwhcsro-01107（平仓）→**evt-mxwhby8p-01106**（开仓order trace，与trade_records、orders.db一致）；十笔均统一到开仓trace。`exit_reason/status/created_at/策略参数`保留，不篡改因果标签或交易历史。
- 两表目标10行汇总均为 `sum(pnl)=−0.74353193U, sum(fees)=0.21949193U, wins=0, n=10`；trades总行数仍344、trade_records仍872；与原始备份/归因前备份比较，**非目标行全行双向EXCEPT差均0/0**。原始备份仍保留旧值（trades−.7702332/1win、records−.58320639）。

## 三、验证与边界

- 单测4例：真实fill汇总（双边entry fee+exit fee+fillPnl）、缺单/数量不守恒/错symbol fail-closed、显式10笔映射与唯一trace、临时DB审计只读/备份/白名单更新/备份旧值不覆盖/重复备份拒绝。`py_compile` PASS；r205 4 passed。
- 六门禁全PASS：complexity_freeze 592文件/275362 LOC（工具在scripts，不计生产LOC，基线未变）；architecture21包/环1；blocking9/41；dependency0；init_residue0；order_mutation63/unguarded0。
- 最终全量：**1 failed（仅既有r85）/9458 passed/1 skipped/96 warnings，470.65s**；较r204 9454精确+4新例，无新增归因失败。曾发现T4 trace残留后取消首跑、amend重跑，最终结果覆盖不计中断。
- **范围诚实的边界**：本轮是“已人工核验十笔”的权威历史回填，不是全库344/872行普适修复；没有修改生产在线TradeJournal/PnLReconciler写入逻辑，未来成交仍须通用归属/费用口径改造或逐批核准。07:20前一仓4204585811222179841及其它历史行可能仍失真，不应把这次修复外推为“全部账本已自动正确”。

## 四、当前状态与待确认

- 系统仍离线，HLS暂停/AGI严格闸门提交6fb140d尚未装载生效；本轮没有启动、没有新pid/健康观察、没有下单撤单划转或改密钥。
- 用户仍需确认：①隔夜外部ONDO 30x五笔净亏196.8268U是否为本人/已知终端，若不是请立即账户/API安全处置；②是否以当前约221.68 USDT权益启动已暂停HLS的r204栈。确认前不自动启动。
- 下一轮候选：以新样本/影子对账设计通用真实PnL归属（费用/资金费/分批/FIFO、trades/trade_records/trade journal单源），并继续HLS费后正期望校准；在用户确认后完成r204/r205装载观察。

---

# 【同日后继·r206】通用只读FIFO对账：r205之外仍有22笔旧账偏差，历史绩效不能直接信

> 时间：2026-12-22 09:23～09:36；全栈仍离线、只读诊断，未写DB/未启动/未交易。提交 **ed6e547**。  
> 证据：[r206计划与验证](/E:/新建文件夹/okx_quant_trading/docs/ops/_r206_fifo_diagnostic_plan.out)、[273笔fills FIFO审计输出](/E:/新建文件夹/okx_quant_trading/docs/ops/_r206_fills_fifo_readonly_audit.out)、[最终全量](/E:/新建文件夹/okx_quant_trading/docs/ops/_r206_fills_fifo_audit_regression.txt)。

- 新增 [audit_fills_fifo.py](/E:/新建文件夹/okx_quant_trading/scripts/ops/audit_fills_fifo.py)＋4例测试：按OKX fills时间升序、账户net-mode从0仓FIFO分摊真实fillPnl/fee/开仓fee；仅fully_closed参与比较，对orphan/unlocal/仍未平仓显式报告，不猜策略、不写库、不自动回填。
- 只读fills273笔（12-18 17:15～12-21 16:10）识别57个entry order，56个fully_closed，1个BTC0.02仍open；orphan0。全部56个账户FIFO实际净−76.39077770U（其中24个本地无对应行的unlocal净−75.46639894U，含外部/手动等，**不归因本机策略**）。
- 本地能按trade_id匹配32个entry：实际FIFO合计−0.92437876U，本地trades.pnl_usdt合计−0.42654507U，旧账高估 **+0.49783369U**（少记亏损）。其中仅r205十笔相等（−0.74353193U）；另 **22笔不相等**：实际−0.18084683U vs 本地+0.31698686U，高估+0.49783369U。分组：HLS12笔高估+0.432277U、trend4笔高估+0.060968U、grid6笔高估+0.004589U（旧策略标签仅描述）。
- 示例：trend SUI entry4204432726306828289本地+0.050324U，FIFO实际−0.0034695U；HLS SUI entry4204487423956856833本地+0.500135U，实际+0.1479232U。**结论：r205十笔修复正确，但旧trades.pnl_usdt/历史HLS、trend正收益记录不能用于策略学习/参数优化；偏差范围远超r203的十笔。**
- **未自动回填22笔**：FIFO是账户级经济真值，旧记录可能跨策略/并发/外部手动，策略意图归属不能直接推断；24个unlocal不归因。后续应分账“账户FIFO真值”与“策略意图”、影子对账审核后回填，并修在线writer；本轮仍只有r205白名单十笔已修正。
- 验证：py_compile PASS；r2064例通过；六门禁全PASS（生产LOC不变592/275362）；最终全量 **1 failed（仅既有r85）/9462 passed/1 skipped/96 warnings，766.06s**，比r205+4新例无新增归因失败。
- 状态未变：实盘栈仍0进程/未启动，r204 HLS暂停待授权生效；隔夜外部ONDO30x净亏196.8268U及是否启动仍待用户确认。未改密钥/config/未交易。

---

## 用户确认更新（2026-12-22 10:05）

用户明确回复：**「ONDO是本人操作」**。据此，隔夜5笔ONDO-USDT-SWAP 30x交易定性为**本人手动交易**，不再按疑似未授权访问处理；净亏196.8268U及客观取证保留（无本机clOrdId、本地无记录、30x、两次买入1434张后分三次平仓）。本确认只说明交易来源，**不等于授权启动r204实盘栈**。10:05恢复只读OKX探针成功：is_testnet=False、positions0/pending0/algo0、totalEq≈221.426812U、PROBE_OK；本机仍0栈进程、health离线、heartbeat/startup不存在。启动r204仍待用户明确确认。

---

# 【r204 装载验收】用户「确认以当前权益启动r204」→ 10:07启动、15分钟观察PASS、当前保持运行

> 时间：2026-12-22 10:06:40～10:22:26 Asia/Shanghai。用户先确认ONDO为本人，再明确授权启动。  
> 证据：[装载验收原件](/E:/新建文件夹/okx_quant_trading/docs/ops/_r204_load_acceptance.out)；boot commit **cfbcc16**；engine **pid27384**；tree_clean=true；当前运行未回滚。

## 一、加载与稳定结果：PASS

- 启动前：0栈进程、8080空闲；OKX只读is_testnet=False/positions0/pending0/algo0/totalEq≈221.431243U/PROBE_OK；config HLS enabled=False、AGI mode=enforce仅[high_leverage_scalp]、dynamic_adjust=True。WMI启动start.py ReturnValue0/launched_pid35372；8个python成对（start35372→34180、watchdog1724→14936、main38884→27384、dashboard26696→17232）。
- boot：commit **cfbcc16**、role engine、pid **27384**、recorded_at10:07:01、tree_clean=true/dirty_count0/config_dirty[]；未再受旧stop_inflight影响。就绪phase=running/main_ready=true/dashboard_ready=true/elapsed10s；稳定后startup_status dirty_tree.clean=true（极早两个快照dirty=True只是旧状态过渡）。health最终HTTP200/heartbeat_age0s/restart_count0。
- 15分钟观察10:07:08～10:22:08共31样本：**31/31** HTTP ok、trading_engine healthy、watchdog running、restart_count0。首样本risk仍旧值418.529231为过渡；稳定30样本（10:07:39～10:22:08）pid恒27384、heartbeat_age4～6s、paused全false、raw==engine_equity∈**[221.69643397,221.70169856]U**、ext realized/fills全0/last_errorNone。
- 最终10:22:14：raw=engine=221.69645931U、effective_peak221.70169856、drawdown≈2.36e-5、daily_pnl≈−0.00523925U、consecutive_losses0；position_state timestamp10:22:14 count0/totalEq221.69646140/avail221.67857882/used0；heartbeat running uptime911s/thread23。OKX只读positions0/pending0/algo0/totalEq≈221.43268730U/PROBE_OK。**系统当前保持运行。**

## 二、HLS保护真实生效＋其他策略自然运行

- 新engine日志10:07:08.591明确：**`Strategy 'high_leverage_scalp' disabled, skipped`**，初始allocation high_leverage_scalp=0.0。全日志与HLS相关只有descriptor/start order/disabled/allocation0/1条热更新ERROR，**无任何HLS信号、挂单、成交**。
- 启动后新orders共2条，**都属trend**：entry4207827395711578113（sell limit trend_entry），exit4207828451803770881（buy market reduce_only dynamic_tp2_sl_uplift_stop）；无HLS订单。第二层AGI enforce仅HLS未自然触发（第一层已阻止HLS启动），单测验证其fail-closed语义保持。
- 自然trend仓：OKX10:10:28.598 sell0.07 XRP@0.7513，10:11:00.072 buy0.07@0.7513平仓；实际fillPnl均0，双边fee各−0.00262955，真实净**−0.00525910U**。风险状态pos1在10:11:39/10:12:09样本，10:12:39回到0；book[XRP]到10:20:39，10:21:09起[]，ext仍全0（r202宽限尾后不重判再获自然验证）。

## 三、残余（不阻断PASS，后续r207候选）

1. **在线PnL writer仍未修好，自然再次证明**：新trend真实OKX净−0.00525910U，但本地trades.pnl_usdt=−0.00596274U（多报亏−0.00070364；exit price.7511/实际fill.7513；fees仅单边.00262955），trade_records.pnl=−.00262955/fees=.0052591仍只扣一边。r205只回填历史十笔，本轮未在运行中改库；未来字段不能直接当交易所真值，通用在线记账需后续。
2. 新pid日志3193行：INFO1102/DEBUG1799/WARNING270/CRITICAL16/ERROR6。CRITICAL16全部为启动#486种子1、external-flow stale断流1、equity-flow隔夜权益缺口/停机窗重锚2、#129无持仓liveness11+汇总1。两笔equity-flow把本人手动ONDO亏损归为withdrawal/外部资金流出，语义不准确但重锚peak到当前221.70避免旧高水位误熔断。
3. ERROR6：原有scalping未注册1；本次disabled HLS被learned_params热更新尝试产生1条 `hot_reload_config 'high_leverage_scalp' not registered`（无交易影响，P3噪音；未在运行中热修）；网络/持仓同步TimeoutError2；自然快速退出触发 `get_algo_order_history HTTP400 code50015 Either parameter state or algoId is required`2，并有`Staged TP mid/far failed` WARNING。后者是快速退出的既有分段TP/历史查询缺陷，需r207排查，不是r204引入；当时平仓已真实成交。无NameError/tp_sl_error/LIQUIDATION误报/Traceback。
4. HLS保持暂停，未授权恢复；没有下单/撤单/划转/改密钥/push。**r204保护装载目标PASS并保持运行**；通用PnL记账与上述P2/P3留待后续，仍不宣称“全库/未来自动记账已完全修好”。

---

## 2026-12-22 12:05 续查更正：运行稳定；PnL口径的“虚增”定性过重，须撤回/降级

用户「继续」后12:03只读复核：r204栈自10:07已运行≈1h56，health200/pid27384/restart0；raw=engine≈221.696529U、ext0/0、book[]、position_state count0、OKX positions0/pending0/algo0、totalEq≈221.437167U/PROBE_OK；全天仅一笔trend自然往返，无HLS信号/订单。实时ERROR/CRITICAL仍为已知噪音/超时/快速TP HTTP400，无新增资金暴露。

**关键更正**：[r207复核与订正证据](/E:/新建文件夹/okx_quant_trading/docs/ops/_r207_runtime_review_pnl_convention_erratum.out)。审阅TradeJournal源码确认 `trades.pnl_usdt`/`trade_records.pnl` 是**平仓腿增量估算**=毛盈亏−平仓费−模型额外成本，开仓手续费已在开仓时从权益扣，不包含在该增量。因此：
- 前两轮把`trade_records.pnl−fees`当全往返净并据此称“假盈利/账本失真”，以及r206用全往返FIFO净直接比本地增量字段、把差额+.4978U全部称“高估盈利”，**包含口径差/开仓费，定性过重，现撤回/降级**；不能再说1个win是假盈利。
- 新trend：真实全往返净−0.00525910U=开仓费−0.00262955＋平仓腿真实增量−0.00262955；`trade_records.pnl=−0.00262955`与平仓腿增量吻合。`trades.pnl_usdt=−0.00596274`多扣模型成本约−0.00333319，且exit_price.7511非实际fill.7513，是估算成本/非实际成交价问题，不是漏开仓费。
- **r205却把历史十笔两个表都改成全往返净并清零模型成本，虽等于OKX往返净，但偏离在线TradeJournal增量口径，造成十笔与未来记录口径不一致**。这是上轮整改的副作用，须在后续离线修订：拆分entry fee/exit fee/成交价/平仓腿增量/全往返净/模型估算影子；恢复或重算十笔为统一约定后再用于学习。
- 本轮只读，不改DB/代码/config、不重启；系统保持运行。后续r207应优先真实fill/费用的明确口径与在线writer修复，需用户确认维护/重启窗口后装载。

---

## 2026-12-22 12:51 r207维护窗口：授权停栈→合入→主树全量→干净重启→10分钟观察PASS

用户明确确认维护窗口。12:29重试只读OKX flat/PROBE_OK后stop rc0（在途0、6进程全退、端口释放）；仅fast-forward合入r207分支已提交代码`371d224`（不夹带隔离夹具脏改动）。主树六门禁PASS，完整数据全量**1 failed仅既有r85/9465 passed/1 skipped/72 warnings，479.16s**（证据`_r207_main_final_regression.txt`）。首次启动发现仅未跟踪回归证据使boot tree_clean=false，即提交`e9fc6dc`并在同授权窗口再次stop/start；最终boot commit`e9fc6dc`/engine**pid17708**/tree_clean=true/dirty0/ready10s。10分钟21样本全health ok/healthy/running/restart0；稳定20样本raw==engine∈[221.69642106,221.69645507]U、ext0/0、pausedfalse、pos0；最终OKX positions0/pending0/algo0 totalEq≈221.45260061 PROBE_OK。新pid日志无HLS热更新ERROR、无algo history HTTP400；HLS仅disabled/allocation0，无信号订单；ERROR5全为网络Timeout。**r207两项边界修复已实装观察PASS保持运行未回滚**。但核心在线真实PnL/fee口径与r205十笔往返净副作用尚未修，不宣称完成；HLS继续暂停。详见`_r207_load_acceptance.out`。


---

## 2026-12-22 13:27 r208申请→授权维护窗口：十笔真实增量口径已应用，主树全量通过，boot160abdc/pid12556观察PASS保持运行

用户确认维护窗口应用r208。13:10只读flat/PROBE_OK后stop rc0在途0/6进程全退；ff合入46e5099。工具备份`backups/trading_pre_r208_incremental_20261222.db`134856704bytes并APPLY成功：两表十笔按TradeJournal平仓腿增量口径，合计−.63544165U、真实盈利1笔(T1+.0006098)、trades.fees平仓费.11140165、records.fees双边.21949193，全往返净−.74353193仅独立诊断；主库/备份integrity ok。4例通过、六门禁PASS、主树全量1 failed仅既有r85/9465 passed/1 skipped/459.12s。提交160abdc后启动：首两次仅start wrappers未就绪，stop清理后同窗口重试成功；boot commit160abdc/engine pid12556/tree_cleantrue dirty0/ready10s；5分钟11样本全绿，raw==engine范围221.69642420–221.69965144U、ext0/0、pausedfalse、pos0、hb age4–5s；新orders2条均trend，ext0保持，HLS无信号订单。最终13:27 health200/hb running uptime320s/raw=engine221.69867614/peak221.69965144/daily+.00219683/ext0/0 poll12/writer12556；系统运行未回滚。在线writer估算口径仍未改，不宣称全目标完成。证据`_r208_load_acceptance.out`。

---

## 2026-12-22 13:55 r209授权维护装载PASS：在线真实fill记账补丁入库、主树9467 passed仅r85、boot63cf1e5/pid17744、10分钟观察稳定

用户确认维护窗口。flat/probe后stop在途0/6进程全退；仅ff合入d5535e1+0ddc47d；定向20 passed、六门禁PASS，主树全量1 failed仅r85/9467 passed/1 skipped/521.67s；提交63cf1e5后WMI启动，boot pid17744 tree_cleantrue ready10s。21样本全部ok/healthy/running/restart0（样本1 eq0 seed过渡，样本2起raw==engine∈221.69854120–221.69860787U），ext0/0 pos0；最终health200/hb uptime621s/raw=engine221.69854120。新orders0，**窗口无自然成交，真实fill/实际费用在线路径未获自然验证，仅定向6例**；待自然成交核对。系统保持运行未回滚，回退5239807；HLS暂停。证据\_r209_load_acceptance.out\。

---

## 2026-12-22 14:48 r210深化观察：r209运行≈64分钟稳定但自然成交仍为0，真实fill记账待实盘实证

14:48只读：health200、pid17744 running/restart0/uptime3824s；risk raw=engine221.69844986U/peak221.69860872/dd7.17e-7/daily−0.0001580U/pausedfalse/ext0/0 poll146/writer17744；position_state14:46:51 count0/used0/totalEq221.69844834；OKX只读positions0/pending0/algo0/totalEq≈221.43908496U PROBE_OK。自r209 boot13:44:27后orders0、trades/trade_records新增0，唯一13:25 SUI往返在boot前不算r209实证。

新pid日志13:44:32–14:48:39共8851行INFO2880/WARNING1007/DEBUG4934/CRIT14/ERROR16；ERROR16全部既有TimeoutError（pending更新2、reconciliation取仓3、full sync orders3、账户风控5、sync positions2、reconciliation取orders1），无HTTP400/NameError/tp_sl_error/Traceback。HLS仍仅4条descriptor/order/disabled/allocation0，无信号订单；learned_params热更ERROR消失。结论：运行稳定、无HLS，网络Timeout仍是主线稳定性风险；r209真实fill价/实际费用/不扣模型成本的在线路径尚无自然成交证据，不可标为实盘验证完成。下一步继续等自然成交并核对实际fill、增量PnL/win与模型成本零，若异常回退5239807；网络超时另作专项。

---

## 2026-12-22 14:58 r211交易核心全链路深化审计（只读）

用户「交易核心，全链路深化」。13:44–14:58实盘pid17744健康/flat/raw=engine≈221.6985U。154次资金分配决策：130次ema_trend BTC/ETH被symbol_not_focused、4次trend被strategy_not_focused/symbol、20次grid XRP allowed后**全部被EV成本门否决**，0新订单/0自然成交。聚焦配置nano<500、focus XRP、候选池[XRP,SUI,ARB]、single_position=true，属强选择但已现零开单/低利用率警告106/no_trade_activity65；不可为追交易盲放宽。新pid ERROR18全Timeout；order_persistence fetch_open_orders慢515次、总计1234.9s、中位1.657s、p90 5.437s、最大19.297s、65次>5s，是当前最高P1执行可靠性风险。HLS无信号订单；r209真实fill路径仍待自然成交。详见.docs/ops/_r211_trading_core_full_chain_audit.out（实际文件名 docs/ops/_r211_trading_core_full_chain_audit.out）。本轮只读不改代码/DB/未重启。

---

## 2026-12-22 15:43 r212授权装载＋首个自然成交实证：r209在线fill记账	rades与OKX完全一致；发现	rade_records残余不一致

用户确认维护窗口应用r212；flat后stop在途0/6进程全退；main r211 docs导致分支不可ff，改cherry-pick6c7760b→a706a39无冲突。定向32passed、六门禁PASS、全量1 failed仅r85/9473 passed/1 skipped/487.59s；boot b5305e6/pid26772/treeclean/ready10s。5分钟11样本HTTP ok/healthy/running/restart0，风险同步正常，r212退避加载，HLS暂停。

自然trend SUI short于15:39:36两笔fill卖8+2@.5498费−.002749，15:39:53.967买10@.5501实现−.003费−.0027505；本地trades exit_price.5501、pnl_usdt−.0057505、fees.0027505(平仓腿)、win0、模型成本全0，**与OKX fills及增量口径完全一致，r209核心修复自然正面通过**。但同笔trade_records仍pnl−.003(gross非增量)、fees.00549815(双边)、slippage_cost.002→r213须统一记录表，不可将records当净PnL。r212退避调用间隔需更长观察量化；系统运行未回滚，回退46c0b22+备份。详见_r212_load_acceptance.out。

---

## 2026-12-22 16:41 r213b授权维护装载PASS：r180兼容修复后主树全量9474 passed仅既有r85，干净boot9154aa7/pid12968，5分钟11样本稳定

用户「确认维护窗口应用r213b」。flat/PROBE_OK后stop在途0/6进程全退；ff f357b32→a9de771。compile、定向61passed、六门禁PASS；主树全量1 failed仅既有r85/9474 passed/1 skipped/458.07s，原新增失败的r180跨策略FIFO已通过。提交证据9154aa7后WMI启动launched19256；boot commit9154aa7/engine pid12968/treecleantrue ready10s。11样本全ok/healthy/running/restart0；raw==engine≈221.69005–221.69008U、ext0/0、pos0、pausedfalse；终态health200/hb12968 uptime320s/poll11/writer12968。自boot orders0，故**records同步在线路径待自然成交实证**；trades真实fill已由自然SUI样本验证。系统保持运行未回滚，回退f357b32，HLS暂停。证据_r213b_load_acceptance.out。

---

## 2026-12-22 17:27 r214授权装载PASS：独立clean标志退避初筛生效，主树全量仅既有r85/9475 passed，boot68a890a/pid12108，5分钟11样本稳定

用户确认维护窗口应用r214。flat/PROBE后stop在途0/6进程全退；ff79189af→2acba79。定向33passed、六门禁PASS、主树全量1 failed仅既有r85/9475 passed/1 skipped/460.55s。提交证据68a890a后WMI启动launched20740；boot68a890a/pid12108/treecleantrue ready10s。5分钟11样本全ok/healthy/running/restart0；样本1eq0 seed过渡，样本2起raw==engine约221.69018–221.69020579U/ext0/0/pausedfalse/pos0；终态17:27:20 risk raw=engine221.69018714 poll12 writer12108，pos0。自boot orders0。初筛对照：r213b7.19次/min vs r2146.14次/min（约−15%），gaps中位6.581→8.89s，gaps>=8s41.7%→63.3%，ERROR9/36.8min vs2/5min；仍短窗且不是每轮退避，不称Timeout根因消除。r213b/r214自然成交实证仍待。系统保持运行未回滚，回退79189af，HLS暂停。证据_r214_load_acceptance.out。

---

## 2026-12-22 17:54 r215授权维护完成：生产DB白名单修复3笔trades/3笔records，主树全量仅既有r85/9475 passed，boot fd3ddce/pid18444健康

用户「确认维护窗口应用r215」。17:44 flat/PROBE后stop在途0/6进程全退；main aeaa22f→ff688759c。compile、r205回归4passed、六门禁PASS；主树全量1 failed仅r85/9475 passed/1 skipped/483.97s；证据提交fd3ddce后停栈apply。备份\	rading_pre_r215_apply_20261222_1753.db\；工具仅13笔白名单，rc0 APPLY。生产核验integrity ok；trades仅D1/D2/D3三行变，records仅同三id变，其余行及29其他表hash全同、0 False。13笔两表pnl合计−.6387878U，trades fees.1195478U，records fees.23578663U，两表modelcost非零0。D1增量−.00262955/net−.0052591 win0；D2+.00503390/net+.0022639 win1；D3−.0057505/net−.0084995 win0。未验证旧行保持。启动WMI0 launched11228；boot fd3ddce/pid18444 recorded17:53:51 dirty_py[]/config_dirty[]，dirty_count3仅当时未提交的3份apply/verify证据docs，随后已提交；health200。17:54:42 hb pid18444 running uptime50.1s/risk raw=engine221.69013308U/pausedfalse/ext0/0 poll2 writer18444；post-repair选中records pnl/fees/modelcost正确、DB integrity ok。回退pre_r215备份+aeaa22f。HLS暂停。

---

## 2026-12-22 18:36 r216授权装载PASS：EV否决反馈聚焦让位代码入库，主树全量仅既有r85/9478 passed，bootd3921e2/pid24428，5分钟11样本稳定；自然触发待观察

用户确认维护窗口应用r216；18:21 flat/PROBE后stop在途0/6全退；ffb7a60dc→dfd31b8。compile、定向103passed、六门禁PASScomplexity592/275464；主树全量1 failed仅r85/9478passed/1skipped/457.67s。提交证据d3921e2后WMI启动launched35952；bootd3921e2/pid24428/treecleantrue dirty0 ready10s。5分钟11样本全ok/healthy/running/restart0；样本1eq0 seed过渡，样本2起raw==engine≈221.690103–221.690121U/ext0/0/pausedfalse/pos0；终态raw=engine221.69012072U/poll13/writer24428/uptime320s。窗内Trend signal0、grid EV veto仅1未达阈值、FOCUS-ROTATE0、orders0；r216装载稳定但自然触发无证据，勿称盈利改善。回退b7a60dc，HLS暂停。证据_r216_load_acceptance.out。

---

## 2026-12-22 19:15 r217授权装载PASS＋自然验证：SUI/ETH未受理pending释放冷却生效；出现ARB真实趋势空仓(部分已平/余仓带SLTP)，同时暴露records部分平残余线索

用户确认维护窗口应用r217。18:52flat/PROBE→stop在途0/6全退；ffc168645→8289a32。compile、定向145passed、六门禁PASS592/275495；全量1 failed仅r85/9487passed/1skipped/644.31s。提交6043558后启动；boot6043558/pid39644/treecleantrue ready10s。21样本19:04:31–19:14:31全ok/healthy/running/restart0。r217自然日志：SUI pending过期19:07:11释放backoff300s，ETH19:08:59释放；ARB19:07:03 trend short conf.71在19:07:08 allow_pool获准，entry4208908299091554305 limit.10199 filled50；SL.1053/TP多档4 algo live；随后buy20 reduce部分平仓records open quantity30 pnl.002 fees.0020388 slippage.001082非零→部分平/TP路径可能未走权威结算，r213b自然全面通过不能宣称；trades暂无closed。终态health200 hb39644 uptime620.7s risk raw221.69490053/engine221.69010053 ext0/0 poll22 writer39644 pausedfalse daily−.00005434；position_state count1 ARB short avg.10199 mark.10187 unreal+.0036 used1.53435；OKX pos1 pending0 algo4 PROBE_OK。系统带实仓运行持续观察，回退c168645+DB备份，HLS暂停。证据_r217_load_acceptance.out。

---

## 2026-12-22 20:17 r218授权维护完成：等待ARB尾仓自然全平flat后停机，TP/SL权威记账装载PASS；全量仅r85/9490 passed，boot245cfa0/pid15876空仓5分钟稳定

用户确认维护窗口应用r218。19:30–20:00 ARB尾仓未退故拒绝仓中停栈；20:00:43 flat/PROBE_OK后stop在途0/6全退。r217真实趋势仓位经历19:09、19:23部分TP，19:58/20:00自然全平；末记录旧路径trades exit.10058 qty50 gross+.0253 pnl_usdt+.02194698 fees.0015172含slippage/funding/spread非零，records pnl.0267971 fees.003556 modelcost非零——r218前历史错账线索待后续离线回填。main b506426→ffb0fceeb；compile/定向106passed/六门禁PASS592/275502；全量1 failed仅r85/9490passed/1skipped/521.42s。提交证据245cfa0后启动WMI0 launched37544；boot245cfa0/pid15876/treecleantrue dirty0 ready10s；5分钟11样本全ok/healthy/running/restart0，eq221.713796–221.713809U/ext0/0/pausedfalse/pos0；终态20:16:31 hb15876 uptime330.3s/raw=engine221.71379613/peak221.71380859/poll10/writer15876。自boot orders0、closed trades0，r218自然algo fill验证待下一笔；系统空仓运行未回滚，回退b506426。HLS暂停。证据_r218_load_acceptance.out。

---

## 2026-12-22 20:59 r218自然部分止盈对账PASS：本地TP1市价reduceOnly buy22 coins order4209102106907095041，trades/records与OKX fills完全一致；r218 conditional algo路径仍待自然触发

20:43:32策略tp_tp1触发，OKX两fill买2@.10095 pnl+.0008费−.0010095 + 买.2@.10094 pnl+.0001费−.00010094；ctVal10→22coins，加权exit.100949090909，gross+.0009 exitfee.00111044。TradeJournal20:43:41、order_tracking20:43:47：两表pnl均−.00021044=gross−exitfee，模型成本全0，exit_price同实际加权，exit_reason tp_tp1，win0；trades.fees/records.fees均.00111044平仓腿（开仓费.002777225已开仓扣权益）。records open余33coins、position_state qty3.3 margin1.6663 mark约.10107 unrealized−.00264；OKX pos1/algo4。**r209/r213b普通路径自然部分止盈闭环PASS；r218专用conditional algo TP/SL尚未自然触发，仅回归通过**。证据_r218_natural_partial_acceptance.out。

---

## 2026-12-22 22:29 r218自然conditional-algo TP对账PASS：21:14 algoId4209064484537085953买平22coins@.10029，r218阻止legacy覆盖；两表累计pnl+.01408637/fees.00221363/模型0完全一致；ARB仍余11coins在手

20:43普通本地tp1已平22coins；21:14:33真实Algo fill recorded buy ordId4209163786127126530 algoId4209064484537085953 px.10029 qty22coins fee.00110319 reason=tp。OKX fillPnl+.0154/exitfee.00110319，该slice增量+.01429681，累计第一slice−.00021044→+.01408637。TradeJournal之后无legacy Algo fill trade_records覆盖，r218 authoritative同步成功。trades exit.10029/qty44/gross.0163/pnl_usdt+.014086369999997704/fees.00221363/win1/exit take_profit/modelcost0；records open qty11/filled_price.10099/pnl同+.01408637/fees同.00221363/modelcost0。经济closed44全往返净≈+.01186459（entryfee分摊.00222178）；TradeJournal增量只扣exit。剩余position_state qty1.1contracts avg.10099 mark.10031 unreal+.00748/margin.555445；OKXpos1/pending0/algo3。22:29 risk raw221.73189412/engine221.72496412 daily+.01115553 ext0/0 pausedfalse hb15876 uptime8298s。**r217→r216→自然开仓→普通TP1及conditional TP两种自然记账均PASS；剩余11coins及最终全平继续观察**。证据_r218_natural_algo_acceptance.out。

---

## 2026-12-23 00:40 r218自然全生命周期对账PASS（累计增量+.028718515U/经济净+.02594129U）；用户授权r219只读影子+r220旧账回填：主树全量9496passed仅r85，r220生产仅白名单trades1+records2行修复

r218末笔23:20:11 conditional algo ordId4209416950692687873/algoId4209064708680691713 TP11coins@.09961 gross+.01518 fee.000547855；OKX累计gross+.03148/entryfee.002777225/exitfee.002761485/增量+.028718515/全往返经济净+.02594129 win1。trades exit.09961/qty55/pnl+.028718515/fees.002761485/exit take_profit/modelcost0；records same pnl/fees/statusclosed/filled_price.09961/modelcost0，但quantity仍11残余字段待r221。用户确认维护窗口r219+r220，等至00:23 flat/PROBE后stop在途0/6进程全退。r219合并17cbf06；r220 cherry0c459ad+基线aeec1dc+证据8a9eac6；定向25/六门禁PASS complexity593/275612；全量1failed仅r85/9496passed/1skipped/96warnings/766.91s。证据6062de0后r220生产apply rc0 rows14，备份trading_pre_r220_apply_20261223_0040.db；核验integrityok，trades仅旧ARB1行，records2行（旧ARB+D2 filled_price.5531→.55322），29其他表hash全同；旧ARB pnl+.0247639/exit.101444/fees exit.0025361 records双边.003556/model0；r218末trade未动且正确。evidence_r219_r220_load_acceptance.out/_r220_production_verify.out/_r219_r220_main_final_regression.txt。待启动与shadow实证。


## 2026-12-23 00:41 r219+r220启动PASS：bootfc7efdf/pid15164/treecleantrue，risk raw=engine≈221.739435 pausedfalse flat；data/shadow_admission.jsonl真实首2条（00:41:01 UTC+8 BTC/ETH ema_trend long被capital_focus_symbol_not_focused拒）已落盘，r219只读影子真实生效无委托；r220旧ARB回填生产已验。详细证据_r219_r220_load_acceptance.out。
