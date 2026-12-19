【每日巡检日报】2026-12-19

> 本日包含：①09:00 r191 四修装载验收（只读，未二次重启；运行栈已于 2026-12-18 11:54:00 由外部/操作者 start.py 装载 HEAD edb77eb：engine pid 6912／boot edb77eb／tree_clean=true；用户「继续」→授权装载验收）：四修实机生效（Fix1 无 51006、Fix2+Fix4 恢复开单且无 reversal probability=0.00 拒单、Fix3 回撤历史重锚生效）；240s 观察窗 8 样本健康稳定、窗口零新订单/零 HLS 信号；重大发现：engine 现 paused=True（Weekly max loss，12-19 00:00:02 触发，weekly_pnl=-108.20、停止交易 24h、resume=rejected:pause_not_operator_resumable），与 trades 表周内实盘 +0.12 背离，疑似周基线/外部资金流污染，待操作者复核；证据 `docs/ops/_r191_no_trade_root_causes_load_acceptance.out` 。

一、结论摘要

- **r191 四修装载验收（09:00 只读，未二次重启；运行栈已于 2026-12-18 11:54:00 由外部 start.py 装载 HEAD edb77eb；engine pid 6912／boot edb77eb／tree_clean=true；用户「继续」→授权装载验收）**：startup_status started_at=11:54:00.067846 launcher_pid=34736 argv=['start.py'] dirty_tree clean；boot_fingerprint commit=edb77eb role=engine pid=6912 rec 11:54:04 tree_clean=true config_dirty=[]。四修实机生效：Fix1——12-19 真实 51006 价格带错误 0 条（12-18 上午 6503bbb 曾 19 行＋ARB HLS 3 连败 60s block）；Fix2+Fix4——12-18 11:54 装载后引擎恢复开单并达 L4 单日 26≥24 上限，12-19 `reversal confirmation insufficient`=0（12-18 上午 428 条 probability=0.00 封死 ETH/SUI/XRP/ARB）；Fix3——cb 4h 回撤 0.0、last_level 0.0、minor 冷却 False、points 1281（12-18 08:47 为 4h 1.83%／last 2.54／minor remaining 122s，残影高点 504.44 不再入历史）。240s 观察窗 8 样本（08:54:58–08:58:31）：health 200 ok/healthy/running restart=0 全程、orders.db 恒 {590/2086/15620} m18296（窗口零新订单）、ERR 88→89（均 TimeoutError 族）、CRIT 恒 2、HLS 0 信号、traceback 0。账户已清仓（MMT 手动仓由操作者平仓；外部已实现 106.4862 正确隔离 realized_since_boot/fills 23、foreign_upl 0）。**重大发现（非 r191，需操作者复核）**：engine 于 12-19 00:00:02 触发 Weekly max loss 暂停（weekly_pnl=-108.2015、weekly_max_loss=0.05、停止交易 24h、resume_receipt=rejected:pause_not_operator_resumable），而 trades 表 12-15 以来仅 38 笔净 +0.1165（fees 0.3192）→ 经复核为**幻影周损**（周基线 608.55 高于引擎真实峰值 506.95、本周实盘盈亏 −9~+0.1），疑 boot 首 tick 把外部 MMT 手动仓瞬态 foreign_upl 污染的 engine_equity 锚成周基线，属既有口径问题、本轮未触碰未擅自恢复；证据 `docs/ops/_r191_no_trade_root_causes_load_acceptance.out`。
- **昨日（12-18）背景**：11:45 r191 四修开发轮提交 edb77eb（四修＋35 例单测＋全量回归 9387 passed／1 failed 既有 r85）；11:54 外部 start.py 装载 edb77eb；装载后引擎恢复开单（12-18 晚达 L4 单日 26 次上限）；12-19 00:00:02 触发 Weekly max loss 暂停。

二、运行状态

- 当前 engine pid=6912（boot edb77eb，tree_clean=true）、watchdog 25624、dashboard 34048、main.py 9220→6912；health 200 ok/healthy/running；uptime≈75306s（≈20.9h）；git HEAD=edb77eb，工作树干净。

三、风控与资金

- engine is_paused=True（pause_reason=Weekly max loss exceeded，pause_owner=engine:risk_drawdown，pause_time=2026-12-19T00:00:02，resume_receipt=rejected:pause_not_operator_resumable；释放＝重启清暂停并重锚基线／下周一 12-22 00:00 周翻篇，日志「24h」系文案误称）；weekly_pnl=-108.2015、daily_pnl≈0.0005、hourly_pnl≈0.0001；current_equity=606.8361、engine_equity=500.3499、effective_peak=506.9545、engine_peak_equity=506.9545、peak_equity=909.4970；circuit_breakers has_data=True points=1281、4h=0.0、minor 冷却 False；kill_switch enabled=false（维持 r187 解除）；manual_override 3 条（TRUTH/JELLYJELLY/NOT）；manual_protection protected=[] ok；账户已清仓（positions 0/pending 0/algo 0）。

四、异常与问题清单

- 当日 CRIT 2：12-19 00:00:02 Weekly max loss exceeded（停止交易 24h）＋WEEKLY_LOSS_LIMIT 告警（同一事件）；ERR 89 全为既有 TimeoutError 族（position sync／reconciliation／account risk）。无 51006、无 traceback、无 orphan、无 #486。
- **口径背离（重点，复核结论＝幻影周损）**：weekly_pnl=-108.20（周基线 608.55），但引擎真实峰值（EquityMonitor/risk_status engine_peak_equity）仅 506.95，且 trade_records 12-15 以来 71 笔合计 −9.01、trades 表 38 笔 +0.12——引擎本周绝无 −108 亏损；疑 boot 首 tick 把外部 MMT 手动仓瞬态 foreign_upl 污染的 engine_equity 锚成周基线（与 Fix3 同族、落在周期基线层），属既有 equity/外部流归属口径（Fix3 只覆盖 4h 回撤历史，未改 daily/hourly/weekly 三基线）。

五、本日改动与验证结果

- **r191 四修装载验收（本次 docs-only 提交，不重跑回归/四门禁）**：新增 `docs/ops/_r191_no_trade_root_causes_load_acceptance.out`（[A]–[G]：装载事实、四修实机生效证据、240s 观察窗 8 样本、当日 CRIT/ERR 逐条、final probe/check/verify、Weekly max loss 暂停发现与口径背离、残余与边界）；更新 `docs/ops_action_ledger.md`（顶部 2026-12-19 09:00 摘要行＋文末明细节段）并新建 `docs/ops/daily_report_2026-12-19.md`。提交信息 `docs(r191): r191 四修装载验收（engine 6912，boot edb77eb；只读，未二次重启）`；台账候选行未转义竖线恒 5；docs-only 不改代码/测试/config/.env；提交后 commit_msg_guard／ledger_row_gate(--evidence＋默认) 复核；未二次 stop→start（栈已运行 edb77eb）、未触碰手动仓/未 push。

六、今日计划与待确认项

- **待确认项**：①engine 现因 Weekly max loss 暂停（12-19 00:00:02，weekly_pnl=-108.20）——**经复核为幻影周损**：周基线 608.55 高于引擎真实峰值 506.95（EquityMonitor/risk_status），且 trade_records 周内 71 笔合计仅 −9.01、trades 表 +0.12，引擎本周绝无 −108 亏损，疑 boot 首 tick 把外部 MMT 手动仓瞬态 foreign_upl 污染的 engine_equity 锚成周基线（与 Fix3 同族，但落在周期基线层）；释放＝重启（丢暂停＋重锚基线）或等周一 12-22 00:00 周翻篇，常规 resume 拒绝。请操作者决策：急于恢复则授权 stop→start，或等自动释放，或立项根治；②账户已清仓（MMT 手动仓已由操作者平仓，外部已实现 +106.49 已隔离），如需补充/划转请自行处理；③旧 idle start.py 壳 16724/34736 下次 stop.py 清理。
- **自主闭环项**：只读续观运行栈（engine 6912／boot edb77eb）：health 200、restart_count=0、cb 4h 回撤 0.0、minor 冷却 False；HLS live 后续自然信号/订单与 r191 四修（ARB/SUI tick 对齐、range/reversal 逐笔放行）实机观察；Weekly max loss 暂停状态与恢复；异常即停手报告，不写 data、不运行 start.py。
