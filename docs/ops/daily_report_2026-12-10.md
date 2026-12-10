# 日报 2026-12-10（跨夜窗口：12-09 23:0x–12-10 01:3x）

- 窗口主题：影子信号镜两步（r147/r148）＋L1 杠杆缓存化（r149）三批收口；全部零交易所写、不装载，装载统一待用户指令。

## 〇、前夜结转（台账/文档在案，一句带过）

- r145 14U 增长方案（docs-only）：`docs/ops/_growth_plan_14u.md`——14.1354U 事实核对、成本/毛利 88.28%、SL 从未先盈利 80%、Stage 0–3 路线与一票否决清单。
- r146 L8 延迟埋点（4f8c18b）：`execution/latency_trace.py`＋`order_attempts.latency_breakdown`（纯观测）；回归 12 env 补齐后 16 passed＋4 已知红；装载后看 `[LATENCY]` p50/p95。

## 一、r147 影子信号镜 Step 1：risk_gate 前信号→意图落账（b88d0c3，不装载）

- 背景：r133 影子挂全门禁之后，暂停期 0 样本（r146 实测 `data/shadow_mirror.jsonl` 不存在）；把影子入口前移到风控裁决之前。
- 红证：11 用例，父提交 c4ae3e4 上 **9F/2P**（2 绿＝设计内 legacy 守卫），证据 `docs/ops/_r147_red_proof.txt`；b88d0c3 定向 11P＋相邻拒单溯源/暂停门 72P。
- 实施（3 文件 +420）：`execution/shadow_intent.py`（intent/verdict 两行、fail-open、开关与 r133 同源）；`services/signal_processor.py` 观测包装（原风控体不动、死信回填 blocked、异常路径落 exception 后重抛）。
- 回归（b88d0c3 隔离 worktree，env 对齐）：**8,714P/10F/3S/881.23s**。10F＝已知红 4（复杂冻结累计 +3,731/本批 numstat +183；r74/r77 普查 564≠553；r85 live_runner 写方）＋r49 取证面 6（两份 r146 证据未入库，git 状态判定；本批入库后主树 r49 复跑 28P 闭合）。零新增不可归因红。
- 验收（装载后）：暂停期 intent/verdict 成对产生、phase=pre_risk_gate、每 intent 恰一条 verdict、零委托；装载前 0 样本。

## 二、r148 影子信号镜 Step 2：虚拟撮合＋纸面绩效（afd6fba＋92a8dcc＋ac7d67c，不装载）

- 预注册：`docs/ops/_r148_shadow_paper_design.md`（v1 先于数据定版，Stage 1 窗口不改口径）。
- 交付：`execution/paper_matcher.py`（纯离线确定性撮合：下一整分钟起、限价=委托价 maker 0.02%、市价=下一根 open＋3.6bp taker 0.05%、15min 未触 unfilled、按策略括号退出同根先 SL、Wilder ATR SL、MFE 悲观口径、14.1354U 基准回撤）＋`scripts/ops/shadow_paper_report.py`（只读 CLI：join 账本/暂停覆盖率/漂移/Stage 1 九 flag → `data/shadow_paper_report.json`）。
- 红证：19 用例父提交 c4ae3e4 上 **19F**；口径修正 5 断言在 afd6fba 上 **5F/14P**；证据 `docs/ops/_r148_red_proof.txt`、`docs/ops/_r148_fix_red_proof.txt`。
- 回归（ac7d67c 隔离 worktree，env 对齐）：**8,748P/10F/3S/841.54s**（收集 8,761；10F 与 r147 同族：已知红 4＋r49 取证面 6；较 r147 树 +34 新用例全绿）。
- 验收（装载后）：`shadow_intents.jsonl`→≥100 笔纸面成交→报告九 flag 全 true 进 Stage 2 评审。

## 三、r149 L1 杠杆缓存化（838e343，不装载）

- 口径（r133 §B2 L1）：`_set_leverage` 506s→≈0；缓存优先、缺失同步限时 2s、失败降级不阻塞、预热清单、成交后异步 verify。
- 红证：15 用例，父提交 afd6fba 上 **11F/4P**（4 绿＝既有缓存行为基线守卫），证据 `docs/ops/_r149_red_proof.txt`；838e343 定向 15P，三批合计定向 118P。
- 回归（838e343 隔离 worktree，env 对齐）：**8,743P/10F/3S/819.49s**（收集 8,756；10F 与 r147 同族；较 r147 树 +29 新用例全绿）。
- 验收（装载后）：`[LATENCY]` prelude/pretrade 无杠杆 REST；无 `LEVERAGE_SETUP_FAILED` 中止；`_leverage_degraded` 可读；预热默认空清单＝启动不写交易所。

## 四、影子 Stage 1 当前状态（四问口径）

- 暂停＋L0 下能否产生样本：**代码就绪、当前 0 样本**（引擎仍 b296747/pid 28688；装载后即开始积累，无需解暂停/恢复实盘）。
- 零委托 100%：结构＝shadow_intent/paper_matcher 无任何下单/撤单/划转/网络调用（AST 门禁锁定）；运行＝orders.db 自装载后 0 新单（max create_time 2026-12-09T14:32，total 16,550）。
- 覆盖/漂移口径：预注册（trace 或 ±2s+symbol+strategy join；漂移=mirror 记录价 vs order_attempts 真实成交）；暂停期以触发后首根 1m 参考漂移仅观测不计否决。
- 0 样本期：Stage 1 flag 中无样本项输出 null，不造假绿。

## 五、待办

- 三批装载待用户统一指令（保持暂停＋L0＋shadow=shadow；验收 boot 指纹/repair_id/零委托/影子样本可跑）。
- 装载后按日跑 `python scripts/ops/shadow_paper_report.py --fetch`，≥100 笔纸面成交出第一份 Stage 1 预检。
- 续接 L2（滑点取价禁同步 REST）→L3（门禁期零 SQLite 阻塞）→L4（风控/账户单次快照），各批红证＋回归＋不装载。
- 风险边界：暂停/L0/手动仓/交易所条件单不动；零下单/撤单/划转；r118 WIP 不碰；`.env`/密钥不打印不提交。

## 六、r156 trend_scan 启用签字落盘（config enabled: true，随下一轮装载生效；本次零重启）

- 指令：运营者原文「启用 trend_scan 改 true 随下一轮装载生效」——签名启用 r129 B1 全局趋势扫描器（此前默认 off，回放命中 52.76%＜55% 已入档）。
- 变更：`config.yaml` `trend_scan.enabled: false→true`＋签字注释一行；top_n=24／interval_sec=60／concurrency=3／min_turnover 5,000,000／max_spread 20bp／rank_weights 等参数全部不动；YAML 解析已验证（enabled=True）。
- 生效方式：当前引擎 pid 25612（boot=e5deb70，本日 07:40:55 起动）热内存仍为 off；**本次不重启不装载**，随下一次装载 boot 一并加载（config 既有规则：默认 off，签字改 true 后随下次引擎重启加载）。
- 影响面：扫描器只读公开行情、纯展示，不接聚焦分配/regime_gate（r129 设计）；对风控门、sizing、下单链路零行为影响。生效后验收＝`data/trend_scan_snapshot.json` 按 60s 刷新、看板扫描器状态由「尚未运行」转运行。
- 边界：零重启；零下单/撤单/划转；暂停/L0/手动仓/交易所条件单不动；r118 WIP 不碰。

## 七、r157 peak_repair 签章（engine 基准 14.1447，随下一轮装载消费；零重启零暂停变更）

- 背景：旧签章 pr-605a9d5a9a4e（21.9721×3，signature operator @12-09T23:04:48）**已于 12-09 23:06:01 装载消费**（journal＋`data/peak_repair_applied/peak_repair_pr-605a9d5a9a4e.json`，boot_pid 28688）。螺旋回归的原因是之后手动仓 OKB-USDT-SWAP 空单保证金环（≈10.3）按 #497/r117 从 engine 口径剔除，engine_equity 落到 ≈14.07–14.13 而 engine_peak 停在 21.9721 → 12-10 07:41 装载 sanity 35.62% ≥ tier3 复锁（pause_owner=engine:risk_drawdown）。
- 签章决策：实算回撤口径为 engine 归因（external_pnl_exclusion.enabled=true）；脚本 basis A 账户口径 24.3835 签入会让 engine dd 变 ≈42.35%（更糟）→ 弃用。本轮签 **A2 = max(engine_equity, initial_capital) = 14.1447**（三 peak 同置），装载后 engine dd ≈ 0.50%；账户口径靠 peak 自动抬升自愈（24.41>14.1447 ⇒ 首 tick peak:=24.41，dd=0）；手动仓平仓后 engine equity 回升同样自动抬升，无假回撤。
- 产物：`data/peak_repair.json`（签字载荷，data/ gitignore，待下一次装载由 `_consume_peak_repair()` 消费）＋审阅副本 `docs/ops/peak_repair_proposal_20261210.json`（sha256 8b29d219…，repair_id **pr-8b29d2195442**）＋证据 `docs/ops/_r157_peak_repair_20261210.md`。`validate_signed_repair` 本地通过（True/ok）。
- 下一轮装载预期：三 peak→14.1447、归档 `data/peak_repair_applied/peak_repair_pr-8b29d2195442.json`、journal 追加、risk_status.repair_id=pr-8b29d2195442；**暂停不自动恢复（#354）**，解除仍需操作者单独指令。
- 边界：零重启、未改暂停状态、零下单/撤单/划转；手动仓/跟单仓/交易所条件单未动；r118 WIP 不碰。

## 八、r158 装载轮（签字执行：装载「装载即恢复交易」；12:26–12:56）

- 指令与口径：运营者「装载轮签字」；就重启后暂停语义（#286 boot 丢弃磁盘暂停＋r157 修复后 dd≈0.5% 不复锁 ⇒ 重启即自动恢复交易）经问询，运营者选择「装载即恢复交易」——本轮＝全栈重启装载 r154/r155/r156＋消费 r157 签章＋交易状态随装载恢复。
- 预检：现役 boot=e5deb70（07:40:55）已含 r147–r153；本批增量＝r154 `execution/paper_matcher_v2.py`＋`scripts/ops/shadow_paper_report_v2.py`（离线）＋r155 `--since-ts` 窗过滤＋conftest 影子环境隔离＋r156 `config.yaml` trend_scan.enabled=true＋r157 签章数据文件；装载前交易所只读全平；手动 OKB 空单已于 11:33 操作者解除 L0 后平仓（engine=account=25.2314，口径重合无保证金环）。
- 装载链（rc 全 0）：`scripts/ops/backup_state.py --label pre_restart_r158_load`（trading.db integrity=ok）→ stop.py（6 pids）→ rotate_contaminated_ledgers.py（archive 轮转）→ start.py 约 10s：watchdog 24096／stub 3236／worker 12460／dashboard 10564；boot fingerprint commit=**4816ae2**、**config_dirty=[]**（r156 已随树装载）、脏树 988 项 [#368] 宣告在案。
- r157 repair 消费：12:27:43.875 **APPLIED pr-8b29d2195442**——归档 `data/peak_repair_applied/`＋journal 第 2 行＋源 `data/peak_repair.json` 已删＋`risk_status.repair_id=pr-8b29d2195442`；随后启动 sanity 先按 current 25.23 重置、repair 三 peak→14.1447，再由自动抬升规则（equity 25.2315＞14.1447）改写为 25.231464——设计路径（repair 生效后再被自愈规则覆盖，非签章失效）；当前账户/引擎 dd≈0，无假回撤。
- 暂停语义（#286）：磁盘 is_paused/pause_time(07:41:17)/pause_reason 被 boot 丢弃（receipt `boot_does_not_restore_pause_286`），启动风控链重算 dd≈0.5%＜tier1 → **未复锁**；pause_journal 12:27 后新增 0；L4.trading_paused=False／L5.emergency=False ⇒ 交易随装载恢复（操作者口径）。
- 交易所与账本：12:29 只读探针 totalEq=25.2176（引擎 risk_status 读数 25.2314，时点/标记价差）、POSITIONS／PENDING／ALGO 全空；orders.db 自 12:27 **零成交**——12:55:15 新增 1 行 rejected（XRP-USDT-SWAP trend buy，`min_notional`／`micro_trade`「notional 4.50 < min 5.00」，#395 族既有硬下限，无 exchange id、零敞口）；risk_gate 拒单均为 capital_focus/regime_gate 常规语义，非暂停。
- 激活核对：r156 trend_scan 持续 24/24 ok（60s 刷新、errors=0，快照 12:33 仍在更新）；r147 影子 intent 账本 `data/shadow_intents.jsonl` 累计 2,088 行（07:40 以来）；r140 `data/allocation_decisions.jsonl` 恢复落行（13 行且增长，r140 验收观测起点兑现）；r154/r155 离线件在位（报告 v2 CLI 含 `--since-ts`）。
- 装载后首份影子 Stage 1 预检（v1 只读 CLI `--fetch`）：intents 1,047→纸面成交 704／平仓 668／胜率 16.02%／成本毛利比 7.32%／SL 从未先盈利 26.9%／最大回撤 1,919.8%（基准 14.1354U，v1 破产钳制未拦）→ **stage1_ready=False**（经营性观察非闸门；v2 预注册稿口径待签字）；`--fetch` 五 symbol 公共 K 线 URL 超时降级用缓存（网络抖动，非阻断）。产物 `data/shadow_paper_report.json`。
- 观察窗（12:27–12:56，≥28min）：CK1（12:37）is_paused=False、心跳 pid=12460 uptime 600.8s、trend stale=False、新单 0、pause 136 行无新增；CK2（12:34）同口径全绿；CK3（12:55:53 收官）is_paused=False、心跳 pid=32892 running 981.1s、trend ts=12:53:49 持续、pause 新增 0、attempts 141（regime_gate/capital_focus 常规族）；全窗 ERROR/CRITICAL 36 行逐条归类＝#368×1／repair APPLIED×2／#486×1／#129×23／TimeoutError×5＋patrol 超时 3＋alert 投递 1（同根交易所 REST 慢段，既有网络族），零 traceback。
- 窗口内二次 boot（12:39:17–22，操作者手动 start.py）：旧栈 12:37:55–12:39:17 静默消失（无 stop.py 痕迹/无 traceback）；新栈 watchdog 28476／stub 27464／worker 32892／dashboard 7024+26208。旁证：launcher #368 CRITICAL 由运营者粘贴给并行会话触发只读交叉核对（存证 `docs/ops/_r158_fingerprint_crosscheck.md`，提交 3daa9a4）；本机无匹配计划任务；本会话零 taskkill/stop/start。影响：两轮指纹同 commit=4816ae2、config_dirty=[]、tracked 代码零差异（dirty 991＝989 untracked 证据＋2 docs 修改）⇒ 装载内容不变；repair_id=null 属每 boot 消费字段（boot#1 已消费，journal＋archive 凭据完整）；raw peak 909.497 被 boot#2 初始化带回审计字段，effective_peak 重锚 25.2314、engine_peak 25.231464 ⇒ dd≈0 未复锁；功能活化（trend_scan/shadow/allocation）在新 boot 续行。
- 窗口结论：心跳/看板 restart_count=0/错误面/零 pause 新增/订单零成交五项在两次 boot 合并窗口下全部达标，r158 装载轮验收有效。
- 影子 Stage 1 v2 首跑（指令「跑一下 shadow_paper_report_v2 积累样本」）：窗口 `--since-ts 2026-12-10T12:27:00`（装载时点起算），111 意图→limit 主口径 filled 17／closed 13／win 15.4%／mean −23.8bps／cost-gross 45.8%／SL 从未先盈利 45.5%／maxDD 3.53%（market 对照口径 −26.5bps）；stage1 flags：filled≥100 F／bps>0 F／cost≤30% F／SL≤40% F／zero-exchange-orders T／maxDD≤10% T／drift null（无真实成交可 join）⇒ **stage1_ready=False（积累中）**。产物 `data/shadow_paper_report_v2.json`（K 线缓存已回写）。**运维要点：`--fetch` 必须带代理 `HTTPS_PROXY=http://127.0.0.1:7897`（直连全超时；v1 同病），后续每日跑沿用同窗口。**
- 边界：零代下单/撤单/划转；手动仓/跟单仓/交易所条件单不触碰；r118 WIP 不触碰不代提交；回滚预案＝stop.py → `git checkout e5deb70 -- <r154/r155 路径>` → start.py（r156 config 与 r157 数据另议）。证据：`docs/ops/_r158_load_and_window.txt`。

## 九、开始交易启单轮（指令「开始交易」；18:26–18:50）

- 指令与诊断：运营者「开始交易」。三个叠加阻断收敛为一次全栈重启：①**EXTREME  Circuit breaker 暂停**（13:45:08，manual reset required）：pause_journal 实证引擎口径 equity 27.4964→25.2918（≈−8%），来源是外部 UMA-USDT-SWAP 空单 126.58U（≈4.9× 权益）标记价波动——risk_events 同期 `skipped:foreign_only_exposure`／`skipped:reduce_disabled`，保护减仓单 orders.db rejected 无 exchange id 零触达（r117/#503 外仓隔离按设计生效）；#286 boot 丢弃磁盘暂停 ⇒ 重启即解除，本轮**未用** reset_pause 令牌通道（reset_trading.py 需要 KILLSWITCH_DISABLE_TOKEN，无必要故未走）。②**影子模式**：`.env OKXQT_SHADOW_MIRROR=shadow` 在进程启动时读入，`_reject_order_async(status="shadow_mode")` 拦截全部实盘单（07:46/12:01 有抑制记录）；③**派生干预标志**：`/api/intervention/status` 的 global_paused 是 risk_status.is_paused 的派生字段（非独立持久化），intervention_signal.json 不存在 ⇒ 随重启一并清除。运营者已于 18:27–18:28 自行平掉全部外部仓（margin 15.50→0、totalEq→30.37、realized≈+4.4），重启择时于外仓全平之后，避免外来 MTM 再度触发 CB。
- 变更与动作链（rc 全 0）：`.env` 第 39 行 `OKXQT_SHADOW_MIRROR=shadow→off`（原子 tempfile+os.replace，变更前后仅回显该键）→ `backup_state.py --label pre_restart_start_trading_20261210_183126`（VERIFY OK）→ `stop.py`（6 pids 全停）→ `rotate_contaminated_ledgers.py`（ledger_pre_rotate_20261210_183140，仅轮转 risk_events/notification_log，不轮转 pause_journal）→ `start.py` 约 10s。boot fingerprint：18:31:50、commit=**560b03d**、pid 25756、脏树 988 项 [#368]、config_dirty=[]。**环境继承要点**：未采用引擎单杀——新 worker 会继承旧 watchdog 的 shadow=shadow 环境（start.py 的 load_dotenv 为「已存在环境变量优先」语义），故自本会话 shell 全栈停启；psutil 实读 worker 25756 环境 `OKXQT_SHADOW_MIRROR=off`（仅打印该键）。
- 启动与暂停语义验证：18:32:14 trading gate OPENED；startup sync local=0 exchange=0 ok=True；OrderPatrolService started；#286 boot 丢弃磁盘暂停，pause_journal 自 boot 0 新增（全场 138 行不变，末两行仍为 13:45:08 pause＋13:45:10 escalate）；启动 sanity 以 current 重置 effective_peak ⇒ dd 0.00%＜6.00% 无复锁；risk_status：is_paused=False、current 30.38637、effective_peak 30.38638、engine_peak 30.38640（raw peak 909.497 留审计）；L4/L5 全 False；KillSwitch enabled=False（dashboard_web）无待恢复。
- 实盘链路正证：18:36:58 首笔真实交易所单 SUI-USDT spot_grid buy limit 0.5911×11.1809（clOrdId `okxqtspotSUI1796899006347spot`，exchange id **4174057863125905409**，后被引擎换挂 cancelled）；18:43 换挂 4174071558065336321（clOrdId `okxqtspotSUI1796899407817spot`）；18:49:45 引擎再次换挂（前两笔 cancelled、第 3 笔 init 下单中），non-terminal=1 属网格换挂常态；全窗口零 `[shadow] suppressed`（pid 25756）；attempts 累计 80＝REGIME_SWITCH 23（range_bound）／order_placed 2／order_cancelled 4／signal_rejected 52（capital_focus_symbol_not_focused 51＋capital_focus_strategy_not_focused 1，聚焦分配常规语义）。
- 观察窗（18:34:02–18:48:04，15 帧×60s 全绿）：paused=False 全程、shadow_suppressed=0 全程、trend_ts 持续刷新至 18:46:19（60s 节奏）、attempts 8→70、new_orders 1→2（即首单＋换挂）。错误面 18:31:45–18:50 共 75 行逐条归族＝网络超时族 46（order_tracking resolve_missing 超时 13——跟踪两笔新 SUI 单＋position_manager 12＋patrol 12＋account_manager 4＋reconciliation 5，REST 慢段既有族）／#129 manual_override_liveness 设计发布 23／告警投递 2（#448 既知）／单发 4（boot 指纹、风控账户同检、调度发布、`[spot_grid] JSON 状态保存失败 WinError 5` 1 次瞬态——18:47 状态文件已再保存成功自愈，留观察）；零 traceback、零 CRITICAL 新类。
- 窗口末终态：看板 /api/health ok（heartbeat_age≈3s、restart_count=0、watchdog running）；策略六 running、Global breaker 清零；订单在挂 1 笔（换挂后 init）。
- 边界：运维零下单/撤单/划转；手动仓/跟单仓由操作者本人 18:27–18:28 平仓（非本会话操作）；交易所条件单未触碰；仅改 .env 影子键并入队重启；r118 WIP 不触碰不代提交。回滚预案：`.env` 影子键改回 shadow＋stop/start 即回影子拦截态。证据：`docs/ops/_r159_start_trading_window.txt`。
