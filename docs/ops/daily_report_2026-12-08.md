# 日报 2026-12-08

## 一、r127 启动同步成交张数崩溃修复（已提交 `add7384`，未装载）

- 指令「授权执行，JCT −203是手动仓位」：只授权修复 `OrderStartupSynchronizer` 崩溃点；整栈未拉起（自动交易恢复属运营者单独确认项）。
- 根因：12-07 13:15–13:17 三次启动崩溃循环 `AttributeError: 'OrderStartupSynchronizer' object has no attribute '_contracts_to_coins'`——该方法只在 `OrderPatrolService` 上。两处误调：run() 匹配分支（直接抛出）、`_resolve_missing_local()`（被 except 吞掉→dirty_orders 关闸）。触发条件＝非正常停机后的恢复路径（本地未完结单与交易所挂单匹配）。
- 修复（`execution/order_persistence.py` 两处各 1 行）：改用同文件 L944 既有模块级 `_contracts_to_coins_helper`；状态机/闸门/告警零改动；净增 0 行（4/4）。
- 红证：`docs/ops/_r127_startup_sync_red_proof.txt`（修复前 2 failed，实盘同款 AttributeError＋脏单关闸）；修复后定点 **33 passed**（新增 2＋相关 31）。
- 全量分片回归 `docs/ops/_regression_20261208_0914_chunked_final.txt`：**8417P / 3F / 0E / 0S**（起点 `add7384`、504 文件、20 桶、1278s、BelowNormal、guard **CLEAN**）。3F 全数归因：c01 freeze＋c13 census＝并行 r118 未提交 9 个 `orchestration/*` 净增 +415（numstat 逐文件 net 14/29/55/210/39/3/57/7/1 与门禁 [B] 一致，本轮零交集、未 `--update`）；c10＝常驻 #498。本轮测试在 c17 桶内 0 红。
- 边界：未动阈值/资金/杠杆/委托/`config.yaml`；未触碰用户手动仓位（ETH-USDT-SWAP 空 1.73 与 09:11 外部 reduce-only 单）与任何订单。
- 实况探针 `docs/ops/_r127_live_probe_20261208.txt`：本仓无引擎/看板进程；交易所仅 ETH 空 1.73（cross 50x）；JCT 已不在场；`risk_status.json` 已被改写为 `is_paused=false`（12-07 15:03）。

## 二、12-07 13:36 整栈停摆成因补证（只读，追加到 `docs/ops/_stack_outage_20261207_1336.txt` §6）

- 结论：**人为 hard-stop（start.py 菜单 2 / hard_stop() 路径）**，非崩溃、非关机、非计划任务。
- 证据：OS uptime 自 11-30（无重启）；System/Application 日志停栈时刻无关机/崩溃事件；13:35:54–13:36:0x PowerShell 控制台 5 秒内 10+ 密集启停＝四轮 `Stop-Process -Force` 循环特征；锁文件被清理（hard_stop 特有）；`data/stop_inflight.json` 无新记录（排除 stop.py）；两个 supervisor 计划任务 Disabled、`OKX_DailyCheck` 无关。
- 上下文：13:30:23 运营者干预置 paused；13:35:20–23 保证金率 33.8% 紧急告警、STRK −192.96%；停栈后 STRK 在交易所被手动平掉。无法从本机日志定位具体控制台/用户（无 4688/4104 审计）。

## 三、r128《核心交易模块深化》总体计划（只读分析＋文档，未启动引擎、未改交易代码）

- 交付：`docs/ops/_core_trading_deepening_plan.md`。模块地图（执行链/TP-SL 出场/风控对账/信号调度/监控告警/行情感知）＋逐模块现状盘点（台账债务归并）＋B1–B5 批次路线＋第一批（1a 全局趋势扫描＋1b 开单全链路验证）详细设计与验收指标＋待拍板 5 项。
- 新登记 **#520**（P2）：决策审计链因果回路断——`record_decision_execution`/`record_decision_outcome` 全仓零调用，6,060 条条目 `executed` 恒 false / `outcome` 恒 pending；条目无 trace_id；`trades.signal_id` 仅 16/266 非空。修法归入 B1/1b（context 增 trace_id＋事件侧回写）。
- 只读证据：`order_attempts` 210,981 行（signal_rejected 83,060／order_rejected 4,995／placed 1,632／filled 1,128／cancelled 348，18 层拒因）；`orders.db` filled 1,964 行中 1,520 行 `filled_quantity=0`（77%，#426/#432 仍活）；`fill_quality` 559；`trades` 266（trace_id 259 非空）；trace_id 实链正证（12-07 09:09 ETH 单 9 条事件同 evt id，经 `agi_order_context()` 透传）。
- 第一批验收要点：扫描 N=24 单轮 p95≤15s、周期 60s、覆盖率≥95%、30 天回放方向命中≥55%；验证 7 天窗≥99% 成交单有完整 trace 时间线、拒因 100% 可归因、页面 p95<1s；全量回归照常（外来 +415／#498 归因）。
- 边界：引擎不启动（运营者未点头）；不动 ETH-USDT-SWAP 手动空单 1.73 与外部挂单；不改策略/杠杆；密钥红线；r118 外来 WIP 不触碰；计划待运营者审核后再启动 B1。

## 四、r129 B1 落地：1a 全局趋势扫描＋1b 开单全链路验证（已提交 `8520d1b`，未装载、默认 off）

- 用户 12-08 拍板后当日完成：红证先行（@`61f3ec7` 仅测试 **37F/1P**）→ 修复（定点＋邻接 5 文件 **110 passed**）→ 全量回归（22 桶 **8477P/4F/0E/0S**，4F 全归因：c04 freeze＋c16 census×2＝复杂度基线未重锚（[A]+1654＝r118 外来 414＋本批 1240）、c17 #498；未 `--update`）→ 验收实测。
- 1a：Top-24 USDT 永续 / 60s / 只读；实跑 3 轮 **9.16/10.36/10.17s**（≤15s ✓、每轮 24/24、coverage 100%）；快照 `data/trend_scan_snapshot.json`＋GET `/api/trend/scan`；30 天回放 directional 2606：方向命中 **52.76% 未达 55%（FAIL，如实入档，不指标购物）**、strong 50.26%，decile **+2.1603%** ✓、flips **1.10** ✓ → 排序有正信号、方向命中不足，扫描器维持 off 展示态，模型迭代列后续批次。
- 1b：`DecisionContext.trace_id` 入哈希（旧链零影响）＋`record_decision_execution/outcome` 纯观测回写开关＋`decision/audit_writeback.py` 四事件回写＋`dashboard/verification_routes.py` trace/recent/summary 三 GET；7 天窗：trades **28/28**、placed 104/104、filled 100/100、cancelled 7/7、拒因 **21838/21838** 可归因；接口 p95：trace 659ms（8/8 found）/recent 85ms/summary 933ms/trend 534ms（全部 <1s）、POST 405。看板 SPA 加「全局趋势」「开单验证」两页签（结构校验过；JS 机检与浏览器端到端待看板重启）。
- 证据：`docs/ops/_r129_b1_acceptance_20261208.txt`、`docs/ops/_r129_b1_red_proof.txt`、`docs/ops/_regression_20261208_101756_chunked_final.txt`、回放报告 `docs/ops/trend_scan_backtest_20261208_1017.json`／`_1019.json`。
- 边界：未重启引擎/看板/watchdog、未下单/撤单/划转、未碰 ETH-USDT-SWAP 手动空单 1.73 与外部挂单、未改策略/杠杆/风控参数；`config.yaml` 仅追加 `trend_scan:` 段（enabled=false），外来 r118 9 文件＋give_back hunk 未代提交。待办：重启装载（用户签字）、trend_scan 启用单独签字、趋势模型迭代、r118 入库后基线重锚。

## 五、r129 装载执行：整栈重启（用户「按需要处理，授权执行」）

- 装前快照（只读交易所）：无栈进程、8080 空闲、kill_switch off、本地未完结单 0；**账户现场已与旧记录不同**——`CP-USDT-SWAP` 手动空 −61（20x isolated、liq 距现价约 3.9%）＋手动挂单 2 张（启动时），ETH-USDT-SWAP 空 1.73 已不在场；权益≈21.3 USDT（历史峰值曾 759/882）。全程未碰手动仓位与挂单。
- 10:56:40 `.venv/Scripts/python.exe start.py` 固定五步，**18s 整栈就绪**：watchdog 29428／引擎 27500（worker 24664）／Dashboard 14364（:8080）。启动同步 `local=0 exchange=2 aligned=0 inserted=2 dirty=0 ok=True`，两个外部手动单补录 `exchange_orphan`（只读、不撤不改），r127 崩溃点未复现——r129＋r127＋r126＋r125 守卫首次全部进活进程。
- **运行时装载证明**（引擎日志）：`MarketTrendScanner initialized (enabled=False, top_n=24, interval=60s)`、`DecisionAuditWriteback subscribed (order/trade events → audit chain)`；boot_fingerprint commit=`29cddfc`、role=engine、tree_digest=sha256:5dd0182f…（dirty=510＝外来 r118 工作区，指纹如实标注 ≠HEAD 签字）。
- **E2E 真实 HTTP**（Bearer 鉴权，不打印 token）：`/` 200 且两页签在；trend/scan 200/223ms rows=24；recent 39ms；summary 517ms；trace×8 全部 200 found=True **p95 431ms**；POST 405。全部 <1s。
- **启动即被存量回撤口径自动暂停**（约 2 分钟后）：`Max drawdown 95.39% exceeded 12%`（risk_status 存量 `peak_equity=759.35` vs `current_equity=21.62`）→ `_handle_max_drawdown` 全平 **0 个引擎仓**后 `_is_paused=True` 已写盘；对手动 CP 仓的减仓处置全部 `skipped:manual_override`，**仓位/挂单零触碰**；引擎 0 订单 0 成交（仅 REGIME_SWITCH×5＋signal_rejected×2），错误日志 10:58:52 后停止增长，栈稳定运行。
- 结论与待办：栈 UP 且安全（风控自动暂停、手动仓受保护、引擎不交易）；出金×峰值修复（4b269fb）已装载但**存量峰值 759 未校正⇒每次启动必暂停**；恢复交易需运营者先做历史峰值/出金对账后另行决定；trend_scan 仍为 off 展示态。证据并入 `docs/ops/_r129_b1_acceptance_20261208.txt` §5。

## 六、r130 AGI 能力分析与强化方向（只读分析＋文档，未改代码、未启动/装载）

- 指令「分析agi能力。深化分析强化方向」。交付 `docs/ops/_agi_capability_analysis_20261208.md`：四层能力地图（编排器 11 mixin/14,721 行、受限执行通道、信号侧审计代理、TopLevelAGI）＋逐层运行时证据＋资金链正证＋强化方向 S1–S6；新登记 **#521–#526**。
- 关键数字（窗口 12-05T18:03→12-08T11:30）：动作历史 deployed 77＝reallocate 62／param_adjust 10／pause 3／resume 2；11:1x 窗 processing 205（14.5%，179 陈旧），11:30 一轮写入后文件滚动重写为 1,008 条、旧泄漏被截掉；pending 2 条自 **2026-10-16** 挂起 53 天。近 200 周期动作 2,623 alert_action（87.4%）。
- 信号侧（7d）：`order_attempts` REGIME_SWITCH 37,226／signal_rejected 19,816／order_rejected 1,877（intelligent_agent **1,834**）／order_placed 104／order_filled 100／cancelled 7。Agent 1,834 拒因＝#496 组合 **1,185（64.6%）**（紧急 regime 845＋未知 regime 340）＋sideways conf<0.55 645＋超时 4；对 placed 104 的拦截比 17.6:1（非严格串行分母，见文档口径）。
- 动作有效性：300 样本 improve 16%（48）；param_adjust **0/48 改善、18 恶化**；`param_restore suppressed: action efficacy too` 已实际拦截 restore，但生成端未限流。12-05 18:08–20:45 出现每 5 分钟 3–4 条同策略重复 param_adjust、全部未部署且失败原因不入账。
- 资金链正证：`allocation` 乘入 `risk_fraction`（`core/adaptive_position_sizer.py:312`）路径成立；但 `config.yaml` `nano_equity_threshold: 500`＋AGI equity 读数 18.67 ⇒ 专一模式 ON，`_risk_monitor.py:160–165` 将 sizing allocation 覆盖为 spot_grid=1.0/其余=0 ⇒ AGI 权重当前不触达 sizing（#524）；`_dynamic_allocations` 内存态、重启归零（`risk/adaptive_controller.py:119/385`）。
- 一致性问题（#523）：`agi_orchestrator_state.json` paused=['ema_trend']（10:57:06 恢复）vs `strategy_manager/state.json`（11:27）六策略全 running；pause 集合构造期 add 未与部署结果绑定（`_action_dispatch.py:841`／`_guard_actions.py:2511`），manager 生命周期 persist 只写不读；12-07 当日 pause/resume 5 次；今日 health_insufficient 告警在场却未发 resume。
- 权益口径（#524/#502 族）：AGI 同源权益 12-06 23:31=611.51 → 12-08 11:03=20.92 → 11:25=18.67（停机期无成交，切换归因未做）；risk_status 同时存在 peak 759.35／engine_peak 461.22／effective_peak 21.33／current 19.81。
- 安全偏离在册：实盘 `agi_orchestrator.autonomous: true`＋`always_require_confirmation: []` 使 HIGH 风险 reallocate 自动执行（代码缺省 `["reallocate"]`）；当前 77 次 deployed 全为降风险方向，增权另被 `capital_reconciliation_failed` 拦截。
- 边界：只读（SQL/JSON/日志/源码走读），未改代码/配置/参数、未下单/撤单/划转、未触碰手动仓位与外部挂单、未重启；r118 外来 WIP 不触碰不代提交。r118 落地后需按文档口径复核 §3/§4。

## 七、r131 长期强化方向（只读分析＋文档，未改代码、未重启、未改暂停/L0）

- 指令「深化分析交易系统，给出长期强化方向」：交付 `docs/ops/_core_trading_longterm_direction.md`（六节：系统级诊断／弱点地图 W0–W12／长期方向 D1–D6／B1–B5 映射＋90 天双周路线／七项拍板／专项 6.1–6.3），原始统计与复现命令 `docs/ops/_core_trading_longterm_evidence_20261208.txt`。全程只读（sqlite `mode=ro`、日志 grep、12:28 交易所只读快照），未下单/撤单/划转、未改代码/配置/阈值、未重启。
- 诊断口径（可复现）：order_attempts 211,723（REGIME_SWITCH 120,337＝56.8%／signal_rejected 83,280／order_rejected 4,995／placed 1,633／filled 1,129；近 7 天 placed 105/filled 101）；trades 266 笔净 +19.60、成本 15.46≈毛利 44.1%、MFE 有值 26/266＝9.8%；orders.db filled 1,965 中 `filled_quantity=0` 1,521（77.4%）、12-01 以来 93/102（91.2%）；pnl_reconciliation 1,543 行 gap_alert 933（60.5%）；alert_delivery 31,693 条 delivered 730（2.3%）/no_channel 27,711（87.4%）/failed_all_channels 66；decision_audit_chain 6,060 条 executed 全 false/outcome 全 pending/trace_id 0/末条 12-06T22:46；复杂度 557 文件/266,251 LOC/102 个 ≥150 行函数；最近全量回归 8,477P/4F 全归因；备份 45 份 4.2GB 全本地。
- 外部资金流（11-22 起 20 条）：提现 −797.54、入金 +1,382.37、净 +584.83；同额一进一出（128.93/128.93、158.60/158.89、153.70 前后）疑为账户间划转；r122「出金×峰值」修复已装载，但峰值口径未收敛（909.50/759.35/461.22/21.33 并存）＝每次启动必暂停的根因。用户「提现/入金不计入 PnL 与回撤」约束已纳入方向 D1 设计（外部流永不计入、划转成对抵消、全部峰值同源、peak_repair 签字流程）。
- **#527（P0 新登记）**：11:58 暂停态下 `trading_recovery` 把新出现的外部口径 BTW 空仓减半（24→12，市价买 12 张 ordId 4167457483147423745、trace `evt-mxe65zc7-00172`），manual_override 登记晚 0.4s（11:58:31.866）；与 AZTEC 11-16 误吃 24 张同族。交易所现全平（用户操作），但 recovery 不受 pause 阻断、新仓登记竞态仍在；隔离策略入 §5 待拍板。
- 专项 6.1：B1 52.76% 判为验收口径错配＋五态标签未校准（strong 50.26%<weak 55.55%、ADX≥25 最低 49.81%、decile +2.16% 与 flips 1.10 已达标）；选项 A 改 rank/decile 验收（推荐）/B 90–120 天预注册 horizon 校准；扫描器维持 off。
- 专项 6.2：95.39% 暂停＝提现口径与历史 engine 峰值未对账叠加（10:57 startup 97.67%→effective reset；10:58:23 提现 150.15；10:58:34 三峰下移；10:58:36 仍以 engine_peak 461.22 判定，而文案打印 effective 21.33 与之矛盾）。暂停保持不动；恢复前提＝峰值/外部流对账＋证据化 peak_repair（须签字）＋#527 修复或风险确认＋手动仓登记策略＋L0 决定＋签名回执。
- 90 天路线：W1–2 口径矩阵＋外部流 v2 规格＋#527 红证；W3–4 Equity Ledger 设计＋对账消费者 MVP＋filled 红证；W5–6 filled 修复装载＋#520 首笔实盘正证＋B1 校准预注册；W7–8 延迟预算＋纸面镜像 MVP＋成本模型对齐；W9–10 恢复演练＋B2 收尾＋B3 TP/SL 方案；W11–12 季度 KPI 复盘＋异地备份演练。
- 边界与现状：引擎运行中＋自动暂停、L0 操作者 11:21 武装，均未改；交易所 12:28 快照 POSITIONS []/PENDING []/ALGO []、totalEq 21.9538；外来 r118 WIP 与 r130 提交（a734461）不触碰不代提交。待拍板七项见文档 §5（其中 5 项已于 r132 拍板，见 §八；原 §5 已重构为 §5.1 决策记录／§5.2 仍待拍板）。

## 八、r132 拍板执行：手动仓隔离修复＋B1 验收口径＋告警 ledger_only（代码变更，未重启）

- 指令：按 5 项拍板逐项执行（①B1 选项 A ②恢复清单制 ③手动仓隔离 ④告警 ledger_only ⑤quality_first）；代码变更红证先行、测试＋全量回归、提交合入；引擎不重启、不停看板；暂停/L0/手动仓不动。
- ① **#527 手动仓隔离（红证先行）**：新增 `tests/unit/test_r132_recovery_engine_ownership.py`；修复前树红证 7F/2P（外部 BTW short −24 被减 12 张、引擎台账零读取；2P＝引擎仓仍处置的反向护栏）→ `docs/ops/_r132_recovery_isolation_red_proof.txt`。修复 `services/trading_recovery.py`：`TradingRecoveryService` 注入 `EngineBookReader` 正面归属门——减仓与全平在处置前读引擎持仓台账（`strategy_name` 有真实署名的未平仓 symbol 集合），**不在台账的 symbol 一律跳过**（`[#527]` 回执不限频），**台账不可读 ⇒ fail-closed 整批跳过**；白名单（#190）保留为第二道防线（覆盖登记竞态）。r41 旧用例注入假台账保持原语义；修复后 9 新用例全绿＋r41 26 绿＝35 passed，recovery 相关另 4 文件 42 passed。
- ② **B1 验收口径（选项 A）**：`scripts/validate_trend_scan.py` verdict 改为 `acceptance_ok = decile_spread_ok && flips_ok`，hit_rate 52.76%（strong 50.26%）降为信息项（打印 `[info]`、不决定退出码），报告 JSON 增 `acceptance=rank_decile`＋`acceptance_note`；`tests/unit/test_r132_trend_scan_acceptance.py` 6 绿（含「12-07 实盘回放那组数在新口径下 PASS」的直接断言）。扫描器维持 off、default 不接交易门。
- ③ **告警 ledger_only**：`config.yaml` `allow_live_without_delivery: true`（注释含 2026-12-08 拍板，hunk 级提交、不代提 r118 give_back/arbitrage hunk）；新增只读端点 `GET /api/alerts/delivery_recent`（tail `alert_delivery.jsonl`＋`alerts_failed/` 文件与最新落盘，limit≤500）＋看板风险页「告警投递账本」面板（60s 低频、只读）；`tests/unit/test_r132_alert_ledger_only.py` 9 绿（override 正向＋关闭后仍 fail-closed 的反向断言）。实测端点 200，今日回执如实显示 `no_channel_configured`——ledger_only 就是当前现状。
- ④ **恢复清单推进（可签字状态）**：新出 `docs/ops/_r132_flow_peak_reconcile.md`——20 条外部流逐笔对账（合计 −797.54/+1,382.37/净 +584.83 与证据一致）＋两处未归因缺口 **−218.98**（12-02→12-05）与 **−440.05**（12-06 22:37→12-08 10:58，含 12-07 硬停与 JCT/STRK 手动平仓）＋流调整峰值 244.52 与引擎归属口径（trades 净 +19.60、权益 21.95＞初始 21.53 ⇒ 回撤≈0）的对照＋peak_repair 签字提案（四峰重置为 ≈21.95，或备选先修 engine_peak）。清单状态：①对账表已产出（剩 −440.05 账单级归属）②提案已成形待签 ③#527 代码已修（装载等下次启动）④手动仓登记＝代码门为主＋白名单为辅（待您一句确认）⑤L0 待决定 ⑥签名回执未开始。
- ⑤ **文档**：`_core_trading_longterm_direction.md` 增 §5.1 决策记录（5 项）、§5.3 恢复清单状态；§4 加 quality_first 注记（D1–D4 优先、D5/D6 顺延）；§6.1 标注选项 A 已采纳；§6.3/§7 更新 r132 边界。
- 全量回归：run_id `20261208_1305_chunked`（22 桶，BelowNormal，511 files，1,235s，mutation CLEAN）＝ **8,515 passed / 4 failed / 0 error / 0 skip**（`docs/ops/_regression_20261208_1305_chunked_final.txt`）；4 红全归因——c05 复杂度冻结（[A] 共享树净增 +1,803：本批冻结口径内 +149＝trading_recovery +54／alerts_routes +95，validate 在 scripts/ 不计；外来 r118 8 py 净 +414；其余约 +1,240 为共享树其他会话 WIP；[B] 点名本批 2 文件；[C] register_routes +19）、c16 普查分母 ×2（557 vs 冻结 553，共享树漂移）、c17 #498 常驻；未 `--update`。红数较上轮（8,477P/4F）不变。
- 边界：引擎/看板/watchdog 未重启（新代码装载等下次签字）；未下单/撤单/划转；未动暂停、L0、交易所手动仓与挂单；r118 外来 WIP（9 py＋config give_back hunk＋`_r118_*` 文档）不触碰不代提交；密钥红线不变。

## 九、r133 B2 批次：执行链与订单生命周期（#426 修复＋延迟基线＋状态机方案＋纸面镜像，代码变更，未重启）

- 指令：B2 六项——①filled_quantity=0 专项（体检→根因→修复→验收）②延迟量化＋≤5s 改造点 ③状态机单一权威方案 ④纸面镜像 MVP ⑤W1-2 账本口径矩阵＋外部流 v2 规格 ⑥−440.05 只读归因。约束不变：引擎/看板/watchdog 不重启、暂停/L0/手动仓不动、不下单/撤单/划转、装载留签字。
- ① **#426**：orders.db 16,548 行，filled×0＝1,521/1,965（77.4%），12-01 以来 93/102（91.2%）；分布弥漫（XRP 31/36、BTC 28/30、ETH 22/24；limit 51/55、market 42/47；trend 51/56、ema_trend 27/29…）⇒ 终态落盘路径问题。根因＝`_order_tracking` 算出币数成交量但从未回写 `order_info["filled_quantity"]`，唯一终态落盘点 `_persist_order_terminal` 把未知塌成 0（违反 #206 None 语义），sync/巡检不改写终态行。修复四分支回写（filled／部分成交／超时撤单／交易所撤单）＋终态未知保持 None；红证 4F→4P，定向 21P 全绿。验收（装载后）：新 filled 行 filled_quantity>0 ≥99%、抽查误差 ≤1e-9、撤单有成交必须 >0。
- ② **延迟新基线**（12-01→08 日志逐笔重建）：A 队列 1,939 笔 p50 0.10s/p95 0.20s；B 门禁链 113 笔 p50 19.87s/p90 36.44s/p95 37.83s；C REST ack 105 笔 p50 2.02s/p95 6.49s；端到端 p50 22.84s/p95 40.09s（r128 的 4.2/13.3s 为 trace_id 全 0 的决策审计口径、不可复核）。B 段 ≈20.7s/单，前五：update_status 尾部 650s、滑点取价 362s、设杠杆 REST 303＋203s、指纹掩码尾部 215＋139s、create_order 尾部 161s。L1–L8 改造点＋≤5s 预算（队列 0.3／本地 0.5／报价 0.5／风控 0.7／REST 2.5／余量 0.5）；验收（装载后）p50≤3s、p95≤5s。
- ③ **状态机**：物理写者已是 `OrderStore.transition_status`，但五路调用方规则不一（failed→CANCELLED vs REJECTED、永不写 PARTIAL_FILLED、无 status_source、无单飞租约、时间基准不一）；P1 `apply_exchange_observation`＋status_source（≈1.5d）／P2 观测租约（≈1d）／P3 投影统一归 B4，本轮不改。
- ④ **纸面镜像 MVP**：`execution/shadow_mirror.py`（off/shadow/mirror，默认 off 零行为变化；shadow 只记录不下单、REJECTED shadow_mode、交易所零委托；mirror 记录后照常下单）＋JSONL 账本 fail-open＋挂载点（全部门禁后、place_order 前）＋只读报告 `scripts/ops/shadow_mirror_report.py`；5 测试绿。验收（启用 24h）：shadow 零委托 100%、mirror 覆盖 ≥99%、漂移 p50≤10bp/p90≤30bp、off 零侵入。
- ⑤ **文档线**：`docs/ops/_r133_ledger_metrics_matrix.md`——14 行账本口径矩阵＋四条统一规则（数量标单位、金额标含费与计价、看板数字可指矩阵、历史脏数据只标注不回写）；外部流 v2 规格（全量账单 JSONL、bill_id 去重、水位回放、class/成对划转、60s 采集、日对账 SLA、3 日超限告警、三阶段迁移）。纯文档不涉装载。
- ⑥ **−440.05 归因**（只读 /account/bills＋/asset/bills，证据 `docs/ops/_r133_bill_attribution_20261208.txt`）：窗口 86 条——成交 84 条 pnl −451.68＋fee −5.34、资金费 +0.27，合计 −456.75；STRK −316.00（54 条）、ETH −237.78（8 条）、PIEVERSE +59.35、AZTEC +35.16、JCT +2.52；资产账单净 0；残差 +16.70。结论：暂停/硬停期间手动/框架外平仓与费用，无未记录划转；peak_repair 签字项不变，−218.98 同法可补。
- 观察（非本轮操作，未重启）：看板自 **14:56:42** 起停止监听——`dashboard_run_20261208.log` 末条 HTTP 请求 14:56:42，8080 现无监听；引擎与 watchdog 日志分别止于 14:57:48／14:56:46（`risk_status.json` 末写 14:57），当前无引擎/看板/watchdog 进程，仅 14:57:44 遗留的 start.py 控制台（PID 18572/3752）。停机前最后一条为「Trading paused (Max drawdown exceeded)」。按约束未重启，恢复走签名启动流程；本轮全部工作为只读分析＋离线代码/测试（回归在栈外运行）。
- **全量回归（两轮，clean stamp）**：首轮 run_id `20261208_151049_chunked`＝8,502P/11F（11 红＝6 台账证据未入库的暂存次序瞬态＋1 init-residue 真实新红已修复＋4 已知）；修复＋提交 bd67727 后第二轮 run_id `20261208_153407_chunked`（22 桶 1,181s，8,513 items，mutation guard CLEAN at bd67727）＝ **8,509 passed / 4 failed / 0 error / 0 skip**，4 红全为已知项并逐条归因（c04 复杂度冻结 [A]+1,936 共享树漂移含本批 +139；c16 普查分母 ×2 558 vs 553；c17 #498 常驻），未 `--update`。结果 `docs/ops/_regression_20261208_153407_chunked_final.txt`。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；r118 外来 WIP（8 py＋config give_back hunk＋`_r118_*` 文档）不触碰不代提交；密钥红线不变。装载注意：#426 修复随下次签字重启生效；纸面镜像默认 off 无行为变化；②③纯方案、⑤纯文档。

## 十、r134 B3 批次：TP/SL 与出场体系结构性重做（只读体检＋MFE 采集修复＋P1–P4 方案，代码变更，未重启）

- 指令：B3 三项——只读体检（TP/SL 结构与触发率、MFE/MAE 采集率从 9.8% 修起、成本占比 44% 分解、出场路径分布）；带验收指标的结构改造方案（MFE 修复类独立小修红证先行直接做，动出场行为只出方案不装载）；确认 W1-2 文档进度。
- **① 体检（只读，266 笔＋60,050 采样，全文 `docs/ops/_r134_b3_tpsl_exits.md` §2）**：出场 30d n=117——TP 直接 24（20.5%，净 +3.10）／保本停 30（25.6%，+0.42）／止损 20（17.1%，−3.85，胜 15%）／分批 13（11.1%）／移动 11（9.4%）／网格 9（7.7%）／风控减仓 6（5.1%，−2.17）；**保护性提前退出 46.2%＝TP 直接触发的 2.3 倍**。MFE 名义占比 p50 0.44%／p90 4.27%（≥0.5% 到达 48%、≥1% 38%），**保本触发 0.9% 高于 MFE p50**；保本族 MFE p50 0.13%、SL 族 0.29%（入场质量问题）。成本：全期净 19.60＝毛利 35.06−成本 15.46（费 6.45＋滑点 4.90＋点差 2.94＋资金费 1.17）＝**44.1%**；30d 毛利 5.12−成本 4.52＝**88.3%**（费用占成本 60.6%）。MFE 采集全量 26/266＝**9.8%**（10/11 月 0%——采集器 c068b6f 12-05 上线；12 月 92.9%），缺口＝无快照平仓两路径。
- **② MFE/MAE 修复（红证先行，提交 058dca1）**：`get_position_history_between` 窗口采样＋`_reconstruct_excursions` 重建＋接两路径（兜底平仓始终重建；部分平仓仅双峰均 0 时重建，不覆盖既有峰值）＋`_load_history` 字符串时间归一；fail-open；红证 4F/1P→5P，定向相邻 33P；验收＝装载后新平仓行 mfe/mae 覆盖率 ≥99%。
- **③ 结构方案 P1–P4（未装载待签字）**：单一出场仲裁器（提前退出 ≤25%）／阶梯 TP 对齐 MFE（TP 触发 ≥35%）／保本/移动分层（捕获 p50 9.8%→≥40%）／成本前置期望门槛（成本/毛利 ≤30%）；总验收表见文档 §4。
- **④ W1-2 确认**：账本口径矩阵（14 行）＋外部流 v2 规格已在 bd67727 入库，无欠账。
- **全量回归（clean stamp at 058dca1）**：run_id `20261208_160821_chunked`（22 桶 1,224s，8,518 items，mutation guard CLEAN）＝ **8,514 passed / 4 failed / 0 error / 0 skip**；4 红全已知——c04 复杂度冻结（总 LOC +2,020＝外来 r118 +1,936＋本批 +84）／c16 普查分母 ×2／c17 #498；未 `--update`。结果 `docs/ops/_regression_20261208_160821_chunked_final.txt`。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；r118 外来 WIP 不触碰；密钥红线不变。装载注意：MFE 记账补全只填新 trades 行字段、不参与决策，随下次签字重启生效；P1–P4 未实施。

## 十一、r135 B4 批次：风控与对账/资金架构（D1 单一 Equity Ledger，只读体检＋设计方案＋两项只读对账小修，零生产变更，未重启）

- 指令：B4——①只读体检（单一 Equity Ledger 口径现状与缺口、暂停/恢复拆权现状、nano 档分层预算 #524 旁路）②带验收指标设计方案（外部流 v2 落地接口、峰值对账/peak_repair 流程化），先方案不动风控/资金行为 ③可独立小修走红证＋定向回归 ④−218.98 同法归因补账。
- **① 体检（只读，全文 `docs/ops/_r135_b4_risk_treasury.md` §1）**：当前权益 4 源一致——risk_status／equity_monitor／AGI 均 21.9721，account_history latest 21.97（engine_equity 21.1864 为外部流排除后的设计偏移，不入一致性集）。**峰值族四分母并存**：peak 759.35（来自 account_history MAX 909.50＠12-06 22:37:14.96，提现前约 6s）、effective_peak 21.33、engine_peak 461.22（r117 引擎连续段）、initial_capital 21.53；engine 模式回撤取 461.22 ⇒ 约 95.4% ⇒ **每次 boot 复活 max_drawdown 暂停（死螺旋）**，唯一解除通道＝签字 peak_repair（现提案 21.95，flow-adjusted 备选 244.52）。暂停/恢复：词表封闭（4 owner／5+5 收据）已核，缺口＝无 risk:drawdown 细分 owner、max_drawdown/hourly 处置不写 pause_time（无行为消费方，纯账本）、#523 paused_strategies 无对账出口。nano #524 旁路量化：_risk_monitor 静默把 dynamic_allocation 覆盖为 1.0/0.0、evaluate_open 硬门（grid 472 拒）、独立 BTC 高价门阈 2,000（10,197 拒）、signal_rejected 累计 61,408（重放起点 12-06 23:15）；AGI 611.51→22.06 跳变已由 r132/r133 流归因解释，无隐匿资金流。
- **② 设计 E1–E5（未实施待签字）**：E1 单一 Equity Ledger（`data/equity_ledger.json` 一源出全部分母＋四读者切换＋≥3 天双写＋漂移≤0.5%）／E2 暂停恢复拆权（risk:drawdown owner＋pause_journal＋#523 alert-only）／E3 nano 显式优先级（focused＞tier＞组合＋allocation_decision 日志＋config 漂移修正）／E4 外部流 v2 落地接口（JSONL＋bill_id 去重＋水位回放＋60s＋日对账 SLA 残差绝对值≤max(1 USDT, 0.5%×权益)＋3 日 EXTERNAL_FLOW_GAP＋断流告警）／E5 peak_repair 流程化（只读提案→签字文件→boot 消费→repair_id 溯源，提案幂等）。8 项验收指标总表见文档 §6。
- **③ 小修（红证先行 9F→10P，提交 2c360a9）**：`scripts/ops/equity_caliber_audit.py`（多源口径审计，critical 时 exit 1；实跑 1 critical＋1 warning，正确反映死螺旋）＋`scripts/ops/_r135_bill_attribution.py`（begin/end 直查＋billId 游标＋archive 兜底，规避 ts 并列重复页早停）；测试 10 项；红证 `docs/ops/_r135_red_proof.txt`（含 transfer 语义修订的二次红线）。
- **④ −218.98 归因（只读 618 笔账单）**：type=2 成交 +124.09、type=5 强平 −179.31（清算瀑布主亏）、资金费 −0.05 ⇒ 已实现+费用 **−55.27（占 25.2%）**；主亏 BTC −44.24／ZEC −18.26／MSTR −15.73。type=1/6 划转 37 笔经四时刻权益探针证实内部零和、不入账；asset 8 笔全 0；**残差 −163.71**＝两端合成值时点差＋浮盈浮亏（DB 实测两端 −123.90、账单后残 −68.63），**无未记录划转**。证据 `docs/ops/_r135_bill_attribution_20261208.txt`。
- **全量回归（clean stamp at 2c360a9）**：run_id `20261208_170733_chunked`（22 桶 8,528 items，mutation guard CLEAN）＝ **8,524 passed / 4 failed / 0 error / 0 skip**；4 红全已知——c04 复杂度（[A] +2,020＝r118 外来 +1,936＋r134 已提交 +84，本批生产 0，不 `--update`）／c16 普查分母 558 vs 553 ×2／c17 #498。首跑 165330 被 Harness 默认 10min 超时截断（非代码问题），2h 超时复跑零新红。结果 `docs/ops/_regression_20261208_170733_chunked_final.txt`。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；r118 外来 WIP 不触碰；密钥红线不变（账单脚本仅只读 API）。装载注意：本批零运行时代码变更、无装载项；E1–E5 与 peak_repair 基准选择均待签字。

## 十二、r136 E5 批次：peak_repair 流程化（提案→签字→boot 校验消费→归档＋repair_id；代码提交 d64e519，未装载）

- 指令：用户三项拍板落地其一——peak_repair 基准＝A（21.95，max(current,initial)）按 E5 流程化实施（提案脚本→签字文件→boot 校验 hash→消费→归档＋repair_id），B 值（244.52）仅作看板/归因展示口径；E1–E5 按 E5→E2→E1→E4→E3 顺序（红证＋全量回归，不装载）。本批＝E5；E2 随后。
- **① 流程实施（红证先行 10P，提交 d64e519，7 文件 +834）**：`risk/peak_repair.py`——提案 canonical sha256 只覆盖 `{basis, values, superseded, note, evidence}` 五核心字段（sort_keys＋紧凑分隔符＋ensure_ascii=False；`created_at/schema/inputs/flow_adjusted/signature` 不入哈希）；`validate_signed_repair` 9 种拒因（missing_signature／hash_mismatch 等）；消费四步＝校验→归档 `data/peak_repair_applied/peak_repair_<id>.json`（payload＋applied{at,boot_pid,repair_id,source_path}）→journal `data/peak_repair_journal.jsonl`（repair_id 去重）→删除源文件，**归档失败不消费**；未签字/篡改隔离 `.rejected_%Y%m%dT%H%M%S` 零消费可复原；`repair_id="pr-"+sha[:12]`。`risk/global_risk.py` +47——`_initialize_equity` 在 r117 engine_peak 恢复后调 `_consume_peak_repair()`（三峰同置＋`risk_status.repair_id/peak_repair` 导出）；**未参与暂停/解除路径（#354 语义不变）**，无文件零行为变化。`scripts/ops/peak_repair_proposal.py`——只读生成、幂等同 sha。红证 `docs/ops/_r136_red_proof.txt`（ImportError→AttributeError→10P）＋未签字/篡改/已签三态端到端演练。
- **② 真实提案（待运营者签署）**：`docs/ops/peak_repair_proposal_20261208.json`——基准 A＝max(21.9721,21.5341)＝21.9721 三峰同置；superseded 759.347／21.3298／461.2169；sha256 `605a9d5a9a4ea38d7158b919aeaf97bcf6739dbfe7ead34875e3b0fcf79c3629` ⇒ repair_id `pr-605a9d5a9a4e`。签署＝复制为 `data/peak_repair.json`＋顶层追加 `signature{signed_by, signed_at}`、不改数值；boot 校验（hash over 五核心字段）→归档＋journal＋risk_status.repair_id；步骤/拒收恢复 `docs/ops/_r136_e5_peak_repair.md` §5。
- **③ 验收对照**：死螺旋复现 0（算术 21.9721/21.9721≈0.03%≪25%，待装载实测）／未签字/篡改 0 消费（隔离可复原）／repair 审计行三处溯源（归档＋journal＋repair_id，journal 重放幂等）／提案幂等同 sha／不代解暂停——均通过或待装载实测（对照表 §3）。
- **全量回归（clean stamp at d64e519）**：run_id `20261208_174901_chunked`（22 桶 8,538 items，mutation guard CLEAN）＝ **8,534 passed / 4 failed / 0 error / 0 skip**，结果 `docs/ops/_regression_20261208_174901_chunked_final.txt`。4 红全为已知项、零新红：c04 复杂度冻结（[A] 生产总 LOC +2,291＝264,597→266,888（共享树累计漂移；本批 numstat 生产净增 +460＝peak_repair.py 224／global_risk.py 47／提案脚本 189），[C] 点名均为外来文件增长——按 numstat 归因、不 `--update`）／c16 普查分母 ×2（558 vs 冻结 553）／c17 #498 常驻。对比 r135 末轮 8,524P/4F：+10 全为本批新测试（test_r136_peak_repair），红集合不变。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停（is_paused=true）、L0、交易所手动仓与挂单未动；r118 外来 WIP 不触碰不代提交；密钥红线不变。装载注意：本批零运行时行为变化（无签字文件 boot 不消费）；生效需运营者签署并重启（签字文件我未代签）；死螺旋归零以装载后 `equity_caliber_audit.py` exit 0 与 risk_status 三峰实测复核。

## 十三、r137 E2 批次：暂停恢复拆权（risk:drawdown 独立 owner＋pause_journal＋CB 恢复挡板＋#523 对账；代码提交 647b420，未装载）

- 指令：E1–E5 顺序第二项。E2 目标＝暂停/恢复拆权：risk 类暂停有专属 owner＋子码、pause_journal 全量落账、CB 自动恢复不再误清风控暂停、#523 有只读对账出口；operator 恢复通道语义不变、不新增恢复通道。
- **① 实施（红证先行 35P，提交 647b420，8 文件 +744/−12）**：`utils/pause_ownership.py` 词表 4→5——新增 `engine:risk_drawdown`＋6 子码封闭映射（max_drawdown／daily_loss／hourly_loss／weekly_loss／consecutive_losses／emergency_drawdown，前缀匹配，`risk_pause_subcode()`）；`pause_owner` 优先级 operator→equity 自锁→risk→other→unknown。`risk/global_risk.py`——`pause_journal.v1` 追加式落账（schema/ts/event/owner/subcode/reason/pid/equity{current,engine,peak,effective_peak,engine_peak}，best-effort 不阻断），全暂停/恢复站点接线（start 失败／自锁／破产／紧急回撤／max_drawdown／日/周/时/连亏／期滚动释放／手动 reset／全局 pause+resume／CB 触发+EXTREME 升级+自动恢复／pause_trading／reset）；补齐 `_pause_time`（此前 max_drawdown/hourly/consecutive 不写）；**CB 60s 自动恢复挡板**——`not is_equity_self_lock(reason) and risk_pause_subcode(reason) is None`，fail-closed。`scripts/ops/paused_strategies_reconcile.py`（#523 alert-only，exit 1 仅 critical）。测试 20 新增；r80 结构门保持（PAUSE_OWNERS 4→5 为有意扩展）。红证 `docs/ops/_r137_red_proof.txt`（ImportError→11F/3P→35P；相邻 163P+61P）。
- **② 验收对照**：pause_time 缺失 0／journal 100% 站点覆盖（触发＋恢复成对）／5 owner 6 子码封闭／hard-pause 恢复语义不变（risk 暂停 resume=REJECTED、claim=SKIPPED）／CB 自动恢复 fail-closed（不清 risk/自锁、只清自身 breaker）／#523 exit 码语义。行为增量严格限定：CB 收紧＋pause_time 补齐＋append-only journal（无决策消费方）；回滚＝revert 两 py。
- **全量回归（clean stamp at 647b420）**：run_id `20261208_181658_chunked`（22 桶 8,558 items，mutation guard CLEAN）＝ **8,554 passed / 4 failed / 0 error / 0 skip**，结果 `docs/ops/_regression_20261208_181658_chunked_final.txt`。4 红全已知：c04 复杂度冻结（[A] +2,430＝264,597→267,027＝r136 时点 2,291＋本批 numstat 精确 139，不 `--update`）／c16 普查 ×2／c17 #498。对比 r136 的 8,534P：+20 全为本批新测试，零新红。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；r118 外来 WIP 不触碰；密钥红线不变。装载注意：装载后验收＝pause_journal.jsonl 出现行且 owner/subcode 正确、caliber_audit 的 pause_time_missing 转 0；装载等签字。

## 十四、r138 E1 批次：单一 Equity Ledger（5s 双写＋原子写＋observe-only 四读者＋漂移审计；代码提交 5b25122，未装载）

- 指令：E1–E5 顺序第三项。E1 目标＝一源出所有分母：`data/equity_ledger.json` schema `equity_ledger.v1` 由 RiskManager 唯一原子写，迁移期双写、读者 observe-only（W3 读切换另行签字）。
- **① 实施（红证先行 18P，提交 5b25122，9 文件 +695/−4）**：`risk/equity_ledger.py` 新模块——`build_ledger_payload`（统一回撤口径 (peak−current)/peak）／`atomic_write_ledger`（tmp→fsync→os.replace，revision 单调）／`read_ledger`（缺失/损坏/超龄>30s→None）／`ledger_drift_pct`。`risk/global_risk.py` `_export_risk_status` 每 5s 双写（旧文件原样保留，ledger 失败 fail-open）。四读者 observe-only：allocator `get_equity_ledger_observation()`（决策口径未切换）／equity_monitor `get_equity_status()` 增 `ledger_observation`（缺失→fresh=False）／`/api/capital_allocation` 增 `equity_ledger` 块（缺失→null）／审计脚本接 ledger。审计增三码：`equity_ledger_drift` critical>0.5%／`equity_ledger_missing` warning／`equity_ledger_stale` warning>60s；ledger.account_equity 并入 currents。
- **② 验收对照**：①72h divergence=0＝装载后运行时门（同 tick 同源、测试证漂移 0）②原子写 0 撕裂读（roundtrip/无残留/revision 1→2，测试证；p99≤5s 装载后实测）③读切换未做（observe-only，W3 另行签字）④审计一致快照三码不出现（测试证）；实跑现状正确出 `equity_ledger_missing` warning、exit 1 仍由死螺旋 critical 决定。
- **全量回归（clean stamp at 5b25122）**：run_id `20261208_184542_chunked`（22 桶 8,576 items，mutation guard CLEAN）＝ **8,572 passed / 4 failed / 0 error / 0 skip**，结果 `docs/ops/_regression_20261208_184542_chunked_final.txt`。4 红全已知：c04 复杂度冻结（[A] +2,654＝264,597→267,251＝r137 时点 2,430＋本批 numstat 精确 224：equity_ledger 143／global_risk 26／allocator 20／equity_monitor 19／capital_routes 16，不 `--update`）／c16 普查 ×2／c17 #498。对比 r137 的 8,554P：+18 全为本批新测试，零新红。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；r118 外来 WIP 不触碰；密钥红线不变。装载注意：零决策行为变化；装载后验收＝ledger 每 5s 出行且 revision 递增、missing 转消失、drift 恒 0（72h 双写窗口）；W3 读切换另行签字。

## 十五、r139 E4 批次：外部流 v2（全量账单 JSONL＋水位回放＋日对账 SLA＋断流告警）

- 指令：E1–E5 顺序第四项（用户口径原文：「全量账单 JSONL＋bill_id 去重＋watermark＋flows_since＋60s＋日对账 SLA max(1 USDT,0.5%×equity)＋3 日 EXTERNAL_FLOW_GAP＋10min 断流告警」）。
- **① 实施（红证先行 20P→21P，提交 28df6e8 七文件 +1326/−4＋a4ded94 修正两文件 +42/−6）**：`kernel/external_flow.py` 新增 `ExternalFlowLedger`——月度 JSONL `data/external_flows/external_flows_YYYYMM.jsonl` 逐笔留痕（bill_id 去重跨重启、130/131 计入净流、其余 class=other 不记账）＋单调 watermark 原子写＋r122 legacy 种子迁移（零水位让位 legacy，装载首轮仍回放停机流水）＋`flows_since(ts)` 跨月重放幂等＋断流 >10min→EXTERNAL_FLOW_STALE critical（每 episode 一次）。`PeriodBaselineReanchor` 消费切换：ledger 新鲜（≤120s，显式 bool fail-closed）→ledger 净流并清空 tracker 增量防双计；过期→EXTERNAL_FLOW_STALE warning＋回退旧通道；无接口→r122 原样。AccountManager 装配＋账户 tick 60s 节流轮询。新增 `scripts/ops/external_flow_reconcile.py`：residual＝ledger_net−(Δeq−pnl)、SLA＝max(1USDT,0.5%×末日权益)、未覆盖日与今日不计、连续 3 覆盖日破约→EXTERNAL_FLOW_GAP＋exit 1；live 冒烟 7 日全 uncovered→rc0 零假警。
- **② 验收对照（r135 §2 E4 四项）**：①bill_id 重复入账=0（重复轮询/重启回放测试）②watermark 单调＋断流>10min 告警（水位不倒退/旧单不入账/fetch_gap 恰一次）③7 日 SLA 达标率 100%＝脚本就绪、运行期指标装载后 7 覆盖日观测（三连破约/两日不告警/未覆盖排除/今日排除 4 例）④JSONL 重放重建同一净流序列（flows_since 跨月＋坏行容错＋内存 delta 同函数口径）。
- **③ 装载面加固（live 发现）**：邻居测试经 AccountManager tick 向实盘 data/ 写零水位（会让装载首轮跳过停机流水且 reanchor 清空 tracker 增量，12-06 事故类）——修复三件套（零水位让位 legacy 种子＋删除误写文件＋测试 tmp cwd 沙箱），新增钉测试修复前必红。
- **全量回归（clean stamp at a4ded94）**：run_id `20261209_093619_chunked`（22 桶 8,597 items，mutation guard CLEAN at a4ded94）＝8,593P/4F/0E/0S；4 红全已知——c04 复杂度冻结（[A] +3,067＝r138 末 2,654＋本批 413 numstat 精确：external_flow +402/−3／account_manager +15/−1，不 --update）／c16 普查（r74）／c17 普查（r77）＋#498（r85）；首轮 run 091409 新红 1（r231 MagicMock 冒充 ledger 被 bool() 误判新鲜），修复后复跑归零。对比 r138 的 8,572P：+21 全为本批新测试，零新红。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；外来 r118 WIP 不触碰不代提交；装载待签字。
- 装载注意：账户 tick 每 60s 增加一次只读 asset/bills 拉取；reanchor 账单源由 tracker 切至 ledger（同源同口径）；日对账建议外部计划任务每日跑一次（只读、exit 1 按 alarms.jsonl 处置）。回滚＝还原两 py 文件。
- 待办：下一项 E3（nano 显式优先级 resolver＋allocation_decision 日志＋config 漂移修正＋行为等价回归）。

## 十六、r140 E3 批次：nano 分层预算显式优先级 resolver＋allocation_decision 100% 日志＋config 漂移修正

- 指令：E 系列第五项（用户口径原文：「nano 显式优先级 resolver：focused＞tier＞portfolio＋allocation_decision 日志 100% 覆盖＋config 漂移修正＋行为等价回归」）。
- **① 实施（红证先行 16P→17P，提交 da7bfcc 九文件 +854/−25＋f84bc3e 修正四文件 +35/−10）**：`_risk_monitor` 新增命名解析器 `resolve_dynamic_allocation()`——`ALLOCATION_LAYER_PRECEDENCE=(focused_allocation, tier_budget, portfolio_allocator)` 显式声明；删除两段静默覆盖（旧：先取组合分配器、聚焦模式再无条件覆写），聚焦层命中即胜出、组合层不再被调用；组件异常按旧语义降级（聚焦层炸→组合层→tier 默认）；sizing 拒绝日志补 `alloc_layer/alloc_reason`。`CapitalAdaptiveAllocator.evaluate_open` 拆包装——判定本体零改动＋`_record_allocation_decision` 审计旁路（schema `allocation_decision.v1`：symbol/strategy/allowed/reason/mode/layer/allocation/open_position_count/trace_id/ts），全部 return 分支逐条落 JSONL（默认 `data/allocation_decisions.jsonl`，`focused_allocation.decision_log` 可覆盖，data 域 gitignored），IO 异常 fail-open；`signal_processor` 调用透传 trace_id（与死信/拒单事件逐笔关联）。新增只读审计 `scripts/ops/allocation_decision_audit.py`：snapshot（装载前抓 funnel 基线）/verify（JSONL 拒绝计数 vs stats 增量逐理由码比对，rc 0/1/2），`REASON_LAYER_HINT` 把 `high_value_symbol_low_equity` 登记为独立 high_value_gate 层（不入 capital_focus 映射）。
- **② config 漂移修正（③ 指标）**：`focused_allocation` 注释对齐现值 `spot_grid`——git blame 实锤：值 2026-11-25（87c814dfc）改为 spot_grid，注释停在 11-11 的 auto 语义；方向=注释对齐值（行为零改动，auto 轮换代码保留，改回 auto 即启用）。提交采用 selective staging 仅暂存本批注释 hunk，外来 r118 give_back hunk 未入提交（工作树仍保留其脏状态）。
- **③ 验收对照（r135 §2 E3 四项）**：①allocation_decision 覆盖率 100% = `evaluate_open` 统一包装＋7 分支连调 7 行理由码一一对应＋fail-open 钉（运行时覆盖率装载后按 JSONL 行数核对）；②472/10,197 类拒绝互证 = capital_focus 域 JSONL↔stats 增量逐理由码一致（双向错配均检出；高价值门 10,197 独立登记不入本映射）；③config 漂移=0（注释门禁测试防回归，注释须提及当前值）；④行为等价 = resolver vs 旧两段式参考实现 12 例矩阵逐值相等＋AST 源门禁（`_compute_unified_position_size` 只调 resolver、不再直连两源）。
- **④ 自查修复轮（r140a）**：CLI 冒烟发现审计脚本 `_rejections_of({})` 把「baseline 缺失」伪造成零基线（fail-safe 方向=误报错配 rc=1，不漏放但不诚实）→ `_load_json` 缺失返回 None、verify/snapshot 显式 rc=2＋钉测试（双缺失分支）。
- **全量回归（clean stamp at f84bc3e）**：run_id `20261209_112913_chunked`（22 桶 8,610 items，mutation guard CLEAN at f84bc3e）＝8,610P/4F/0E/0S；4 红全已知——c04 复杂度冻结（[A] +3,169＝264,597→267,766＝r139 末 2,654 后 267,664＋本批 102 numstat 精确：capital_adaptive_allocator +62/−1／_risk_monitor +58/−19／signal_processor +3/−1，scripts/tests 不入 [A]，不 --update）／c16 普查（r74）／c17 普查（r77）＋#498（r85）。首轮 run 20261209_110731（stamp da7bfcc）8,609P/4F guard CLEAN，修复轮后复跑 +1 钉测试归入 closing run；对比 r139 的 8,593P：+17 全为本批新测试，零新红。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；外来 r118 WIP 不触碰不代提交；装载待签字。
- 装载注意：装载即开始向 `data/allocation_decisions.jsonl` 追加决策行（每笔开仓信号一行，量级 ~千行/日）；判定/额度零变化。② 互证操作：装载前 `allocation_decision_audit.py snapshot` → 观察窗后 `verify`（stats flush 滞后可加 --tolerance）。回滚＝revert 3 个 py＋1 脚本。
- 待办：E 系列完成。下一项 B3 P1（单一出场仲裁器，early exits 46.2%→≤25%）。

## 十七、r141 全栈装载：签字执行 r132–r140 积压批次（commit fce9dcc 脏树装载，12:06 起）

- 指令：运营者「装载」——签名解除 r132–r140 各批「装载待签字」状态，全栈按当前提交树重启装载（引擎/看板/watchdog 全量）。
- **① 装载链（rc 全 0）**：预检确认前栈已停（无 python 进程、心跳缺失，日志止于 12-08 14:57:48，非崩溃循环）；脏树 823 项中 12 个 dirty_py 与 12-08 指纹逐一 sha256 一致（外来 r118 WIP 零漂移）→ `backup_state.py --label pre_restart_r141_load`（trading.db integrity=ok、52 JSON，`backup/pre_restart_r141_load_20261209_120630`）→ 账本轮转 2 份（`data/archive/ledger_pre_rotate_20261209_120638`）→ `start.py` 11s 就绪：watchdog 15732／main 2676／worker 26736／dashboard 23856。
- **② 健康清单全绿**：心跳 12:07:09 起持续推进（12:09:10 uptime 140s、20 线程）；boot_fingerprint 重写 commit=fce9dcc（脏树宣告 [#368] 在场）；看板 /api/health status=ok、restart_count=0、watchdog running；orders.db init/pending=0；错误日志自启动仅预期行零 traceback；只读探针（`_probe_121_postboot_exchange.py`）totalEq=26.596，持仓/挂单/条件单三段全空、零下单。
- **③ 启动风控事件链（已知 #524/#502 权益口径族，空动作告警级）**：#486 权益未信跳过首 tick → [r122] sanity 回撤 94.23% ≥ tier1 → TIER 3 reduce 60%（无仓可减）→ Max drawdown ≥12% 强制清算（无仓可清）→ BASELINE RESET (deposit) 按外部流重锚 → 12:07:20.697 risk_drawdown 自锁暂停（pause_owner=engine:risk_drawdown，resume=rejected:pause_not_operator_resumable）；trading_recovery 重置策略级回撤字段不动全局暂停、ema_trend 冻结 60min。暂停维持现状，唯一签章解除通道＝peak_repair 提案 `docs/ops/peak_repair_proposal_20261208.json`（repair_id pr-605a9d5a9a4e，未签字零消费）。
- **④ 装载激活核对**：r138 equity_ledger.json 5s 双写（rev=10）；r137 pause_journal 新行 owner/subcode 正确；r139 外部流水位重建＋冷启动 STALE 告警恰一次、reanchor 走 ledger 通道；r140 分层预算 resolver 生效（allocation_decisions.jsonl 待解暂停后观测——暂停下 risk_gate 先行拒单）；AGI Orchestrator（r118 WIP give_back）assembled、learning 恢复；三策略压力测试 excellent 全过。
- **⑤ 交易所终态**：全平（无持仓/挂单/条件单）。12-08 在册手动 ETH 空 1.73 与外部 reduce-only 挂单已不在场；12-09 上午 11:42–11:47 有两行非本轮 boot 的 pause_journal（pid 28076/33460），账户侧操作属并行会话范围，本批只记录终态。
- 取证：`docs/ops/_r141_load_and_window.txt`（全量时间线与探针输出摘要）。
- 边界：零下单/零撤单/零划转；未触碰交易所挂单（本无）；未代签 peak_repair；未改阈值/杠杆/config；外来 r118 WIP 不触碰不代提交。观察窗≥30min（心跳/restart_count/error 三指标）。
- 待办：① peak_repair 签章（#524 解除自锁）待运营者决定；② B3 P1 单一出场仲裁器（r140 结转）；③ r139 日对账 SLA 连续 7 覆盖日观测。

## 十八、r141 B3-P1 批次：单一出场仲裁器（优先级仲裁＋60s 冷却＋安全旁路＋exit_decision 日志；代码提交 8e7de3e＋32c7926，未装载）

- 指令：B3 第一项（用户口径：「下一项 B3 P1（单一出场仲裁器，early exits 46.2%→≤25%）开工——先做出场路径勘察与红证设计」）。命名说明：与同日 12:06「r141 全栈装载」轮同名不同批——装载轮＝r132–r140 积压签字装载（fce9dcc 树，12:07 重启），本批代码在其后提交，未进入该次装载。
- **① 勘察＋红证**：16 条出场面（handle_signal 10 调用方＋动态止损/阶梯 TP 直排 _order_queue＋execute_order 两路＋条件单成交＋孤仓强平 documented）；基线 30d 54/117=46.15%（保本 30／分批 13／移动 11）；dup60 全史 15 对（14 对 tp_tp1→tp_tp1 直排 13–53s、1 对交易所成交不可达）。红证 35F/0P（`docs/ops/_r141_red_proof.txt`）。
- **② 实施**：`kernel/exit_arbiter.py` 五级优先级＋safety 永久旁路设锚（止损不被延迟）＋(symbol:pos_side) 60s 冷却（首到先得、拒绝不移动锚、缺 pos_side 用 symbol:* 全挡）＋exit_decision.v1 JSONL 全量留痕＋全程 fail-open＋`enabled:false` 回滚杠杆（代码缺省 False、config.yaml true 仅装载后生效）。四闸门 G1 handle_signal／G2 动态止损直排／G3 阶梯 TP 直排（拒绝时 SL-uplift 联动一并跳过）／G4 execute_order＋O1 条件单成交换锚（set_exit_arbiter 注入）；初版误放 core/ 触发 execution→core 反向依赖＋包级环，修复提交 32c7926 下沉 kernel/（execution fan_out 已含 kernel，零新增边），依赖/架构门禁双绿。
- **③ 验收对照（r134 §4 P1）**：审计脚本 `scripts/ops/exit_arbiter_audit.py` 就绪（baseline 在 live DB 只读复算 0.4615 与 r134 逐位一致，verify rc 0/1/2 已冒烟）；dup60 谓词内置（当前 30d＝0、全史 14 对直排已覆盖）；日志四类行 schema 100%＋fail-open 语义单测。未装载故零运行期样本，data/exit_decisions.jsonl 全程不存在（零污染）。
- **全量回归（clean stamp at 32c7926）**：run_id `20261209_125420_chunked`（22 桶 8,649 items，mutation guard CLEAN at 32c7926）＝8,645P/4F/0E/0S；4 红全已知——c04 复杂度冻结（[A] +3,447＝264,597→268,044，本批 numstat +278 精确）／c16 普查（r74）／c17 普查（r77）＋#498（r85）；对比 r140 closing 8,610P：+35 全为本批新测试、零新红。首轮 run 20261209_121434（stamp 8e7de3e）的 4 新红已归因：3 处＝core/ 错放的真实架构违规（32c7926 下沉 kernel/ 修复转绿）、1 处＝c08 learning settlement 全局 RNG 顺序 flake（HEAD 单跑通过、numstat 未触碰该模块、closing run 未复现）。证据：`docs/ops/_regression_20261209_125420_chunked_final.txt`。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；外来 r118 WIP 不触碰不代提交；装载待签字。
- 装载注意：装载即启用四闸门＋O1 成交换锚；运行期用 `exit_arbiter_audit.py baseline`（装前）→观察窗→`verify` 判 rc；回滚＝config `exit_arbiter.enabled:false` 或 revert 8e7de3e＋32c7926。
- 待办：B3 P2（TP ladder：TP trigger 占比 20.5%→≥35%）。

## 十九、r142 B3-P2 批次：阶梯 TP 对齐 MFE 分布（pct 固定档位＋小资金单档近 TP＋审计 tp 口径；代码 118dcc2 待装载）

- **① 红证先行**：`tests/unit/test_r142_b3p2_tp_ladder.py`（21 用例）＋r121 2 张期望升级 [1,1,0]→[2,0,0]（注明局部替代）；HEAD 44484b3 上 19F/10P（10 通过＝向后兼容保留项），证据 `docs/ops/_r142_red_proof.txt`。
- **② 实施（提交 118dcc2 九文件 +839/−81）**：config staged_tp 增 pct（near 0.6%／mid 1.35%／far 2.2%，ratio 回退旧口径；min_tp_cost_mult=3.0 保留）→引擎 pct 解析（旧 dict 等值语义不变）→管理器 `resolve_staged_tp_levels` 统一出档（place_staged 使用）→小资金 allocate 全部给近档（2 张 [2,0,0]，0 量档跳过＝单档近 TP 全量出）→包装层回退复用 resolver＋P17 通用逐档防护→审计脚本增 `tp-baseline`/`tp-verify`（schema `tp_ladder_baseline.v1`，tp_verify_rc rc 0/1/2，默认目标 0.35/0.45）。设计：`docs/ops/_r142_b3p2_tp_ladder.md`。
- **③ 验收对照**：live DB 只读复算 tp_direct 24/117＝0.2051、TP 族 48/117＝0.4103（与 r134 逐位一致；装载前 tp-verify rc=1 符合预期，装载后观察窗复测目标 ≥0.35/≥0.45）；费用门槛 0.3% 语义保留（pin＋拦截/放行测试）；小资金 2 张单档近 TP（单测＋放置集成）。
- **④ 测试与回归**：目标绿 29P＋邻接 187P；全量回归 run_id `20261209_142308_chunked`（23 桶 8,673 items，guard CLEAN at 118dcc2）＝8,669P/4F/0E/0S，4 红全已知——c04 冻结（[A]+3,478＝264,597→268,075，本批 +31 numstat 精确）／c17＝r74/r77 census＋r85 killswitch（新增测试文件使 r74 由 c16 移入 c17，c16 转绿）；对比上轮 8,645P：+24P 零新红。证据：`docs/ops/_regression_20261209_142308_chunked_final.txt`。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；外来 r118 WIP 不触碰不代提交；装载待签字。
- 装载注意：near 固定入场＋0.6%；快速行情可能 51279 拒单（逐档 fail-open）；far 高于 2.2% 目标时仅尾仓；回滚＝revert 118dcc2 或删除 config pct 字段回旧口径。
- 待办：B3 P3（保本/移动分层：MFE 捕获 p50 9.8%→≥40%、保本族 ≤15%）。

## 二十、r142 装载批：B3-P1＋P2 装载（HEAD 56b2b2a，最小停机窗 30s）

- **预检与备份**：dirty_py 12/12 与 12:06 指纹一致零漂移；树静止；账户全空（totalEq=27.03）；暂停自锁在 force；`backup_state.py --label pre_r142_load` integrity=ok（57 JSON）。
- **停机窗**：仅杀 main 2676 → watchdog ~30s 重拉（main 17420/worker 27280，16:48:03）；看板/watchdog 未动。
- **boot 核验**：commit=56b2b2a＋[#368] 脏树宣告（r118 WIP，预期）；API key 7 keys passed；三策略 RUNNING；启动风控链按 #524/#502 口径重放且全空动作，16:48:45 自锁重新置位；错误扫描 9 行全部已知，零 traceback。
- **装载激活**：P1 仲裁器四闸门随 boot 在位（干净 import 链证明新字节可导入），运行时行为待首个出场信号（暂停下零出场，exit_decisions.jsonl 未生成）；P2 pct 档位已在 disk config 且 boot 读取，应用面待解暂停后首笔开仓。
- 装载后账户：totalEq=27.03 不变、持仓/挂单/条件单全空、新单=0。边界：暂停维持、零下单/撤单/划转、r118 WIP 不触碰、观察窗≥30min。取证 `docs/ops/_r142_load_and_window.txt`。
- 待办：B3 P3（保本/移动分层）。

## 二十一、r143 B3-P3 批次：保本/移动分层（profit_lock 0.4%＋移动 0.5%＋MFE≥1% 门＋冷却 120s；trend/grid 关保本改移动接管；代码 35ab68f 待装载）

- **① 红证先行**：`tests/unit/test_r143_b3p3_be_trailing.py` 22 用例；HEAD 23e36a6 上 16F/6P（6 绿＝门控前 legacy 行为守卫），证据 `docs/ops/_r143_red_proof.txt`。
- **② 实施（提交 35ab68f 九文件 +591/−41）**：profit_lock 保本 0.009→0.004、追踪 0.007→0.005、冷却 60→120、新增 trailing_activation_mfe_pct 0.01（仅门控 trailing 全平，partial/保本不受影响）；EnhancedStopLoss 增 breakeven_enabled/trailing_min_profit_pct 族开关（四处保本上抬统一门控）；trend 两层关保本、trailing 4%→1%、min_profit 1.2%（移动层接管原保本触发点）；grid 两层关保本、触发线仅武装移动层、trailing 保持 1.0%；scalping 不动；审计增 capture-baseline/capture-verify（schema mfe_capture_baseline.v1、trailing_stop 归族）。设计：`docs/ops/_r143_b3p3_be_trailing.md`。
- **③ 验收对照**：live 只读复算 n=117——保本族 30/117＝0.2564（dynamic_tp1_breakeven_stop 26＋profit_lock_breakeven 4）、MFE 捕获 p50 0.0982（n=26）与 r134 §4 逐位一致；基线 data/_mfe_capture_baseline.json（gitignored），装载前 capture-verify rc=1 符合预期；装载后观察窗复测目标 capture≥0.40／be_share≤0.15。
- **④ 测试与回归**：目标绿 22P＋邻接批 142P；全量回归 `docs/ops/_regression_20261209_170412_chunked_final.txt`（23 桶 8,695 items，mutation guard CLEAN at 35ab68f）＝8,690P/5F/0E/0S，5 红全归因——c04 复杂度冻结（[A] 264,597→268,120＝+3,523，本批 +45 numstat 精确；不 --update）／c08＝#501 概率 flake（'rejected'≠'pending_validation'，单跑绿）／c17 三红＝r74 普查＋r77 普查＋r85 killswitch；对比 r142 8,669P：+21P 零新增不可归因红。
- **⑤ r142 装载观察窗收官**（16:48–17:27，39min ≥30min）：心跳全程 ≤10s 新鲜、零出场零新单零 traceback、totalEq=27.0274（装前 27.0266）基本不变；窗口通过（证据 `docs/ops/_r142_load_and_window.txt` §七）。
- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；外来 r118 WIP 不触碰不代提交；装载待签字。
- 待办：B3 P4（成本优先 EV 门：cost/gross 44.1%→≤30%；SL 出场从未先盈利 ≤40%）。

## 二十二、17:24:57 运行栈进程集体消失（观察上报，未重启）

- **现象**：17:24:57 trading 日志戛然而止（止于两条开仓信号日志）；watchdog 最后心跳 17:23:08 正常；17:28–17:33 全机无任何 python.exe（引擎/worker/watchdog/看板同时消失）；heartbeat.json 被删（本仓代码无删除路径）。
- **旁证**：17:24:12 explorer.exe 崩溃＋Winlogon 1002 shell 重启，疑控制台侧外部动作；本会话当时仅只读查询与回归收尾，未执行 taskkill/stop/start。
- **影响**：17:15 后 0 新单；交易所探针 17:27:29 书平（totalEq=27.0274、持/挂/条件单全空）；暂停自锁在盘（risk_drawdown，global_state 17:24:35 trading.paused=True）。
- **处置**：按现行约束未重启；待操作者确认。提示：栈从本树重启即装载已提交 r143/P3，装载口径需签字。

## 二十三、r144 B3-P4 批次：成本前置期望门槛（期望<1.5×p90 成本拒绝/降档＋追价 mild 衰减；代码 3c0ffee＋6a1aae0 待装载）

- **① 红证先行**：`tests/unit/test_r144_b3p4_ev_gate.py` 25 用例；HEAD d72ce7d 上 25F/1P（1 绿＝缺省不注册门的向后兼容断言），证据 `docs/ops/_r144_red_proof.txt`。
- **② 实施（提交 3c0ffee 十文件 +987/−17）**：roundtrip_cost 增 `cost_rate_p90`＋`ev_gate_verdict` 三档梯（<0.5 拒绝／[0.5,1.5) 降档×0.5／≥1.5 放行，无数据/先验/样本<20 fail-open）；`decision/ev_gate.py` 公共闭包只拦开仓（平仓/伪来源豁免，`EV_COST_GATE` error 60s 限频）；工厂仅当 `anti_harvest.ev_gate.enabled` 注册（缺省零行为）；trend/scalping 策略层降档（scalping 与滑点降权取积）；追价分级 `_detect_chase_level`（hard 铁则原样／mild ×0.5）；审计 `ev-baseline`/`ev-verify`（schema `ev_gate_baseline.v1`，rc 0/1/2）；config 两处 hunk 选择性暂存（r118 WIP 未入）。设计：`docs/ops/_r144_b3p4_ev_gate.md`。
- **③ 验收对照**：live 只读复算 n=117——成本/毛利 **0.8828**、SL 从未先盈利 **0.8000**，与 r134 逐位一致；基线 `data/_ev_gate_baseline.json`（gitignored），装载前 `ev-verify` rc=1 符合预期；装载后观察窗复测目标 ≤0.30／≤0.40。
- **④ 测试与回归**：目标绿 25P＋邻接 193P（含 gates）；全量回归 `docs/ops/_regression_20261209_181046_chunked_final.txt`（23 桶 8,720 items，guard CLEAN at 6a1aae0）＝**8,715P/5F/0E/0S**。首跑（3c0ffee）8,711P/9F 中 c15 5F 新红＝新用例事件循环助手缺陷（`get_event_loop().run_until_complete` 跨用例耦合→协程泄漏→连带 r38 泄漏断言），改 `asyncio.run(coro)` 后同序复跑 41P 绿（6a1aae0，test-only）。复跑 5 红全归因——c04 复杂度冻结（[A] 264,597→268,408＝+3,811，本批 +288 numstat 精确；不 `--update`）／c10＝事件循环滞后 321.3ms>250ms 负载时序 flake（同桶首跑绿、单文件隔离 8 passed/15.41s）／c17＝r74/r77 普查＋r85 killswitch；对比 r143 8,690P：+25P 零新增不可归因红。
- 边界：引擎/看板/watchdog 未重启（栈自 17:24 事件后离线待操作者确认）；未下单/撤单/划转；暂停、L0、交易所手动仓未动；外来 r118 WIP 不触碰不代提交；装载待签字。
- 待办：B3 P1–P4 全部交付（均未装载）；装载签字后按观察窗复测四项验收；14U 增长方案（只读事实核对与外部研究）并行推进中。
