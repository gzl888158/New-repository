# 日报 2026-12-07

## 一、r123 永续/交割合约只读二期（已提交 `955ae36`，未装载看板）

- 运营者指令「永续 / 交割合约模块完善」；范围限定只读面二期，写路径仍被 `_READ_PATHS` 白名单拒绝（只新增 4 个 GET 端点）。
- 内容①到期分桶（新 `kernel/contracts_expiry.py` 76 行）：临交割 ≤3d / 交割周 ≤7d / 临近月 ≤30d；负天数不折 0（expired ≠ today）。
- 内容②SWAP 资金费率（新 `core/okx_contract_derivatives.py` 277 行）：费率 / 年化（rate×3×365）/ 溢价 / 下次结算；范围＝持仓＋watchlist（watchlist 缺省空 ⇒ config.yaml 未改）。
- 内容③FUTURES 基差：标记价 vs `index-tickers` idxPx；days≤0 不年化。④批量 mark-price / open-interest。⑤目录缺条目的持仓不再静默丢弃（降级「未知」保留，修长存缺陷类）。
- 接口：`core/okx_contract_client.py` 310→379（`_derivatives()` 懒加载＋5 个委托）；改 `dashboard/contract_routes.py` 113→120、`dashboard_api.py` 650→653；新 `dashboard/contract_derivatives_routes.py` 40 行；`/api/contracts/instruments` 加 `expiring_within` 过滤＋`/api/contracts/derivatives` 聚合端点；`static/dashboard_v2.html` 到期/费率/基差/OI 列。
- 红证：worktree `_r123red`（c6ca59a）终版 14 条测试 7F/7P 全为行为级红（ModuleNotFound `kernel.contracts_expiry`／`dashboard.contract_derivatives_routes`、KeyError `expiry_bucket`、assert 1==2 丢仓、AttributeError get_funding_rates/get_mark_prices/get_derivatives）；测试文件 md5 508632bb… 与提交版逐字节相同。证据 `docs/ops/_r123_contracts_phase2_red_proof.txt`。
- 门禁：`test_complexity_freeze`＋`test_r74_census_predicate_gate_309`＋契约套件 64 passed（提交前定点）；全量回归 `docs/ops/_regression_20261207_084655_chunked_final.txt` 8409P/4F——4F 全数归因外来：3F＝并行会话现货 WIP 破坏 freeze（`dashboard/spot_routes.py` 131→250、`core/okx_spot_client.py` 287→297、生产总 LOC +602）与 census（新增生产 .py ⇒ files_scanned 552≠551），1F＝常驻 #498（qbot 第二写点，P2 未签）。mutation guard rc=1（MUTATED）复核：仅 `dashboard/spot_routes.py` 09:07:19 与 `core/okx_spot_client.py` 08:54:22 两文件，均为并行现货写、与本轮合约文件无交集 ⇒ 判外来漂移有效（r114/r122 同先例）；合约套件在 c09 桶内 399P/0F。
- 装载：新路由/字段只在看板进程重启后生效；**引擎无需重启**（纯看板只读面）；静态 HTML 每请求读盘即时生效。未重启前不得声明「已装载」；重启属运营者确认项。

## 二、r124 综合概览完善（已提交 `1267fb8`＋`b470fa3`，未装载看板）

- 运营者指令「综合概览模块完善优化」；纯展示层，未动阈值/资金/杠杆/委托。
- 修复①画布空态自毁（长存 UI 缺陷）：6 处图表（`equityChart`／`overviewStrategyChart`／`overviewPositionChart`／`strategyBarChart`／`strategyPnlTrend`／`fundingChart`／`liquidityChart`）空数据时曾把 `canvas.parentElement.innerHTML` 整体改写为「暂无…」，canvas 被销毁后 `updateOrCreateChart` 永远找不到锚点 ⇒ 数据恢复也永久停在空态。改为 `setChartEmpty()`（隐藏 canvas＋兄弟节点提示）与 `clearChartEmpty()`（恢复），数据恢复即可回图。
- 修复②权益面板空数据时显示「最大回撤 0.0%」：`renderEquityCurve` 加空分支（badge `--`，不画图）。
- 完善③综合概览新增 OPS 行（三卡）：资金利用率（`capital_utilization`：利用率/目标、仓位乘数/档位、闲置资金、保证金对账与推荐动作）、风控水位（`risk_dashboard`：综合风险分/等级、当前回撤（effective_peak 口径）、30 日最大回撤、开仓状态＋暂停原因）、引擎权益口径（引擎权益/引擎峰值/外部已实现隔离/账户权益＋外部浮动）。
- 完善④引擎权益口径数据面：`dashboard/engine.py` 新增 `_read_engine_account_display()`（89 行，含注释），读 `data/risk_status.json` 并归一 dict/标量两种 schema（`external_pnl_exclusion.realized_since_boot`／`foreign_unrealized_pnl`、`drawdown_basis.engine_denominator`）；快照 >120s 判 stale，**数值全部置 None、不回落旧值**（#486/#491 陈旧种子教训），UI 显式提示「风控状态文件缺失或过期（不回落旧值）」；`get_risk_dashboard` 结果新增 `engine_account` 键（向后兼容，旧消费方无感）。
- 性能⑤文本区块级哈希跳过：`_sectionHashes`＋`_sectionChanged()`，`renderHistoricalPerformance`／`renderOverviewMarket`／`renderOverviewOperations` 数据未变时不再每 tick 重建 innerHTML（图表原本已有 `_hashData` 跳过）。
- 红证：worktree `_r124red`（955ae36，修复前）7F——每例均 `AttributeError: type object 'DashboardEngine' has no attribute '_read_engine_account_display'`；同树 HTML 中 `setChartEmpty/clearChartEmpty/renderOverviewOperations/ovUtilBadge` 出现次数 =0。证据 `docs/ops/_r124_overview_red_proof.txt`。
- 门禁⑥基线修正 `b470fa3`：发现 r121/r122 轮（4b269fb）把 `scripts/complexity_baseline.json` 的 `total_loc` 从 262833 手补到 263632，而该树逐文件 `splitlines()` 实际合计 263217 ⇒ 普查等式 `den.lines == baseline.total_loc` 带 +415 通胀（`test_r74_census_predicate_gate_309` 在其后所有提交上必红，属遗留缺陷不是本轮引入）。本轮按逐字节口径收敛：`total_loc` = 263778（＝b470fa3 树 scan 实测，含本轮 engine.py +89），`dashboard/engine.py` 3097→3186，函数 `get_risk_dashboard` 155→157（加键 2 行，属有意增长）；file_count 551 不变。
- 验证：干净 worktree `_r124verify`（b470fa3）133 passed＝`test_complexity_freeze`（PASS 551/263778）＋`test_r74_census_predicate_gate_309`（含 census 等式）＋`test_r77_publish_fail_closed_324`＋`test_r124_overview_engine_account`（7/7）＋`test_dashboard`＋`test_dashboard_risk_metrics_167`＋`test_okx_contract_client`。
- 全量回归：见下节（干净 worktree `_r124verify` 内运行，被测树＝`b470fa3` 提交树）。

## 三、门禁与全量回归

- 最终运行：stamp `_regression_20261207_091855_chunked`，在干净 worktree `_r124verify`（检出 `b470fa3`，对共享树并行写免疫；498 files / 8368 items / 22 桶）执行。终判 **8351 passed / 13 failed / 0 error / 4 skipped**；mutation guard rc=0 `CLEAN`（起点 09:18:56 commit=b470fa3，启动后零 .py/基线保存 ⇒ 被测树与提交树逐字节相同）。`VERDICT: FAIL` 仅因 13 F，逐条归因如下——**无一是 r123/r124 代码回归**。
- 7 F（chunk 08）＝干净树环境性：4×`test_kill_switch.py`（`disable` 走 `sign_disable`/`verify_disable_block`，要求 `.env` 的 `KILLSWITCH_DISABLE_TOKEN`；干净树只有 `.env.example` ⇒ fail-closed 拒绝）＋3×`test_manual_override_*`（运行期豁免表 `data/manual_override_positions.json` 为非跟踪文件，干净树缺失）。正证：同提交 `b470fa3` 主树（有 .env 与运行期 data）定向复跑这 3 个文件 **40 passed**。
- 6 F（chunk 16）＝ 5 环境性＋1 已知项：4×`test_r84_kill_switch_disk_plane_367_370.py`（同令牌因，日志 `verdict=token_env_unset`；进程内置哑元 `KILLSWITCH_DISABLE_TOKEN` 后 **16 passed**）＋1×`test_r72_live_state_writer_isolation_301.py::test_301_live_risk_status_never_shows_fixture_shape_during_unit_run`（`NameError: name 'pytest' is not defined`——该用例仅在「实盘 risk_status.json 不存在」时走 `pytest.skip` 分支，而文件未 `import pytest`；干净树无实盘文件首次暴露，属潜伏测试缺陷，登记候选，非生产代码）＋1×`test_r85_killswitch_disk_proof_375.py::test_only_the_kill_switch_class_writes_the_state_file`（写侧普查多出 `qbot/live_runner.py`＝**#498**，P2 未签、qbot 第二写点；084655 同红，非本轮引入）。
- 基线门禁转绿：`test_complexity_freeze`（PASS 551/263778）、`test_r74_census_predicate_gate_309`、`test_r77_publish_fail_closed_324` 全过 ⇒ `b470fa3` 修复的 +415 手补膨胀已收敛，084655 的 3 条基线红不再出现。
- 证据：`docs/ops/_regression_20261207_091855_chunked_final.txt`。

## 四、装载说明与待办

- r123＋r124 均为看板侧交付：**引擎不需要重启**；看板进程重启后新路由（`/api/contracts/derivatives`）与 `engine_account` 字段才生效；静态 HTML 即时生效。装载＝运营者确认项，本报告不声明已装载。
- 队列不变：扩容 A/B/C（须签字）＞#496（须签字）＞#493＞#498（P2 未签）＞#501＞#502 候选＞#505（须签字）＞#504 余部……；#508（r120）已提交未装载。
- 未动：阈值/资金/杠杆/委托；config.yaml 未碰；并行会话现货/编排 WIP 未碰（提交走 pathspec／隔离索引）。

## 证据

- `docs/ops/_r123_contracts_phase2_red_proof.txt`
- `docs/ops/_r124_overview_red_proof.txt`
- `docs/ops/_regression_20261207_084655_chunked_final.txt`
- `docs/ops/_regression_20261207_091855_chunked_final.txt`

## 五、r125 现货交易对与行情完善（本仓 `a4166c2`＋`9186cc0`＋`3f6188d`＋`c4f42ac`＋本次留痕提交，12-07 10:36 看板已装载）

- 指令「现货交易对与行情完善」，边界＝只读：不进交易池、不下单、不改策略/杠杆/提现；写路径仍被白名单拒绝，`url_map` 里非 GET 的现货路由为 0。
- 做了什么：目录侧把被丢弃的 46 个 instruments 键做成可用口径（下架排期 8、`upcChg` 变更预告 68、零费率 4、新上币 8、多报价币 588、三档价格限制带、单笔上限、开盘方式）；行情侧补点差与盘口感知（买一/卖一/`spread_bp`/`has_book`，实测 BTC-USDT 0.0216bp、全场中位 42.03bp、p90 185.03bp、最差 19442.97bp）与日内（UTC0/UTC8）涨跌、振幅、区间位置、流动性分层、`vol24h`/`last_sz`；新增 `/api/spot/candles`·`/api/spot/book`·`/api/spot/detail` 三只读端点与 `data/spot` TTL 缓存（candle 60s／book 10s）；现货页签重做（排序／筛选／标记列／详情卡）。
- 为什么值得做：点差是 r121/r122 成本口径的地基——12-06 统计「价差＋滑点 ≈ 毛利 44%」，而 1258 个对放在同一把尺下，中位点差 42bp、p90 185bp，说明「TP 难触发」是结构性的（MFE p50 仅 0.37%），不是参数不够激进。
- 质量：红证先行（HEAD 干净树 28F/2P）；复杂度门禁 [C] 走真重构消解（`register_routes` 160 行→8 行映射表），[A]/[B] 以「HEAD 基线＋本轮 645 行」最小差分入镜、不用 `--update`；干净树 151 passed、freeze PASS（552／264423）；真盘逐路由离进程实测（缓存写 `%TEMP%`，生产 `data/spot` 未碰）。
- 修掉的静默缺陷：`/api/spot/quotes?flag=zero` 因 `quote_extras` 漏 `is_zero_fee` 而空表，改为由 `SIGNAL_KEYS` 反推＋结构断言，修后实测 4 行且与目录一致。
- 全量分片回归：**8395 passed / 3 failed / 0 error**（起点 `787543a`、502 个 `git ls-files` 测试文件／20 桶轮转／墙钟 1429s／BelowNormal／mutation guard **CLEAN**：起点后零 .py 写）；三条红全数归因外来：c01 `test_live_repo_matches_committed_baseline` 与 c11 `test_309_census_denominator_equals_the_frozen_baseline` 同一根因＝主树未提交的 `orchestration/quant_agi_orchestrator/*` 净增恰好 +415（r118 在途，`git diff --numstat` 逐项核对：_diagnostic_account_plugins 210／_perception 57／_config_schema 55／_learning_state 39／_config_init 29／_action_dispatch 14／scheduler 8），与本轮文件无交集；c08 `test_r85_killswitch_disk_proof_375::test_only_the_kill_switch_class_writes_the_state_file`＝常驻 **#498**（`['core/kill_switch.py', 'qbot/live_runner.py']` 第二个 L0 状态写点，P2 未签）。本轮 30 例落在 c13/c14/c15，0 红。（`docs/ops/_regression_20261207_0943_chunked_final.txt`）。
- 装载：本仓看板进程 pid 25696/4736 重启后新字段与新路由生效；引擎不加载该模块、无需重启；HTML 已即时生效（`curl :8080/` 与磁盘逐字节相同），未重启前现货新列为空、详情显示「详情加载失败」，无资损面。重启＝运营者确认项。
- 装载执行（运营者批准）：10:36:32 只停 `dashboard_api.py` 的 25696/4736，10:36:33 按 `start.py:_launch` 同参裸起 19480/7584，8080 五秒内复听 ⇒ 停机 <6s；引擎 28508／watchdog 29580 与 `heartbeat.json`（age 7.8s）未受影响。复测 `candles·book·detail` 由 404→200、写方法 405、`?flag=zero` 出 4 个真零费率对，全场中位点差 47.48bp（早间 42.03bp，行情自身漂移）。
- 装载即抓到的第三例静默归零：旧进程写的 11 键 `instruments.json` 被新代码按目录 6h TTL 照用，四个信号计数一度全 0，`refresh=1` 恢复 8/4/8/67；已加磁盘缓存形状版本封套 `_CACHE_VERSION=2`（红证先行：`test_old_shape_catalog_cache_is_not_trusted` 先红 `cache≠live`），`core/okx_spot_client.py` 301→306、基线 264423→264428（不吃外来 +415），现货四文件 38 passed。守卫待下一次看板重启进活进程，本次活进程数据已正确。
- 装载后复跑与自纠：10:50 那次（起点 `3f6188d`）**8389 passed / 10 failed**，其中六条是我自己造成的——把并行副本独有的运营账本冠上本仓取证目录前缀写进了账本，`scripts/ledger_row_gate.py --evidence` 判「引用了不存在的证据」，正是 c17 `test_r49_ledger_row_gate_217.py` 六例所断言的事；改回裸文件名＋说明后 gate **OK／247 条点名证据全部存在且已入库**、该文件 **28 passed**（文档提交 `c4f42ac`）。第七条 c18 `test_learning_settlement_ingestion::test_strategy_evolution_result_is_candidate_only`（`'rejected' ≠ 'pending_validation'`）属桶内进程级状态敏感：该桶按驱动同法重算 25 个文件、现货/r125＝0，单跑该文件绿、桶内三个可见文件组合跑 **40 passed**，机理是 `strategy_evolver._build_candidate` 在 `best_fitness` 仍为 `-inf` 时返回 None。
- 终版全量分片回归（起点 `c4f42ac`，11:18:30–11:41:44，墙钟 1394s）：**8396 passed / 3 failed / 0 error**，BAD-CHUNKS 只剩 `[1, 8, 11]`，BelowNormal／mutation guard **CLEAN**（起点后零 .py／基线写）。三条红逐字复算：c01 冻结门 `[A] 生产总 LOC +415（264428 → 264843）`、c11 普查门 `264843 ≠ 264428`（同一根因＝主树未提交 `orchestration/*` 9 文件净增恰好 +415），c08＝常驻 **#498**；与本仓现货文件零交集。**r125 的代码面背书以该次为准。** `_CACHE_VERSION` 守卫仍需下一次看板重启才进活进程（线上缓存已刷成新形状，无损坏面）。
- 提醒：并行会话工作在另一副本（`E:\新建文件夹\okx`），其 `withdraw_watcher` P0 修复与本仓 `config.yaml`（无该键）不同源；两副本合并前编号与基线不可互认。

## 六、实盘栈停摆取证（13:12–14:55，只读；本会话未重启任何进程）

- 14:50 按「闭环」去做第二次看板重启前置检查，发现**整栈已停**：无任何 python 进程、8080 无监听、`data/heartbeat.json` 不存在、`data/app.lock` 不存在；engine 最后一行 13:35:58（pid 19260）、watchdog 最后 13:32:26、dashboard 最后 13:13:46；无停止横幅/退出记录 ⇒ 外部强停（Stop-Process 级），非崩溃退出。全序见 `docs/ops/_stack_outage_20261207_1336.txt`。
- 当日启停史：10:46:52 WS 断链 → watchdog `29580` 强杀 4276、10:47:15 起 23656；13:12:38 公共 WS 停更 3842s＋私有 WS 心跳超时＋EMERGENCY REGIME → 13:12:58 强杀 23656、13:13:01 起 22600；**13:14:27 出现第二个 watchdog `29688`**（两次整栈启停叠加）；13:15:12–13:17:18 连续三次启动崩溃：`AttributeError: 'OrderStartupSynchronizer' object has no attribute '_contracts_to_coins'`（`execution/order_persistence.py:807`，该方法只定义在 `OrderPatrolService`，文件无本地改动、属已提交代码的潜伏点）；13:17:21 第四次成功（26208/19260）运行至 13:35:58。
- 风险侧事实：13:35:54 STRK-USDT-SWAP 浮亏 −192.96%、liq 距离 4.68%，close/reduce 全部 `verdict=skipped:manual_override`；13:30:23 已由 `operator:intervention` 置 `is_paused=true`（回撤 41.93%>25%）。**14:52 只读交易所核对：STRK 已不在仓（已被人工平掉）**，当前唯一持仓 JCT-USDT-SWAP −203 张（uPnL +1.2）、条件单 0 条。
- r125 二次重启处置：单起看板只会展示 13:35 旧快照（含已平的 STRK），且可能与整栈拉起争 8080 ⇒ **未执行**；`_CACHE_VERSION` 守卫已在 HEAD，任何下一次启动自动装载，不再是待办。待运营者决定：整栈何时拉起、`is_paused` 是否保持、是否授权修 `OrderStartupSynchronizer` 崩溃点（执行路径，需单独签字）。

## 七、r126 深化交易策略：趋势相位门（已提交 `b79eef7`＋`804e97d`，未装载）

- 指令「深化交易策略」。选型依据（读账）：`ema_trend` 是唯一有实盘正期望的趋势策略（30d +9.66／69 笔、7d +10.21／32 笔），其入场只有「EMA 多空排列＋ATR% 下限＋量能确认」，**没有 ADX 拐头／背离维度**；而库里已有一套审过单测的相位标尺 `analysis/trend_phase.py`（ADX 拐头 ≥1.0 且 RSI 顶/底背离 → `EXHAUSTING`），只接在 AGI 信号链（`core/signal_generator.py` 3 处），策略路径完全没用 ⇒ 「衰竭期追单」缺口在策略侧无人看守。
- 改动：新 `strategies/_trend_indicators.py`（Wilder ADX 带 `adx_prev`／±DI、Wilder RSI 带回看、`classify_entry_phase` 直接复用既有分类器，一把尺）；`DonchianBreakoutStrategy._wilder_adx` 改为委托共享标尺（golden ADX `13.6715726522` 逐位一致，测试冻结＋「截断一根 ADX＝adx_prev」恒等）；`EmaTrendStrategy` 与 `DonchianBreakoutStrategy` 入场在原有门之后新增 **EXHAUSTING 拒绝**（ema_trend 在资金费率增强后；donchian 在 ADX 下限门后），日志 `P126 相位过滤`＋指标 `{strategy}_filter_total{reason=phase_exhausting}`；`phase_filter_enabled` 默认 `true`、UNKNOWN／数据不足 fail-open 放行；config.yaml 未改。
- 边界：只收紧入场、不动出场／仓位／杠杆／阈值／资金；新模块零三方依赖、不触网络与磁盘；donchian 仅重构不改变数值路径（golden 钉死）。
- 红证`_r126red`@`1e2b222`——只放测试 → 收集期 `ModuleNotFoundError: strategies._trend_indicators`；再放纯增量模块（策略未接线）→ **5F/14P**，五条红全是 `AttributeError: ... has no attribute 'classify_entry_phase'`（缺口精确落在两组策略的入场门接线）。证据 `docs/ops/_r126_trend_phase_gate_red_proof.txt`。
- 验证：主树 r126 **19 passed**；相关面 `test_trend_phase`／`test_234_ghost`／`test_sniper` **39 passed**；干净树 `_r126verify`@`804e97d` 定点 **51 passed**（架构门 2＋r126 19＋census 等式＋freeze 13＋…）。
- 门禁修正（同轮）：①`complexity_baseline.json` 收口 **553 文件／264597 行**（＝HEAD 264428＋本轮 +169），并把并行 r118 预提交垫入 baseline 的 9 个 `orchestration/*` 条目回锚到已提交树值（HEAD 自身「entries 合计 264843 ≠ header 264428」的 +415 自相矛盾消除）；②架构门 `[B] 包 strategies 新增依赖 analysis（fan-out 7→8）` 属本轮真实新边 ⇒ 按门禁文档路径 `architecture_metrics.py --update` 重锚（`804e97d`；语义差仅此一条边，既有环仍只有 `core <-> dashboard`），理由＝策略层复用既有相位标尺比复制实现更安全。
- 全量分片回归：第一跑 `docs/ops/_regression_20261207_150904_chunked_final.txt`@`b79eef7` **8399P/15F/0E/4S**，guard **CLEAN**；15F 中 2F＝架构门同一新边（c03 `test_architecture_metrics`／c16 `test_292`，真实门红，已按 --update 收口），其余 13F 与既往环境红同型。终版第二跑 `docs/ops/_regression_20261207_152942_chunked_final.txt`@`804e97d`（起点 15:29:43，guard **CLEAN**、被测树＝提交树）：**8401P/13F/0E/4S**，BAD-CHUNKS `[8,16,17]`，**零代码回归**——11F 环境性（c08 7F＝4×`test_kill_switch` 缺 `.env` `KILLSWITCH_DISABLE_TOKEN`＋3×`manual_override` 缺运行期 whitelist；c16 4F＝`test_r84` 同令牌因），同提交主树哑元令牌复跑 4 文件 **56 passed** 正证；1F＝**#515 候选**（`test_r72` skip 分支 `pytest.skip` 缺 `import pytest`，仅干净树无实盘 `risk_status.json` 时触发）；1F＝常驻 **#498**（qbot 第二写点，P2 未签）。
- 装载：引擎侧代码 ⇒ 须整栈重启生效；当前**整栈停摆未拉起**（13:36 外部强停后无 heartbeat、无 python 主进程、boot 指纹停 12-06 23:15）⇒ **未装载**；重启属运营者确认项。
- 未动：阈值／资金／杠杆／委托；config.yaml；并行 WIP。
