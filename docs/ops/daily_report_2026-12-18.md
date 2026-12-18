【每日巡检日报】2026-12-18

> 本日包含：①08:41:07 外部/操作者 start.py 启动装载 HEAD 6503bbb（engine pid 21660／boot 6503bbb／tree_clean=true；dashboard 30028→27580 加载 r190 路由）；②08:43–08:47 r190 开单验证审计链聚合补全只读装载验收（未二次重启）：API `/api/verification/trace/<trace_id>` 实机返回六阶段 `stage_status`＋`missing_text`（三态缺失原因 no_match／source_missing／source_unreadable），`/` 静态页含 `body.missing_text` 与原 query-note；240s 观察窗 8 样本健康稳定、窗口零新订单、零 HLS 信号；③窗口内 08:45:57 出现外部手动仓 MMT-USDT-SWAP short −915（10x cross，保证金≈123.7U，非本系统），系统按纪律识别 orphan_position → 未自动平仓 → 自动登记 manual_override（count 5）→ 全局风控/心跳补挂/止损注册全部 skipped（不触碰），单币 margin ratio 25.05–25.20%>25% WARN、#497 upl 不计入引擎盈亏；请操作者核对；证据 `docs/ops/_r190_verification_audit_chain_load_acceptance.out` 。

一、结论摘要

- **r190 装载验收（08:41–08:47；HEAD 6503bbb；engine pid 21660／boot 6503bbb／tree_clean=true；只读，未二次重启；用户「装载」）**：检查发现运行栈已于 2026-12-18 08:41:07 由 start.py 重启装载（startup_status：phase=running、main_ready=true、dashboard_ready=true、elapsed=18s、launcher_pid=3992、parent_pid=22596、argv=['start.py']、started_at=08:41:07.820321、dirty_tree clean；watchdog 周期覆盖写后 launcher 留痕保留）；新 engine pid=21660 boot `6503bbb` recorded 08:41:11 tree_clean=true dirty_count=0 config_dirty=[]；dashboard pid 30028→27580 同步加载 r190 路由。r190 实机验收：`/api/health` 200（24ms，ok/healthy/running hb_age=3 restart=0）；`/api/verification/recent?limit=3&days=7` 200（48ms）count=3；`/api/verification/trace/evt-mxs9q995-00013` 200（237ms）返回 `stage_status`（六项）＋`missing_text`（「缺失阶段：审计链决策（无匹配记录）、orders（无匹配记录）、fill_quality（无匹配记录）、trades（无匹配记录）」）；未知 trace 200（241ms）found=False、六阶段全 no_match、missing_text 列全六阶段；`GET /` 200 len=254121 含 `body.missing_text` 与面板 query-note 原文。240s 观察窗 8 样本（08:43:44–08:47:17）：health 200、restart=0、risk writer=21660 paused=False eq 495.2888（样本7 491.3825 因外部 MMT 手动仓；engine_equity 495.2888）、cond 0/0/0、kill_switch false applied:proof_verified、orders.db 恒 `{cancelled:589, filled:2055, rejected:15460}` m18104（窗口零新订单）、log lines(pidsince)=2277 WARN=150 ERR=4 CRIT=7 traceback=0 opened=0 closed=0、HLS live 窗口 0 信号；ERR 4＝TimeoutError 3＋MMT 框架外持仓检测 1；CRIT 7＝#486 1＋#129 正解A 4＋orphan_position Alert 1＋manual-override-scope skip 1。**窗口内外部手动仓**：08:45:57 出现 MMT-USDT-SWAP short −915（10x cross，avgPx 0.1346/mark 0.1352/upl −5.49，保证金≈123.7U，非本系统开单），系统按纪律识别 orphan_position 未自动平仓→自动登记 manual_override（count 5）→全局风控/心跳补挂/止损注册全部 skipped（不撤不改不碰）；单币 margin ratio 25.05–25.20%>25% WARN、#497 upl 不计入引擎盈亏；账户 cash 495.0243 avail 365.8263 frozen 123.708 eq 489.5343、risk current_equity 491.3825 engine_equity 495.2888；**若非你本人开仓请立即核对**。隔夜既有（非本轮窗口）：旧引擎 boot 0853e4d/HLS live 产生 HLS 7 笔 XRP 实盘平仓净 −0.2139、orders.db 17960→18104（+144）、trading.db 858→876（+18）；旧 idle start.py 壳 [16724,35616] 留存待下次 stop.py 清理。未改代码/config/.env/data、未下单/撤单/划转/补挂、未触碰 MMT 手动仓、未 push；回滚目标 43292ca；证据 `docs/ops/_r190_verification_audit_chain_load_acceptance.out`。

二、运行状态

- 当前 engine pid=21660（boot 6503bbb，tree_clean=true）、watchdog 36064→34980、dashboard 30028→27580；health 200 ok/healthy/running；heartbeat uptime≈370s（08:47:30）；git HEAD=6503bbbf8505，工作树干净。

三、风控与资金

- kill_switch enabled=false（applied:proof_verified 保持）；risk paused=False；engine_equity 495.2888／current_equity 491.3825／effective_peak 495.2888；manual_override 5 条（新增 MMT-USDT-SWAP:short，08:46:00 自动登记）；manual_protection protected=['MMT-USDT-SWAP'] coverage_ok=True ownership_ok=True degraded=False；外部 MMT 手动仓单币 margin ratio 25.05–25.20%>25% WARN。

四、异常与问题清单

- 窗口 ERR/CRIT：既有 TimeoutError 3、#486 1、#129 正解A 4；新增外部手动仓 MMT orphan_position（08:45:59 Alert/未自动平仓→白名单）1 ERROR＋2 CRITICAL（Alert＋manual-override-scope skip）；均为外部仓处置流程按设计运行，未触碰手动仓。

五、本日改动与验证结果

- **r190 装载验收（本次 docs-only 提交，不重跑回归/四门禁）**：新增 `docs/ops/_r190_verification_audit_chain_load_acceptance.out`（[A]–[G]：装载事实（08:41:07 start.py，launcher 留痕保留）、进程树、r190 实机 API/HTML 验收、240s 观察窗 8 样本、MMT 外部手动仓事件全链与处置、ERR/CRIT 逐条、final probe/check/verify、残余与边界）；更新 `docs/ops_action_ledger.md`（顶部 2026-12-18 08:50 摘要行＋文末明细节段）并新建 `docs/ops/daily_report_2026-12-18.md`。提交信息 `docs(r190): r190 装载验收（engine 21660，boot 6503bbb；只读，未二次重启）`；台账候选行未转义竖线恒 5；docs-only 不改代码/测试/config/.env；提交后 commit_msg_guard／ledger_row_gate(--evidence＋默认) 复核；未二次 stop→start（栈已运行 6503bbb）、未触碰 MMT 手动仓、未 push。

六、今日计划与待确认项

- **待确认项**：①MMT-USDT-SWAP short −915（10x cross，08:45:57 出现，保证金≈123.7U，单币 margin ratio 25%+）是否为操作者本人手动开仓？系统已自动登记 manual_override 且不补 SL/不撤单/不平仓，请核对并在交易所侧自行管理风险；②隔夜 HLS live 7 笔 XRP 实盘平仓（净 −0.2139 USDT）与旧 idle start.py 壳 [16724,35616] 是否需清理/复核；③如需只重启看板/清理旧壳请另行发令。
- **自主闭环项**：只读续观运行栈（engine 21660／boot 6503bbb）：health 200、restart_count=0、MMT 白名单保护（心跳补挂/止损注册跳过日志持续）、#497 外部仓 upl 不计入引擎盈亏、单币 margin ratio 告警是否持续；HLS live 后续自然信号/订单与 r190 看板开单验证页签实机使用反馈；异常即停手报告，不写 data、不运行 start.py。
