# 2026-12-23 运维日报

## 08:15 隔夜运行审计（r219/r220已上线、r218自然全生命周期已对账）
- 08:13:55运行：health200/pid15164/uptime27209s；risk raw=engine221.64486229U、daily−0.09457467U、peak221.74088546U、pausedfalse、ext0/0；position_state count1 SUI long qty6coins avg.5777 mark.5768 unrealized−.0054U/margin1.73275U；OKX positions1/algo4/PROBE_OK。系统健康但隔夜实际回撤约0.043%，主要有一笔ARB趋势空单pnl_usdt−.1938816U，部分其他recovered_close路径仍有模型成本非零/与records不完全一致，待按退出路径专项。继续运行未人工干预。
- r219真实shadow已积累787行（00:41–08:13）；拒绝类型主要为ema_trend symbol焦点拒、grid单仓、ema capacity、trend焦点等。原始重复行不能当独立样本；r223实现episode链式去重与信号价偏离<=50bp过滤（离线报告工具，不改运行时）。真实离线结果见`_r223_shadow_robust_review.out`和`_r223_shadow_robust_h*.json`。
- 稳健79 episodes：trend symbol焦点拒（多ETH）跨5/15/30/60m净均+9.51/+27.06/+48.70/+109.10bp，胜率50/85.7/78.6/92.3%，为最值得继续验证的候选；ema symbol焦点拒短期负/混合不足以放宽；grid过滤后全为负，原报告高收益为陈旧格价伪影。仅单夜研究，不能直接调实盘参数。
- r221隔离修复closed records quantity待授权装载；历史r218 closed quantity11仍待离线迁移。

## 08:19 隔夜ARB最大亏损真实fill核验（重要）
- 08:18:38仍持SUI long qty6coins avg.5777 mark.5751 unrealized约−.0156U；risk raw=engine≈221.62983109U、daily≈−.10960587U、pausedfalse。
- ARB short 4209680791607422977 truth：开仓51coins@.09954 fee.00253827；TP21coins@.09945 fillPnl+.00189 fee.001044225；SL30coins@.10272 fillPnl−.0954 fee.0015408。总gross−.09351、exitfees.002585025、平仓腿增量−.096095025、全生命周期净−.098633295、加权exit.1013735294、win0。
- 生产trades写gross−.1908/pnl−.1938816重复计损，records写pnl−.0950508/fees.005123295/qty21——两表均非truth。根因是04:28 r218已处理algo SL30coins后，ghost bill回填用旧open rec(.0019)加4bills(−.0954)再次关闭/累计，Journal剩余量口径也不符交易所flat。详见`_r224_recovered_close_mismatch_investigation.out`。修复须统一algo已记账去重+ghost最新DB回读+数量口径；未隔离验证前不热改生产。

## 08:21 r224隔离候选与实时风险
- worktree `okx_quant_r224_dev` branch`r224-ghost-authoritative-race`提交e2e42d8：ghost匹配bills后回读同id最新DB；已closed跳过；发现相对快照pnl/fees/qty/filled_price改变则保留最新权威累计，journal零增量收口、record只closed，不再重复加bills。仅覆盖已观察并发窗口；候选17相关测试＋compile＋六门禁PASS（complexity593/275660），**未合入/未装载/未热改**。若候选扫描时已是最新open仍须持久化账单去重+quantity口径+集成truth验证。
- 08:20:58 health200/pid15164、risk raw=engine221.62020487U、daily−.11923208U、pausedfalse、ext0/0；仍持SUI trend long qty6coins avg.5777 mark.5724 unrealized约−.0318U/margin1.73275U（07:57开仓、08:01 partial remaining6），保护在手，继续自然监控不人工干预。r219 shadow已795行。


## 09:29 授权维护r221+r224已装载（flat窗口）
r221→4346e53、r224并发guard→a6fdabf、测试encoding修复→fbe5190；备份trading_pre_r221_r224_apply_20261223_0920.db integrityok。主树全量9500passed仅既有r85+测试自身encoding后已修；定向39/25passed、六门禁PASS。boot fbe5190/pid18772/treecleantrue，09:29:15 health200 risk raw=engine221.57757357U pausedfalse ext0/0 poll2 positioncount0 shadow900行。r224仅部分缓解并发旧快照，根治仍未完成；历史recovered_close白名单离线修复未执行、未热改。详见_r221_r224_load_acceptance.out。


## 09:32 r225 recovered_close白名单truth正式应用到live（已授权）
停栈flat在途0备份ackups/trading_pre_r225_apply_20261223_0931.db; SQLite integrityok。仅SQL更新两笔白名单trades各1行+records各1行：ARB420968 truth pnl_usdt−.096095025/fees exit.002585025/exit.1013735294/records pnl同/fees总.005123295/qty51；SUI421045 pnl_usdt−.071854/fees exit.002854/exit.5708/records fees总.0057425/qty10；模型成本0、direction_realized1、win0、recovered_close。apply失败前两次为只读precheck列序错，事务无写；修正后rc0 integrityok。核对pre副本与live：trades2行/records2行变；另account_history/equity_curve/learning_state/order_attempts差异来自停栈复制主文件未用SQLite backup API携带WAL恢复/启动写入，不是本次SQL目标。下次备份用sqlite backup API。核验_r225_production_verify.out。重启结果另记。


## 09:37 r226继续错账审计：再核验4笔recovered_close，离线候选trades4+records4行待授权apply
按OKX fills逐笔重建：XRP long421007... gross+.0073 exitfee.0026801 inc+.0046199 qty7 exit.765742857；ARB long421010... gross+.00579 exitfee.00252016 inc+.00326984 qty48；ARB long421012... gross+.01989 exitfee.002553225 inc+.017336775 qty48；SUI long421040... gross−.0002 exitfee.0028884 inc−.0030884 qty10 exit.57768。模型成本slippage/funding/spread全应0，records总费=entry+exit实际、trades费=exit腿。sqlite backup API建ackups/trading_r226_more_candidate_20261223.db，integrityok，相对live仅whitelist trades4行+records4行变化；**未写live**，等用户确认后flat窗口apply。验证_r226_more_candidate_verify.out。


## 09:40 用户确认后r226四笔白名单离线候选正式应用到live；重启待确认
flat/PROBE_OK→stop rc0→SQLite backup API备份	rading_pre_r226_apply_20261223_0940.db integrityok trades355/records866。apply rc0 live integrityok；相对fresh backup仅trades4行+records4行变化，其他SQL未涉及。XRP421007 truth增量+.0046199/exitfee.0026801/totalfee.00535655/qty7/exit.7657428571；ARB421010 +.00326984/.00252016/.005037425/qty48/exit.1050066667；ARB421012 +.017336775/.002553225/.005096505/qty48/exit.106384375；SUI421040 −.0030884/.0028884/.0057769/qty10/exit.57768。模型成本全0、win按正负、direction_realized1、两表pnl一致。证据_r226_production_verify.out。


## 14:08 r228五项运行时根治：代码/门禁/影子验证完成；装载验收被既有OKX白名单故障阻断（严格门未闭合）
- r228五项：ledger接线（algo/order_tracking/ghost）、outbox崩溃恢复、混合账单差额/quarantine、Journal币数口径与entry+exit总费、ARB420968+SUI421045真实回放；17新单测+main定向35passed；六门禁+order-mutation PASS；complexity基线显式刷新为596文件/277300LOC。r228代码a0ab378已fast-forward到main。
- 主树最终全量 `_r228_main_final_regression.txt`: **1 failed, 9518 passed, 1 skipped in 867.46s**；唯一失败为既有r85(killswitch writer census，额外qbot/live_runner.py；与装载前基线一致，非r228回归)。影子双跑旧稳定代码复现错账（ARB−.0969408/qty21；SUI−.1413972/qty4），r228回放与OKX truth一致（ARB−.096095025/records fees.005123295/qty51；SUI−.071854/records fees.0057425/qty10），ledger均records_synced2/quarantine0。见`_r228_implementation.out`/`_r228_shadow_compare.out`。
- **严格flat/装载门未闭合**：会话开始前原pid31416已自12:24:39起OKX-50110（7把key在出口45.67.201.48全部无白名单），OKX私有API不可用，无法独立确认交易所实际flat；本地只读open_records0、最后trades exit 12:04:18、position_state count0（可能缓存）。13:09:43排查时误触`stop.py --help`实际停栈，13:10:49恢复稳定4562c07/pid20260；随后watchdog在重载/全量测试启动窗口多次startup sync超时。13:21:48起自动以合并后a0ab378启动，13:26:56当前engine pid20624，boot_fingerprint commit=a0ab378/tree_clean=true/recorded13:26:56，日志`[r228] authoritative fill ledger ready: data/trading.db`；health200、heartbeat运行；ledger表已建但行0/quarantine0（无认证无新fill）。
- 该live落到r228是**故障窗口中的watchdog自动装载，不是按计划在flat+停栈备份门后执行**；未做预装载停栈备份。13:53:35用SQLite backup API补建装载后备份`backups/trading_pre_r228_apply_20261223_135335.db` integrityok/trades360/records869/open0/ledger空，及orders备份，仅可作当前回滚点。稳定代码提交4562c07与r226前备份仍在；未盲改历史truth/未改密钥白名单/未push。
- 外部阻塞：OKX API key IP白名单失效（会话前已存在）；已对Vortex当前102节点×7key只读探测全部50110。已恢复Vortex core并钉可达节点`🇭🇰|香港-IEPL 03`，当前出口IP **109.105.193.131**。需运营者在OKX把该IP加入7把API key白名单（或恢复原先被允许的代理节点），然后重启交易栈并重新验收flat/risk/ledger；当前引擎对私有API fail-closed。详见`_r228_load_acceptance.out`。


## 14:42 r228装载验收最终完成：OKX白名单恢复→实际flat→停栈备份→b979a8e/pid22212健康；L0误武装已授权解除
- 用户恢复白名单后，14:35签名OKX balance返回code0（出口109.105.193.131/香港-IEPL03）；只读probe确认exchange positions0/pending0/algo0、local active0/nonterminal0；14:42复验仍positions0/pending0/algo0。
- 14:35 stop.py rc0、端口释放；SQLite backup API停栈备份`backups/trading_pre_r228_apply_20261223_143529.db` integrity ok/trades360/records869/open0（ledger表存在但空）及orders备份integrity ok。
- WMI启动rc0；boot commit **b979a8e**/engine pid**22212**/recorded14:35:43/treeclean true/config_dirty[]；14:35:51 `[r228] authoritative fill ledger ready`；health200/watchdog running/restart0；risk真实equity≈221.584157、paused=false，positions0；持续观察至14:42+无重启、无401/50110、无r228异常；ledger0/quarantine0/open0（无新自然fill）。
- 12:30因API不可达UNKNOWN自武装的L0（kill_switch enabled=true）在flat/真实权益复原后，经DASHBOARD_TOKEN+KILLSWITCH_DISABLE_TOKEN既有运营者门于14:39:21成功解除：request_id `r228-load-release-cd634ef2d3e1`，by ops_agent_r228:sha256:306ca828，risk paused=false；已留审计/告警。未改阈值/密钥白名单/历史truth；未push。回滚备选4562c07+r226前备份+本次备份仍保留且未触发。最终验收见`_r228_load_acceptance.out`。


## 15:26 r229深化核心及链路装载：AGI编排器装配恢复/RuleEngine统计/趋势心跳/空ghost修复；AGI首三周期已观察
- 只读取证r228运行：QuantAGIOrchestrator assembly failed unexpected okx_client（自12-08起每boot），RuleEngine stats error 'matches'（每300s），trend/ema_trend datetime dict心跳被误判empty（15分钟23次），空ghost group每10s min(empty)调试噪声54次。
- r229(8c6fa67)修复：orchestrator接受可选okx_client（恢复enabled/autonomous的AGI编排器）；_core_health.low_precision_rules兼容matched_count/legacy matches；latest_strategy_signal_time支持datetime/ISO/epoch dict；empty ghost_groups直接0。新增7例+定向668passed；六门禁PASS；complexity597/277385；主树全量`_r229_main_final_regression.txt`: 9525 passed,1 skipped,1既有r85 failed,871.51s。
- flat复核(OKX probe positions0/pending0/algo0,totalEq221.30724)→15:08 stop rc0→SQLite backup API `backups/trading_pre_r229_apply_20261223_150810.db` integrityok trades360/records869/open0/ledger空+orders备份→WMI启动 boot **b949952**/pid**10752**/tree_clean，15:08:40 r228 ledger ready，15:08:42 QuantAGIOrchestrator assembled/TopLevelAGI assembled，health200/risk真实pausedfalse eq221.584。
- live实证修复：assembly failed0、RuleEngine stats error0、heartbeat dict empty0、ghost噪声0；heartbeat timeout warning真实出现(15:10:35 trend3667s等)。AGI恢复首三周期：15:14:10 cycle6222 routed22 queued0 deployed3(暂停trend→param leverage3→2→reallocate target0被grace抑制；既有健康循环随后自动恢复trend running)；15:19:12 cycle6223 deployed2(leverage→1.0、reallocate0.1 grace抑制)；15:24:14 cycle6224 deployed1(仅reallocate0.1 grace抑制)，均rejected0/healthD/status ok；TopAGI cycle6 linkage1仅提示。实际config.yaml未改/git clean；allocation仍trend0.2；至15:26 health200 heartbeat running restart0，positions0/ledger0/quarantine0/open0；新ARB趋势信号被波动率gate拦，无新fill。AGI有意pause与60s健康循环auto-resume冲突已记录为后续深化项。未回滚未push；详见`_r229_load_acceptance.out`/`_r229_core_chain_hardening.out`。


## 18:11 r230：live首次真实成交暴露r228浮点尾差→跨生命周期污染/quarantine已修；AGI杠杆1/2振荡已修；在仓XRP受控维护完成
- 16:47巡检见3笔新closed+1open partial；ledger有order_tracking records_synced2、ghost_bill records_synced1、order_tracking quarantined1；quarantine id1 post_apply_state_mismatch：XRP trade4211406675225849857 truth应qty7/pnl−.00200725/fees exit.00270725，DB却qty14/pnl−.001406/fees.005406，record qty8.88e-16/fees.01081/exit ghost_close。根因：7.000000000000001−3−4=8.88e-16未归零→Journal判partial不删snapshot；下一entry真实7coins走_add_to_position叠加旧closed_quantity/fees/PnL；runtime expected按全平closed14→post_apply quarantine。AGI则每5min在trend.leverage1↔2振荡（param_adaptation→2与guards→1并存，_reconcile只去重reallocate）。
- r230 bd76292：Journal remaining<=tol归零；AGI _reconcile同(strategy/symbol/param)param_adjust保留数值最小并审计；新增幂等白名单脚本r230_repair_xrp_4211406675.py。新3回放测试；定向693passed；六门禁PASS；complexity597/277420；main全量`_r230_main_final_regression.txt`=1既有r85 fail/9528passed/1skipped/856.29s。
- 维护窗口**非flat**：16:01起XRP long4coins一直自然未平；probe确认exchange POSITION1、4条reduceOnly algo(TP.7797/.7855/.8066+SL.7501) live；risk pausedfalse。等约2h未flat后做受控停启（未人工平仓），保留open仓+交易所保护单；备份`trading_pre_r230_apply_20261223_175912.db` integrityok/trades363/records872/open1/quarantine1+orders备份。
- 停栈后repair --apply rc0：仅trades/trade_records/ledger/link/quarantine五表各1行变（停栈backup vs live diff）；truth qty7.000000000000001/exit_price.7735/fees trade.00270725 record.00541415/pnl−.00200725/exit dynamic_tp2_sl_uplift_stop；ledger quarantine→records_synced、link records_synced、quarantine resolved1、ledger_stats records_synced4/unresolved0/integrityok。open第三生命周期未动。
- 17:59:44 boot **381f738**/pid**38144** treeclean；日志ledger ready、Restored1 open positions、loaded4 active conditional；18:10 health200/heartbeat uptime650.8s/restart0、risk eq221.5571 pausedfalse writer38144/killfalse、positions1；poststart probe仍exchange position1/algo4，未删保护单。18:05 AGI cycle6255 kept14 dropped5全部param_adjust_dedup（keep最小1.0），仅deploy trend.leverage→1.0；18:10 cycle6256 kept15 dropped4、无新deploy/无→2.0，振荡停止；ledger quarantine日志0。
- 新发现待深化：4条live reduceOnly条件单总0.15contracts(15coins)>当前仓0.04contracts(4coins)，partial后仍全量live，可能影响后续新仓；本轮仅记录未动，建议下轮专项。详见`_r230_load_acceptance.out`。未push/未改阈值密钥/未动其它truth；回滚b373488+上述backup当前未触发。


## 19:03 r231条件单分摊/撤单专项：live XRP4coins却4条reduceOnly共15coins → 根因修复并实际自动缩量到SL4+TP2+2
- 审计实盘：r230 pid38144 position XRP long0.04张=4coins；exchange conditional4 live reduceOnly(SL.7501 sz.07=7、TP.7797 sz.02=2、.7855 sz.03=3、.8066 sz.03=3；总15coins)；本地conditional_orders.json SL7、TP .7797=2、.7855=3.0、.8066=3.5（本地合计15.5），与exchange实量不符。
- 根因时间线16:01：entry7coins fill于16:00:52→16:01:01 heartbeat正好同步发现没有TP/SL，抢跑正常post-fill placement补挂SL.7501(7)+adaptive TP.8066(50%=3.5请求→OKX round.03=3coins)；同时OrderExecutor挂staged TP near.7797(2)→TP1在16:01:07-18真实成交3coins使净仓仅4→post-order mid.7855/ far.7921继续按旧total7构造；16:01:41检查net4/active8.5才拒绝far。`place_take_profit`存请求3.5而非交换实际3.0；`_sync_with_exchange`只新增missing不刷新existing；`update_stop_loss_after_tp`新SL即时触发失败后无任何剩余量对账；heartbeat只查有无不查总量；orphan cleanup只处理无仓/反向同向超量不清。另OKX conditional raw posSide=net而旧sync当本地side，lever常缺失刷新会降1。
- r231 f02b96f：_plan_tp_quantity_trim预算从近到远；_normalize_algo_quantity按lot round_down实量只写追踪缓存（保留发送请求量，a0acdb0修正r219期望，全量9534passed仅既有r85/858.34s；首轮曾误改发送致r219 short失败，已修并重跑）；_sync_with_exchange对existing刷新exchange qty/price/side(net按sell→long/buy→short)/lever缺失保留；heartbeat新仓cTime90s宽限避让post-fill；之后按实际net调用reconcile：TP能容纳近档留、mid超预算先挂新缩量成功再撤旧、far撤；SL qty≠net先挂同trigger新net-size成功再撤旧fail-closed。新6回放测试；r231/r219/r180/r185/r178等190passed，更广221passed；六门禁PASS，complexity597/277651。
- 18:52:31受控在仓维护（XRP仍4coins，exchange4条原生保护单在）stop rc0；备份`trading_pre_r231_apply_20261223_185231.db` integrityok/trades363/records871/open1/ledger records_synced4/unresolved0+orders备份+conditional_orders_pre_r231_20261223.json。boot **315e223**/pid**7260** treeclean；logs ledger ready/Restored1open/Loaded4active/AGI assembled。
- 18:53:52–56 live自动实效：新TP.7855 algo4211780190512852993(qty2)成功→撤旧mid4211432890028503041（3→2）；撤过量far4211432658100269057；新SL.7501 algo4211780326576074753(qty4)成功→撤旧SL4211432203437715457（7→4）；stats tp_replaced1/tp_cancelled1/sl_replaced1/sl_cancelled1/errors0。18:54 post probe：exchange pos1 long0.04张、conditional仅3条：SLsz.04、TP.7855 sz.02、TP.7797 sz.02；localJSON同3条。18:56/19:03后续heartbeat无重复churn；health200/restart0/risk eq≈221.539 pausedfalse。r230 AGI 18:58 cycle6265只一次deploy1.0，19:03 cycle6266无deploy（kept16 dropped5），无翻转；ledger无新quarantine。未push/未改阈值/未动truth；回滚可dcbd5a0+r231停栈备份。详见`_r231_load_acceptance.out`。


## 21:09 r232 深化优化与巡检：私网认证中断暴露网格陈旧重建 fail-open，离线修复+全量验证（未装载）

### 【每日巡检日报】2026-12-23（r232 阶段）

#### 一、结论摘要
实盘**不安全可用**：OKX 私有 API 自 19:54:53 起在出口 IP 上全部 50110，本轮仍不能认证查询交易所真实持仓/保护单；进程存活与 health=healthy 不等于交易链路可用。L0 kill switch 已于 20:01:36 因风控数据不可达按上限保守自武装，新开仓冻结；本地账仍显示 XRP 多仓、最后已知交易所侧有仓且有三张保护单，**不能宣称 flat**。深化审计发现并离线修复一个 P1 fail-open：私网 401 时网格重建把“持仓未知”当无仓，撤保护单失败仍清空本地保护登记和网格状态（20:23 已实际发生 3 张）；r232 修复已过 8 新测试和全量（唯一失败为既有 r85），**尚未装载到运行进程**。需运营者先恢复 API 白名单，再受控装载与验收。

#### 二、运行状态（20:59 只读快照）
- 进程/健康：engine pid 7260、launcher 7268；`/api/health` HTTP 200、status=ok、trading_engine=healthy、watchdog=running、heartbeat_age=9s、restart_count=0；heartbeat uptime≈7572s。`boot_fingerprint.json`：commit=**315e223**、pid=7260、recorded_at=18:52:45。主树 HEAD 已是 **23d76df**（r232），但运行进程未重启，仍为旧代码。
- 私网：trading 日志 19:54:53 首次 OKX-50110（出口 109.105.193.139 不在密钥白名单），19:50 后累计 2446 条 HTTP 401 debug、1519 条 50110 注记（截取时点）；当前代理组 `日本自动`、实测出口 **103.76.86.13**，7 把密钥均未获授权。前序扫描 102 节点 `NO_WORKING_NODE`（`_r232_proxy_scan.log`），本轮未再扫、未改代理/密钥。WS 登录 4001、私有 GET/POST 持续失败；公共 ticker 可用（20:49:39 XRP last=0.768）。
- 本地状态：conditional_orders.json saved_at=20:23:36、active_orders/pending_orders 均空；position_state 20:58:07 仍 `XRP-USDT-SWAP:long active qty=0.04`；trade_records 1 条 open（trade_id 4211431936948416513，qty≈4.0），但 trades 表无 exit_time IS NULL，本地两套账不一致。最后已知交易所侧：19:54:01 full sync 1 position；18:54 验收 SL 4@0.7501、TP 2@0.7797、TP 2@0.7855 三张 live。20:59 私有真值仍未知；公开价 .768 位于最后已知 SL/TP 之间，只能作为弱旁证。

#### 三、风控与资金
- `kill_switch_state.json`：enabled=true，enabled_by=risk_monitor:margin，triggered_at=20:01:36.652，reason 明示 `risk_margin value=1.0000 [UNKNOWN: 数据不可达、按上限保守处理，非实测值]`；保护性冻结新开仓，平仓通道按设计不被该开关禁止（但私网不可认证，实际也无法本机发单）。
- risk_status 20:58:45：equity≈221.53741058U、effective_peak≈221.54378886U、daily_pnl≈−0.00598247U、is_paused=false；该值沿用断链前快照口径，不能当交易所最新权益。`is_paused=false` 与 L0 enabled=true 属两个口径，后者单独生效。本轮无成交、无人工下单/撤单/划转/平仓。

#### 四、异常与问题清单（P0→P3）
- **P1 实盘私网认证全阻断（未解除，外部阻塞）**：出口切换后白名单失效，OKX-50110 覆盖 REST+私有 WS；进程心跳正常但无法管理/确认仓位与保护。最后已知小仓 XRP 约 4 coins 在交易所侧有原生三张保护单，风险边界有限但未确认。**需运营者把当前出口 103.76.86.13 加入 7 把 API key 白名单，或恢复此前允许的 109.105.193.131 出口**；恢复前不重启、不擅改密钥/代理。
- **P1 r232 已发现并离线修复：网格陈旧重建 fail-open**：20:23:24/36 `/api/v5/trade/cancel-algos` 明确 401/50110，旧代码仍记录 “Cancelled 3 SL/TP orders for XRP…(sl=True,tp=True)”，pop 三张登记并保存空 conditional_orders.json，20:23:39 继续 Grid rebuilt；20:27/20:30 又重复重建。根因是 `_get_symbol_net_position→get_positions()` 把 `get_positions_checked()` 的 None（失败）映射为 [] 再返回 None，与真空仓不可分，重建处把 falsy 放行；随后撤单忽略返回/异常直接摘登记并清 `_grids/_stop_loss_orders/VP`。已修：重建前用 `get_positions_checked()` 严格确认，None/异常/畸形/仍有仓即中止；撤保护单仅在同 symbol 本地登记范围内，仅 cancel_* 明确成功才 pop+持久化，任一未确认即中止且不清策略状态。交易所端保护单是否仍 live 本轮无法认证；恢复后必须先对账，旧进程内已被污染的状态需重启清掉。
- **P2 认证失败放大/日志风暴（未修，r233 候选）**：每笔请求轮流尝试 7 把 key，海量 401/50110 占满延迟，并拖累公共行情出现 429；应加入按出口/私网鉴权状态的共享熔断与低频只读探测，避免每请求全池轮转。
- **P2 陈旧数据仍驱动本地自适应（未修，r233 候选）**：私网不可达时 dynamic allocator/adaptive controller 等仍基于缓存 equity/利用率改写内存 allocation（无实际新开仓，L0 兜底）；需把 auth-circuit/数据新鲜度作为自适应循环硬门。
- **P2 账务口径/可观测性缺口（未修）**：trade_records open 与 trades closed 不一致、health 显示 healthy 但私网全断、risk_status is_paused=false 而 L0 armed；应补 auth-degraded/数据新鲜度健康位并对账，不在断网窗口修改 truth DB。
- P3：无新增。

#### 五、本轮改动与验证结果
- 改动提交 **23d76df**（r232-grid-rebuild-failclosed 分支已 ff 到主树 master，未重启未装载）：`strategies/grid_strategy/_grid_strategy.py` 新增 `_confirm_symbol_flat_for_rebuild`、`_cancel_symbol_protection_for_rebuild` 并接入重建；新增 8 例单测；complexity 基线显式刷新为 597 文件/277685 LOC（净 +44 LOC，全部 fail-closed 逻辑；复核 PASS）；order_mutation 基线新增 2 个 own-scoped 边界说明（--check 65/65 PASS）。
- 红绿：修复前 8 failed；修复后 8 passed；r232/r97/r231/r230/r188/grid_core/conditional 联合 **230 passed**。architecture_metrics PASS（包21/环1）、blocking_rest_guard PASS、dependency_guard PASS、init_residue_guard PASS、order_mutation PASS。
- 全量：r232 worktree 首跑因缺主树未跟踪实盘夹具 14 failed（不计）；主树强制 `PYTHONUTF8=1` 首跑 2 failed（r85+测试自身要求未强制 UTF-8 的 r71 用例，单跑默认环境 1 passed，确认环境伪红）；**默认环境最终主树全量 `_r232_main_final_regression.txt`：1 failed, 9549 passed, 1 skipped, 74 warnings in 585.92s**，唯一失败 `test_r85_killswitch_disk_proof_375::test_only_the_kill_switch_class_writes_the_state_file` 为既有基线（qbot/live_runner.py 多写者），零新增红。py_mutation_guard 20:49:05 起 marker，收尾 CLEAN（零 .py/基线保存）。这些仅证明离线候选，不宣称实盘修复已生效。
- 证据：`docs/ops/_r232_incident_evidence.out`、`_r232_implementation.out`、`_r232_main_final_regression.txt`；未改 .env/密钥/代理、config.yaml、data 交易状态/DB/truth、未人工动单、未 push。

#### 六、今日计划 / 待办
1. **运营者动作**：给 7 把 OKX API key 的白名单加入当前出口 `103.76.86.13`，或恢复此前被允许的出口 `109.105.193.131`。
2. 恢复后先只读 probe：确认 exchange positions/pending/algo、totalEq、最后一笔成交；核对本地 position_state/trade_records/trades/conditional 差异，不先改 truth。
3. 确认可安全维护后：记录窗口→stop.py→SQLite API 备份→按正常流程启动装载 23d76df→观察就绪/心跳/权益/回撤/开平仓/网格重建与保护订单；失败回滚 315e223+停栈备份。L0 解除需真实通道恢复后按运营者 token 流程，不在本轮擅自解除。
4. r233 深化：私网 auth 共享熔断/退避降低 401 风暴与 429，数据陈旧时冻结自适应与策略状态改写，并补健康状态告警语义与本地账对账。
