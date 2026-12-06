# 日报 2026-12-06

## 一、r119 装载（07:14:11，commit 284ba83）

- 运营者签字：L0 解除＋重启装载＋35 分钟观察窗。
- 装载链：备份 `pre_restart_r119_20261206_071346`（两库 integrity ok）→ 停栈在途 0 笔 → rotate 2（`ledger_pre_rotate_20261206_071401`）→ start `Git 提交: 284ba83`，boot 07:14:11 / engine pid 29472。
- 指纹 commit=284ba83 dirty=60 config_dirty=['config.yaml']（r118 WIP 未碰）；`git merge-base --is-ancestor f19e02d 284ba83` = true。
- L0：boot 按磁盘 fail-closed 恢复 ENABLED；07:15:37 经令牌通道解除（rid `r119_l0_release_6d8f19af`，`applied:proof_verified`）。EXTREME 暂停按 #286 不跨 boot（provenance `boot_does_not_restore_pause_286`）。

## 二、35 分钟观察窗（70×30s，判据全过）

- paused 70/70=False；kill switch 70/70=False；零 L0/暂停/EMERGENCY/减仓动作。
- engine_equity 788.6668–788.6772（极差 0.0104）；engine_peak 789.673 恒定；pid 单值 29472 无重启。
- recovery 仅 1 次执行（07:14:37 boot 清理，`_verify_recovery` 0.13%＜6% 通过）；cooldown 自适应 15min→1h，后续 4 次尝试全被拦 ⇒ ≤1 次/h。
- 窗口成交：engine ETH ema_trend long 0.004（+0.0149，07:16:39→07:48:01）；外部 #497 新增 1 笔（+0.0149）；末态空仓。
- 噪声基线：巡逻超时关闸 1 次 22 s；ERROR 26 行全为已知族；CRITICAL 33 行全为设计内（#129 豁免 ×16、白名单收据 ×9 等）。

## 三、窗口发现（未修）

- 利用率对账口径：07:40:59–07:42:30 跟单外部保证金 197.95 混入账户 used（策略账 1.06），`reconciliation_failed` 状态约 90 s 后自愈；未计入资金计划（fail-closed）。归 #504/#505 同族。
- `risk_status.current_drawdown` 仍为 10.73%（effective_peak 883.48 分母，#502 候选）；recovery 已改用引擎口径（0.13%）。
- #507 OR 判据无决定性活体刺激（跟单 ETH 保证金峰值 25.1% 权益，低于 0.5 门限）⇒ 本窗只证未回归误武装。

## 四、待办

- 扩容：须等 r118 落地后改 config.yaml；A 不动（默认）／B 60/单（≈30%）／C 92/单（≈47%），B/C 放大负期望须运营者明示承担。
- 队列：#496（须签字）＞#493＞#498（P2 未签）＞#501＞#502 候选＞#505（须签字）＞#504 余部……

## 证据

- `docs/ops/_r119_load_observation.md`
- `docs/ops/_r119_observe_20261206.tsv`

---

## 五、r120 #508 AGI 智能收益口径＋开单→结单链路深化（已提交 59aaad4，未装载）

- 运营者指令「深化AGI智能收益计算，开单结单链路」。三个提交：5a09e69（主修复）／4b162f7（隐含量判据补费用前提）／59aaad4（零收益记录不参与隐含量判定）。
- ① 账单归属上限（kernel/pnl_bill_matching.py）：`_take_to_size` 由「至少吞一张」改为 `limit=target_sz×3.0+0.05 张`，超限账单跳过；全跳过返回 `bill_size_mismatch`（target=None 仍 fail-open）。执行器幽灵回填与对账器共用一把尺。实锤污染：两笔 `recovered_close` 吞跟单整仓平仓账单（253×／151×）——4159973918172229633（0.007 ETH → pnl 5.0938／fees 0.4703）与 4161467142506262531（0.005 ETH → 4.5499／0.5161），合计虚增 +9.64 USDT；真实方向应约 −0.26／+0.03。
- ② 结单累计（execution/order_executor/_order_tracking.py）：部分平仓把 pnl／fees／slippage／spread 累计进 open 记录并减 quantity；全平经 `_merge_close_totals` 合并累计值，pnl_percent 用整仓 margin 作分母（缺 open 记录退化为最后一刀语义）。
- ③ AGI 收益口径（analysis/contribution_analyzer.py）：`pnl_integrity_violation` 两条硬判据——fee/名义>2%（且 fee≥0.02）或（pnl≠0 且 fee/名义>0.5% 且 implied_qty=|pnl+fee|/|fill−entry|>qty×10）；排除量单列 integrity_excluded_trades／integrity_excluded_pnl，snapshot（_serialization.py）与 attribution（_pnl_attribution.py）透出 excluded 字段，7d／30d 趋势窗口同尺过滤；不静默改历史数据。对账器（risk/pnl_reconciler.py）整单跳过 cancelled／failed／superseded_sync_placeholder。
- 红证：worktree `_r120red`（fb5dd7e）5 组——RED-1 精确复刻污染 pnl=5.0937912／fees=0.4702888；RED-2 cancelled 被回填 corrected=1／update_called=True；RED-3 `_merge_close_totals` 缺失；RED-4 size-cap 旧语义 2F（超大整笔认领、邻居期望 1 实得 0）；RED-5（worktree `_r120red2` @4b162f7）零收益清理单被 implied 误标（assert 'implied_quantity' is None）。详见 `docs/ops/_r120_red_proof.txt`。
- 绿证：工作树 test_r120 13 passed、test_309 37 passed；committed tree 59aaad4 在干净 worktree `_r120verify2` 验收 complexity-freeze PASS（548 文件／LOC 262972＝基线 262972）＋ r120＋size-cap 28 passed。
- 回归：`docs/ops/_regression_20261206_120139_chunked_final.txt`（4b162f7）8348P/1F（唯一 #498）marker CLEAN；`docs/ops/_regression_20261206_122319_chunked_final.txt`（59aaad4）8348P/2F＝#498＋#509（环境 flake，test_338 撞实盘每 10 分钟 clock_skew 写者，单跑 2/2 绿）；终跑 `docs/ops/_regression_20261206_124517_chunked_final.txt`（59aaad4）**8349P/1F（唯一 #498）marker CLEAN**，22 桶。
- 只读回放（30 天，当前判据）：closed 391；排除 14 条（fee_to_notional 4＋implied_quantity 10），pnl 合计 3.9808，两笔 ETH 污染在内；零 pnl 清理单不再标记（收紧前 15 → 14）。
- 历史污染 2 笔 +9.64 的 data/trading.db 数据手术须签字，本次未做；引擎侧口径已修正，历史行保持原样（排除量单列，不静默改数据）。
- 新登记 **#509（P3，未修）**：`test_338_check_reaches_the_persist_call_but_refuses_the_live_data_dir` 与实盘每 10 分钟 `scheduler.clock_skew_refresh` 写 `data/clock_skew_status.json` 的前后对比竞态（12:35:09 现场 pid 29472）；#398 同根。修它要动 tests/conftest.py 或改判据，须另轮。
- 现场环境观察（未动进程）：`logs/stack_supervisor.log` 每 ~15–30 分钟拉起新 watchdog 链（11:17／11:32／11:47／12:02；venv watchdog 16324→system 28784；12:02 尝试起 main PID 2688）；单实例互斥应挡第二引擎，活引擎仍 29472，未观测第二引擎成交。须运营者核实调度器重复注册。
- 盘上：代码 HEAD=59aaad4，运行引擎仍 284ba83／pid 29472（**未装载**，装载须运营者另签）。阈值／资金／委托未动；r118 WIP（config.yaml＋9 文件＋baseline 合并值）未碰（baseline 以 scoped 手工补丁入库 262972）。

## r120 证据

- `docs/ops/_r120_red_proof.txt`
- `docs/ops/_regression_20261206_120139_chunked_final.txt`
- `docs/ops/_regression_20261206_122319_chunked_final.txt`
- `docs/ops/_regression_20261206_124517_chunked_final.txt`

---

## 六、r120b #508 收益口径收尾：时间线／健康摘要／归因顶层同尺（已提交 77ce73f，未装载）

- 运营者指令「完善」。把 r120 的完整性判据补齐到分析器内仅剩的裸聚合与两处消费面透出。
- ① `get_contribution_timeline`：原先直接查库后 `sum(pnl)`。改为与 `analyze()` 同尺——`_filter_bill_contaminated` 过滤并告警；干净记录按小时聚合 `strategies`／`total_pnl`；污染记录按小时累计 `excluded_trades`／`excluded_pnl`；输出小时集合＝两者并集，排除-only 的小时保留条目（图上看得到污染位置，不静默改数）。消费者 `/api/contribution/timeline` 为 jsonify 透传，新增字段向后兼容。
- ② `get_health_summary`：逐策略与顶层透出 `integrity_excluded_trades／integrity_excluded_pnl`。
- ③ `_attribute_pnl`：顶层 `excluded_trades／excluded_pnl` 合计（contribution 不可用时契约补 0）。
- 红证：worktree `_r120bred`（baba8e8）新用例 3 failed——attribution 顶层 `KeyError: 'excluded_trades'`、health `KeyError: 'integrity_excluded_trades'`、timeline `KeyError: 'excluded_trades'`。详见 `docs/ops/_r120b_red_proof.txt`。
- 绿证：工作树 test_r120 16 passed（13＋3）；test_309 37；complexity 13；消费面 723＋pnl_projection 80 passed；干净 worktree `_r120bverify`（77ce73f）complexity-freeze PASS（548 文件／LOC 262992＝基线）。
- 回归：`docs/ops/_regression_20261206_133237_chunked_final.txt`（77ce73f，22 桶 8353 items）**8352P/1F＝唯一 #498**（qbot/live_runner.py 第二写点，P2 未签），marker CLEAN。
- LOC：+20（1774／669，`_attribute_pnl` 184→190），纯口径可观察性；scoped 手工补基线双端（工作树 263407 含 r118 合并值；HEAD blob 262992），未执行 `--update`，r118 WIP 未碰。
- 只读回放（30 天）：timeline 173 行、排除 14 条 pnl 3.9809（两笔 ETH 在内：12-05T22:00 +5.0938／12-06T10:00 +4.5499）、干净 PnL 13.1432；health 7d 排除 4 条 9.8781、7d 干净 pnl −16.1563。
- 盘上：代码 HEAD=77ce73f，运行引擎仍 284ba83／pid 29472（**r120／r120b 未装载，装载须运营者另签**）。阈值／资金／委托未动。

## r120b 证据

- `docs/ops/_r120b_red_proof.txt`
- `docs/ops/_regression_20261206_133237_chunked_final.txt`

---

## 七、运营者指令「停止交易系统」（18:35，已执行）

- `python stop.py`：在途单普查 0 笔（residue 0，落 `data/stop_inflight.json`）→ 6 个栈进程全部退出（engine pid 29472／watchdog 15116／dashboard 等）→ 无残留 → 8080 已释放。
- 自动拉起任务已禁用：`OKXQuantStackSupervisor`、`OKXQT_ExternalWatchdog`（均每 5 分钟；18:32 现场还在 `watchdog missing -> started`）。`OKX_DailyCheck`（09:00 只读日报）保留。复查 18:38+ 无栈进程、端口空闲。
- 停前状态：已处于暂停（10:08:36 起，drawdown 27.71%>25% 紧急熔断，operator:intervention）；引擎持仓 {}、条件单 active/pending/failed 全空；current_equity 573.27、engine_equity 628.71 vs engine_peak 789.67（≈20.4%）。
- 未触碰外部跟单持仓与委托；未改阈值／资金。恢复：启用上述两任务或 `python start.py`（装载须另签）。

## 八、21:33–00:49 夜间装载链：r122 #511/#512 随并行重启装载＋观察窗（含 #510 上线、#513 更正、#514 候选）

- 恢复与重启：21:33 恢复交易系统（r117d 盘上）；并行会话随后完成种子修复（12-07 00:0x 手工 peak_repair → 611.364271）与三次 engine-only 受控重启（23:15:37／23:36:25／00:23:23）。23:02:26／23:04:54 两次静默 exit_code=1 查明系并行受控重启，**#513 撤回**。
- 本轮交付：`a5779c0` #511（`services/signal_processor.py` 暂停门覆盖 adjudicator/gate 主链——`can_trade()` 为假即拒开仓并 dead-letter `trading_paused:global_risk:<reason>`，平仓放行、异常 fail-open）；`6dd6236` #512（`scripts/ops/stack_supervisor.ps1` 无 cmdline 匹配 watchdog 时按任意 `watchdog.py`＋本项目新鲜心跳 ≤120s 判活）。红证 `docs/ops/_r122_pause_open_gate_511_red_proof.txt`（worktree 2F→主树 6P）。
- 装载正证：`git merge-base --is-ancestor a5779c0 6dd6236`＝true；boot 00:23:23（stub 4276 → worker pid 28508）指纹 commit=6dd6236、digest sha256:76ce7188…、dirty=325、dirty_py 无 `signal_processor.py` ⇒ 该文件盘上装载字节＝HEAD blob；并行 `4b269fb` 随后把 boot 时在盘的 r121/r122 WIP 字节提交入库（提交不改盘上字节）。门禁跑 00:04:51→00:24 的 marker CLEAN **跨 boot** ⇒ 被测树＝boot 树。
- 门禁与回归：`docs/ops/_regression_20261207_000450_chunked_final.txt` **8376P/1F/0E、guard CLEAN**（唯一红 #498，qbot 第二写点，P2 未签）；并行 00:24:20 跑 `docs/ops/_regression_20261207_0024_chunked_final.txt` 8353P/1F CLEAN、唯一红同为 #498（正交佐证）。作废跑 233720（guard MUTATED，并行 23:57:08 保存 `risk/global_risk.py` 在窗内）。
- 观察窗 30×30s（00:26:20–00:41:18）：paused 30/30 False；hb pid 恒 28508；engine_equity 611.48116–611.48661（极差 0.0009%）；dd ≤3.8e-5、tier 全 False、kill_switch enabled=False；零真实风险动作（关键词假阳已逐族原文普查剔除）。⚠ #511 行为刺激缺席：窗内无「暂停中开仓信号」⇒ 只证未回归。
- 交易所快照（00:20 只读）：引擎自 23:00 零成交/零新委托；外部 BTC 0.02 @46549.2（23:48:57–23:49:11 建仓）＋3 条件单在场（SL 45289.4×0.02、TP 48920.2×0.01、TP 47971.8×0.01）；无 okxqt 新单。
- #510 交叉：并行 `kernel/external_flow.py`（水位落盘 `data/external_flow_state.json`）＋`risk/global_risk.py` boot 宽限（≤90s）同 boot 上线，已随 `4b269fb` 提交；本会话只纳入观察。
- 新登记 **#514 候选（P3 环境 flake，未修）**：conftest 告警账本 teardown 按 pid 归因＋Windows pid 复用 ⇒ 旧行误判（实证：死 dashboard 23072 的 305 行留 tail-400 窗；23:37 我的 chunk 复用 23072 被判 +72 行）。修法＝归因加时间戳窗。
- 边界：未改阈值/资金/杠杆；未撤改非 okxqt 委托；未手补保护单；未碰并行 WIP 字节；`data/trading.db` 两笔 +9.64 手术与扩容（A/B/C）均须签字、未做。
- 证据：`docs/ops/_r122_pause_gate_load_observation.md`、`docs/ops/_r122_pause_gate_window_samples.jsonl`、`docs/ops/_regression_20261207_000450_chunked_final.txt`、`docs/ops/_regression_20261206_233720_chunked_final.txt`、`docs/ops/_regression_20261207_0024_chunked_final.txt`、`docs/ops/_regression_20261206_2334_chunked_final.txt`、`docs/ops/_r122_pause_open_gate_511_red_proof.txt`。
