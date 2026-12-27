# 每日巡检日报 2026-12-26

【每日巡检日报】2026-12-26（r260 震荡行情分析策略深化增强）

一、结论摘要
系统运行安全健康（pid=7592，boot 4b49624，r258+r259 已装载）。本轮为震荡行情分析补齐可解释的区间质量评分：新增只读模块 `services/range_analysis.py`（支撑/阻力、区间宽度、边界触及、Kaufman 效率比、ADX、布林带宽、价格位置 → `range_quality∈[0,1]`），由 `MarketRegimeEngine.get_symbol_regime` 附加透传（不改既有 regime 分类判据）、AGI `fused_regime_data` 透传，并由震荡策略 `oscillation_harvest` 消费（低质量拦截/置信度加权/质量崩塌离场）。提交 73af820，未重启装载；策略仍禁用，实盘行为零变化。

二、运行状态
- 引擎 pid=7592（boot 4b49624，含 r258/r259），health=ok/ready=true；本轮未重启。
- 今日 regime 更新 86 条：range_bound 67（78%）、trend_bullish 19；震荡分析为高频场景。

三、风控与资金
- 未改既有 regime 分类/置信度公式、策略阈值/网格/风控/资金/杠杆/密钥/DB；`oscillation_harvest` 仍 enabled=false。

四、异常与问题清单
- P2（本轮修复）震荡行情分析缺少区间结构证据：range_bound 仅 `confidence=0.5+|directional|*0.3`，无法区分健康震荡与趋势前夜；已新增 range_quality 及明细。
- P2（本轮修复）震荡策略无区间质量门控与区间崩塌保护：`min_regime_confidence=0.4` 对 range_bound（恒 ≥0.5）空转；已接 min_range_quality=0.45 拦截与 exit_range_quality=0.25 离场。
- 既有待办：profit_lock 保本早退 B3 回放；`get_fills None` 告警；3 条历史 `pending_fill` 清理。

五、本轮改动与验证结果
- 提交 73af820：`services/range_analysis.py`（203 行，fail-closed、5s TTL + K 线时间戳失效）；`market_regime_engine.py` +6 行附加字段；`core/_agent_market_regime.py` +1 行透传；`oscillation_harvest_strategy.py` +22 行消费；`config.yaml` 增 `min_range_quality: 0.45`、`exit_range_quality: 0.25`。
- 测试：`tests/unit/test_r260_range_analysis.py` 9 例；r260 9 + oscillation 3 + market_regime_engine 49 = 61 passed。
- 门禁：complexity PASS（609 文件/280576 LOC，基线显式刷新 +231）；architecture/blocking_rest/dependency/init_residue PASS。
- 全量回归（_r260_full_regression.txt）：2 failed / 9685 passed / 1 skipped / 963.39s；2 红均为既有环境问题（r85 既有；test_223 Py3.12.4 -X utf-8 生效），与 r260 无关。

六、今日计划
- 待确认：是否重启装载 r260（分析字段透传 + 策略消费；策略禁用下仅新增输出字段）。
- 自主闭环：range_quality 与真实区间收益回放校准；profit_lock 保本早退 B3；`get_fills None` 告警；历史 pending_fill 清理。


七、r260 重启装载与观察（用户确认后执行，02:20–02:22）
- 停机：stop.py 优雅退出（在途单普查 0 笔，6 进程退出，launcher 壳 [7368,28480] 清理）；独立复核相关 python=0、8080 无 LISTENING。
- 启动：WMI Win32_Process.Create 脱离会话启动 start.py；startup phase=running、main_ready/dashboard_ready=true、elapsed=10s、launcher_pid=16108。
- 指纹：boot commit=4c82737（含 r260 73af820）、pid=24272；boot 时 tree_clean=false dirty_count=1 仅 docs/ops/_r260_full_regression.txt 行尾差异（dirty_py=[]、config_dirty=[]），启动后已还原，工作树干净。
- 健康实测（02:21:53）：status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、kill_switch_enabled=false、risk_state_fresh=true、risk_state_age=6.51s、heartbeat_age=7s、watchdog_phase=running；heartbeat pid=24272。
- 日志观察（02:20:24 起约 2 分钟）：Traceback=0；ERROR/CRITICAL 均为已知噪音/外部风险：boot 脏树指纹告警（docs 行尾，已清理）、#486 启动权益种子守卫、手动白名单 BTC-USDT-SWAP 跳过与 r179 所有权冲突告警（仅告警不自动处置）、#129 豁免无持仓放开 12 symbol。无新代码错误。
- 待观察：regime 输出是否带 range_quality/range_metrics（oscillation_harvest 仍禁用，仅新增字段）；首笔订单 LATENCY（r259）；r257/r258 恢复腿 exit_reason。


八、r261 启用震荡策略（02:30–03:00）
- 变更：config.yaml strategies.oscillation_harvest.enabled: false → true；首轮全量回归暴露小账户门禁红灯（	est_small_account_growth_gate::test_enabled_strategies_respect_micro_size：oscillation_harvest 声明杠杆 3 > 21U 阶段硬边界 2），已将 leverage: 3 → 2 对齐门禁（实际有效杠杆由 tier 配置 ≤2 决定），未放行例外。
- 生效参数：1H、lookback 96、min_range_quality=0.45（r260）、exit_range_quality=0.25（r260）、min_signal_quality=0.5、min_regime_confidence=0.4、min_band_touch_count=2、bollinger 双确认、adaptive=true、leverage=2、max_concurrent=2、capital_allocation=0.15、SL 2%/TP 4%、cooldown 300s、loop 60s。
- 启用后 enabled 策略：grid、trend、ema_trend、donchian_breakout、oscillation_harvest、funding_rate_enhancer、volatility_breakout_filter；sniper、bollinger_mean_reversion 仍禁用。
- 校验：yaml 解析通过；定向 19 passed（小账户门禁 7 + r260 9 + oscillation 3）；complexity/architecture/blocking_rest PASS（无 Python 改动）；全量回归首轮 3 failed/9684 passed（1 新红已修），复跑 2 failed/9685 passed/1 skipped/963.59s（2 红均为既有环境问题 r85/test_223）。
- 装载：运行中引擎不热加载新增策略，需重启生效（待用户确认）；重启前实盘零变化。回滚预案：恢复 enabled: false 并重启。
- 风险提示：该策略历史仅 7 笔样本（+0.27，胜率 28.6%）；启用后由 r260 区间质量门槛 + 既有质量/冷却约束把关，重启后观察 low_range_quality 拦截占比、首笔成交 exit_reason、AGI range_bound 进攻是否切换至 oscillation_harvest。


九、r261 重启装载与 P1 告警：OKX 私有 API 出口 IP 白名单失配（08:14–08:18）
- 停机：stop.py 优雅退出（在途单普查 0 笔，6 进程退出，launcher 壳 [16108,23096] 清理，8080 释放）；WMI 启动 start.py，startup phase=running、main_ready/dashboard_ready=true、elapsed=10s、launcher_pid=18464。
- 指纹：boot commit=12a6f66（含 r261 配置启用 + r260），pid=20884；boot 时 tree_clean=false dirty_count=1 仅 docs/ops/_r261_full_regression.txt 行尾差异（dirty_py=[]、config_dirty=[]），已还原。
- 策略装载：日志确认 oscillation_harvest 加载成功（129.6ms，#5，状态持久化 redis=True，标的 BTC/ETH/XRP/ARB 四个，bar=1H，enabled=True）；发现既有提示「Circular dependency among {trend, arbitrage, oscillation_harvest}」但拓扑加载完成。
- **P1 故障**：启动后所有 OKX 私有接口返回 HTTP 401 / OKX code 50110「Your IP 118.166.46.77 is not included in your API key's IP whitelist」。日志：[OKX-50110] 出口 118.166.46.77 不在密钥指纹 3efdd6ec 的白名单内，7 把密钥在出口 118.166.46.77 上全部无可用白名单。代理仍为 http://127.0.0.1:7897，但代理出口 IP 已变为 118.166.46.77（02:22 上次装载时可用，之后变更）；curl 经代理复核出口 IP 确为 118.166.46.77；本机无 Clash 控制 API（9090 不可达）。
- 影响：account/positions/trade-fee 全部 401 → Global risk equity baseline unavailable; trading is fail-closed → health=degraded、trading_paused=true（pause_source=global，reason=Equity baseline unavailable）、trading_ready=false、kill_switch=false；持仓同步连续失败（streak 14/3，保留本地快照）。无新下单、无在途单，资金无新增风险敞口。
- 自愈路径限制：#354 规定权益基准恢复后暂停不自动解除（sticky self-lock），需运营者显式 global_resume；引擎当前保持运行并周期重试（08:17:12 仍报 Cannot initialize global risk）。
- 处置建议（需用户操作其一）：A. 在 OKX 官网把 118.166.46.77 加入 7 把 API Key 的 IP 白名单；B. 把本地代理（127.0.0.1:7897）切回上次可用出口 IP 节点；恢复后执行 global_resume 并复核 health=ok/ready=true。未改密钥/白名单/代理配置、未 push。


十、P1 恢复闭环（09:00–09:06，用户指示「继续」后自动收敛）
- 出口 IP 复核：代理（127.0.0.1:7897）出口由 118.166.46.77 经 18.183.235.133/54.248.9.69 轮换后稳定为 67.159.52.89；连续 6 次采样一致；scripts/check_ip.py 只读探测私有 API /api/v5/account/balance 返回 code=0（账户权益 253.08 USDT）⇒ 当前出口在白名单内。
- 熔断自愈：09:03:11 [OKX-50110] 私网签名通道恢复（/api/v5/account/positions）：清零全拒熔断状态；09:04:07 Global risk equity baseline initialized（Initial equity 253.28，Startup drawdown 72.15%≥tier2 → effective peak 重置为 253.28）；09:03:38 持仓同步恢复（margin=2.82, PnL=-0.03, net_exposure=0.06）；P18 daily_start_equity 修正 21.00→253.28。
- 解除暂停：09:04:29 经 dashboard /api/intervention/global_resume 下发（令牌取自 .env 未打印）→ [告警闭环] global_resume 生效(applied:equity_self_lock)，恢复交易。
- 恢复后实测（09:05:12）：status=ok、trading_engine=healthy、trading_paused=false、trading_ready=true、pause_source=none、kill_switch=false、risk_state_fresh=true；risk_status：current_equity=253.28、effective_peak=253.28、drawdown≈0、daily_pnl=0、is_paused=False。
- 策略活动：oscillation_harvest 已进入监控循环，4 标的过滤日志：BTC/ETH/XRP higher_tf_trending、ARB 
ange_untested（无信号属正常过滤）；日志 Traceback=0，错误为已知噪音（单次 TimeoutError、#129 豁免告警）。
- 未改密钥/白名单/代理配置/阈值/参数/DB，未 push。


十一、r261 观察期数据（重启后 08:14–09:09，用户指定观察项）
- 装载确认：boot 12a6f66（r261 enabled=true + leverage=2，含 r260），pid=20884，health 09:09:22 ok/ready=true/paused=false/kill_switch=false；出口 IP 稳定 67.159.52.89。
- 策略加载与监控循环：oscillation_harvest 加载成功（129.6ms、#5、redis 状态持久化、标的 BTC/ETH/XRP/ARB、1H、enabled=True）；启动以来策略日志 622 行，4 标的按 60s 循环评估。
- 过滤分布（08:14:50–09:09）：higher_tf_trending 144、
ange_untested 48、low_range_quality 0、oscillation_harvest_entry 0。说明：higher_tf_trending 在 _check_signals 中先于 _evaluate 执行，BTC/ETH/XRP 被高周期趋势过滤未进入区间质量门；ARB 通过 range_quality≥0.45 门后因边界触及不足返回 
ange_untested。
- 首笔成交 exit_reason：暂无 oscillation_harvest 成交（trade_records 查询 0 条），exit_reason 待首笔触发后观察；当前唯一 open 持仓为 XRP grid 空单（02:27 开，margin≈2.85、leverage=2）。
- AGI range_bound 进攻切换：09:06:47 AGI 周期 regime=trend_bullish、equity=253.28（已修正）、allocation plan 3 策略（ema_trend/grid/trend），未触发 range_bound 进攻，故尚未切换至 oscillation_harvest；待全局 regime 转为 range_bound 后观察 AGI 是否选中 oscillation_harvest 及其资金分配。


十二、r262 震荡市深化：AGI 策略活动感知 / 震荡过滤自适应 / 冷启动进攻 / 策略选择（09:10–09:45）
- 提交 36d3b80（14 文件，+1041/-23）：新增 `_range_strategy.py`（268 行）与 `_oscillation_filter_adaptive.py`（93 行）；AGI 感知新增 `strategy_activity`（策略活动快照 + 震荡策略排序选择），决策写入 `range_bound_selection` 并补理由；震荡市进攻支持冷启动补位（enabled + 评估样本≥10 + 区间质量≥0.5 + score≥0.45，不挤占真实健康候选，boost 按 0.5 缩放）；震荡策略按近期评估过滤窗口自适应触及验证参数（range_untested 占优 → min_touch 2→1、邻近度 ×1.5 封顶 0.004；不放松趋势过滤/质量阈值/区间质量门槛）。
- 配置：config.yaml `offensive_allocation` 新增 4 个冷启动键（enabled=true、scale=0.5、min_range_quality=0.5、min_evaluations=10）；oscillation_harvest 仍 enabled=true/leverage=2。
- 验证：新增 22 例全过；定向 650 passed（r262 22 + oscillation 3 + r260 9 + orchestrator 616）；complexity PASS（611 文件/281068 LOC，基线显式刷新 +492）、architecture/blocking_rest/dependency/init_residue PASS；全量回归 8 failed / 9701 passed / 1 skipped / 577.01s（6 红＝回归期间台账引用未入库证据的临时态，文档入库后复跑 test_r49 转绿；2 红＝既有环境问题 test_223/test_r85）；新增 22 例全过。
- 边界：未改风控/趋势过滤/质量阈值/杠杆/密钥/DB；未重启（须用户确认）；未 push。待观察：`strategy_activity` 字段、`adaptive_filter.mode` 是否切 relax_touch 及首笔 entry、range_bound 冷启动进攻补位、首笔 exit_reason。


十三、r262 重启装载与观察期验证（09:39–09:47）
- 重启前：09:39:38 health=ok/ready=true/paused=false/kill_switch=false，出口 IP 67.159.52.89（白名单 code=0，权益 253.06U），工作树干净（HEAD 0988ca4）。
- 停栈：stop.py 停栈前在途单 0 笔，通知 6 进程全部退出，清理 app.lock/heartbeat/startup_status，8080 释放；独立复核相关 python=0、8080 无 LISTENING。
- 启动：WMI Win32_Process.Create 启动 start.py（ReturnValue=0，launcher_pid=29268）；startup phase=running、main_ready/dashboard_ready=true、elapsed=10s。
- 指纹与健康：boot commit=0988ca4、pid=24736、tree_clean=true、dirty_count=0；heartbeat pid=24736/status=running。health（09:41:54）status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、pause_source=none、kill_switch_enabled=false、risk_state_fresh=true/fresh（启动后约 90s 内为 pre_boot_snapshot 保护，09:41:45 新进程写出首份 risk_gate_status 后转 fresh）、risk_state_age≈8s、watchdog_phase=running。
- 日志：Traceback=0、无 OKX 401/50110；ERROR/CRITICAL 均为已知噪音（#486 启动权益种子守卫 1 条、#129 豁免无持仓 13 symbol、order_executor leverage degraded 非阻塞 1 条、ML sklearn 告警）。oscillation_harvest 加载成功（81.8ms/#5/redis=True/4 标的/1H/enabled=True），prelaunch_allow 通过；过滤日志 higher_tf_trending（BTC/ETH/XRP）、not_range_bound（ARB）。
- r262 实盘验证（AGI 周期 09:45:52，cycle=6962，status=ok，errors=[]）：`perception.strategy_activity` 已生成（oscillation_harvest：enabled=true、filter_total=20={higher_tf_trending:15, not_range_bound:5}、evaluation_samples=0、range_quality_avg=null、adaptive_filter.samples=0、in_contribution=false）；`range_bound.selected=oscillation_harvest`（score=0.40、冷启动=是、评估样本=0）；`decision.range_bound_selection` 已携带；当前 regime=trend_bullish 按设计不追加震荡理由；allocation plan 3 策略无异常。冷启动进攻待 regime 转 range_bound 触发；过滤自适应窗口从 0 累积，待 range_untested 样本≥20 且占比≥0.6 观察 relax_touch。
- 边界：未改密钥/白名单/代理/风控/阈值/杠杆/DB；未 push。证据见 `docs/ops/_r262_restart_load.out`。


十四、r263 AGI 统筹能力深化：全策略覆盖 / 跨闭环联动 / 待确认队列统筹（09:50–10:10）
- 提交 fe1d779（12 文件，+747/-12）：新增 `_coordination.py`（255 行，只读、fail-closed、JSON-safe）与测试 12 例（372 行）。
- 感知新增 `perception.orchestration_view`：启用策略全集（runtime deployable，空集合权威 fail-closed）、贡献策略、`enabled_without_contribution` 覆盖缺口（实盘 donchian_breakout/oscillation_harvest）、持仓策略、震荡选择、顶层联动状态（funding_rebalance_needed/optimization_pause_advised/health_grade）、受限执行通道待确认队列（count/by_type/oldest_age_seconds/stale；实测 2 条 2026-10-16 积压约 71 天）。
- 诊断新增只读统筹告警：`top_level_funding_rebalance`(info)、`top_level_optimization_pause`(warning)、`pending_actions_stale`(warning，最久等待≥3600s)、`enabled_strategy_unallocated`(info，启用策略无 24h 贡献)，可由 `coordination.*_enabled` 关闭；不改动作生成。
- 决策新增 `decision.coordination`（enabled/planned/unallocated、allocation_coverage、open_position_strategies、range_bound_selected、top_level_linkage、pending_actions、advisories）并追加统筹理由（未纳入计划策略仅观测/冷启动态不自动增配）。
- 接线：`_perception`/`_diagnosis`/`_decision_core` 钩子；`_orchestrator` 新增 `set_top_level_linkage_provider`/`set_pending_actions_provider`；`_config_init` 读取 `agi_orchestrator.coordination` 三项（config.yaml 已增块）；scheduler 注入 TopLevelAGI `get_linkage_state()` 与受限通道 `get_pending_summary()`（新增只读方法，兼容 naive/tz-aware 时间戳）。
- 验证：定向 720 passed（r263 12 + orchestrator 616 + r262 22 + channel 49 + top_level_agi 21）；complexity PASS（612 文件/281426 LOC，基线显式刷新 +1 文件 +358 LOC）；architecture/blocking_rest/dependency/init_residue PASS；全量回归 8 failed / 9713 passed / 1 skipped / 475.90s（6 红＝回归期间台账引用未入库证据的临时态，文档入库后复跑 test_r49 转绿；2 红＝既有环境问题 test_223/test_r85）；新增 12 例全过。
- 边界：只读统筹，未改风控/分配权重/执行动作/密钥/DB；未重启（须用户确认）；未 push。待观察：orchestration_view 与 decision.coordination 实盘输出、2 条历史 pending 积压告警、enabled_strategy_unallocated 覆盖缺口提示、TopLevelAGI 联动回流。


十五、r263 重启装载与观察期验证（10:24–10:32）
- 重启前：10:24:41 health=ok/ready=true/paused=false/kill_switch=false，出口 IP 67.159.52.89（白名单 code=0，权益 253.03U），工作树干净（HEAD 8a0c199）。
- 停栈：stop.py 停栈前在途单 0 笔，通知 6 进程全部退出，清理 app.lock/heartbeat/startup_status，8080 释放；独立复核相关 python=0、8080 无 LISTENING。
- 启动：WMI Win32_Process.Create 启动 start.py（ReturnValue=0，launcher_pid=18696）；startup phase=running、main_ready/dashboard_ready=true、elapsed=10s。
- 指纹与健康：boot commit=8a0c199、pid=30336、tree_clean=true、dirty_count=0；heartbeat pid=30336/status=running。health（10:27:32）status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、pause_source=none、kill_switch_enabled=false、risk_state_fresh=true/fresh（启动初期 pre_boot_snapshot 保护约 130s，10:27:25 新进程写出首份 risk_gate_status 后转 fresh）、risk_state_age≈7.5s、watchdog_phase=running；10:31:28 复测 heartbeat_age=0s、risk_state_age=0.33s。
- 日志：Traceback=0、无 OKX 401/50110；ERROR/CRITICAL 均为已知噪音（#486 启动权益种子守卫 1 条、#129 豁免无持仓 13 symbol、ML sklearn 告警）。oscillation_harvest 加载成功（98.2ms/#5/redis=True/4 标的/1H/enabled=True），prelaunch_allow 通过并 RUNNING；过滤日志 higher_tf_trending（BTC/ETH/XRP）、range_untested（ARB 持续评估阶段过滤，自适应窗口开始累积）。
- r263 实盘验证（AGI 周期 10:30:59，cycle=6970，status=ok，errors=[]）：`perception.orchestration_view` enabled_available=true、enabled=[donchian_breakout, ema_trend, grid, oscillation_harvest, trend]、contribution=[ema_trend, grid, trend]、enabled_without_contribution=[donchian_breakout, oscillation_harvest]、open_position=[ema_trend]、range_bound_selected=oscillation_harvest、top_level_linkage={available:true, flags false, health_grade:N/A, last_update:10:30:59.728185}、pending_actions={available:true, count:2, by_type:{reallocate:2}, oldest_age_seconds:6144748.7, stale:true}；`decision.coordination` planned=[ema_trend, grid, trend]、unallocated=[donchian_breakout, oscillation_harvest]、allocation_coverage=0.6、advisories=[pending_actions_stale]；rationale 含 2 条统筹理由；诊断新增 `pending_actions_stale`（2 条最久 1706.9h）与 `enabled_strategy_unallocated`（donchian_breakout/oscillation_harvest），top_level_* 未触发（联动标记 false）。r262 能力同步：oscillation_harvest evaluation_samples=5、range_quality_avg=0.7739、adaptive_filter.samples=5/neutral、range_bound score=0.61 冷启动=是。
- 边界：未改密钥/白名单/代理/风控/分配权重/执行动作/DB；未 push。证据见 `docs/ops/_r263_restart_load.out`。

十六、r264 策略生命周期审计哈希链「被篡改」误报闭环（10:30–10:53）
- 现象：看板「策略生命周期审计 · 哈希链」徽标显示「被篡改」（`/api/strategy_audit/status` 的 `integrity.valid=false`）。
- 取证（只读）：`data/strategy_manager/audit.jsonl` 共 9258 行；**全部条目内容自哈希自洽（hash_mismatch=0，无字段被篡改）**，但哈希链断裂 77 处（`hash_prev` 与上一条 `hash_current` 不匹配）、重复 event_id 174 个（涉及 348 行）；77 处断裂**全部**紧跟在 `strategy=trend`、`reason=胜率极低 0.0% (50笔, 总PnL=-50.00)` / `累计亏损 -50.00 USDT, 胜率 0.0%, 50 笔交易 — 负期望策略永久退出` 的 pause+exit 行之后；该签名行共 2342 条（1171 对，占 25.3%），最早 2026-09-13，最近 2026-12-26 10:04:17（对应 r262/r263 全量回归时段）。
- 根因：`tests/unit/test_adaptive_learning.py::TestIntelligentAgentExitUpdates` 用 50 笔 -1U 的 trend 成交触发 `learn_from_history`；`StrategyAuditLogger` 缺省路径为 CWD 相对的 `data/strategy_manager/audit.jsonl`（不经 `data_dir`、测试未隔离），测试进程把 fixture 审计行插入实盘账本；实盘引擎进程仍持有内存链尾（未重载），随后追加时从旧链尾续链 ⇒ 重复 event_id + 链分叉（顺序重启可无缝续链，只有交错写主才会分叉）。与 r73 探针「写主=测试会话」结论一致。
- 修复（提交 688349c，生产文件净增 0 行）：`kernel/strategy_audit.py` 缺省路径支持 `OKQ_STRATEGY_AUDIT_LOG` 环境变量覆盖；`verify()` 补齐链首条自哈希校验（原先从索引 1 起跳）；`tests/conftest.py` 新增会话级 autouse fixture `_strategy_audit_log_redirect`，把测试进程缺省审计路径改指 `%TEMP%/okq_test_strategy_audit_<pid>/audit.jsonl` 并重置单例；`tests/unit/test_live_ledger_isolation.py` 新增 3 例（默认路径隔离、链首条篡改检出、conftest 门禁自检）。
- 验证：py_compile 通过；complexity_freeze PASS（612 文件 / 281426 LOC，与基线一致、未刷新）；architecture_metrics PASS（包 21 / 环 1）；定向 50 passed；全量回归 **2 failed / 9722 passed / 1 skipped / 903.37s**，2F 与基线同源（r71 py-mutation-guard UTF-8、r85 killswitch 多 `qbot/live_runner`）；回归期间实盘 audit.jsonl 行数保持 9258 不变（隔离生效）。证据见 `docs/ops/_r264_full_regression.txt`。
- 实盘链修复（用户确认后执行）：备份 `backups/audit_jsonl_before_r264_20261226_104759.jsonl`（13504621 B，SHA256 049A232E…）；`stop.py` 停栈（在途单 0 笔、6 进程退出、8080 释放、独立复核 zero）；运行 `scripts/archive/_rebuild_audit_chain.py` 重建（脚本另留 `data/strategy_manager/audit.jsonl.bak`）：9258 行全量保留、业务内容字段 0 变更，仅重编 event_id 为 `strat_audit_000001..009258` 并重算 `hash_prev/hash_current`，校验 bad_entries=0、dup_event_ids=0、chain_continuous=True。
- 重启装载与观察：WMI 启动 `start.py`（launcher_pid=16692），startup READY elapsed=11s；boot commit=688349c、pid=29092；health（10:51:10）status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、kill_switch_enabled=false、risk_state_fresh=true（pre_boot_snapshot 约 130s 后转 fresh）；日志 Traceback=0，ERROR/CRITICAL 均为已知噪音（#368 脏树、#486 权益种子、#129 无持仓豁免、#174 量纲门禁）；重启后新审计行 `strat_audit_009259..009263` 续链成功，`verify()` 返回 valid=True / total_entries=9263 / broken_at=None / invalid_entries=[]。
- 遗留说明：历史 2342 条测试 fixture 行按审计不可删原则保留在账本内（已重链为合法历史），看板 pause/exit 统计仍含该批行；如运营者要求可另做一次性隔离归档（需再停栈重建）。重启时工作区存在并发产生的未提交 r265 有限套利改动（`strategies/arbitrage/*`、`config.yaml`，`arbitrage.enabled=false` 未启用，语法编译通过），boot_fingerprint 记为 dirty=6；未改密钥/白名单/代理/风控/分配权重/执行动作/DB；未 push。


十七、r265 有限套利深化：净收益门槛 / 名义与并发上限 / 有限槽位排序（10:40–11:08）
- 提交 2c8c8d6（10 文件，+823/-31）：新增 `strategies/arbitrage/_limited.py`（纯函数、JSON-safe、fail-closed）与 `_limited_mixin.py`（LimitedArbitrageMixin），`ArbitrageStrategy` 继承该 mixin；config.yaml 增 5 项（max_symbol_notional_pct 0.25、max_total_notional_pct 0.60、limited_slippage_pct 0.0005、limited_basis_convergence_ratio 0.7、limited_min_notional 5.0），arbitrage 仍 `enabled=false`。
- 净收益门槛：`estimate_funding_net` 按有限持有期结算次数（max_hold_hours/8h，上限 2 期）+ 同向预测 0.5 期 bonus − 往返手续费（taker_fee×4）− 双边滑点（slippage×2），要求 net>0 且 net_pct≥min_net_profit_pct（原先未消费该配置）；`estimate_basis_net` 按收敛折价（默认 0.7）扣同样成本，基差套利首次具备净收益/成本校验（原先只算毛利）。
- 有限预算：单标的 cap=总权益×0.25、总 cap=总权益×0.60、剩余额度扣减当前 open 名义（quantity×entry_price）、并发槽位 max_concurrent、最小名义 5U；拦截原因 invalid_capital / max_concurrent / total_notional_cap / symbol_notional_cap / below_min_notional，信号层在请求 ticker 前先拦截并记 filter_stats。
- 有限槽位排序：`_check_funding_rates` 先收集候选并过滤低净收益（记 net_earnings_insufficient），`rank_limited_candidates` 按 net_pct 降序→机会分降序→标的升序，在 `target_slots=max_concurrent-open` 内择优开仓，不再按标的下标先到先得。
- 可观测性：`get_health` 新增 `limited_arbitrage` 快照（当前名义/总cap/单标的cap/剩余/利用率/并发/门槛/滑点/收敛比例）；`update_config` 支持 5 项热更新。
- 验证：新增 `tests/unit/test_r265_limited_arbitrage.py` 17 例，套利单测合计 80 passed（63+17）；complexity PASS（614 文件 / 281819 LOC，基线显式刷新 +2 文件 +393 LOC，[C] 超长函数告警经 mixin 抽离消除）；architecture/blocking_rest/dependency/init_residue PASS；全量回归 3 failed / 9738 passed / 1 skipped / 801.69s（test_338 为实盘并发写 data 干扰，单独复跑通过；test_223/test_r85 既有环境红；新增 17 例全过）。
- 边界：只改 arbitrage 策略内部约束，策略仍 disabled（不新增实盘敞口）；未改风控/杠杆/密钥/DB；未重启（须用户确认）；未 push。证据见 `docs/ops/_r265_limited_arbitrage.out` 与 `docs/ops/_r265_full_regression.txt`。


十八、SQLAlchemy 弃用警告修复（11:03）
- 提交 7f779e2（data/sqlite_storage.py + 基线，+8/-5）：`declarative_base` 改从 `sqlalchemy.orm` 导入消除 `MovedIn20Warning`；显式 `sqlite3.register_adapter(datetime, lambda val: val.isoformat(" "))` 消除 Python 3.12 默认 datetime 适配器弃用警告（格式与旧默认一致）。
- 验证：`python -W error::DeprecationWarning -c "import data.sqlite_storage"` 通过；`test_storage_sharding.py` 10 passed、`test_arbitrage_strategy.py` 63 passed，警告中无 SQLAlchemy/sqlite 弃用项（仅剩实盘运行 state-guard RuntimeWarning）；complexity 基线刷新为 614 文件 / 281822 LOC 并 PASS。


十九、test_223 与 test_r85 两条既有红修复（11:10–11:25）
- test_223 根因：宿主环境 PYTHONUTF8=1 / PYTHONIOENCODING=utf-8，子进程传拼错 `-X utf-8` 仍处 UTF-8 模式（utf8_mode=1），守卫按契约返回 0 而非 5，反证被环境掩盖。修复：子进程 env 隔离（剔除 PYTHONUTF8/PYTHONIOENCODING 并显式 PYTHONUTF8=0），bad 用例返回 5、good 用例 `-X utf8` 返回 0 且输出 STAMP；守卫判据未改。
- test_r85 根因：①文件级谓词把 `qbot/live_runner.py` 误归写侧（其 `_disk_gate` 以 `read_json_opt(self.data_dir / "kill_switch_state.json")` 只读 L0，atomic_write_json 仅写 qbot 自有 journal/heartbeat/halt）；②写侧修复后暴露 readers 集合漂移（未登记只读站点 `dashboard/trading_health_view.py`、`qbot/live_exec.py`）。修复：豁免 AST 谓词扩展支持 `_read_live_json`/`read_json_opt` 及 Name/Attribute 调用与路径拼接参数；`registered_readonly` 登记 `qbot/live_runner.py`；readers 期望集合显式登记两处只读站点；写侧封闭集仍仅 `core/kill_switch.py`。
- 验证：两测试文件合计 **36 passed**（r71 23 + r85 13，31.05s）；complexity/architecture/blocking_rest/dependency/init_residue 全部 PASS（生产 LOC 不变）；提交 e1d08fd（2 测试文件，+42/-12）；未改生产代码/风控/密钥/DB，未重启，未 push。证据见 `docs/ops/_r265_test_223_r85_fix.out`。


二十、最近两天自动交易账单分析（11:58，只读）
- 窗口：近48小时 12-24 11:56 ~ 12-26 11:54（另附 12-24 00:00 起三日与按日）；数据源 OKX `/api/v5/account/bills`（152 条）、`/api/v5/asset/bills`（无充提）、本地 trading.db/orders.db 只读。
- 总览：近48h 账单净额 **+11.4312 USDT**（交易 +11.4332、资金费 -0.0020；type=6/162 保证金划转 -180.68 为内部零和）；权益 241.48 → 253.19（+11.71，+4.85%）；12-24 00:00 起三日累计 +22.88（含 12-24 08:43 GPRO 外部交易 +11.50）。
- 自动策略：84 fills，gross -0.4001 / fee -0.1850 / **net -0.5851**；本地 trades 27 笔已平仓胜率 14/27=51.9%，pnl_usdt -0.5414（不含开仓费 0.0437，对账一致）。按模块：ema_trend -0.5298、trend -0.1272、grid -0.0088、profit_lock +0.0806、oscillation_harvest 0 fills。按标的（近48h）：BTC -0.3920、ARB -0.0929、ETH -0.0654、XRP -0.0315、SUI -0.0033；三日累计另含 12-24 00:32 XRP -0.0547（三日 XRP -0.0862，合计 -0.6398）。
- 外部/人工（引擎外同一账户）：近48h **+13.4962**（WET +6.4711、BTC +3.2048、INIT +1.7478、XRP +1.3675、CRML +0.7050；CRML 为本地 sync 对账 192 手）；三日另含 GPRO +11.5007。外部大单（BTC 4.32/5.8/5.96 合约、INIT 243 手、XRP 14.84 合约、WET 多笔）均不在本地 trades/orders。
- 风控处置：12-25 15:31 外部 XRP 大仓被 global_risk 平 11.16 合约，net **-1.4778**（excluded_external，r203 证据）；剩余 3.68 合约外部 15:51 平仓 +1.3675。
- 异常：12-24 四次 L0 自动上锁（risk_margin UNKNOWN，代理/API 不可达）合计约 1h13m；12-25 15:36→16:54 L0 上锁约 1h18m（risk_correlation=1.0 单标的误触发，16:54 r204 修复后解除）；框架外持仓告警 2 次（CRML 192、BTC 0.04）；近48h 本地订单 98 笔（filled 49 / rejected 46 / orphan cancelled 3），拒单率 46.9%（trend 37、ema_trend 8、profit_lock 1）。
- 当前：权益 253.19、可用 250.56、占用 2.61；持仓 SUI grid 多单 9 手（0.5826，浮盈约 -0.009）；kill_switch=false、is_paused=false。
- 建议：复核 ema_trend 信号与最小盈利门槛（自动最大亏损源）、明确外部交易归属并隔离其对风控指标干扰、排查 46 笔拒单与代理 UNKNOWN 上锁、坚持自动/手动账单隔离归因。未改代码/配置/密钥/DB，未重启，未 push。证据见 `docs/ops/_r265_bill_analysis_20261226.out`。


二十一、ema_trend 信号过滤与最小盈利门槛收紧（r266，13:20–13:55）
- 排查：近48h 账单 ema_trend 30 fills 净 **-0.529782**（gross -0.427370 / fee -0.102412），占自动策略亏损 90.5%；近30天 39 笔中 BTC/ETH 多单净 -0.589/-0.044，空单 +0.410/+0.393；stop_loss 7 笔 -1.081，take_profit 5 笔 +0.766。根因：①`evaluate_ema_trend` 只要 EMA 快线>慢线即出信号（confidence 固定 0.75/0.85），无 ADX/DI、无 EMA 分离度、无新鲜交叉要求，止损后 60s 即同向追单；②`_profit_covers_fees` 仅要求毛利 >1.5×往返费（≈0.15%），未扣滑点、未校验净收益率与盈亏比，Agent 层 2% 固定目标门也恒通过。
- 改动（只收紧入场）：新增 `strategies/_ema_trend_filter.py`（`ema_signal_filter`：新鲜交叉/EMA 分离度/ADX≥22+DI 方向对齐，ADX 不足 fail-open；`ema_profit_gate`：按实际 TP/SL 扣 2×(taker 0.05%+滑点 0.05%) 后要求净收益≥0.4%、毛利≥3×成本、盈亏比≥1.25）；`strategies/ema_trend_strategy.py` 接入两门并记录 `filter_stats`/`ema_trend_filter_total` 指标、`get_health().ema_filter` 暴露参数；`config.yaml` 新增 9 项（require_fresh_cross=true、min_adx=22、min_ema_spread_pct=0.0015、min_net_profit_pct=0.004、min_fee_coverage=3.0、slippage_pct=0.0005、min_reward_risk=1.25、adx_period=14、require_di_alignment=true）。杠杆1/仓位3U/止损2%/TP2.8×ATR/质量门0.55 均未变。
- 验证：新增 `tests/unit/test_r266_ema_trend_filters.py` 12 例，定向 73 passed；complexity PASS（615 文件/282082 LOC，基线显式刷新 +1 文件 +260 LOC）、architecture/blocking_rest/dependency/init_residue PASS；load_config + EmaTrendStrategy 初始化确认 9 项生效；提交 9ec5c3f；全量回归 **9753 passed, 1 skipped, 0 failed in 482.70s**（含新增 12 例，0 红，证据 `docs/ops/_r266_full_regression.txt`）。
- 边界：未改风控/杠杆/仓位/密钥/DB，未重启（须确认），未 push；重启后观察 filter_stats 分布、成交频率与首笔净盈亏。证据见 `docs/ops/_r266_ema_trend_filter.out`。


二十二、r266 重启装载（14:27–14:31，用户确认后执行）
- 停栈：`stop.py` 停栈前在途单 0 笔，6 个进程全部优雅退出，清理 app.lock/heartbeat/startup_status，8080 释放；独立复核项目 python=0、无 LISTENING。
- 启动：WMI `Win32_Process.Create` 启动 start.py（ReturnValue=0，launcher_pid=13268）；startup phase=running、main_ready=true、dashboard_ready=true、elapsed=11s；boot commit=c237d5d、pid=15512、tree_clean=true、dirty_count=0。
- 健康：启动初期约 90s 按 r236 保护显示 degraded/ready=false（risk_gate 旧快照），14:29:33 新进程写出首份 risk_gate_status 后转 fresh；14:30:04 实测 HTTP 200：status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、kill_switch_enabled=false、risk_state_fresh=true(age=7.09s)、watchdog_phase=running、heartbeat_age=5s；heartbeat pid=15512、uptime=130.2s、status=running。
- 日志（14:27:00 起 1565 行）：Traceback=0、OKX 401/50110=0；ERROR/CRITICAL 15 条均已知噪音（#129 豁免 13+汇总 1、#486 启动权益种子守卫 1）。r266 实盘生效：ema_trend 14:28:35 BTC、14:28:39 ETH、14:29:53 BTC、14:29:56 ETH 均记录 `r266 信号过滤拒绝: no_fresh_cross`；无新开仓（现有 1 个 SUI 旧仓由对账保留）。
- 边界：未改密钥/白名单/代理/风控阈值/杠杆/DB，未 push；证据见 `docs/ops/_r266_restart_load.out`。


二十三、r267 交易策略自适应转换深化（15:30–16:05）
- 短板（6 类）：①P32 `_strategy_weights/_strategy_active` 初始词表与 `_select_regime_target_weights` 仅覆盖 grid/trend/scalping/arbitrage，新策略 ema_trend/oscillation_harvest/donchian_breakout 无目标权重/激活位，`_rebuild_strategy_active_global` 硬编码 4 键；②MarketRegimeEngine `get_position_adjustment()` 无新策略键，回退 overall；③AdaptiveController `_calculate_regime_scores` 只 tilt 旧策略；④CapitalAdaptiveAllocator `_enabled_strategies` 只遍历 strategy_priority（缺 oscillation_harvest/donchian_breakout），AUTO 聚焦永不选中且无 regime 感知排序；⑤`_check_per_symbol_active` 仅子串判定 grid/trend，`_apply_emergency_recovery` 未关闭新策略，`_check_regime_compatibility` 未覆盖 oscillation_harvest（强趋势/高波动放行）与 donchian_breakout（区间/低波动放行、UNKNOWN 未 fail-closed）；⑥#405 `_apply_regime_hysteresis` 缺键默认值等于比较对象，`_regime_confirmed` 无可达写点，防抖从未生效（旧测试钉死该 bug）。
- 改动：新增 `kernel/strategy_switch_matrix.py`（纯函数：canonical_regime/regime_fit/extended_position_adjustments/extended_target_weights；放 kernel 避免 services→risk 新包依赖）；`services/market_regime_engine.py` 合并新策略仓位调整（旧键不变）；`core/_agent_market.py` 仅对配置启用的新策略扩展目标权重/激活位（无 config 保持旧词表兼容）、全局权重按 union keys 平均、修复 #405 滞后播种（首次播种，变更需持续 180s 确认，emergency 立即确认并清 proposed）；`core/_agent_signal_checks.py` per-symbol 精确键判定 + emergency recovery 覆盖新策略 + oscillation/donchian regime 兼容分支（UNKNOWN fail-closed）；`risk/adaptive_controller.py` 新策略按 regime_fit 赋分；`core/capital_adaptive_allocator.py` AUTO 聚焦纳入已启用新策略并按 regime_fit 稳定排序（provider 异常 fail-safe 回退旧序）；`orchestration/scheduler/_config_builder.py` 注入 `set_focus_regime_provider(market_regime_engine.get_regime)`；`test_r89` 的 TestHysteresisDeadCode405 更新为 TestHysteresisSeeded405。
- 验证：新增 `tests/unit/test_r267_adaptive_switch_matrix.py` 13 例，定向 247 passed（r267+r89+auto_strategy_mode+market_regime_engine+adaptive_controller_regime_scores+r243+r176+r84+r183）；complexity PASS（616 文件/282356 LOC，基线显式刷新 +1 文件 +274 LOC，[B] 6 个存量文件接入增长经 --update 显式接受）；architecture PASS（包21/环1）、blocking_rest/dependency/init_residue PASS；提交 bd33abc（10 文件，+566/-36）；全量回归 **9766 passed, 1 skipped, 0 failed in 488.97s**（含新增 13 例，0 红，证据 `docs/ops/_r267_full_regression.txt`）。
- 边界：未改风控阈值/杠杆/仓位/密钥/DB/config.yaml；未重启（当前运行 pid=15512、boot c237d5d，须用户确认）；未 push。观察项：P32 新策略权重/激活位、regime adjustment 新键、聚焦策略随 regime 切换、emergency recovery 新策略关闭、`_regime_confirmed` 防抖生效。证据见 `docs/ops/_r267_adaptive_switch_matrix.out`。


二十四、r268 交易策略自适应转换深化（16:10–16:40）
- 深化短板：①AdaptiveController `_calculate_regime_scores` 在 extreme_volatility 下用 regime_fit(0.55/0.60/0.45) 覆盖引擎已收缩的 extended 得分(如 0.25)、unknown 下覆盖为 1.0，等于放松紧急风控；②紧急退出后 confirmed 仍为 emergency，需等 180s 才切回，且 emergency 分支每拍 pop 退出计时、recovery 又重设 now，60s 恢复窗口永远不到期（总延迟 180+60s 且反复重置）；③300s 冷却早退阻塞 180s 滞后观察（最长 480s 转换延迟）；④聚焦排序无置信度/陈旧门控且 get_focus TTL 60s 缓存不随 regime 变化失效；⑤extended_target_weights 缺 legacy GRID-BUZZY 的「趋势萌芽 bypass」，趋势萌芽时仍给 oscillation_harvest 高权重。
- 改动：`risk/adaptive_controller.py` 对 emergency/unknown/空跳过 regime_fit 覆盖（canonical 归一，非紧急保持倾斜）；`core/_agent_market.py` 紧急退出立即确认、普通变更仍需 180s，移除 emergency 分支的 exit_time pop（统一由 recovery 清理），置信度门控与滞后观察前移到冷却早退之前（冷却期不写权重），extended_target_weights 传入 momentum/trend_strength；`kernel/strategy_switch_matrix.py` extended_target_weights 新增可选 momentum/trend_factor，range_bound 萌芽时 ema/don 提权、osc 降权（0.14/0.05/0.06 等），默认不启用兼容旧调用；`core/capital_adaptive_allocator.py` 新增 focus_regime_min_confidence(0.5) 与 regime 变化清缓存，data_stale/低置信/unknown 不重排，get_focus 每次探测 regime 变化不等 TTL。
- 验证：新增 `tests/unit/test_r268_adaptive_switch_deepening.py` 14 例，更新 test_r267 两处目标权重断言（萌芽/平静）；定向 261 passed；complexity PASS（616 文件/282439 LOC，基线显式刷新 +83 LOC，[B] 4 个文件增长经 --update 显式接受）、architecture/blocking_rest/dependency/init_residue PASS；提交 f02142c（7 文件，+369/-33）；全量回归 **9780 passed, 1 skipped, 0 failed in 693.19s**（含新增 14 例，0 红，证据 `docs/ops/_r268_full_regression.txt`）。
- 边界：未改风控阈值/杠杆/仓位/密钥/DB/config.yaml；未重启（当前运行 pid=15512、boot c237d5d；r267+r268 待确认重启装载）；未 push。观察项：紧急退出即时切回且 60s 恢复窗口保留、冷却期滞后推进、高置信才重排聚焦、range_bound 萌芽权重、紧急态资金权重不再被抬高。证据见 `docs/ops/_r268_adaptive_switch_deepening.out`。


二十五、r267+r268 重启装载（18:50–18:56，用户确认）
- 停栈：`stop.py`（18:50:07）在途单普查 0 笔、6 进程全部退出、清理 app.lock/heartbeat/startup_status、8080 释放；独立复核项目 python.exe=0、8080 无 LISTENING。
- 启动：首次 `Start-Process -WindowStyle Hidden` 启动后进程树被 Shell 沙箱回收（仅写 phase=watchdog_start 即无残留，非代码故障）；改用 WMI `Win32_Process.Create` 启动 start.py（18:53:14，ReturnValue=0，launcher_pid=30076），`startup_status.json` phase=running、main_ready/dashboard_ready=true、elapsed=10s；boot_fingerprint commit=df93ff8、pid=25044、tree_clean=true。
- 健康：初期 risk_gate_status 为旧快照，health 按 r236 保护显示 degraded/pre_boot_snapshot（非故障）；18:56:12 新进程写出首份 risk_gate_status 后转 fresh，18:56:17 复测 HTTP 200：status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、risk_state_fresh=true(age=5.43s)、watchdog_phase=running、heartbeat_age=7s；heartbeat pid=25044、uptime=170.3s、status=running；app.lock=25044。
- 日志与新代码：重启窗口 Traceback 0；改动模块相关 ERROR/CRITICAL 0；ERROR/CRITICAL 18 条均为已知噪音（#129 manual_override_liveness 无持仓豁免 16+汇总、#486 启动权益种子守卫 1 条、risk.global_risk 账户风险检查 1 条）。新策略（oscillation_harvest/donchian_breakout/ema_trend）加载注册成功；18:53:54 起 DynamicAllocator/Allocation shift 日志含五策略权重（如 18:54:27 grid=0.4242、trend=0.1818、ema_trend=0.1511、donchian=0.1349、oscillation≈0.108）；18:54:11 P32 目标权重日志正常（BTC/XRP GRID+SCALP，ETH/ARB/SUI GRID-BUZZY 且带 trend_factor），r268 萌芽参数已随 fused 传入。
- 边界：仅重启装载，未改密钥/白名单/代理/风控阈值/杠杆/DB；未 push。当前运行引擎 pid=25044、boot commit df93ff8。观察期关注 P32 新策略权重/激活位、聚焦按 fit 重排与缓存即时失效、紧急退出即时确认+60s 恢复窗口、紧急态资金权重不再被抬高、冷却期滞后推进；继续跟踪 ema_trend filter_stats 与 oscillation_harvest 首笔成交/exit_reason。证据见 `docs/ops/_r268_restart_load.out`。


二十六、r269 自适应转换平滑与聚焦稳定（19:00–19:15）
- 短板：①P32 权重平滑只遍历 target——新策略首现直接跳到目标权重、目标归零/被过滤的键（平静 range 的 donchian、紧急下全部新策略键）瞬时消失，无淡入淡出；②`IntelligentTradingAgent.__init__` 初始词表仅 legacy 4+spot_grid，配置启用新策略在首次 per-symbol commit 前不在全局视图/fail-closed 聚合中；③聚焦排序直接消费引擎原始 regime、无 P32 同款 180s 滞后，高置信 flicker 会立即翻转焦点；④data_stale/低置信/unknown 时返回空串导致已确认 regime 被瞬时丢弃、焦点回弹默认优先序。
- 改动：`core/_agent_market.py` 平滑覆盖 target∪old（新键从 0 淡入、移除键按 alpha 淡出并在 <1e-4 清理、old 空冷启动保持目标直给），新增 `_seed_extended_strategy_vocab()`；`core/intelligent_agent.py` 在 `__init__` 同行调用该 helper（不增长 __init__ 行数，满足 complexity [C]）；`core/capital_adaptive_allocator.py` 新增 `focus_regime_hysteresis_sec`（默认 180s，0 关闭），普通 regime 变更满窗口才确认并清缓存，紧急进出立即确认，陈旧/低置信/unknown 保持已确认 regime（新鲜冷启动仍回退默认序），provider 重置同步清滞回状态；更新 test_r268 helper 显式关闭滞回，新增 test_r269 7 例。
- 验证：定向 284 passed（含 agent_system）；complexity PASS（616 文件/282500 LOC，基线显式刷新 +61 LOC，[B] capital_adaptive_allocator 836→873、_agent_market 514→538 经 --update 显式接受，[C] __init__ 保持 165 行）、architecture/blocking_rest/dependency/init_residue PASS；提交 1205a41（6 文件，+255/-13）；全量回归 **9787 passed, 1 skipped, 0 failed in 481.20s**（含新增 7 例，0 红，证据 `docs/ops/_r269_full_regression.txt`）。
- 边界：未改风控阈值/杠杆/仓位/密钥/DB/config.yaml；未重启（当前运行 pid=25044、boot commit df93ff8；r269 待确认后装载）；未 push。观察项：P32 新策略权重淡入淡出过渡（尤其 emergency 后恢复）、初始 active 视图含启用新策略且 False、聚焦随 regime 确认滞后 180s 翻转/紧急即时/陈旧数据不打回默认序。证据见 `docs/ops/_r269_adaptive_switch_smoothing.out`。


二十七、r269 重启装载（20:55–21:00，用户确认）
- 停栈：`stop.py`（20:55:50）在途单普查 0 笔、6 进程全部退出、清理 app.lock/heartbeat/startup_status、8080 释放；独立复核项目 python.exe=0、8080 无 LISTENING。
- 启动：WMI `Win32_Process.Create` 启动 start.py（20:56:10，ReturnValue=0，ProcessId=5528），`startup_status.json` phase=running、main_ready/dashboard_ready=true、elapsed=10s、dirty_tree.clean=true；boot_fingerprint commit=60c77b8、pid=20136、tree_clean=true；app.lock=20136；项目进程 6 个结构正常。
- 健康：初期 risk_gate_status 为停栈前快照，health 按 r236 保护显示 degraded/pre_boot_snapshot（非故障）；20:59:21 新进程写出首份 risk_gate_status 后转 fresh，20:59:30 复测 HTTP 200：status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、risk_state_fresh=true(age=8.82s)、watchdog_phase=running、heartbeat_age=4s；heartbeat pid=20136、uptime=190.5s、status=running。
- 日志与新代码：重启窗口 Traceback 0；改动模块相关 ERROR/CRITICAL 0；ERROR/CRITICAL 聚合 27 条均为已知噪音（#129 manual_override_liveness 26、core.okx_client 公网 WS/订阅抖动 4+2、#486 启动权益未可信/账户风险检查 2+2+2、_override_liveness published_symbols 2）。20:57:00 起 DynamicAllocator/Allocation shift 日志含五策略权重（启动首拍 ema_trend≈0.446、donchian≈0.318、oscillation≈0.237；20:57:37 grid=0.4242、trend=0.1818、ema_trend=0.1511、donchian=0.1349、oscillation≈0.108）；20:57:30 P32 目标权重日志正常（BTC/SUI GRID+SCALP，ETH/XRP GRID-BUZZY 带 momentum/trend_factor，ARB GRID mode），r268/r269 平滑路径已装载。
- 边界：仅重启装载，未改密钥/白名单/代理/风控阈值/杠杆/DB；未 push。当前运行引擎 pid=20136、boot commit 60c77b8。观察期关注 P32 新策略权重淡入淡出（尤其 emergency 后恢复）、初始 active 视图含启用新策略且 False、聚焦 regime 180s 滞回/紧急即时/陈旧数据保持已确认；继续跟踪 ema_trend filter_stats 与 oscillation_harvest 首笔成交/exit_reason。证据见 `docs/ops/_r269_restart_load.out`。


二十八、r270 量化持续亏损根因分析（21:35–21:55，只读）
- 核心结论：①账户大额回撤/亏损主因是框架外手动持仓与外部出入金污染——17 次 orphan_position、sync 6 笔净 -14.52 USDT（USELESS 10x 7 分钟 -13.59；12-25 又见框架外 BTC 0.04 多单约 1,960 USDT 名义）、历史峰值 909.5 未随提现修正导致 12-19 weekly loss 与 12-19 20:36–12-20 18:41 回撤 25% 紧急熔断约 22h（当前 effective_peak 已修正 253.1）；②自动策略 10 月 +28.97（仅 grid 红利）→11 月 -7.95→12 月 -0.44，近 5 日 trades 口径 -1.29、估算含开仓费真实净 -1.40，lifetime +20.58 全靠 10 月；③近 5 日亏损全由止损/恢复平仓贡献：hls -0.631（0/6 胜，已停用）、ema_trend -0.413（9/15 胜但 avgW 0.026 vs avgL 0.108，payoff 0.24，3 stop -0.317 + 4 authoritative_fill_recovery -0.140，15 笔全多单撞 12-24/25 回调）、trend -0.227（14/32 胜，recovered_close 15 笔 -0.133，ARB 单笔止损 -3.48%/滑点 0.46% 吞 6 胜）；④费用把弱毛利打成净亏：12 月费用前毛利约 +0.456、估算总费约 1.25→真实净约 -0.79；近 14 日 trend 费用/毛利 202%、hls 575%、ema 62%、grid 50%；⑤权益 253 但 nano 阈值 500 永远单持仓专一模式，max_position_usdt=3/max_order_usdt=6 过小，利用率 1.04%、可用 250.56 闲置；唯一 SUI grid 持仓浮亏 -0.097（止损 0.5681 已挂）占槽 10.7h，24h 467 次 single_position_limit + 110 次 strategy_not_focused，10:51 后无新开仓；⑥oscillation_harvest 0 received/2705 source_rejected、donchian_breakout 0 exchange_accepted，却分到约 24% 权重；12-25 21:00–12-26 02:22 压测门禁异常报 893.6% 回撤 critical 封锁全策略约 5h（重启后当前 blocked=False）；risk_correlation=1.0 Kill Switch 拦截 156 次、L4 24笔上限触发 984 次、SUI 黑名单被 override 放行（近5日 SUI -0.632）。
- 建议优先级：P0 隔离外部手动单/出入金（禁止 sync 接管、清理 SUI override、核查 BTC 0.04 孤儿单）、权益/峰值基线排除外部流、排查压测 893.6% 与 Kill Switch 相关性退化；P1 先修 ema_trend/trend 退出结构与方向过滤、保持 hls disabled、grid 收紧、osc/don 零成交前关闭或剔除分配/聚焦；P2 校准 nano 阈值/仓位上限/单槽超时让位/降频与费用门控，且必须在期望转正后渐进放大。
- 边界：只读分析，未改代码/配置/密钥/DB，未重启，未 push；当前运行 pid=20136、boot commit 60c77b8、health=ok；证据见 `docs/ops/_r270_loss_root_cause_analysis.out`。


二十九、r271 自动策略亏损根因深化（剔除手动盈亏，21:55–22:15，只读）
- 自动口径总账：10 月 +28.97（仅 grid）→11 月 -7.95→12 月 -0.44；近 14 日 86 笔 pnl -0.8798、平仓费 0.7790、估算总费 1.0906、费用前毛利 -0.1008、真实净 -1.1914（费用贡献约 92%）；近 5 日 55 笔 -1.2945、真实净 -1.3963（费用前毛利已 -1.0402，转为止损驱动）；分策略近 14 日真实净：ema -0.2993（payoff 0.25/PF 0.59）、trend -0.2095（payoff 0.66/PF 0.56、毛利 -0.0692）、grid +0.1443（PF 1.26）、hls -0.8270（已停用）。
- 深化根因：①多套退出/止损体系并存且冲突（策略 0.8%/1.5%/2%/3.5% + adaptive_tp_sl 3.5%/0.8% + profit_lock 0.4%/0.1%/0.5% + trailing tiers 0.1%），实测退出距离 0.03%~3.44%，trend ARB 单笔 -3.44%/-0.102 吞 6 胜；②breakeven 触发 0.4% 高于失败单典型 MFE——ema 近 14 日 6 笔亏损单 4 笔 mfe=0、2 笔仅 0.21%~0.25%，全部未触发保护，而触发时仅锁 +0.10%~+0.17%（接近/低于往返成本 0.165%，费用占毛利 50%~69%；grid 7 笔 profit_lock 4 笔近零/负）；③recovery 退出未归因且手动同 symbol 破坏止损保护：ema 11 笔 -0.0739、trend 23 笔 -0.1359（占 trend 亏损 80%）；日志证实 12-25 21:08–21:25 BTC 因手动 0.04 BTC 与自动 0.0002 BTC 同 symbol+side 导致 heartbeat skip 止损维护，21:25 自动仓 authoritative_fill_recovery -0.0979，21:44 才登记 orphan；12-25 23:47 manual_override BTC 再次跳过 stop 注册；12-24 23:13–23:16 连续重启后 23:48 BTC recovered_close -0.1483；④策略 edge 分化：ema 近 5 日 15 笔全多单、BTC -0.3655 占 88.5%，BTC 8 笔均名义 9.92U vs ETH 6.30U；trend 近 14 日 21 笔亏损单 0 笔 MFE≥0.01（≈0.18%）、盈利单持有 31m vs 亏损 81.5m、中位捕获 33%、亏损后 1h 再入场 8 次、费用占毛利 202%；grid 唯一薄利（+0.144U/14d、费用占毛利 47%）；⑤21U 成长参数 vs 253U 权益脱节：config total_capital=21.0（注释对齐旧 totalEq 21.03），测试钉死 21U/6U，50U 表因最近 20 笔净 -1.59U 未达 R4 门槛未生效；名义上限泄漏（ema max 9.97U、trend max 28.2U、grid max 21.4U、hls max 113.3U），BTC 最小手数 0.0001≈4.98U < min_notional 5U 被迫取整 0.0002≈9.96U 超 6U 上限 66%；配置 leverage 1 实际成交 2x（nano 1.5x 取整）；⑥oscillation_harvest received=0/2751 source_rejected、donchian_breakout 68 queued→0 accepted 却分约 24% 权重；压测 893.6% 封锁 5h、Kill Switch 156 次、L4 24 笔上限 984 次；当前 SUI grid 旧仓占单槽 10.7h、利用率 1.04%、10:51 后无新开仓。
- 建议：P0 同 symbol 手动/自动隔离+multi-position 独立 reduceOnly 止损或拒开、recovery 成交 100% 归因+重启交接审计、修压测/KS 异常与 osc/don 零成交占权重、清 SUI override；P1 合并退出参数到单一 ATR 风控模型（breakeven 退出≥往返成本 0.25%~0.3% 且 MFE≥1×ATR 后启动）、ema 观察 r266 样本并加回调/反转过滤、trend 暂停重做、hls 保持停用、grid 保 EV 门控+旧仓超时让位；P2 对齐 total_capital 21 与权益 253、修 BTC min_notional/手数取整过仓、executor 统一名义上限、明确 2x 杠杆口径，且必须在近 20 笔净正/PF>1.2/费用占毛利<30% 后再放大。
- 边界：只读分析，未改代码/配置/密钥/DB，未重启，未 push；证据见 `docs/ops/_r271_auto_loss_deep_dive.out`。


三十、r272 自动策略亏损根因 P0→P1 修复执行（22:20–22:55，提交 5229895，未重启）
- 用户确认「按 P0 → P1 开始执行修复」后落地，依据 r271 只读根因。
- P0：①`_signal_handling.handle_signal` 开仓路径新增手动仓隔离拒开（同 symbol 存在 `manual_override` 即拒开并记 `manual_override_isolation`，平仓不受影响，纯函数 `kernel/r272_guards.py`）；②`_heartbeat_restore_blocked` 改为引擎台账归属优先于 symbol 级手动豁免（引擎自己的仓继续补挂 SL/TP，非台账手动仓仍跳过，歧义桶 fail-closed 并升 CRITICAL）；③recovery 成交写 `exit_attribution=algo/unresolved` 并 WARNING 留 ordId/tradeId/strategy；④压测单仓亏损封顶保证金、账户回撤封顶 100%（修 893.6% 异常）；⑤清理 `data/intelligent_agent_state.json` SUI `blacklist_overrides`（未跟踪运行态文件，重启生效）；⑥停用 `oscillation_harvest`（0 received/2751 rejected）与 `donchian_breakout`（68 queued→0 accepted）停止占用分配/聚焦权重；risk_correlation=1.0 误武装已由 r204 单品种 N/A 修复，本轮未改代码。
- P1：①`ProfitLockEngine` 新增 `min_net_profit_pct` 保本退出硬门（exit=max(exit_pct, buffer, min_net_profit)），config `breakeven_exit_pct` 0.001→0.0025、`min_net_profit_pct=0.003`；②`TpSlMonitor.breakeven_buffer` 计入滑点（生产 config `breakeven_slippage_pct=0.0005`，缓冲 0.15%→0.225%；缺省 0 保持旧契约）；③`ema_trend` 新增 `require_price_side=true` + `require_impulse_confirmation=true/impulse_lookback=3`（过滤回调段逆势与假交叉）；④`trend.enabled` auto→false 暂停观察；⑤`grid` `max_hold_hours` 72→12、`time_exit_after_hours` 48→6 释放旧仓单槽；⑥hls 保持 disabled。
- 验证：新增 `test_r272_auto_loss_p0_p1.py` 11 例；定向通过；complexity PASS（617 文件/282611 LOC，显式刷新基线 +111 LOC，[C]=0）、architecture（包21/环1）/blocking_rest/dependency/init_residue PASS；全量回归 9797 passed / 1 skipped / 1 failed（`test_r71_probe_window_kit_289` 与运行中引擎写 data/ 临时文件竞态，单跑 41 passed，与改动无关）/923.25s。
- 边界与后续：未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push，未重启（当前运行 pid=20136、boot commit 60c77b8）；待用户确认后重启装载，观察手动 override 冲突拒开、心跳归属优先补挂、压测回撤≤100%、profit_lock 保本退出≥0.3%、ema 新过滤命中与旧仓 6h/12h 退出。P2 未做（total_capital 21 vs 权益 253、BTC 手数取整过仓、executor 名义上限、2x 杠杆口径、recovery 100% 归因与重启交接审计、osc/don 执行链缺口）。证据见 `docs/ops/_r272_p0_p1_fix.out` 与 `docs/ops/_r272_full_regression.txt`。


三十一、r272 重启装载与观察期验证（00:07–00:15，用户确认）
- 第一次重启（00:07）：stop.py 在途单 0 笔、6 进程全退、8080 释放、独立复核 zero；WMI 启动 start.py 就绪 10s（pid=16108，boot commit=2777746，tree_clean=true）。发现 SUI `blacklist_overrides` 被旧引擎 23:07 学习保存回写覆盖，运行中改文件会被内存态回写。
- 第二次重启（00:11）：停栈后定向清理 `data/intelligent_agent_state.json` `blacklist_overrides=[]` 再启动（WMI ReturnValue=0，ProcessId=2860，就绪 10s，pid=25036，boot commit=2777746）。当前 8 个 python 进程成对正常，8080 LISTENING pid=29504；启动后 00:11:56 保存状态仍为 `blacklist_overrides=[]`。
- 健康：首启 00:08:20 pre_boot_snapshot（预期保护态），00:10:25 转 fresh/ok；当前 00:14:39 HTTP 200 status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、risk_state_fresh=true(age=5.66s)、watchdog_phase=running、heartbeat_age=5s、kill_switch=false；heartbeat pid=25036 uptime 110s+。
- 装载验证：ProfitLockEngine exit@=0.25% 生效；Allocation shift 仅 grid/ema_trend（0.7368/0.2632），无 trend/osc/don 权重；manual_protection protected_symbols=[]、coverage_gaps=[]；首启 pid=16108 于 00:09:24 由新 grid 超时策略以 `tp_time_full` 平掉 SUI 旧仓（-0.1254 USDT / -2.34%），随后重建 SUI 网格；当前 position_state positions={}、active_orders={}。
- 日志（00:07 起）：无 Traceback；ERROR/CRITICAL 18 条均为已知噪音（日志桥 2、#486 1、#129 liveness 14、代理超时 1-2 偶发）。
- 边界：仅重启与 SUI override 清理，未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push；当前运行 pid=25036、boot commit=2777746。证据见 `docs/ops/_r272_restart_load.out`。


三十二、r273 市场趋势判断与自适应策略自动识别调整深化（02:00–02:35，提交 7f81d77，系统停机状态下实施）
- 问题定位（日志实测）：①`canonical_regime` 缺 strong/weak_trend_up/down、uptrend/downtrend、sideways、high_vol/volatile 等别名，P32 直接用原始 regime_str 判紧急可被别名绕过，聚焦滞回/AdaptiveController legacy 倾斜失配；②趋势判断无 ADX 斜率，无法区分趋势加速与衰竭（12-21 主引擎 regime 707 次：range_bound 485/trend_bearish 215/trend_bullish 7；RegimeArbiter 冲突 2429 次；12-27 停机前 78 次 range_bound、冲突 270 次）；③AdaptiveController 倾斜不看 regime 置信度/stale；④allocation shift 高频抖动（12-21 1385 次/中位最大变动 4.44%，12-27 约 1.5h 154 次/中位 6.19%，约每 35s 一次）；⑤`_map_market_regime` 别名回落 UNKNOWN。
- 修复：①扩展 `_REGIME_ALIASES` 统一词表，`fused_regime_data` 输出前 canonical 并透传 `adx_slope/trend_phase`；P32 `_map_engine_regime_to_local`/`_select_active_strategies_impl`/`_apply_regime_hysteresis`/`_select_regime_target_weights` 全链路归一；②`compute_trend_vote` 计算 ADX 3 根斜率，引擎按 `market_regime.trend_adx_slope_weight=0.15/scale=10.0` 加速加分、衰竭减分（不翻转方向），明细写入 `adx_slope/trend_phase`（缺省权重 0 保持旧契约）；③AdaptiveController 新增 `adaptive_strategy.regime_confidence_gate=0.5`，stale/低置信跳过倾斜与 fit 混合，新策略按置信度在引擎 adjustment 与 regime_fit 间插值（缺失 confidence 保持纯 fit）；④`_apply_allocation_shift(force=)` 利用率循环 force=False 受 `min_interval_sec=300` 节流与 `min_delta=0.01` 死区约束，显式调仓 force=True 不受限；⑤`_map_market_regime` 别名归一映射；新纯函数模块 `kernel/regime_adaptation.py`。
- 验证：新增 `test_r273_trend_regime_adaptive_deepening.py` 24 例；相关定向 222 passed；complexity PASS（显式刷新基线 618 文件/282774 LOC，+163 LOC，[C]=0）、architecture（包21/环1）/blocking_rest/dependency/init_residue PASS；全量回归 9822 passed / 1 skipped / 0 failed / 899.78s（停机态无竞态）。
- 边界与后续：系统仍处停机（用户 01:36 停止），本轮未启动/重启、未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push；待用户确认启动后观察 regime 词表统一、trend_phase 加速/衰竭、低置信不推动倾斜、allocation shift 频率降至 ≥300s/次、紧急别名正确停用 grid/trend、sideways 不触发滞回抖动。证据见 `docs/ops/_r273_trend_regime_adaptive.out` 与 `docs/ops/_r273_full_regression.txt`。


三十三、r274 市场趋势判断自适应策略自动识别调整深化 II（02:45–03:05，提交 220d4ad，系统停机状态下实施）
- 问题定位：①r273 的 `trend_phase`（accelerating/exhausting）只写入明细/得分，P32 目标权重、扩展策略权重、聚焦排序、AdaptiveController 倾斜均未消费，趋势衰竭时仍按同一权重追趋势；②策略×regime 适配仍是静态 `STRATEGY_REGIME_FIT`，未利用实盘结果自动调整。trading.db 近 30 日 340 笔已平仓按 `REGIME_SWITCH` 归因抽样：grid×range_bound n=233 胜率 0.25 均盈 -0.077、ema_trend×range_bound n=27 胜率 0.74 均盈 +0.21、grid×trend_bullish n=7 胜率 0.14 均盈 -0.036。
- 修复：①新增 `kernel/regime_performance_feedback.py`：只读 sqlite 读取近 30 日 `REGIME_SWITCH` 与已平仓交易，按同 symbol 最近 switch 归因（无则全局最近，再 unknown），按 (strategy, regime) 计算贝叶斯收缩胜率与 `multiplier=clamp(1+0.12*edge*conf, 0.88, 1.12)`（min_samples=8/prior=8/TTL=300s，缺库/异常 fail-open），接入 `AdaptiveController._apply_regime_performance_feedback`（配置启用且非 unknown/emergency 时缩放分数，未配置保持旧行为）；②趋势阶段消费：`trend_phase_strategy_factor`（仅方向性 regime：accelerating 趋势跟随×1.15/均值回归×0.95；exhausting 趋势跟随×0.70/均值回归×1.10），接入 `extended_target_weights(..., trend_phase=)`、P32 `_select_regime_target_weights`（legacy 目标权重 + 扩展权重）、`CapitalAdaptiveAllocator._enabled_strategies` 聚焦排序、`AdaptiveController._calculate_regime_scores`；引擎 `_attach_trend_phase` 在 `get_regime/get_symbol_regime` 融合与原生路径统一附带 `adx_slope/trend_phase`；③config `adaptive_strategy` 新增 regime 表现反馈 7 项参数（enabled=true/30d/8/8/0.12/300s）。
- 验证：新增 `test_r274_regime_perf_phase.py` 13 例；定向 216 passed；complexity PASS（显式刷新基线 619 文件/283058 LOC，+284 LOC，[C]=0）、architecture PASS（模块放 kernel 避免 risk→analysis 新耦合，包21/环1）、blocking_rest/dependency/init_residue PASS；全量回归 9835 passed / 1 skipped / 0 failed / 475.57s（停机态）。
- 边界与后续：系统仍停机（用户 01:36 停止），未启动/重启、未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push；待确认启动后观察 exhausting 时趋势权重下降/均值回归上升、grid×range_bound 降权与 ema_trend×range_bound 加权（±12% 上限、min_samples=8）、每 300s 最多一次 DB 读取、紧急 regime 不受历史乘数影响。证据见 `docs/ops/_r274_regime_perf_phase.out` 与 `docs/ops/_r274_full_regression.txt`。


三十四、r273+r274 重启装载与验证（03:20–03:27，用户确认「重启验证」）
- 启动前系统已停机（项目 python=0、8080 无 LISTENING）；WMI 启动 start.py ReturnValue=0 ProcessId=2612，就绪 10s；boot_fingerprint commit=b263755、tree_clean=true、engine pid=23052、start 03:20:11；8 个 python 进程成对正常，8080 LISTENING pid=19064。
- 健康：03:22:23 与 03:26:08 两次 health 均 HTTP 200、status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、risk_state_fresh=true（age 7.61s→22.76s）、watchdog_phase=running、heartbeat_age 1s→7s、kill_switch=false、restart_count=0；heartbeat pid=23052；`intelligent_agent_state.json` blacklist_overrides=[]、saved_at 03:20:53。
- 装载验证：ProfitLockEngine exit@=0.25%；REGIME 日志 canonical `range_bound`、P32 输出 `GRID+SCALP`；利用率 allocation shift 03:21:10 应用一次后被 300s 节流，03:25:56 第二次来自 `[AGI] reallocate deploy`（force=True 显式调仓，按设计不受节流）；r274 表现反馈离线同参验证返回 29 键（grid×range_bound n=92 mult=0.9868、ema_trend×range_bound n=18 mult=1.0064、trend×trend_bearish n=15 mult=1.0238，均在 ±12% 界内）；XRP grid long 0.05 被新引擎接管，已挂确认 SL 0.7832 + TP 0.8145/0.8214（live）。
- 日志（03:20 起）：22 条 ERROR/CRITICAL 均已知噪音（日志桥 2、#486 1、EXTERNAL_FLOW_STALE 1、r175 重锚 1、#129 liveness 13、position_manager 同步超时 2），Traceback=0。
- 边界：仅启动/验证，未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push；当前运行 pid=23052、boot commit=b263755。证据见 `docs/ops/_r273_r274_restart_load.out`。


三十五、r275 闭环深化：regime×策略反馈全链路闭环 + 审计快照（08:10–08:30，提交 de065dc，系统运行中实施，未重启）
- 断点：r274 表现反馈只接入 AdaptiveController 分数，P32 目标权重与 AUTO 聚焦排序未消费；反馈加载无落盘快照/应用日志，闭环不可审计；provider/配置解析在 controller 内重复。
- 修复：①`kernel/regime_performance_feedback.py` 新增 `snapshot_path`（计入缓存 key，每次新鲜加载原子写 `data/regime_performance_feedback.json`：generated_at/lookback_days/count/entries，fail-open）与 INFO 日志；新增 `apply_feedback_to_weights`/`feedback_multiplier_map`/`make_regime_performance_provider`/`resolve_feedback_stats`；②P32 `_select_regime_target_weights` 末尾 `_apply_regime_performance_to_target` 对 legacy+扩展目标权重统一乘乘数（canonical 非 unknown/emergency、配置启用；provider 可注入；异常 fail-open）；③`CapitalAdaptiveAllocator` 新增 `set_regime_performance_provider`，`_enabled_strategies` 排序键加入乘数（未注入/异常保持旧排序），`_config_builder` 在配置启用时注入 provider；④AdaptiveController 复用 `resolve_feedback_stats`；⑤config 新增 `regime_performance_snapshot_path: data/regime_performance_feedback.json`。
- 验证：新增 `test_r275_closed_loop_deepening.py` 8 例；定向 161 passed；complexity PASS（显式刷新基线 619 文件/283190 LOC，+132 LOC，[C]=0）、architecture/blocking_rest/dependency/init_residue PASS；全量回归 9843 passed / 1 skipped / 0 failed / 486.84s（系统运行中执行无失败）。
- 边界与后续：系统当前仍运行 pid=23052（boot commit b263755），本轮未重启，新代码/配置需确认后重启装载；未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push。重启后观察 `data/regime_performance_feedback.json` 每 ≥300s 刷新、P32 日志目标权重体现乘数、AUTO 聚焦随反馈调整、紧急/unknown 不受乘数影响。证据见 `docs/ops/_r275_closed_loop.out` 与 `docs/ops/_r275_full_regression.txt`。


三十六、r275 重启验证与 P32 配置透传补修（08:46–09:06，用户确认「执行重启验证」）
- 第一次重启（08:46）：stop.py 在途单 0 笔/6 进程退出/8080 释放/复核 zero；WMI 启动 ReturnValue=0 ProcessId=13448，就绪 10s；engine pid=16912、boot 2f720c8、tree_clean=true；health=ok/fresh。发现 `data/regime_performance_feedback.json` 未生成、日志无 r275 反馈：根因 `_config_builder` 只向智能体传 `intelligent_agent` 子配置，缺顶层 `adaptive_strategy`，P32 闭环读到 enabled=False（聚焦/控制器走顶层不受影响）。
- 补修 `f0e98a2`：构造 agent_cfg 时透传顶层 `adaptive_strategy`；定向 r275+r274 21 passed；complexity 刷新基线 619 文件/283193 LOC（+3 LOC，[C]=0）、architecture/blocking_rest/dependency/init_residue PASS；复跑全量回归 9843 passed / 1 skipped / 0 failed / 652.10s。
- 第二次重启（09:02，删掉离线测试快照后）：stop.py 在途单 0 笔/复核 zero；WMI 启动 ReturnValue=0 ProcessId=16304，就绪 10s；engine pid=22508、boot commit=f0e98a2、start 09:02:45；8 进程成对正常、8080 LISTENING pid=3544。
- 验证：09:04:57 health HTTP 200 status=ok/trading_engine=healthy/trading_ready=true/trading_paused=false/risk_state_fresh=true(age=10.08s)/watchdog_phase=running/heartbeat_age=2s/kill_switch=false/restart_count=0；heartbeat pid=22508 uptime 130s+；`intelligent_agent_state` blacklist_overrides=[]。引擎自身写出 `data/regime_performance_feedback.json`（generated_at 09:03:31、count=29、lookback=30；grid|range_bound n=82 wr=0.4146 mult=0.982993）；日志 09:03:32 `r275 regime performance feedback: keys=29 lookback=30d`，P32 对 BTC/ETH/XRP/ARB/SUI 记录 `r275 P32 feedback applied ... range_bound: {'grid': 0.983, 'trend': 1.0148}`；09:03:43 利用率 allocation shift 应用一次后受 300s 节流；XRP grid long 0.07 在管、active_orders=4 live。
- 日志（09:02 起）：21 条 ERROR/CRITICAL 均可解释（日志桥 2、#368 脏工作树 1——唯一脏文件为当时未提交的回归证据文档且 dirty_py=[]/config_dirty=[]、#486 1、#129 liveness 14、启动期同步噪音 3），Traceback=0；文档提交后工作树干净。
- 边界：本轮执行两次重启（第二次为补修后重新装载），未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push；当前运行 pid=22508、boot commit=f0e98a2。证据见 `docs/ops/_r275_restart_load.out`。


三十七、r276 资金利用率交给 AGI，深化分配（09:40–10:00，提交 87fce96，系统运行中实施，未重启）
- 断点：①资金利用率分配仍由 AdaptiveController 利用率循环直接执行 `_apply_allocation_shift(report.allocation_shift, force=False)`；AGI 只感知 capital_reconciliation，未感知利用率快照（当前/目标/缺口/容量/策略目标）。②AGI 仅有 idle_cash_deploy 与利用率过高/趋势收敛，缺少低利用率按 strategy_targets 有界加配、高利用率/超容按目标有界减配的对称闭环。
- 修复：①新增 `orchestration/quant_agi_orchestrator/_utilization_allocation.py`：`build_utilization_actions` 纯函数按 current/dynamic_target/capacity_target/strategy_targets 计算 gap；低利用率 gap≥0.05 按 `step=min(0.10, delta*0.5)` 生成 reallocate increase（最多 2 条，上限 0.80），高利用率 gap≤-0.05 或 force_rebalance/reduce/high tier 生成 decrease（下限 0.05）；emergency/对账失败返回空；`UtilizationAllocationMixin` 受配置启停与 capital_reconciliation_failed/kill_switch 告警守卫，异常 fail-open。②AGI 闭环：新增 `set_capital_utilization_provider`，`_perceive` 增加 `capital_utilization`，`_decide` 透传到 decision，`_act` 在趋势收敛后追加利用率分配动作；调度器新增 `_agi_capital_utilization_snapshot`（归一化 current/target/gap，warming_up/unavailable 不可用），`_config_builder` 注入 provider。③所有权让渡：`risk/_adaptive_capital_utilization.py` 新增 `_agi_owns_capital_utilization`，仅当 `agi_orchestrator.enabled` 且 `utilization_allocation.enabled` 时利用率循环跳过直接 `_apply_allocation_shift`，由 AGI reallocate 部署器执行并审计；任一关闭自动回退旧直改路径。④config `agi_orchestrator.utilization_allocation` 新增 enabled=true/min_gap=0.05/high_gap=0.05/alpha=0.5/max_step=0.10/max_actions=2/min_target=0.05/max_target=0.80。
- 验证：新增 `test_r276_agi_utilization_allocation.py` 8 例；定向 r276+r263 20 passed，AGI/利用率/自适应相关 9 文件 863 passed；complexity PASS（显式刷新基线 620 文件/283438 LOC，+245 LOC，[C]=0）、architecture/blocking_rest/dependency/init_residue PASS；全量回归 9851 passed / 1 skipped / 0 failed / 488.57s（运行中执行）。
- 边界与后续：系统仍运行 pid=22508（boot f0e98a2），本轮未重启，新代码/配置需确认后装载；未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push。重启后观察 AGI 感知/决策含 capital_utilization、低利用率 reallocate increase 步长≤0.10 且最多 2 条、高利用率/force_rebalance decrease、利用率循环不再直改权重、emergency/对账失败/kill switch 不产出动作、关闭开关回退旧路径。证据见 `docs/ops/_r276_agi_utilization_allocation.out` 与 `docs/ops/_r276_full_regression.txt`。


三十八、r276 重启装载与 AGI 利用率分配验证（12:21–12:29，用户确认「执行重启验证」）
- 停栈/启动：stop.py 12:21:19 在途单 0 笔、6 进程全退、8080 释放、独立复核 zero；WMI 启动 start.py ReturnValue=0 ProcessId=27900，就绪 10s；boot commit=e89d361、tree_clean=true、engine pid=26136、start 12:21:40；8 个 python 成对正常、8080 LISTENING pid=28340。
- 健康：12:23:53 与 12:28:28 两次 HTTP 200，status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、risk_state_fresh=true（age 6.28s→11.09s）、watchdog_phase=running、heartbeat_age 2s→7s、kill_switch=false、restart_count=0；heartbeat pid=26136；blacklist_overrides=[]（12:22:25 保存仍空）。
- AGI 闭环验证（state cycle=7246，12:27:25）：perception.capital_utilization 47 键、available=true、status=low、current=0.4324%、target=1.0735%、gap=0.64%、capacity_target=1.0735%、strategy_targets={grid:0.4796, scalping:0.4497, arbitrage:0.4197, trend:0.3597, spot_grid:0.3897, spot_martingale:0.3298}、margin_reconciliation_ok=true、tier=critical_low、action=boost_aggressive；decision.capital_utilization 同步 47 键。gap 0.64% < min_gap 5% 按设计未产出 agi_utilization 加配动作。
- AGI reallocate 链路：12:27:25 actions 8 条（reconciliation kept=8/dropped=1、cost_guard kept=8/dropped=0），其中 risk_response 生成 `reallocate grid decrease target 0.1000`，经 AGI _reallocate_deployer 执行并记录 `Allocation shift applied: grid 0.4712/ema 0.5288 -> grid 0.7368/ema 0.2632`、`[AGI] reallocate deploy: grid -> target 0.1000 (shift -0.3712)`。
- 所有权让渡：12:22:10–12:27:28 利用率循环每 ~35s 输出 `Capital utilization: 0.4%`，期间未触发直改 shift；唯一一次 shift 来自 12:27:25 AGI reallocate deploy，符合 r276 设计。其他：ProfitLock exit@=0.25%；r275 反馈 keys=29，P32 对 5 symbol 应用乘数；XRP grid long 0.03 在管、active_orders=3 live。
- 日志（12:21 起）：18 条 ERROR/CRITICAL 均可解释（日志桥 2、#486 1、#129 liveness 14、阈值语义台账 #174 1），Traceback=0。
- 边界：仅重启与验证，未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push；当前运行 pid=26136、boot commit=e89d361。证据见 `docs/ops/_r276_restart_load.out`。


三十九、r277 AGI 能力短板深化：执行反馈与效果闭环求真（12:40–13:03，提交 d256059，系统运行中实施，未重启）
- 能力分析（实盘 cycle 7246–7248）：强项=感知→诊断→归因→投影→决策→动作→反思闭环、r276 利用率接管（capital_utilization 47 键 available=true/current=0.4324%/target=1.0735%/gap=0.64%）、r263 统筹视图（enabled=[ema_trend,grid]、planned=[grid]、unallocated=[ema_trend]）、动作冲突消解/置信度门控/成本守卫。短板：①allocation grace 把启动后首次被调仓的存量策略误判为新策略——12:27:25 `Allocation shift suppressed for grid (grace 900s): -0.1500` 后 `Allocation shift applied: grid 0.4712/ema 0.5288 -> grid 0.7368/ema 0.2632`（AGI 要求 grid 减到 0.1 却反向钉回 base），12:32:08 `DynamicAllocator synced 0.5674 -> 0.7368` 再钉回，12:32/12:37 `reallocate deploy grid target 0.1000 (shift -0.6368)` 均被 grace 吞掉；②`_reallocate_deployer` 在偏移被抑制时仍返回 deployed=True（渠道记 deployed=1）；③efficacy `samples=300/improved=0/unchanged=300/deteriorated=0/alert=true(critical)`（alert_action 231、reallocate 51、allocation_auto_action 14、allocation_recommendation 4；grid `health_grade=N/A`、`total_trades=2 < min_health_sample=10` 致 0→0 unchanged），每周期 action_inefficacy critical 且 growth_suppressed 持续抑制 `param_restore`；④诊断利用率取 dynamic_allocator `used_margin=0.0` 报 `0.0%`，与 r276 快照 0.4324%（真实 1.21/279.47）口径打架。
- 修复：①`risk/_adaptive_signal_relaxation.py` 新增 `_allocation_known_enabled`（首次以当前 enabled 播种，仅真正新启用/恢复策略获 `new_strategy_grace_sec` 宽限；禁用移除、重新启用可再获宽限），宽限判断用 `grace_until.get(sname, 0.0)`，存量策略启动后首次减配不再被吞/不再被 `_pin_graced_weights` 反向钉回 base；②`orchestration/scheduler/_agi_orchestrator.py` `_reallocate_deployer`/`_idle_cash_deployer` 以 before/after 真实权重变化判 deployed：已在目标→already_at_target、被抑制/死区/反向→allocation_shift_no_effect（deployed=False+原因入 action_results，受限通道降级 notified），有效时返回 before/after/applied；③`_action_efficacy.py` 去毒：`alert_action`/`allocation_recommendation` 不入样；health_grade=N/A 或成交<min_health_sample 返回 None 不可测；到期不可测记 `verdict=unmeasurable` 出队；summary 仅统计可测样本并新增 raw_samples/unmeasurable（兼容历史落盘排除通知类与无 measurable 标记的 health 0→0）；告警与 `_efficacy_growth_suppressed` 基于可测样本；④`_diagnostic_account_plugins.py` `diagnose_capital_utilization` 优先消费 `capital_utilization.current_utilization`（available≠False 且非负），缺失/不可用回退 used_margin/equity。
- 验证：新增 `test_r277_agi_feedback_truthfulness.py` 15 例（首次减配不被宽限吞、新启用策略仍获宽限并钉回 base、部署器 applied/被抑制不虚报/已在目标、idle_cash 无效不虚报/有效回报、通知类不入样、N/A 或成交不足不登记、历史 300 条中毒样本汇总 samples=0/alert=false/growth_suppressed=false、到期不可测出队、可测样本仍触发低效告警、诊断优先快照/不可用回退/无源不告警），更新 `test_agi_action_efficacy.py`；定向 r277+efficacy 24 passed、r277+r273+adaptive 62 passed、AGI/利用率/自适应/统筹 7 文件 698 passed；实盘 learning_state（history 300/pending 40）离线仿真 → samples=0/raw_samples=300/unmeasurable=300/alert=false/growth_suppressed=false；complexity 显式 `--update` 刷新基线（620 文件/283588 LOC，+150 LOC，[C]=0）、architecture PASS（包 21/环 1）、blocking_rest_guard PASS（存量 9）、blocking_rest_transitive 存量 9 未新增、dependency_guard PASS（反向边 0）、init_residue_guard PASS（违规 0）；全量回归 9866 passed/1 skipped/0 failed/488.66s（首次因基线滞后 1 行触发 2 例基线断言失败，刷新后 50 passed 并复跑全绿）。
- 边界与观察：系统仍运行 pid=26136（boot commit e89d361），本轮未重启，新代码需确认后装载；未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push。重启后观察 AGI reallocate decrease 真实逐步减权（不再 0.4712→0.7368 反向）、被抑制动作 deployed=False+reason、efficacy 不再 0/300 与 action_inefficacy critical、param_restore 不再被误抑制、low_capital_utilization 文本 0.4%。证据见 `docs/ops/_r277_agi_feedback_truthfulness.out` 与 `docs/ops/_r277_full_regression.txt`。


四十、r277 重启装载验证（用户确认，13:12–13:28，boot commit=732ca2a，当前心跳 PID=23316）
- 停栈与启动：`stop.py` 优雅退出，独立复核项目 python 进程 0、8080 无 LISTENING；首次 Shell Start-Process 实例随命令结束被回收，改用 WMI `Win32_Process.Create` 脱离会话拉起 start.py（ReturnValue=0 ProcessId=13568）驻留成功；就绪耗时 10s（phase=running/main_ready=true/dashboard_ready=true）；8 进程成对：start.py 13568/8260、watchdog 29260/5256、main 2468/23316、dashboard 25284/8360。boot fingerprint commit=732ca2a dirty=1 config_dirty=['config.yaml']（经核对 `git diff --numstat config.yaml` 为空，仅 CRLF/LF 行尾差异，内容零差异；代码无脏改动）。
- 健康检查三次：13:19:42 / 13:23:05 / 13:27:10 均 HTTP 200、status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、risk_state_fresh=true（age 15.09s/13.01s/14.73s）、watchdog_phase=running、heartbeat_age 5s/7s/1s、kill_switch_enabled=false、restart_count=0（13:18:18 首次查询为启动预热期 degraded/pre_boot_snapshot，随后转 ok）。
- r277 实盘验证：①allocation grace：13:22:30 cycle 7256 `Allocation shift applied: grid 0.4798231965/ema 0.5201768035 -> grid 0.38802729/ema 0.61197271`，`reallocate deploy: grid -> target 0.1000 (shift -0.3798, applied -0.0918: 0.4798->0.3880)`，受限执行历史 status=deployed result deployed=true before=0.4798 after=0.3880 applied=-0.0918；13:27:32 cycle 7257 `shift -0.3864, applied -0.0906: 0.4864->0.3958`；重启后 `Allocation shift suppressed` 计数 0，未再出现 grid 0.4712→0.7368 反向钉回 base 或 900s 内减配失效。②效果闭环：cycle 7256 efficacy `samples=0/raw_samples=300/unmeasurable=300/improved=0/unchanged=0/deteriorated=0/alert=false/pending=15/unmeasurable_this_cycle=25`，cycle 7257 pending 15→8，旧 40 条 pending 按 unmeasurable 逐步出队；告警无 `action_inefficacy`，`param_restore suppressed: action efficacy too low` 计数 0。③利用率诊断：`low_capital_utilization` 文本「资金利用率 0.4% 低于阈值 10%」，与快照 current_utilization=0.4324% 一致，不再 0.0%。④残留观察（下轮候选）：DynamicAllocator 在 AGI 周期之间按 target≈0.5 混合回拉（13:23:00 grid 0.3880→0.4216，13:27:30 前回到 0.4864），AGI 目标 0.1 仅每周期生效一次（约 -0.09）未持续收敛，属 AGI reallocate 与 DynamicAllocator 同步的所有权/仲裁问题，非 r277 回归。
- 日志（13:16:36–13:28）：Traceback=0；ERROR/CRITICAL 均为已知噪音：boot_fingerprint 脏树提示 1（仅 config.yaml 行尾）、#486 权益种子守卫 1、#174 margin_ratio 量纲 WARN 1、position sync TimeoutError 1（13:17:12）、#169 order reconciliation TimeoutError 1（13:24:12 代理抖动）、#129 manual_override_liveness CRITICAL 14（含 override_liveness 1）、CRITICAL 日志桥安装 INFO 2（文本含 CRITICAL 误匹配）；无持续高频新错误。
- 边界：仅重启与验证，未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push；新代码已装载，当前心跳 PID=23316（start 13:16:37）、dashboard PID=8360（8080），继续观察期。证据见 `docs/ops/_r277_restart_load.out`。


四十一、r278 AGI 短板深化：目标权重仲裁 + 趋势去噪 + 实时 HHI + pending TTL/告警降噪（13:57–14:13，提交 ef48411，系统运行中实施，未重启）
- 依据（实盘 cycle 7262）：①AGI 每周期把 grid 0.49→0.40（target 0.1，applied -0.09），35s 级 `DynamicAllocator synced` 按 target≈0.5 回拉（0.3880→0.4216→…→13:56:51 回到 0.4922），目标永不收敛；②利用率 0.4% 同时报 `low_capital_utilization 0.4%` 与 `utilization_rising 连续 3 周期上升`（无绝对水平/步长门槛）并生成 decrease 0.15 候选；③`high_concentration 100%` 来自 13:17:29 启动快照（grid=0/ema=1），analysis 循环 3600s 才刷新，实时权重 grid≈0.49/ema≈0.51（HHI≈0.50）；④2 条 pending 来自 cycle 3506（2026-10-16，1734h，spot_grid/spot_martingale）无 TTL；`spot_overweight` 74 种现货每周期 warning 但现货策略不可执行无动作。
- 修复：①目标权重持久化/仲裁：`risk/_adaptive_signal_relaxation.py` 新增 `set_agi_allocation_target`/`get_agi_allocation_targets`/`_apply_agi_allocation_ratchet`（未过期 AGI 目标下同步只能朝目标方向移动，目标低于当前不得拉高、高于当前不得压低，约束权重固定、差额按比例重分配）；`risk/adaptive_controller.py` `_sync_dynamic_allocator` 在 pin 后、赋值前应用棘轮；`_agi_orchestrator.py` `_reallocate_deployer` 成功时登记覆盖（TTL `allocation_target_ttl_seconds=1800`），already_at_target 刷新 TTL 防漂移；②趋势去噪：`_config_schema.py` `UtilizationTrendGuardCfg` 新增 `min_utilization=0.05`/`min_step=0.005`，`_diagnostic_account_plugins.py` 要求当前利用率≥下限且每步增量≥最小步长；③实时 HHI：`_orchestrator.py` 新增 `set_allocation_weights_provider`，`_perception.py` 新增 `_apply_live_concentration` 用实时权重覆盖陈旧 concentration 并写 `concentration_source/timestamp`，scheduler 新增 `_agi_allocation_weights_snapshot` 并由 `_config_builder.py` 注入；`high_concentration` 告警带口径/时间字段；④pending TTL 与降噪：`restricted_execution_channel.py` 新增 `pending_ttl_seconds=86400`、`expire_stale_pending()`（超期标 expired+原因+`AGI_ACTION_EXPIRED` 审计+stats.expired）、`route()` 路由前自动清理、`get_pending_summary()` 仅统计 status=pending；`_config_builder.py` 传 `pending_action_ttl_seconds`；`spot_overweight` 在 `orchestration_view.enabled_strategies` 无现货策略时降级 info+actionable=False（不生成 alert_action），可执行时保持 warning；`config.yaml` 增 `allocation_target_ttl_seconds: 1800`、`pending_action_ttl_seconds: 86400`、趋势守卫 `min_utilization/min_step`。
- 验证：新增 `tests/unit/test_r278_agi_capability_hardening.py` 19 例（棘轮阻断回拉/允许朝目标移动/增配下限/过期忽略、部署器登记覆盖与已在目标刷新、scheduler 权重快照过滤、utilization_rising 微噪声与最小步长不触发/有效上升触发、趋势守卫默认与覆盖、实时 HHI 覆盖陈旧快照/无 provider 回退/告警字段/实时 HHI 抑制告警、pending 过期/审计计数/0 TTL 禁用/summary 仅计 pending/route 自动清理、spot_overweight 不可执行降级 info 与可执行 warning）；定向 r278 19 passed、10 文件 781 passed；complexity 显式 `--update` 刷新基线（620 文件/283854 LOC，+266 LOC，超长函数 107 不变）、architecture PASS（21/1）、blocking_rest_guard PASS（9，敏感方法 41）、transitive 存量 9 未新增、dependency 0、init_residue 0；全量回归 9885 passed/1 skipped/0 failed/481.63s。
- 边界与观察：系统仍运行（boot commit 732ca2a，心跳 pid=23316），本轮未重启，新代码需确认后装载；未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push。重启后观察：①grid 权重在 AGI 减配后不再被 DynamicAllocator 拉回 0.5，逐周期向 0.1 收敛（约 3–4 周期），到目标后 already_at_target 刷新覆盖 TTL；②0.4% 水平不再出现 `utilization_rising`；③`high_concentration` 告警消失（实时 HHI≈0.50）且带 `concentration_source=live_allocations`；④首轮 route 将 2 条 2026-10-16 僵尸 pending 标 expired 并发布 `AGI_ACTION_EXPIRED`，`pending_actions_stale` 消失，`spot_overweight` 降为 info 不再生成 alert_action。证据见 `docs/ops/_r278_agi_capability_hardening.out` 与 `docs/ops/_r278_full_regression.txt`。


四十二、r279 AGI 剩余 P2 深化：plan/实际权重双口径 + 低成交期代理反馈 + advisory 闭环（14:20–14:32，系统运行中实施，未重启）
- 依据（用户确认实施剩余 P2 三项；实盘 cycle 7262）：①plan 与实际部署双口径——`coordination: planned=[grid], unallocated=[ema_trend], coverage=0.5`，`allocation_plan` 仅 grid（target 1.0）而 `_dynamic_allocations` 为 grid≈0.49/ema≈0.51，动作生成器看 plan 权重、部署器看实际权重，`enabled_strategy_unallocated` 常驻；②低成交期失明——grid `total_trades=2 < min_health_sample=10` → health=N/A，efficacy 去毒后 `samples=0/pending=0`，reflection `decision_quality=0.5/risk_appetite=0.4999`，offense/projection 全默认；③顶层联动/统筹 advisory 未闭环——`top_level_funding_rebalance`/`top_level_optimization_pause` 只发每周期 info/warning 无动作映射或豁免，`advisories` 仅字符串列表。
- 修复：①双口径统一：`_perception.py` `_apply_live_concentration(contrib, perception)` 写入 `perception["allocation_weights"]`；`_coordination.py` 新增 `reconcile_plan_with_live_weights`（无 24h 贡献的启用策略按实时权重作为观测权重纳入 plan 并按剩余份额等比缩放既有计划权重，无实时权重则 0 权重观测纳入，输出 `plan_actual_reconciled`/`cold_start_strategies`/`plan_actual_max_gap`/`plan_actual_weights`），`_decision_core.py` 在分配计划生成后调用；`apply_coordination_to_decision` 输出 `coordination.plan_actual_weights`，max_gap>0.15 时 advisories 增加 `plan_actual_weight_gap`；`enabled_strategy_unallocated` 带 `observed_weights` 与「已按实时权重纳入分配计划」文案、冷却 3600s。②代理反馈：新增 `_proxy_feedback.py` `build_proxy_feedback`（execution_success 0.3 排除通知类、alert_resolution 0.2、utilization_gap 0.2、weight_tracking 0.2、projection_accuracy 0.1，按可用分量归一，无信号 available=False/score=None）；`_perception.py` `_attach_proxy_feedback` 挂载 `proxy_feedback`；`_lifecycle_reflection.py` `_reflect` 输出 `reflection.proxy_feedback`/`health_measurable`/`score_source`，健康度不可测且代理可用时以代理温和驱动 `decision_quality`（0.5+(score-0.5)×0.6，钳 [0.2,0.8]）与 `risk_appetite`（0.5×base+0.5×proxy_appetite，proxy_appetite 钳 [0.4,0.6]），并记录告警类型/利用率 gap/推算准确度供下周期；`_action_efficacy.py` 新增 `metric="proxy_feedback"`，健康度不可测时回退代理分数登记基线（r277 去毒逻辑不变）。③advisory 闭环：`_coordination.py` 新增 `ADVISORY_RULES`/`advisory_rule`/`_advisory_cooldown_ready`——funding_rebalance=observe_only+no_top_level_rebalance_executor 豁免 3600s；optimization_pause=alert_throttled+ops_review_required 豁免 3600s；pending_actions_stale=actionable+action_type=pending_cleanup+handler=restricted_channel.expire_stale_pending 冷却 300s；enabled_strategy_unallocated=cold_start_observation_in_plan 豁免 3600s；plan_actual_weight_gap=reconciled_in_plan 豁免；`apply_coordination_to_decision` 新增 `advisory_plan`（open/waived+规则元数据），rationale 追加豁免/处理器说明并保持 `advisories` 字符串列表兼容。
- 验证：新增 `tests/unit/test_r279_agi_p2_hardening.py` 14 例；定向 r279 14 passed、r279+r278+r277+r263+quant_agi_orchestrator+action_efficacy+r276+restricted_execution_channel+adaptive_strategy_updates+r273 780 passed；complexity 显式 `--update` 刷新基线（621 文件/284329 LOC，+475 LOC，新增 `_proxy_feedback.py`，超长函数 107 不变）、architecture PASS（21/1）、blocking_rest_guard PASS（9，敏感方法 41）、transitive 存量 9 未新增、dependency 0、init_residue 0；全量回归 9899 passed/1 skipped/0 failed/476.54s（运行中执行）。
- 边界与观察：系统仍运行（boot commit 732ca2a，心跳 pid=23316），本轮未重启，r278+r279 新代码均需确认后装载；未改密钥/DB/杠杆/仓位上限/风控阈值/白名单，未 push。重启后观察：①`planned=[grid, ema_trend]`、`unallocated=[]`、`coverage=1.0`、`plan_actual_weights` max_gap≈0、`enabled_strategy_unallocated` 带 observed_weights 且每小时至多一次；②health=N/A 时 `score_source=proxy`、proxy_feedback 五分量逐步可用、`decision_quality/risk_appetite` 不再恒为 0.5/0.4999、efficacy 可登记 proxy_feedback 样本；③advisories 按冷却至多每小时一次并显式 waived/waiver_reason，`advisory_plan` 标注 open/waived，pending stale 带 pending_cleanup 映射。证据见 `docs/ops/_r279_agi_p2_hardening.out` 与 `docs/ops/_r279_full_regression.txt`。
