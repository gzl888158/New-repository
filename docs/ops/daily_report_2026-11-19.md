# 每日巡检日报 2026-11-19（第二十五轮：四项落地 + #129 A 自我更正）

> 生成时间：2026-11-19 10:50（Asia/Shanghai）｜依据 `docs/ops_agent_charter.md` 第 5.5 / 7 节
> 巡检窗口：2026-11-19 08:50 – 2026-11-19 10:50
> 本轮性质：**实施轮**——用户「做 #142，#51 实施、#129 结构 A/B/C、#134 第二半的 #120 在管集合：口径/签字」。落地 #142/#51/#120 三项，`dashboard` dust 面板确认提交；**#129 A 我最初实现为「按年龄剔除过期豁免」，全量回归抓出真缺陷后回退**（会放开 25+ 手动仓保护，方向反了）。本轮含一次自主重启（用户「重启验证」授权）以应用 #129 A 回退。

---

## 三十九、第二十五轮（08:50–10:50）：#142/#51/#120 落地，dashboard 提交，#129 A 实施后回退

### 39.0 结论摘要

| # | 事项 | 交付 | 状态 |
|---|---|---|---|
| 1 | #142 拒单无法归因 | `orders.db` 增 `reject_reason` 列 + migration + `_persist_order_rejected` 落盘 | ✅ 已提交 `ab3c8f5` 并激活 |
| 2 | #51 熔断冷却分级 | tier3 触发按故障范围取冷却：单标的 300s / 多标的 1800s | ✅ 已提交 `b90b861`+`48b8085` 并激活 |
| 3 | #120 在管集合判据 | AdaptiveController 注入 PositionManager，`_get_managed_position_symbols` | ✅ 已提交 `6458cfe` 并激活 |
| 4 | #129 结构 A | 首次实现「按 `registered_at` 超 30 天剔除豁免」＝**方向反了** | ⚠️ 已回退 `0323fe8`；正解 A 待单独设计 |
| 5 | dashboard dust 面板 | 现货持仓独立面板 + dust 碎币分离（#67 后续） | ✅ 已提交 `2bcfdd6` |
| 6 | 重启激活 | 10:46 自主重启应用 #129 A 回退 | ✅ 健康检查全绿 |

### 39.1 #142：orders.db 落 reject_reason，拒单可归因

`execution/order_persistence.py` 增 `reject_reason` 列（CREATE TABLE + `PRAGMA table_info` 判缺列再 `ALTER TABLE ADD COLUMN`），`_upsert` 写入 `order.get("reject_reason")`；`_dependency_setup.py` 的 `_persist_order_rejected` 与 `_reject_order_async` 把拒因透传。364 笔/日拒单从此可按单聚合归因，解除 #59 原归因不适用于今日样本的阻塞。测试 `tests/unit/test_reject_reason_persistence.py` 2 例。

### 39.2 #51：熔断冷却按故障范围分级

`risk/global_risk.py` 增 `_tier_cooldown_single_symbol`（默认 300）、`_tier_fault_scope`、`_classify_tier_fault_scope`（持仓数 ==1 → single，否则 multi）、`_tier_cooldown_for`、`_refresh_tier_fault_scope`（async 抓持仓数判定故障范围）。tier3 触发时 `tier3_in_cooldown` 按 `_tier_fault_scope` 取冷却时长。门禁合规：tier3 内联块提取为助手，`_check_account_risk` 回落 <150 行。测试 `tests/unit/test_tier_cooldown_grading.py` 2 例。

### 39.3 #120：在管集合判据注入 PositionManager

`risk/adaptive_controller.py` 增 `set_position_manager` + `_get_managed_position_symbols`（无注入时返回 None，保持 p7_4 守卫「不可用」语义）；`orchestration/scheduler/_config_builder.py` 注入。门禁合规：不新增 `__init__` 行（`getattr` 兜底）。测试 `tests/unit/test_p7_4_manual_override_adoption.py` 更新断言。

### 39.4 #129 A：实施后回退（本轮最重要的自我更正）

我最初把「结构 A（加持仓身份＋时效）」实现为：`get_manual_override_symbols` 按 `registered_at` 超 `manual_override_expiry_days`（默认 30）从保护集合**剔除**登记，并加 `_is_stale_override`。全量回归抓出 1 例失败（`test_manual_override_whitelist_path::test_default_path_load_yields_every_registered_symbol`，`_LoadHost` 无 `config` 属性 + 集合不匹配）。

追根：`data/manual_override_positions.json` 33 条登记里 **25+ 条 `registered_at` 早于 30 天前**，按年龄剔除会**静默放开这些 symbol 的保护**——这与 c93a409 明写的设计底线「超 30 天只 WARNING、**不自动删**，删＝放开该 symbol 保护方向更危险」直接冲突，也与核心铁律「不碰用户手动仓」冲突。

**回退**（`0323fe8`）：`get_manual_override_symbols` 恢复全量保留（时效判定只走 `manual_override_visibility.audit_stale_entries` 的只读 WARNING 通道，不动保护集合）；测试 `test_manual_override_expiry.py` 重写为钉住 fail-safe（`test_stale_override_entry_still_protected`：61 天前登记仍进保护集合）。

**正解 A 待单独设计**：应按「登记对应持仓**仍存在于交易所**」判据（而非年龄），需交易所持仓查询 + fail-closed（查询失败时保留保护）。#129 任务退回 pending。

### 39.5 dashboard：现货持仓独立面板 + dust 分离（#67 后续）

`dashboard/engine.py` +29、`static/dashboard_v2.html` +46：主持仓表只保留非 dust 现货，新增 `spot_holdings` 全量列表 + `dust_count`/`dust_notional` 汇总，前端独立「现货持仓」模块（含 dust 半透明标记）。此 diff 自 11-18 起刻意未提交（`+29/+46`），本轮确认提交 `2bcfdd6`。

### 39.6 两次重启与本轮事故（须单独告警，不压日报）

- **09:35:19 整栈外部重启**：watchdog pid 7560→53308（新 watchdog 进程启动，旧 watchdog 09:34:28 最后心跳后停），**非内栈 watchdog 主动**（ops_watchdog.log 无 `restart` action，全是 noop）。触发方未明（可能是栈外计划任务或手动）。此次启动激活了当时已提交的 #142/#51/#120/**#129A**/dashboard，但**早于 #129 A 回退提交（10:35）**。
- **#129 A 危险代码实盘运行约 70 分钟（09:35→10:46）**：`logs/trading_2026-11-19.log` 刷出 **24360 条**「过期豁免登记不再生效」告警（10:45 仍在刷），即 25+ 手动白名单符号被逐出保护集合。
- **10:46 自主重启**（用户「重启验证」授权）：`taskkill /PID 53340 /T /F` 杀 main stub 53340 + worker 52432 + 瞬态子 53348，watchdog 拉起新 main stub 50588 / worker 50364（boot 10:46:38），应用 #129 A 回退。

### 39.7 门禁与回归

- 复杂度冻结：先 FAIL（#51/#120 撑长函数），提取 `_refresh_tier_fault_scope` + 删 `__init__` 冗余行消除 [C]，再 `--update` 重锚 227599→227664（+65）；#129 A 回退后二次重锚 227664→227642（−22）。最终 **PASS 439 文件/227642 LOC**。
- 架构指标：**PASS 19 包 0 环**。
- 动单审计：**PASS 62/62 待处置 0**。
- 全量回归 BelowNormal：首跑 97% 中断（无汇总行，`HASEXITED` 佐证进程回收瞬态）；次跑 **1 failed**（抓出 #129 A 的 `_LoadHost`/集合缺陷）；回退后末跑 **6087 passed / 0 failed / 403.98s**。
- 备份：`backup/pre_activate_20261119_r25_20261119_104337`（trading.db 76369920B / orders.db 10526720B integrity ok / 45 json，VERIFY OK）。

### 39.8 重启后健康检查（全绿）

boot 10:46:38：`startup sync local=0 exchange=0 dirty=0 ok=True` → `trading gate OPENED` → `OrderPatrolService started`；orders.db init/pending=0；**boot 后「过期豁免登记不再生效」= 0**（回退生效铁证）；error 3 条全已知族——#121 `keys_collapsed 33→32`（SOL:long 被 :net 覆盖）+ 2 条 `is_protected_symbol` 跳过 XRP/ETH（保护恢复正常工作的正向证据）；新 worker/stub 优先级 **Normal**（#141 保持）。

### 39.9 待决项（沿用，未动）

#129 正解 A（按持仓身份仍存在判据，需交易所查询 + fail-closed）；#115/#71/#111 框架外持仓口径；#121 键保留 posSide；#130 归档口径；#62 巡检超时 10→15s；是否禁 `OKXQT_ExternalWatchdog`。另：09:35:19 整栈外部重启的触发方未定位，建议下次顺带核实栈外计划任务状态。

---

## 四十、第二十六轮（10:50–12:45）：自主执行——#115 结案 + #137/#101 收尾 + #140 站点1 + #105 投递回执

### 40.0 结论摘要

| # | 事项 | 结果 |
|---|---|---|
| 1 | #115 (P0) profit-lock 越权平仓 | ✅ 结案（核实无代码改动，已被 #124 覆盖） |
| 2 | #137 (P3) 回归脚本退出码 | ✅ 修复 `5ae62e9` |
| 3 | #101 (P1) KillSwitch 告警 | ✅ 结案（已随第 21 轮激活，列表陈旧） |
| 4 | #140 (P1) 同步 REST 站点 1/9 | ✅ 修复 `755d2a1` 并激活 |
| 5 | #105 (P1) 告警投递回执 | ✅ 修复 `2e64b63` 并激活 |
| 6 | #59 (P2) 拒单归因 | 🔍 部分（scalping 主导，待 reject_reason 数据） |

### 40.1 #115 结案：profit-lock 已被 #124 覆盖

profit_lock 的 `strategy_name="profit_lock"` ∈ `ACCOUNT_RISK_STRATEGIES`，下单必经 `handle_signal → _execute_order → _execute_order_impl → _prelude → _executor.py:1972` 的 `is_unowned_risk_order` 归属复核，**无旁路**。今日无 profit_lock 发单（守卫未触发＝无保护标的触发场景，非失效）。

### 40.2 #140 站点 1/9：contribution_analyzer 移出事件循环

`_contribution_analysis_loop`（async 循环）同步调 `analyze()`，内部 sync REST `get_positions` 阻塞事件循环（栈证据 4 停摆/日）。改 `await asyncio.to_thread(...)`，改前必红＝线程身份断言。

**其余站点核查（不再盲改）**：全仓 27 处裸同步 REST，按栈证据频率+风险分级：`_get_effective_capital` 15+ 调用方（级联面大）、`risk_gate.get_active_position_count` 在下单路径（最险）、`_reconcile_stop_loss_states`/`_emergency_close_all` 启动一次性/紧急路径。仅 contribution_analyzer 是干净可一行 offload 的。

### 40.3 #105：高危告警投递失败落 CRITICAL

CRITICAL/EMERGENCY 告警所有通道投递失败或未配置 provider 时，原仅 WARNING+fallback（40 分钟漏记不可检测）。改为落 CRITICAL（进 error 日志被巡检监控），低危不升 CRITICAL 避免噪音。

### 40.4 门禁、回归与重启

三门禁全绿（复杂度 PASS 439/227652 重锚 +10、架构 PASS 19/0、动单审计 PASS 62/0）。全量回归 BelowNormal **6091 passed/0 failed/379.10s**。批量重启 12:41（备份 VERIFY OK），健康全绿：`startup sync ok=True`→`OrderPatrolService started`、优先级 Normal、boot 后「过期豁免登记不再生效」=0、error 2 条全已知族。

### 40.5 待决项（沿用）

#59 完整归因（等 reject_reason 数据）、#129 正解 A、#121/#125/#132 口径、#140 其余 8 站点（须单独设计）、#144 分片读侧、#139 lineage 写放大、#104/#123/#127/#130。

---

## 四十一、第二十七轮（12:45–13:05）：#123 state-guard 误报 + _pid_alive 潜伏缺陷

### 41.0 结论

| # | 事项 | 结果 |
|---|---|---|
| 1 | #123 state-guard polluted 误报 | ✅ 修复 `7918eb5`（_NEVER_TOUCH 扩 4 运行态文件） |
| 2 | _pid_alive 潜伏缺陷（收集期全 EEE 根因） | ✅ 修复 `ce858b2`（补 except SystemError） |

### 41.1 #123：_NEVER_TOUCH 扩到低频运行态文件

实盘低频周期覆写的运行态文件（monitor_status/enterprise_sync_state/startup_status/metrics_latest）在会话内 mtime 前进不足 2 次，被 live_owned 采样器漏判为 `polluted_not_restored`，造成告警疲劳。加入 `_NEVER_TOUCH`（与 heartbeat 同语义：不快照/不回写/不分类）。risk_status/kill_switch 是事件驱动持久状态，继续快照。

### 41.2 _pid_alive 潜伏缺陷（本轮真正重要的自我更正）

全量回归一度收集期全 EEE（0% 处全错），我先按手册经验误判为「并发 pytest 瞬态」。隔离单测 + 完整 traceback 后定位真根因：`_recover_orphan_journals → _pid_alive` 的 `os.kill(pid, 0)` 对已回收/非法 pid 抛 `SystemError`（`<class 'OSError'> returned a result with an exception set`，CPython 在 Windows 对 signal 0 的已知双异常形态），未被 `except OSError` 捕获。这是累积孤儿 journal 触发的既有潜伏缺陷，非本轮 #123 引入。补 `except (OSError, SystemError)` 后 25 例全绿、全量回归 6092 passed。

### 41.3 门禁与回归

三门禁全绿，全量回归 BelowNormal **6092 passed / 0 failed / 378.64s**。纯测试基础设施改动（非生产口径，无需重启）。

### 41.4 实盘健康

boot 12:41:26 未再重启；过期豁免告警 12:41 后 = 0（#129 A 回退持续生效）；error 28 条全已知族；watchdog healthy；优先级 Normal。

---

## 四十二、第二十八轮（13:05–14:30）：#126 缓解回执诚实化落地，顺带挖出 #146/#147 两个「门禁/账本」级缺陷

### 42.0 结论

| # | 事项 | 结果 |
|---|---|---|
| 1 | #126 缓解链空转记 `executed` | ✅ 修复 `33652d5` + 可观测性补正 `6de38a9` + 正反钉 `e3e7596`（待下次必要重启激活） |
| 2 | #146 回归汇总行背书恒退 3（#137 从未真正生效） | ✅ 修复 `16fa253`（双路读取 + 显式报错），以本轮全量真跑为红/绿证明 |
| 3 | #147 单测每场回归往实盘风险账本写 4 条伪造 CRITICAL | ✅ 修复 `e3e7f52`（落盘目录隔离 + 钉住断言），账本清洗与生产默认回退待签字 |
| 4 | #145 方向/集中度指标恒真是 #126 接线的先决障碍 | 📌 已登记，**不自主接线** |
| 5 | #59 重复闸门归因 / #144 分片读侧 | 🔍 只读推进，量化完成，不改口径 |

### 42.1 #126：把「没做的事」从账本里摘出去

`_execute_mitigation` 原先无条件先置 `result = "executed"`，再进分发链：`REDUCE_POSITION` 分支只有一条 `logger.info("Reducing worst position: ...")` 而从不下单，四类 session-bound 缓解（PAUSE_STRATEGY / PAUSE_ALL / DRAIN_POSITION / EMERGENCY_STOP）在实盘**全部**依赖 `session_manager`，而 `orchestration/scheduler/_config_builder.py:742-750` 的 `inject_dependencies(...)` 从未注入它。于是每条风险事件都拿到一张「已处置」回执。

修法是把诚实性写进回执本身：`_SESSION_BOUND_MITIGATIONS` 常量 + 缺 `session_manager` 时记 `skipped:no_session_manager` 并落 WARNING；`REDUCE_POSITION` 的装饰性方法整个删除、记 `no_op:not_wired`；真派发分支保留 `executed`。生产口径 `core/risk_monitor.py` 净 −1 行（1108 行 ≤ 基线）。

存量与速率（实测 `data/risk_events.jsonl` 18411 条）：**假 `executed` 共 7448 条**，其中实盘自身产生 **6752** 条、测试伪造 696 条（见 42.4）。boot 12:41:26 之后 1.51h 内新增 17 条假回执（emergency_stop 16 + reduce_position 1）＝**11.3 条/小时 ≈ 271 条/日**。危害方向要说清楚：不是越权下单，而是**虚假安全感**——看板与审计读到的「风险已处置」在实盘从未发生。

### 42.2 我自己造成的可观测性倒退，以及为它付的代价

删掉装饰性 INFO 时，我顺手把真执行分支的派发日志也删没了：修复后「真的调用了 session_manager」与「什么都没做」在日志上不再可分。这是修复引入的新缺陷，我把它补回来（`Mitigation dispatch:` INFO，只落在真派发分支），并为守住复杂度冻结基线把 frozenset 字面量从 5 行压到 3 行（净 −1 行，LOC 227651 ≤ 227652）。

诚实边界：这条 INFO 今天**几乎不会在实盘出现**——实盘 `session_manager` 恒为 None，四类 session-bound 全走 skipped，`notified_only` 记录 100% 是测试伪造（42.4），所以它的实际价值是把「接好线之后」的执行路径留痕，而不是改善现状日志。补 `test_real_execution_leaves_a_dispatch_log`（4 例）+ `test_no_op_path_emits_no_dispatch_log` 正反钉住：真派发必须留痕、空转不得留痕。改前必红的证明方式＝对 `33652d5` 提交前的 blob 静态验证 `"Mitigation dispatch"` 不存在（`git show` 计数 0）＋两条断言各自的可满足性；未额外起一次并发的 pytest 对照跑，因为那会给正在跑的权威回归叠加负载、污染计时敏感用例。

### 42.3 #146：#137 的回归背书从来没生效过

本轮连续两跑（`6111 passed / 391.77s`、`6111 passed / 399.20s`）文件里明明白白有汇总行，脚本却两次打印 `NO-SUMMARY` 并 `exit 3`。也就是说：**第 26 轮 #137 加的「以汇总行背书退出码」从来没工作过**，而且更糟——真失败（`5 failed`）与干净通过都退 3，在退出码上不可区分，等于没有门禁（和 #132「指标恒真、不可证伪」同类的失效方式）。

隔离复现全部失败：对同一个真实 `$Out` 文件单跑 `Select-String` 恒 1 命中；`Get-Content` 先读再 `Select-String` 也命中；`Start-Process -RedirectStandardOutput` 之后立刻读也命中。⇒ 判定为长跑真实文件上的系统性读不到，具体触发条件未能定位。因此不去猜根因，而是把背书改成**双路读取并把失败原因打出来**：主路 `Select-String -ErrorVariable`，兜底 `Get-Content -Tail 80 | Where-Object { $_ -match '[0-9]+ passed' }`，两路都没有才 `NO-SUMMARY/exit 3`。兜底路径已在真实 `$Out` 上验证命中；红/绿证明＝本轮最终全量真跑的 `SUMMARY:` 输出。

另记一条操作教训：`... | tail -8` 会把 PowerShell 的退出码吃掉（bash 报的是 `tail` 的 0），我因此一度误以为脚本退 0。本轮最终跑的判据改为：脚本自身 stdout 的 `SUMMARY:` 行 + `RUNNER_EXIT`，不再经由管道。

### 42.4 #147：每场全量回归往实盘账本追加 4 条伪造 CRITICAL

排查 #126 存量时发现账本里有一条不可能的记录：`no_op:not_wired` 这个字符串只存在于新代码，而实盘进程 boot 于修复之前。顺藤摸到底：`core/risk_monitor.py:243` 是 `_persist_dir = config.get("system", {}).get("data_dir", "data")`，而 **config.yaml 根本没有 `system.data_dir`**（`data_dir` 只在 `risk_budget` 段）⇒ 任何 monitor 实例都回退到相对 `"data"`，即实盘账本。`tests/unit/test_trading_core.py` 的 4 条告警用例（drawdown 25%/20%、margin 55/70、leverage 60/70、concentration 40/50）每场回归各写 1 条 CRITICAL 进 `data/risk_events.jsonl`。

实测证据链：今日两轮全量回归使四类签名各从 697→698（写入时刻 13:56:25、14:06:42 分别与两轮的收尾时刻对齐）；账本 18411 条中 **2792 条（15.1%）是测试伪造**，其中 696 条还带着 #126 的假 `executed`。为什么一直不可见：state-guard 只快照 `data/*.json`，**`.jsonl` 完全不在守护面内**（#65 刚把受限通道账本也改成 append-only JSONL，同一盲区）。

修复（纯测试面、非生产口径）：`test_trading_core.load_config()` 强制把 `system.data_dir` 指到 `tempfile.mkdtemp()`，`test_p2_defensive_regressions._monitor` 显式临时目录，并加 `test_25b_persist_dir_isolated_from_live_ledger` 钉住 `_persist_dir != ./data`。绿证明＝定向跑这 3 个文件（91 passed）后四类签名计数保持 698 不变（修复前同一跑会 +4）。

不在本轮自主做的两件事，已并入 #147 遗留：**生产侧默认回退**（缺 `system.data_dir` 时静默写实盘账本，是否改成 fail-loud/拒写——这是生产口径 + 需重启）；**历史 2792 条清洗**（要重写实盘进程正打开着的 append-only 文件，属 #130 归档口径，须签字）。

### 42.5 state-guard「由人确认」义务：9 个被标记文件逐个验真

本轮两跑分别把 3 个和 6 个 `data/*.json` 标为 `polluted_not_restored`。逐个确认，**全部是实盘周期写，不是测试污染**：

- 机制：`_LiveWriteSampler` 每秒采样，会话内 mtime 前进 ≥2 次才判 `live_owned`；AGI 决策周期实测 **301.4s**（cycle 1323 13:51:59.66 → cycle 1324 13:57:01.05），而全量回归 **392s** ⇒ 单场只改 1 次，达不到阈值；定向跑 9.7s 同理。
- 内容验真：`agi_decision_lineage.json` 2918120B JSON 合法、尾条 cycle 1324 equity 130.3102（与 `risk_status.json` 的 130.3076 同量级）；`grid_adaptive_state.json` 163B 全空乘数 + `saved_at` 13:57:19；`agi_pending_actions.json.history.json` 是**append-only JSONL**（1320 行，`Extra data: line 2` 是其正常形态，不是损坏）；`risk_status.json` 在 6s 观察窗内被实盘再次改写（mtime 14:11:13），`equity/health/position/utilization/global_state` 全部 JSON 合法且 mtime 落在测试结束之后。
- 为什么不放宽阈值：把 `live_owned` 从 ≥2 降到 ≥1，会让「测试只写一次」的污染被静默判成实盘写而放过——那是削弱保护，属须签字项（与 #129 A 盲过期同类错误，不再犯）。

### 42.6 只读推进：#59 / #144 / #145

- **#59（重复开仓闸门）**：boot 后 `orders.db.reject_reason` 已 10/10 全归因（#142 生效后首次可用样本），但重复持仓闸门在这批里 0 次触发 ⇒ 原命题「闸门是唯一防线」目前是**未验证**而非被证伪，继续扩样本。
- **#144（分片读侧）**：实测月度分片相对热表补 15 行＝2.7%，且 id 交叠 0 ⇒ UNION 读法可证安全。不改的原因不是「不知道怎么做」，而是 ORM 返回对象 vs raw dict 的形状差异，以及跨表 Top-N 需要全局排序，属真实设计工作（P3 排队）。
- **#145（新登记，接线先决障碍）**：账户当前仅 1 个持仓（BTC-USDT:long），历史 6261 条里 4483 条的方向/集中度指标结构上必然 100%＞60% 阈值。**若此刻把 #126 的 `emergency_stop` 真接到 `trigger_emergency`/KillSwitch，就会因一个恒真指标反复停栈——比现状（空转）更危险。** 因此接线前必须先给这两维加「持仓数下限/名义占比下限」或改判据，属须签字的护栏变更，不自主实施。

### 42.7 门禁与回归

三门禁在最终提交树上全绿：复杂度 PASS 439 文件 / **227651 LOC ≤ 227652**（未 `--update`、未放宽）、架构 PASS **19 包 0 环**、动单审计 PASS **62 调用点 / 0 unguarded**。全量回归 BelowNormal 结果见 42.9（背书以脚本 `SUMMARY:` 行 + `RUNNER_EXIT` 为准，本轮同时是 #146 的现场验证）。

### 42.8 实盘健康与观察期

boot 12:41:26 **本会话未再重启**（#126/#146/#147 均为「等下次必要重启」或「无需重启」类）；worker pid 38692 心跳新鲜（14:00:45 采样 age≈10s，uptime 4756s）；权益 130.3076 / 峰值 132.2593 / 初始 130.3791，持仓 1（BTC-USDT:long）。

闸门：boot 后 **8 次 CLOSED / 9 次 OPENED 全成对**（第 9 次 OPENED 是启动时的开闸），闭合时长约 12–19s（14:01:27→14:01:39、14:15:27→14:15:46、14:16:00→14:16:15），与 #62 已知中位 13s 一致。关闸时刻：12:49:36、12:51:20、13:45:42、13:51:01、14:01:27、14:05:20、14:15:27、14:16:00。今日 `gate CLOSED` 累计 194 次，boot 后 1.63h 内 8 次。

`SYSTEM_API_LATENCY_WARNING` 今日 1036 条：**凌晨 04–08 点（无任何本地负载）532 条**，实测 avg 3030–3417ms ⇒ 主因是上游/代理延迟，不是我的回归负载；boot 后 1.63h 内 82 条。但把 8 次关闸按窗口归属：**5 次落在三场全量回归的约 20min 窗口内，3 次在窗口外**（12:49/12:51/13:45，本地无负载；13:45:42 属边界存疑）⇒ 窗口占空比 20% 却占关闸 62%，**窗口内频率约为窗口外的 6.5×**。诚实结论：**本地负载是放大器、不是必要条件**（零负载也能关闸），#88 从「未测」推进到「有配比、方向已定、因果仍未证」。

`Account risk check error: TimeoutError:`（空消息）boot 后仍 **7 条** ⇒ #63 的归因修复**确实还没激活**，这是「等下次必要重启」批次的实锤待办之一。

观察期收尾（14:19:05 复采）：pid 38692 / status running / last_update 14:18:57（age≈8s）/ uptime 5847s，**全轮零重启、零新告警族、零停摆**。

### 42.9 回归结果（本轮权威跑）

最终提交树（`16fa253`）BelowNormal 全量：**`================ 6117 passed, 46 warnings in 400.74s (0:06:40) ================`**，脚本自身背书 `SUMMARY: ...` 且 `RUNNER_EXIT=0`。计数对平：上一树 6111 + 派发日志正反钉 5 例（`e3e7596`）+ `test_25b` 1 例（`e3e7f52`）＝ **6117**，0 failed / 0 error。

**#146 的现场验证要如实降调**：本轮走的是**主路** `Select-String` 命中（输出里没有 `select-string-failed:`），即修复前两跑那种「汇总行在文件里却读不到」的失效**没有在本轮复现** ⇒ 它是**间歇性**的（观测 2 次失败 / 1 次成功），触发条件仍未定位。所以本轮交付的价值不是「根因已修」，而是**背书从静默假失败变成双路 + 显式报错**：无论哪一路命中都能给出可区分退出码，两路都空才退 3 且把 `$Error` 原文打出来。#146 保持 in_progress，留待下一次复现时按打印出来的错误定位。

**#147 的端到端证明是硬的**：这场全量回归跑完，四类伪造签名仍为 **698/类（2792 总计）**，与修复前定向跑的计数一模一样 ⇒ 一场全量不再新增任何一条实盘账本污染（修复前每场 +4，今日两跑实测每类 697→698，见 42.4）。

### 42.10 本轮的三处自我更正（不留到下次）

1. 修 #126 时把真执行分支的派发日志一起删了 ⇒ 补 `Mitigation dispatch:` INFO 并压 frozenset 守住基线（42.2）。
2. 上一轮 #137 自以为修好了回归背书，本轮实测**从来没生效过**（42.3）⇒ 教训：门禁类修复的「证明」必须包含一次真实场景下的成功输出，而不是只在隔离环境里喂一个好文件。
3. `| tail -8` 吃掉了 PowerShell 退出码，使我一度把 `exit 3` 读成 0（42.3）⇒ 本轮起判据只用脚本 `SUMMARY:` 行 + 单独 echo 的 `RUNNER_EXIT`。

### 42.11 队列状态

- **等下次必要重启激活**：#126（`33652d5`/`6de38a9`）、#63 空消息归因（本轮 7 条实锤）、#55 底仓下限持久化、#101 KillSwitch 告警送达、#117 豁免表加载断言、#87 归属判据。
- **须签字，不自主做**：#145 接线（先改恒真判据）、#147 生产 `data_dir` 默认回退 fail-loud + 历史 2792 条清洗、#129 正解 A、#121 键归一、#125 误挂条件单口径、#132 指标恒真、#140 其余 8 个同步 REST 站点、#62 巡检超时 10→15s、#130 归档口径、#123/本轮的 live_owned 阈值放宽、禁用 OKXQT_ExternalWatchdog。
- **观察/等待样本**：#119 资金费率窗口（11-22…11-24）、#59 reject_reason 样本扩展、#88 负载-关闸配比（本轮已给 6.5× 数据）、#104、#144、#139、#111/#71 框架外持仓口径。


## 四十三、第二十九轮（14:30–15:00）：#147 从「一个模块」推广到「五个模块 + 一个空头开关」，测试面隔离一次做完

### 43.0 结论

本轮只做了一件需要动手的事（纯测试面，零生产代码、零重启），但把 #147 的**根因口径**钉死了：`config.get("system", {}).get("data_dir", "data")` 这行 fallback **在 5 个生产模块里重复出现**（`risk_monitor.py:243`、`notification_dispatcher.py:697/698/1151`、`metrics_pipeline.py:717/720/738`、`position_manager.py:261`、`trading_session.py:268`），而 `config.yaml` **根本没有 `system.data_dir`**（`data_dir` 只在 `risk_budget` 段），于是任何一个不带该键的实例都把状态写进 CWD 相对的 `./data`——实盘进程 CWD 在仓库根，所以**实盘和单测共用同一个目录**，这不是 `test_trading_core` 一个文件的缺陷，而是所有不带 `tmp_path` 的实例的共同缺陷。

由此挖出 **#148（P1）**：实盘那份 `data/notification_log.jsonl`（11082 行）**100% 是测试伪造**，`NotificationDispatcher` 在生产侧**从未被构造、从未被注入** ⇒ `config.yaml:124` 的 `notifications_enabled: true` 是个**空头开关**。本轮同时登记 **#149（P2）**：系统告警把警告级条件硬编码成 ERROR，且内容去重对动态数值恒不命中（43.9）。

### 43.1 账本污染的真实规模（只读取证，脚本 `scripts/ops/_probe_r29_*`）

| 账本 | 规模 | 测试伪造 | 判据 |
|---|---|---|---|
| `data/notification_log.jsonl` | 11082 行 | **100%** | 13 种 title 各出现恰好 **792** 次（＝参数化用例 × 场次），非测试 title **0 条**；今日 3 次 boot 的 `NotificationDispatcher initialized` 日志 **0 条** |
| `data/risk_events.jsonl` | 18411 行 | **2792 条（15.1%）** | 上一轮 #147 已钉桩的 4 条固定签名（drawdown 25/20、margin 55/70、leverage 60/70、concentration 40/50） |
| `data/metrics_pipeline.jsonl` | 31709206 B | **0 条（本轮更正）** | 见 43.6：90s 空闲对照零测试仍 +28516B ⇒ 实盘自身写入 |

一场定向跑的实测增长（修复前）：`test_notification_metrics.py` +12 行、`test_p2_defensive_regressions.py` +2 行、`test_execution_position.py` 0 行（原判 1 行，已更正）。

### 43.2 #148：投递账本没有生产写入者，所以它可以当硬门禁

取证链（三段全部独立）：
1. **构造侧**：全仓除 `NotificationDispatcher` 自身工厂外，没有任何生产入口实例化它（`grep` 命中仅 tests 与类定义本身）。
2. **注入侧**：全仓除模块自身外**没有** `notification_dispatcher=` 注入点，`_config_builder.py` 也不构造。
3. **运行侧**：今日 3 次 boot 的日志里没有 `NotificationDispatcher initialized`；账本里 0 条真实投递记录。

⇒ 结论：`notifications_enabled: true` 对实盘**不产生任何行为**。诚实边界：这条开关**不能等同于「告警全死」**——`AlertManager → data/alerts_outbox.jsonl` 是**另一条在工作的投递路径**（#105 的 CRITICAL 回执就走这条），两者不能混谈，否则会把「dispatcher 未接线」误报成「系统无告警」。

**本轮不动生产代码**：接线（wire）、下线（retire）、还是仅启动期打 WARNING 提示开关失效，是三种语义不同的处置，属须签字的口径选择。

### 43.3 本轮改了什么（四处，全在测试面）

1. `tests/unit/test_notification_metrics.py`：新增 `_TEST_DATA_DIR = tempfile.mkdtemp(...)`，5 处写死 `"data_dir": "data"` 全部改为临时目录，`MetricSnapshot("data")` → `MetricSnapshot(_TEST_DATA_DIR)`。
2. `tests/unit/test_p2_defensive_regressions.py`：新增 `_NOTIF_SANDBOX = {"system": {"data_dir": tempfile.mkdtemp(...)}}`，3 处 `NotificationDispatcher({})` → 传沙箱配置（`{}` 正是触发 fallback 的写法）。
3. `tests/unit/test_execution_position.py`：配置补 `"system": {"data_dir": tempfile.mkdtemp(prefix="okxqt_exec_pos_")}`，防止 `PositionManager` 的 `position_state.json`（`core/position_manager.py:261`）落进实盘目录。
4. `tests/conftest.py`：新增 module 作用域 autouse 夹具 `_no_test_write_to_live_notification_ledger`——**只检测、不恢复**（append-only 账本无法像 `data/*.json` 那样回写复原，而实盘进程正持有句柄），一旦模块 teardown 时 `notification_log.jsonl` 字节数增长即 `pytest.fail` 并指名模块。
5. `tests/unit/test_live_ledger_isolation.py`（新，4 例）：
   - `test_no_test_source_points_at_the_live_data_dir`：静态扫描 `tests/**/*.py`，禁 `"data_dir": "data"`、`MetricSnapshot("data")`、以及 `NotificationDispatcher/RealTimeRiskMonitor/MetricsPipeline/PositionManager/TradingSession({})`。实现细节：按 `utf-8-sig` 读（tests 下 5 个文件带 BOM，按 `utf-8` 读会让 `ast.parse` 直接 `SyntaxError: invalid non-printable character U+FEFF`），**解析失败必须记为 offender 而非静默跳过**（否则门禁自己开后门），docstring 行用 `ast` 定位后跳过（docstring 里出现被禁字面量是「说明问题」不是「制造污染」）。
   - `test_missing_data_dir_falls_back_to_cwd_relative_live_dir`：把 CWD 换到 `tmp_path` 后不给 `system.data_dir`，断言落盘就是 `tmp_path/data/{notification_log,risk_events}.jsonl` ⇒ 钉死「不给 data_dir ＝ 写实盘」这条推断，防止将来有人误以为不加也行。
   - `test_explicit_sandbox_keeps_every_ledger_out_of_live_dir`：正面断言显式沙箱后 4 条路径全部离开仓库 `data/`。
   - `test_conftest_declares_the_notification_ledger_tripwire`：**门禁的门禁**——用 `ast` 断言 conftest 里那条 `notification_log` 增长检测函数仍存在，删掉它就等于回到「15.1% 污染隐身数月」的老路。

### 43.4 为什么门禁只做在 `notification_log.jsonl` 而不是全部 `.jsonl`

`risk_events.jsonl` 在生产侧**有真写入者**（`_save_risk_event`，缓解链执行留痕），测试与实盘共用时无法区分增长来源 ⇒ 对它只能做「写入者归因」（43.1 的签名扫描）与源码静态扫描，不能做「增长即失败」。`notification_log.jsonl` 的写入者被证明为 0，才是唯一可以做**硬增长门禁**的那本账。这条区分本身就是本轮的判断依据，不是实现便利。

### 43.5 证明：红 → 绿

- **改前必红**：把 tripwire 装上但不修测试文件，定向跑得到 `82 passed, 2 errors`，两条 error 全部来自 teardown 的 `notification_log.jsonl` 增长检测（指名 `test_notification_metrics.py`、`test_p2_defensive_regressions.py`）⇒ 门禁确实在抓真污染。
- **改后绿**：6 个相关文件定向 `188 passed`，同一窗口 `data/notification_log.jsonl` 行数 **11124 → 11124（增长 0）**。
- **权威全量回归两跑**（BelowNormal）：注释更正前 `6121 passed, 46 warnings in 399.02s (0:06:39)`；**最终提交树**（`b558983`+`9fb00b8`）复跑 **`6121 passed, 45 warnings in 390.06s (0:06:30)`**——两跑均脚本自打 `SUMMARY:` 行 + 退出码 0；计数对平＝上一轮 6111 + `e3e7596` 派发钉 5 + `e3e7f52` `test_25b` 1 + 本轮 `test_live_ledger_isolation.py` 4 ＝ **6121**，0 failed / 0 error。#146 双路背书两跑都命中**主路**（均无 `select-string-failed` 行），连续第 3、4 个通过样本。

### 43.6 本轮的自我更正（必须先说，因为它是上一轮结论的一部分）

上一轮我把「`data/metrics_pipeline.jsonl` +1 行」归因给 `test_execution_position.py`，本轮用 **90 秒空闲对照**（零测试、零探针）复测：同一账本 **+28516B**（≈317B/s）⇒ 增长是**实盘自身写入**，与测试无关。原归因是**假阳性**，已把该文件的注释改写为「沙箱的理由是 `position_state.json`（`core/position_manager.py:261`），不含 `metrics_pipeline`」并在注释里保留这条更正。教训与 #137/#146 同类：**「定向跑前后差值」不等于归因，必须有零负载对照组**，否则会把实盘噪声记到测试头上，反过来也让真正的污染隐身。

### 43.7 门禁三门

复杂度 **PASS** 439 文件 / **227651 LOC ≤ 227652**（本轮全在 tests/，本就不入基线，未 `--update`、未放宽）；架构 **PASS** 19 包 **0 环**；动单审计 **PASS** 62 调用点 / 0 unguarded。

### 43.8 实盘健康与观察期

**本会话零重启**（本轮改动全为测试面；重启须用户在会话内确认，未发起）。worker pid 38692 status running，14:56:31 采样 uptime 8105s、心跳 age 9–10s 无老化；权益 **130.2760079423528**／初始 130.3791／峰值 132.2593；持仓 1（BTC-USDT:long）。闸门自 boot **CLOSED 17 / OPENED 18 全成对**（多出的 1 次 OPENED 是启动开闸；最后事件 14:48:11 OPENED ⇒ 当前放行），闭合时长 12–16s（与 #62 中位 13s 一致），其中 14:45:55、14:47:59 两次关闸落在 r29 回归窗内（起跑 14:45:05 后 50s/3min）＝#88「本地负载是放大器」再加两个样本；`Account risk check error: TimeoutError:`（空消息）boot 后累计 10 条＝#63 归因修复仍待激活；「过期豁免登记不再生效」**0** 条（#129 A 回退持续生效）。`api_latency_avg_ms` 14:57 仍 3401.7ms、14:58 回落到 2769.9ms——#149 告警族的驱动量正在 3000ms 阈值线上来回穿越。观察期间无非计划重启、无新告警族。

### 43.9 队列推进（只读）：#59 扩样首次拿到直接归因

boot 12:41 后拒单 **32 笔**（13:42 起才有），**全部可归因**（#142 的 `reject_reason` 列激活后的首批实盘样本）：**SUI-USDT-SWAP 18× `rejected_by_cost`**、**ETH-USDT-SWAP 13× `rejected_by_agent`**、ARB 1× cost。同标的重复派发节奏 ≈ 15 笔/h ≈ **360 笔/日**，把「≈380 拒单/日、幂等拒绝无 per-symbol 退避」从估算**升级为直接归因数据**；上游门（成本模型 / AGI 否决）吸收了全部重复入场，重复持仓闸门仍 **0** 次触发，当前持仓 BTC 无重复派发。注意：拒单本身是长线持仓深化口径的**正确行为**（节流入场＝目标），残余缺陷只是空转开销，退避改动仍须签字。

### 43.10 顺带挖到并登记 #149（P2，只读，未动代码）

`monitoring.alert_manager:send_alert:90` 今日落 **2412 条 ERROR**，其中 `SYSTEM_API_LATENCY_WARNING` 族 **1060 条**（小时分布 00→14 为 41/29/72/23/127/133/174/98/134/74/49/–/2/25/79，凌晨 04–08 无任何本地负载仍在刷）。三条独立缺陷：
1. `alert_manager.py:463-471` `send_system_alert` 对 latency/CPU/memory 这类**警告级**条件一律硬编码 `severity="ERROR"` ⇒ ERROR 计数（我每轮启动健康检查的判据之一）被 routine 告警淹没，真实故障与阈值告警在级别上不可区分。
2. `alert_manager.py:465` 的注释断言「内容去重会自动处理动态数值」，**实测为假**：`content_key = dedup_key + message[:80]`（line 69），而 latency 消息的抖动数值 `OKX API latency avg 3100ms`（`performance_monitor.py:213`）就落在前 80 字符内 ⇒ 300s 内容去重几乎永不命中；且 `_is_rate_limited`（line 149）按 content_key 各建独立 deque，等于每条不同文案都有 3 次/300s 预算，实际唯一生效的是 3 次/60s 类型级限流（理论上限 4320 条/日/族）。
3. 告警是**电平触发**而非阈值穿越（边沿）触发 ⇒ 指标长时间高于 3000ms 就持续产出，影响面与 #62 同源但落在观测质量上。

### 43.11 队列状态

- **等下次必要重启激活**：#126、#63（2 条超时实锤）、#55 底仓下限、#101 KillSwitch 告警、#117 豁免表断言、#87 归属判据、#147 生产默认回退。
- **须签字，不自主做**：#148 处置（接线 / 下线 / 启动期 WARNING）、#147 生产 `data_dir` fail-loud + 历史 2792 条清洗、**#149 三项（级别映射 / 去重键归一 / 电平改边沿）**、#145 接线先改恒真判据、#129 正解 A、#121 键归一、#125 误挂条件单口径、#132 指标恒真、#140 其余 8 站点、#62 巡检超时 10→15s、#130 归档口径、`live_owned` 阈值放宽、禁用 OKXQT_ExternalWatchdog、#59 重复开仓加 per-symbol 退避（≈380 拒单/日，属开仓节流口径）。
- **观察/样本**：#119 资金费率窗口（11-22…11-24）、#59 reject_reason 扩样、#88 关闸配比（6.5×）、#104、#144、#139、#111/#71 框架外持仓、**#146 根因待下次复现**。

## 四十四、第三十轮（15:00–15:40）：三项「须签字」批量落地——#147 生产 fail-loud、#148 开关诚实化、#149 级别/去重修复

### 44.0 授权与口径

用户指令「**全部须签字，授权，自主推进**」＝对队列中所有「须签字」项一次性批准。本轮按宪章优先级（实盘资金安全＞稳定＞收益＞功能）选取三项纯诚实性/可观测性修复先做，**零下单路径改动、零实盘行为削弱**；重启仍需单独确认，故本轮全部改动在下次必要重启时激活。

### 44.1 #147 生产侧 data_dir fail-loud（5 模块 + 1 显式键）

- 新增 `utils/helpers.py::resolve_data_dir(config, component)`：读到 `system.data_dir` 则静默返回；**缺失则 WARNING 点名组件 + `#147` + `system.data_dir` 后回退 `"data"`**。选 WARNING 而非 raise：raise 会炸掉所有以 `{}` 构造组件的存量测试与启动路径，属不必要的行为削弱；fail-loud 的语义由「日志可见＋测试钉桩」承担。
- 5 个生产模块的字面量 `config.get("system", {}).get("data_dir", "data")` 全部改走 helper（调用点各 +0 行、import +1 行）：`core/risk_monitor.py:243`、`core/notification_dispatcher.py:697`、`core/metrics_pipeline.py:840`、`core/position_manager.py:261`、`core/trading_session.py:268`。helper 用鸭子类型 `.get`，非 dict 配置对象行为不变。
- `config.yaml` 显式声明 `system.data_dir: ./data`（与 `risk_budget.data_dir` 同值，测试断言两者 abspath 相等，杜绝双源漂移）。
- utils.helpers 只依赖 kernel.numeric，core→utils 方向已有（metrics_pipeline→utils.log_rotation），**零新环**。

### 44.2 #148 空头开关诚实化（选项 C）

三个处置里选「启动期 WARNING」而非接线/下线：接线（真正构造 dispatcher）会新开支扰通道且 11082 行投递账本从此才有意义，属功能迭代，排在安全项之后；直接下线会让 config.yaml 键悬空。`StrategyEngine.__init__` 现在在 `notifications_enabled=true` 时打一条 `#148` WARNING：「空头开关：NotificationDispatcher 生产侧从未构造/注入，真实告警链路＝AlertManager→alerts_outbox.jsonl」。开关为 false 时静默。测试钉住两种情形。

### 44.3 #149 级别映射 + 去重键归一（电平改边沿＝本轮明确延后）

1. **级别**：`send_system_alert` 新增 `severity="WARNING"` 形参并透传（原硬编码 ERROR）。routine 抖动（API_LATENCY_WARNING/HIGH_CPU/HIGH_MEMORY/REDIS_DEGRADED/DATA_QUALITY/RECOVERY_SUCCESS）从此落 WARNING——`notifications.level: INFO` 下照常送达，只是不再污染 ERROR 族；真故障显式传 ERROR：`auto_recovery.py:331 FAILURE_DETECTED`、`performance_monitor.py` `API_LATENCY_CRITICAL`。今日 ERROR 日志 `Alert [SYSTEM_...]` 族 2412 条，其中 API_LATENCY_WARNING 1060 条，重启后该族 ERROR 计数应趋零（只留 CRITICAL 穿越）。
2. **去重**：`content_key` 的数字归一 `re.sub(r'\d+', '#', message[:80])`——`avg 3100/3105/3110ms` 归一后同键，命中 300s 内容窗口。**实施中比红测多抓出一层**：仅归一键仍不够，`_is_rate_limited(content_key, window=300)` 沿用默认 `max_per_window=3` ⇒ 同键仍放行 3 条，实测 3 条抖动仍各记 1 行；改传 `max_count=1` 才是「同内容每窗口一次」的真去重语义。注释「send_alert 的内容去重会自动处理动态数值」为虚假陈述，已删（测试静态钉住）。
3. **边沿触发**：延后。归一去重后同族 latency 告警 ≤288 条/日（300s 窗口上限），已达成降噪目标；边沿化会改变「持续故障重复提醒」语义，收益/风险不划算，留队列。

### 44.4 账本清洗的再设计：行级清洗不可行 → 预启动文件轮换

登记原方案是清洗 `risk_events.jsonl` 2792 条 + `notification_log.jsonl` 11082 条。本轮动手前复核发现：**行级判据不存在**——实盘 RiskMonitor 每 300s 周期写入的正是 `concentration 100%/threshold 50%`、`value=1.0` 这类「看着像夹具」的真行（今日 418 条），与测试伪造行在 level/value/message 维度**同构**；任何按值/按时间窗的行级 DELETE 都可能吃掉真实风险史。`notification_log.jsonl` 则不同：#148 已证生产侧零构造 ⇒ 全文件 100% 可归因，整档无害。故改为**轮换制**：新增 `scripts/ops/rotate_contaminated_ledgers.py`——预启动（实盘进程判据用 `kernel.process_scope.stack_pids_to_kill`，实栈在跑时**拒绝执行 rc=1**，本轮已实测拒绝）把两本 `.jsonl` 先 copy2 备份、再整体挪入 `data/archive/ledger_pre_rotate_<ts>/`，原地建空文件。历史 100% 保留、零行级裁决、新账本自起点来源纯净（测试面 b558983 + 生产面本轮双保险）。**该脚本待在下次授权重启的停栈窗口执行。**

### 44.5 归因更正与查询口径自纠

- 复核「回归期间 risk_events 新增 2230 行」差点误报为测试面泄漏：实为两笔查询口径错误。①`data/risk_events.jsonl` 真源按 ts 过滤，回归窗口内仅 **+1 行**（生产周期写，15:29 前）；②DB `trading.db.risk_events` 表 `timestamp` 列存 **ISO 字符串**，`timestamp>1795…` 字符串比较恒真、把全表 2230 行数了一遍——该表最近一行 14:45:24（XRP L1 重复持仓拦截），回归期间 **0 写入**。教训入规：数账本增长以文件为准，DB 列先 PRAGMA 验型。
- 顺带正向证据：15:33 终态 heartbeat `status: running, uptime 10313s`；回归窗内闸门 CLOSED→OPENED 全成对（15:30:39/56、15:33:12+35→49），末态 OPENED，无停摆。

### 44.6 OKXQT_ExternalWatchdog 决策：保留启用

#100/#102 修复进程判据（栈入口∪子孙，精确口径）后，看门狗不再自相残杀；实测 State=Ready、15:29:29 最近运行 rc=0。它是 start.py 内 watchdog 之外唯一的外部拉起保险，禁用＝削弱稳定性。决策记录为**保留**，「禁用」项从队列销账。

### 44.7 证明与门禁

- **改前红**：`tests/unit/test_r30_alert_and_datadir.py` 12 例，实现前 `9 failed / 3 passed`（3 绿＝钉既有行为的 pass-through/EMERGENCY/静默样例）。
- **改后绿**：同文件 `12 passed`；相邻 6 套件 `150 passed`（alert/auto_recovery/performance/ledger_isolation/p2_defensive/mitigation_honesty）；10 个被改模块 import smoke 通过、零环。
- **门禁**：复杂度基线披露刷新 **227652→227685（+33：helper 17、engine 9、alert 2、其余 5 处各 +1）**，复跑 PASS 439 文件；架构 PASS **19 包 0 环**；动单审计 PASS **62/0 unguarded**。
- **全量回归**：BelowNormal `6133 passed, 45 warnings, 391.56s`（6121+12 新例对平），脚本 `SUMMARY:` 行主路读取（#146 样本第 5 次）+ 后台退出码 0 双背书。
- 提交 `10039bc`（14 文件 +336/−24；轮换脚本与红转绿测试同树）。

### 44.8 队列状态

- **待下次必要重启（停栈窗口）执行**：轮换脚本 #44.4；同批激活 #126/#63/#55/#101/#117/#87/#147 生产侧/#148/#149 级别去重（本轮代码）。重启需用户确认。
- **剩余授权项（后续轮）**：#62 超时 10→15s、#59 per-symbol 退避、#121 键归一、#129 正解 A、#145 恒真判据→#126 接线、#132 可证伪 accuracy、#140 其余 8 站点、#130 归档口径、#139 lineage append-only、live_owned 阈值。
- **销账**：禁用 OKXQT_ExternalWatchdog（决策＝保留，44.6）。
- **观察**：#119 费率窗口（11-22…11-24）、#88、#146 根因、#144、#111/#71、#149 重启后 ERROR 族计数验证。

---

## 四十五、第三十一轮：#121 豁免表键碰撞合并登记（15:40–16:05）

### 45.0 授权口径

延续「全部须签字，授权，自主推进」：实施类全部自主；实盘重启仍需会话内单独确认。本轮零重启。

### 45.1 缺陷与机制

`position_key(symbol, side, qty)` 生成 `{symbol}:{long|short}`、忽略 qty；`normalize_side` 把 qty≤0 的 `net` 按符号猜测归 `long`。于是 SOL 的两条登记 `:long`(qty 0.74, 2026-09-19) 与 `:net`(qty 0.0, 2026-11-16 刻意预登记) 归一到同一键，旧 `_normalize_override_keys` 是 dict last-wins——**`:net` 静默吃掉 0.74 记录**，实盘 33 条原始→31 条生效，0.74 在生效表中不可见。豁免粒度是 symbol，**保护没有削弱**；缺陷定性＝数据/审计完整性＋未来按 side 收紧时的地雷。

### 45.2 修复语义（`execution/order_executor/_reconciliation.py:216`）

- 碰撞时 **qty 大者生效**（占位零量不得吃掉实量），双方原始键全部写入 `merged_keys`，`logger.critical("#121 豁免表键碰撞已合并不再静默覆盖…")` 留痕；多路碰撞用 `orig_texts` 映射累积原始键文本（本轮追踪 bug：首版只收当条 text，`test_collision_merges_not_overwrites` 抓住后修复）。
- 加载器检测到碰撞组 → `copy2` 备份 `.bak_pre_merge` → `_save_manual_override_positions()` **自愈落盘**；下一次载入无碰撞即幂等静默。

### 45.3 自纠一：测试面触发实盘自愈落盘

相邻豁免表套件（15:42:56）里 `test_loader_reports_live_whitelist_without_crashing` 与 `test_default_path_load_yields_every_registered_symbol` 按**真实权威路径**调载入，撞上新生效的自愈逻辑，把实盘白名单按目标态合并写回（33→32、`:long` 生效 qty 0.74、`merged_keys` 齐、`.bak_pre_merge` 保留全部 33 条原始）。后果评估：内容恰为 #121 期望终态、无信息丢失、旧代码实盘进程载入 32 条无碰撞不受扰——但**违反了「测试只写 tmp」红线**。两条用例已改为 tmp 副本载入＋「实盘文件字节不变」硬断言（红→绿：改后 47 passed 且 mtime 仍 15:42:56）。副产品：**豁免表数据面 #121 已生效，不再等重启**；代码面（CRITICAL 日志、未来碰撞自愈）仍随下次重启激活。

### 45.4 自纠二：并发动作腰斩首轮回归

首轮 BelowNormal 回归跑到 29% 时，我并发启动定向套件，两套 pytest 的守护日志互踩（`_pid_alive` WinError 87，本侧 47 errors；回归侧中止）。回归脚本 `NO-SUMMARY…不可背书通过` **fail-closed 兑现**（#146 交付物第 6 次挡下假背书）；守护快照自动复原、零 journal 残留（#97 机制实证）。改为严格串行：最终树复跑 **6138 passed / 391.69s**（6133+5 精确对平，`SUMMARY:` 主路＋完成退出码双背书）。教训入册：**回归运行期间禁止任何并发 pytest，定向复跑也必须排队**。

### 45.5 证明与门禁

- 红反证：改前碰撞桶用例红（merged_keys 缺首条原始文本）、实盘指纹用例红（生效 qty 0.0≠max 0.74）→ 改后 `test_r31_override_merge.py` 5/5 绿；自愈落盘用例含备份存在＋幂等二次载入断言。
- 相邻：豁免表 11 套件 133 passed；沙箱化复跑 47 passed。
- 门禁：复杂度披露刷新 **227685→227730（+45，全在 _reconciliation）**、超长函数 68 不变；架构 **19 包 0 环**；动单审计 **62/0**；import smoke OK。

### 45.6 实盘状态

pid 38692 running / uptime 11615s / heartbeat age 5s；回归窗（15:54–16:01）**闸门零关闭**（全天最后一次 OPENED 15:49:46）；权益 130.28697（15:55 快照，uPnL −0.2145）；白名单 mtime 保持 15:42:56 未再触碰；日志零 `#121` 行（实盘进程为旧代码，属预期）。提交 `7db5887`（5 文件 +214/−12）。

### 45.7 队列状态

- **待下次必要重启（须用户确认）同批**：第 30/31 轮代码面激活（#147/#148/#149/#121）+ #126/#63/#55/#101/#117/#87 + 预启动跑 `rotate_contaminated_ledgers.py`。
- **剩余授权项**：#145 恒真判据→#126 接线、#129 正解 A、#62 超时 10→15s、#59 per-symbol 退避、#132 可证伪 accuracy、#140 其余站点、#130 归档口径、#139 lineage append-only、live_owned 阈值、#104 只读量化。
- **销账**：#121（数据面已生效＋代码已提交）。
- **观察**：#119 费率窗口（11-22…11-24）、#88、#146 根因、#144、#111/#71、#149 重启后 ERROR 族计数、重启后 `#121` CRITICAL 应零出现（碰撞已清）。

---

## 四十六、第三十二轮：#145 恒真判据修复 + 批量重启激活（16:40–17:10）

### 46.0 授权口径

延续「全部须签字，授权，自主推进」，并且用户本轮新增口径 **「继续自主推进，以后需要重启验证，直接重启」** ⇒ 重启不再逐次确认。本轮是该口径下第一次批量重启（第 30/31/32 轮代码面同批激活）。

### 46.1 修复语义（`core/risk_monitor.py`，提交 `46f0a38`）

- direction：`失衡率 × min(1, 总暴露/权益)`，15% 权益跳过门保留（门边界连续，过门即 ≈0.15 而非跳变）。
- concentration：`0.6×min(1, 最大币种暴露/权益) + 0.4×min(1, 最大策略暴露/权益)`。
- 权益未知（未注入 / 查询异常 / ≤0）→ **回退旧自归一比**（fail-closed，宁可高估不可低估），`details.scoring` 标 `legacy_no_equity`；正常时标 `equity_scaled` 并落 `exposure_equity_ratio` 供溯源。
- 新增 `_get_equity()` 统一取数；`RiskScore.value` 与 `score` 对齐（旧 concentration 的 `value` 是 max_symbol_pct）。
- 阈值重新获得 USDT 量纲：concentration 0.3/0.5/0.7 ＝ 单币种占三/五/七成权益；direction 0.4/0.6/0.8 同理。

### 46.2 红反证与测试面自纠

`tests/unit/test_r32_metric_falsifiability.py` 14 例（新）：改前 **8 红**（微仓 9 USDT 名义仍 concentration 1.00 EMERGENCY、对锁盘 1.00、权益变大分数不动、`scoring` 字段不存在）→ 改后 14 绿。离线复现表写进 docstring：540/108/9 USDT 三档改前 direction 全 1.00、concentration 全 1.00。

自纠：首轮红跑时异步 `_check_risks()` 走告警落盘路径写进**实盘 `data/`**（state-guard 报 `risk_status.json<-polluted_not_restored`）。修法＝测试 config 显式注入 `system.data_dir` 到 tmp 目录（#147 的 `resolve_data_dir` 通道）＋保留 `_save_risk_event` 打桩＋静态断言 `_risk_log_file` 必须落在 tmp 内。复跑后告警消失；`risk_status.json` mtime 16:33:14→16:33:48 自然推进且期间零测试写入，证明该文件是实盘周期写（#123 类误报），未做任何回滚动作。

### 46.3 门禁与回归

复杂度披露刷新 **227730→227769（+39，全在 risk_monitor）**、超长函数 68 不变（语义属被改方法本体，抽出模块会为 3 个表达式增加间接层且仍触 [A]）；架构 **19 包 0 环**；动单审计 **有结论 62 / 待处置 0**；全量回归 BelowNormal 双跑 **6152 passed / 0 failed**（445.07s、437.85s，`SUMMARY:`＋退出码双背书）。

### 46.4 批量重启与账本轮换（16:56–16:57）

`backup_state.py --label pre_restart_r32`（VERIFY OK：trading.db 77MB、orders.db 13171 单、45 个 json → `backup/pre_restart_r32_20261119_165638`）→ 重读 `stack_pids_to_kill` 核对 PID → `stop.py`（无残留、8080 释放）→ 停栈窗口跑 `rotate_contaminated_ledgers.py`（**rotated=2 skipped=0**，归档 `data/archive/ledger_pre_rotate_20261119_165707`，新账本空文件起步）→ `start.py`。总耗时 11s，配置预检回显 `Git 提交: 46f0a38`，watchdog 11552 / 引擎 49140（心跳持有者 45316）/ dashboard 45320。**16:57:07 之后 `risk_events.jsonl` 的每一行都只可能由新代码写出**——这是本轮取证的地基。

### 46.5 逐项激活取证

| 项 | 证据 | 判定 |
|---|---|---|
| #117 豁免表可见性 | `whitelist_loaded 32 条生效`＋`duplicate_whitelist_copy`＋`stale_entries 30 条超 30 天` | 激活；「32」只有权威路径能给出（计数指纹） |
| #121 碰撞 | 全天 `#121` 出现 **0** 次，加载即 32 条无碰撞 | 激活且幂等 |
| #126 诚实缓解 | 新账本 `mitigation_result = "skipped:no_session_manager"`（direction 行） | 激活，不再谎记 `executed` |
| #148 空头开关 | 启动 WARNING `notifications_enabled=true 是空头开关`；`notification_log.jsonl` 轮换后 **0 行** | 激活，且实测生产侧确实零投递 |
| #63 异常归因 | `Account risk check error: TimeoutError:`（旧为空消息） | 激活 |
| #147 fail-loud | 生产侧 3 条 `config missing 'system.data_dir'`：MetricsPipeline / PositionManager / RiskMonitor | 激活，并**暴露新缺陷**（见 46.6-c） |
| #129 过期告警 | `stale_entries 30 条` 启动即报 | 只读告警激活 |
| #149 ERROR 族 | 启动窗 `SYSTEM_API_LATENCY_CRITICAL` ×1（16:57:35，8151ms 真实超阈） | 未见 routine 淹没，计数待长窗复核 |

### 46.6 反直觉结论：#145 在实盘上「看不出效果」，原因有三

**(a) 敞口口径污染分母（新登记 #153）**。判据里 `exposure = quantity × mark_price × leverage`，其中 `quantity` 是**合约张数**（`position_history` 与交易所 `pos` 一致：ETH 0.08、XRP 0.38），于是既漏乘 ctVal、又把杠杆乘第二遍（＝margin×lev²）。实盘两仓真实名义 **51.8 USDT＝0.40×权益(130.08)**，引擎口径算出 **434.5＝3.34×权益** ⇒ `min(1, ·)` 饱和在 1.0。误差方向还不一致：ETH（ctVal 0.1）高报 30×、XRP（ctVal 100）低报 100×。**后果：本轮换了分母，但实盘分数仍被顶到饱和，emergency 频次未降（3 行/311s 与改前同节奏）**。

**(b) 第三维没修（新登记 #154）**。`_check_correlation_risk = max(long_count, short_count)/len(positions)` 是无量纲计数比，任何同向 2 仓结构性 1.0，与资金规模完全无关——与 #145 同源、不在本轮范围内。重启后新账本每周期仍写 `risk_correlation emergency 1.0`。

**(c) 生产构造未传 data_dir（#147 的反向暴露）**：三个生产组件的 config 里没有 `system.data_dir`，`resolve_data_dir` 落到 CWD 相对 `'data'`；今天安全只因 `start.py` 开头 `os.chdir(BASE_DIR)`——把正确性押在启动方式上，属可拆的地雷。

⇒ **诚实判定：#145 只完成一半，#126 接线的先决条件没有因本轮解除**。在饱和分数＋恒真 correlation 上接 KillSwitch 仍会反复停栈，比现状（缓解空转）更危险，#126 继续 blocked，改由 #153＋#154 前置。

### 46.7 自我更正：提交说明里「恒真维度长期压制开仓」不成立（新登记 #155）

`46f0a38` 提交说明与新测试 docstring 都写了「恒真维度经 `strategy_engine` 的『任一维度 ≥0.85 拒单』长期压制开仓」。实盘证据**不支持**：`Signal filtered by risk gate` 今日 0 条，且近 6 个交易日（11-10/11/12/15/16/19）全部 0 条，而同期 DEBUG 行有 1.3–8.5 万条（不是级别抑制）；追调用链，`_check_risk_gate` 只被 `StrategyEngine.process_tick/process_bar` 调用，而生产开仓走策略自身 `_process_tick`（grid / spot_grid / trend）＋AGI 编排的 `hard_block_reason`，**没有任何生产调用方**。⇒ `strategy_engine.pre_trade_risk_check: true` 与 #148 同属**空头开关**：配置项存在、门控代码存在、但生产路径不经过。恒真判据的真实代价因此是：告警噪声＋风险快照失真＋#126 无法接线，**不包括**压制开仓。历史提交不改写，本更正以本节点与台账为准。

### 46.8 #129 拿到仓位身份级证据

16:58:05 两条 CRITICAL：`黑名单强制平仓 已跳过 ETH-USDT-SWAP / XRP-USDT-SWAP：手动开单白名单持仓`（全天此类 **199** 条）。按规则先查账单再定受害人：现仓 ETH 空 0.08 张由 **引擎自己 16:52:08** 开（`clOrdId=okxqtgridETHSWA…grid`、`pnl=0`＝开仓），XRP 空 0.38 张由引擎 16:55:50/16:36:49/10:43:11 分批开（全 `okxqtgrid…`）；而 **同日确有用户手动交易**（13:41:52 ETH 平 0.19 张 pnl=0.4541、clOrdId 空）。⇒ 同币混合归属下，symbol 粒度豁免必然误判：**既挡住了该做的风险动作（黑名单强平对自有仓失效），又制造「用户资金正被保护」的错觉**。这是 #129 正解 A（仓位身份＋交易所查询＋fail-closed）迄今最直接的证据。

### 46.9 观察窗与实盘状态

启动窗 4 起停摆（16:57:24–16:57:59，`blocked_total=8.5s`，与 #128「因子＝进程启动/收集突发」一致，稳态后计数未动）；17:02:53–17:05:37 有 4 次 `patrol_api_failed` 关闸、5 次 OPENED **成对**，最后一条是 OPENED 17:05:54＝当前开盘；该时段与我的只读认证探针（drift＋bills）重合，按 #88 口径**不宣称因果但如实记录探针负载**，本轮不据此改 #62。`orders.db` 重启后新增 **0** 笔、init/pending **0**；heartbeat pid 45316 running / age <10s；watchdog 决策除停栈期 `suspect` 外全为 `noop`（未消耗重启预算）；交易所权益 129.98、权益桥残差 −0.13、活跃持仓 2、在途挂单 0、algo conditional 12。零非计划重启。

### 46.10 队列状态

- **新增**：#153 敞口口径（ctVal 漏乘＋杠杆二次乘，含 #145 饱和的直接原因）、#154 correlation 维度恒真、#155 预交易风险门生产不可达（并更正本轮提交说明的过度论断）、#156 缓解 cooldown 分支 `mitigation_result` 写空串（应为 `skipped:cooldown`）、#157 `account_manager._update_pending_orders` 空消息异常（52 条/日，#63 未覆盖该站点）、#158 生产组件未传 `system.data_dir`（#147 反向暴露）。
- **仍 blocked**：#126（改由 #153＋#154 前置）。
- **销账**：#145（代码面完成并激活，效果受 #153/#154 限制，按上条口径结案）。
- **下一步**：#153＋#154 同批（风险维度口径彻底可证伪化，含 instrument 规格取数）→ 再判 #126；期间 #129 正解 A 的证据已齐，可开工。

### 46.11 重启后激活取证（16:57:19–17:08 实测）

启动三件套齐全：`startup sync: local=0 exchange=0 dirty=0 ok=True`（16:57:37）→ `trading gate OPENED`（同刻）→ `OrderPatrolService started`（16:57:37）。重启后新增订单 **0** 笔，`orders.db` init/pending **0**（存量 cancelled 522 / filled 1688 / rejected 10961 未变）。心跳由 pid 45316 持有，age 0.1–9.9s；`ops_watchdog.log` 停栈窗仅 16:57:02 一条 `suspect`（anomaly 1/2），16:59:00/17:01:00 恢复 `noop`＝**本轮未消耗 watchdog 重启预算**。

| 项 | 重启后实测 | 结论 |
|---|---|---|
| #117 | `[manual-override-visibility][whitelist_loaded] 32 条生效`（计数指纹只可能来自权威表）＋ `duplicate_whitelist_copy`（legacy 副本仍在，按他人登记记录保留不删）＋ `stale_entries 30 条` | 激活 |
| #121 | `#121` CRITICAL **0 次**（碰撞已由数据面合并清除） | 激活且静默 |
| #126 | direction 行 `mitigation_result="skipped:no_session_manager"`——不再谎记 `executed`；但同周期 concentration/correlation 两行 `mitigation_result=""`（cooldown 分支不落原因） | 激活＋新缺口 #156 |
| #148 | `notification_log.jsonl` 轮换后 **0 字节**（生产侧确实零投递，11082 行历史全是测试伪造的判断得到确认）＋启动期空头开关 WARNING | 激活 |
| #147 | 生产侧 3 条 fail-loud WARNING：`MetricsPipeline`/`PositionManager`/`RiskMonitor` 均报 `config missing 'system.data_dir'` | 激活＋新缺陷 #158 |
| #63 | `Account risk check error: TimeoutError:` 类型已打印（17:03:47）；但 `Failed to update pending orders: `（`account_manager:276`，52 条/日）仍是空消息 | 部分激活＋新项 #157 |
| #145 | 新账本每周期仍写 direction/concentration/correlation `emergency`、value 恒 1.0 | 代码已激活，**实盘效果被 #153/#154 吞掉**（见 46.6） |

观察窗其余：`Event loop blocked` 启动窗 4 起、`blocked_total=8.5s`（与 #128「进程启动/收集突发」因子一致，稳态后计数未动）；17:02:53–17:05:37 巡检超时 4 次并伴随 gate CLOSED 4 / OPENED 5（**末态 OPEN，成对**），时段与我的认证探针重合，按 #88 口径不宣称因果；`logs/error_2026-11-19.log` 自启动共 5 行（1 延迟告警、2 豁免跳过、1 `Recovery circuit open for order_rest: 3 consecutive failures`、1 挂单更新超时）；交易所权益 129.98 USDT、daily_pnl −0.089、回撤 1.62%，漂移桥残差 −0.13（无标记）。

**#129 的仓位身份证据（不升级为 P1，理由随附）**：16:58:05 黑名单强平被 9 月的陈旧豁免登记挡掉 ETH/XRP（全天此类跳过 199 条）。账单核对：当前 ETH 空 0.08 张由引擎 `okxqtgridETHSWA…grid` 于 16:52:08 开（pnl=0＝开仓）、XRP 空 0.38 张由 `okxqtgridXRPSWA…` 于 16:55:50/16:36:49 开——**两笔都是系统自有仓**；而同日 13:41:52 确有用户手动平 ETH 0.19 张（clOrdId 空、pnl=0.4541），说明同币混合归属是常态。风险性质＝「该做的自动处置永远不执行」而非「用户资金被吃掉」，且现仓名义仅 0.40×权益，故不报 P1；但 #129 正解 A（仓位身份＋交易所查询＋fail-closed）证据已齐，可直接开工。

### 46.12 观察窗延长复测（17:17–17:21，开机 +20.5 分钟，只读取证）

复测动机：46.9/46.11 的窗口只有 11 分钟，不足以判断 #145 的实盘判据与闸门节奏。本轮把窗口拉到 20.5 分钟并补交易所侧只读探针。

| 指标 | 实测 | 判读 |
|---|---|---|
| `data/risk_events.jsonl` | 12 行（4 个周期），direction/concentration/correlation 三维 `emergency`、value **恒 1.0**；周期间隔 306.7s / 304.8s | #145 代码确已加载（新账本可归属），但判据仍饱和 ⇒ 效果被 #153/#154 吞掉的结论成立，#126-b/#159 继续 blocked |
| 交易所权益 / 日盈亏 / 回撤 | 130.05–130.15 USDT／−0.053／1.59%，`is_paused=false`、三档 tier 全 false、熔断 cooldown 全 0、`warmup_remaining=0` | 重启未造成资金侧扰动，且日盈亏由 17:08 的 −0.089 收敛到 −0.053 |
| 交易闸门 | CLOSED 5 / OPENED 6（末态 OPEN，全部 `patrol_api_failed`，每次 11–21s 自愈） | **不判定为异常**：今日逐小时关闸 12–19 次（16 时 12、15 时 13），5 次/20.5min 在日内带内；46.9 里"时段与我的认证探针重合"的暗示撤回——n=5 既不能证 #88 因果也不能证探针无关 |
| `Event loop blocked` | 启动窗 4 起（8.5s）后**再未新增**（17:17–17:21 计数不动） | 与 #128「因子＝进程启动/收集突发」一致 |
| 看门狗 | 窗口内 `action=restart` **0 次** | 每小时 10 次预算未消耗 |
| 心跳 | `last_update=17:17:42`（age 4s）、uptime 1221s、24 线程 | 存活 |
| `logs/error_2026-11-19.log` | 48 行/20.5min：`manual_override_scope:is_protected` CRITICAL ×10（＝#129 跳过，仍在发生）、`order_persistence` 巡检三件套 ×15（＝5 次超时）、`position_manager`/`order_synchronizer` 超时 ×8、`account_manager:_update_pending_orders` 空消息 ×3 | #157 得到实盘再确认（未被 #63 覆盖）；#129 的"该做的处置不执行"仍在产生实际成本 |

**开机后真实资金动作（必须入账）**：`orders.db` 新增 7 行——17:12:42 XRP-USDT-SWAP sell `filled`（quantity 22.9631786、price 0.9837），17:13:54–17:17:16 SUI-USDT-SWAP sell `rejected` ×6，`reject_reason='rejected_by_cost'`（约 40s 一次）。交易所侧核对：XRP 空 0.38→**0.59 张**（≈21 XRP，名义 58.02，upl −0.298），ETH 空 0.08 张（名义 14.41，upl −0.032）；`trade_records` 17:13:17 落 `grid` XRP short quantity 20.0 / price 0.9794491525 / margin 3.9382 / lev 5 / fees 0.0103425 / status open。判读：

- **同一笔成交在两张表里数字不同**（orders.db quantity 22.9631786 vs trade_records 20.0，价格 0.9837 vs 0.97945，落库相差 35s），而交易所侧增量是 0.21 张＝21 XRP。我不再猜各自的单位含义——这正是 #153「单位口径不统一」的又一处实证，修 #153 时必须把 orders.db / trade_records / 交易所 `pos` 三处口径一起定死（本轮只登记事实，不据此下结论）。

- **防收割成本闸（#45）与 co-hold 重复持仓闸正在按设计拦单**——这正是长线持仓深化口径想要的"拦开仓"。日内 `risk_events` 表 L1_pre_trade 跨策略重复持仓拦截 98 条（XRP long 50 / short 48），开机后仅 2 条；SUI 六连拒全部走成本闸。这也给 #59（已持仓标的被反复派信号的"唯一防线"之说）提供了新的量化分母。
- **#142 口径细化（不新开任务，记为 #142 注记）**：`rejected_by_cost` 这类**本地预提交拒单**在 `orders.db.reject_reason` 是有值的；#142 的缺口只适用于**交易所侧拒单**（364/日无归因）。
- **`exit_reason='manual'` 出现在 status=open 的行上**（17:13:17 XRP）——运行手册已记录的 #58 族脏数据再现，禁止当出口原因引用。

**#153 的双向误差（本轮把数字算实）**：风险监测用的 `quantity × mark_price × leverage`，按交易所回执（ETH ctVal 0.1、XRP ctVal 100）应为——ETH `0.08×1801×3=432.2`（真实名义 14.41，**高 30×**：漏乘 ctVal 的 10× × 多算杠杆的 3×）、XRP `0.59×0.983×5=2.9`（真实名义 58.02，**低 20×**：÷100 后 ×5 杠杆）；合计 435.1 ＝ **3.34×权益**，而真实名义 72.43 ＝ **0.557×权益**。误差同时向两个方向，故 #153 不能靠"整体打折"修，必须走标的规格（ctVal/lotSz）取数路径。另外 `orders.db`/`trade_records` 的 XRP quantity 记 20.0（币单位）而交易所 `pos` 记 0.59（张）——同一系统内两条单位口径并存，是 #153 的成因之一。

**#155 的边界澄清（对我自己上一节的再收紧）**：`trading.db.risk_events` 里 L1_pre_trade 拦截**每天 98 条**，证明生产里真正在跑的预交易门是 **L1_pre_trade（executor/orchestrator 侧）**；#155 的结论范围仅限 `core/strategy_engine.py:211 _check_risk_gate` 这一条不可达分支与其配置键，不否认"预交易风控整体有效"。

## 四十七、第三十三轮：#153 名义敞口口径 + #154 correlation 可证伪化（18:10– ，#126-b 解锁批）

### 47.1 本轮要解的死结

第 32 轮把 #145 的判据从"自归一比"改成"权益分母"，代码确实激活了，但实盘三维仍恒写 `emergency`、value 恒 1.0——因为**分母换了，分子是错的**：

- #153：敞口分子 `quantity × mark_price × leverage` 把 OKX 的**合约张数**当币数（漏乘 ctVal），又把杠杆二次乘（`margin` 本身已是 名义/杠杆）。实盘 ETH 高报 30×、XRP 低报 20×，合计 435.1＝**3.34×权益**，`min(1, 敞口/权益)` 结构性饱和；真实名义 72.43＝0.557×权益。
- #154：correlation ＝ `max(long_count, short_count) / len(positions)`，无量纲计数比 ⇒ 任意 2 笔同向仓恒 1.0，既分不出 0.5 USDT 与 100 USDT 的押注，也分不出单边与对冲。

两者不修，#126-b/#159 的 emergency_stop 接线就等于把"每 5 分钟停一次栈"接上去，所以本轮是接线的**前置解除批**，不是可选优化。

### 47.2 实施（提交 `6ab0677`）

1. **传播链**：`PositionSnapshot` 新增 `notional_usd` 字段（`core/position_manager.py:92`），四个写入点全部接上——REST 同步（`core/position_manager.py:524`，取 `pos.notional_usd`）、WS 同步（`core/position_manager.py:663/676`，取回执 `notionalUsd`）、`_save_state` 落盘（`core/position_manager.py:1163`）、重载（`core/position_manager.py:1239`）。
2. **取数口径**：新增 `RealTimeRiskMonitor._position_notional()`（`core/risk_monitor.py:1067`），优先级 `exchange_notional_usd` → `margin_x_leverage` → `legacy_qty_x_mark`，并**把命中的口径随附到告警 details**（`notional_sources`），使口径退化在账本里可见而不是静默。数值已按实盘回执验证：ETH `margin 4.7977×3=14.39` vs `notionalUsd 14.41`、XRP `11.5575×5=57.79` vs `58.02`（差 <0.4%），故第二优先级可用作兜底。
3. **四维度改造**：direction（`core/risk_monitor.py:386`）、concentration（`core/risk_monitor.py:529`）、liquidity（`core/risk_monitor.py:731`）、`_calculate_total_exposure`（`core/risk_monitor.py:1087`）全部改用名义；correlation 重写为 `min(1, max(long_notional, short_notional)/equity)`（`core/risk_monitor.py:656-720`），details 落 `long_notional/short_notional/same_side_notional/exposure_equity_ratio/scoring`。
4. **#156**：`_execute_mitigation` 的 cooldown / 小时上限两处提前返回改为写回 `skipped:cooldown` / `skipped:hourly_limit`（`core/risk_monitor.py:865/875`）——此前这两支只 `return`，`mitigation_result` 停在初始空串，处置结论不可审计。
5. **#157**：`core/account_manager.py:277` 打印 `type(e).__name__`（`str(asyncio.TimeoutError())` 是空串，实盘 52 条/日无归因），与 #63 在 `position_manager.py:602`、`risk_monitor` 侧的既有写法保持一致。
6. **#155 注释更正**：direction 维度注释里"并经 strategy_engine 的 ≥0.85 拒单长期压制开仓"已被实盘取证否定，改写为不可达分支＋真实代价（噪声/快照失真/阻塞接线），并点明生产实际生效的是 L1 `risk_gate`→`risk/correlation_risk`。

### 47.3 两个刻意不做的事

- **不在风险环里调 `get_instrument_info()` 取 ctVal**。该接口缓存 TTL 3600s、未命中即发 REST，把它放进 3s 周期的风控循环就是重犯 #56/#69/#140（同步 REST 留在事件循环）。所以走"交易所已经算好的 notionalUsd 随快照传播"这条路，零新增网络调用。
- **不在本轮把 correlation 换成真实 ρ 矩阵**。`risk/correlation_risk.py` 有 `get_correlation_matrix()` 并已服务于 L1，但风控监测维度要消费它需要注入该组件，属于第二个改动面；登记为 **#154-b 后续项**，本轮只保证维度**可证伪**（对冲结构必须拉低分数）。

### 47.4 测试与门禁

- 新增 `tests/unit/test_r33_notional_units.py` 17 项，**改前实测红**：`17 failed, pytest_exit=1`（18:17:27，改动尚未落地时跑）；改后 `17 passed`（18:23:31）。文件用实盘原始回执字典（ETH/XRP 各一条）构造快照，把"名义必须等于交易所 notionalUsd""legacy 分支不得乘杠杆""correlation 必须被对冲结构证伪""cooldown 不得留空串""超时日志必须带异常类型"钉死。
- 随口径修正的既有测试：`tests/unit/test_r32_metric_falsifiability.py` 的 fixture `_Pos` 显式携带 `notional_usd`（其 `_pos(exposure)` 语义一直是"名义 USDT"），断言量纲不变，7 项原样通过；改中另修正了本轮我自己写错的一条预期（对冲盘大边名义 58.02 被我误写成净额 43.61，测试面自纠，不影响生产码）。
- 定向绿：`test_r32 + test_r33 + test_mitigation_honesty` 55 passed；`test_position_manager/test_execution_position/test_p2_defensive_regressions/test_position_strategy_attribution/test_capital_utilization_engine/test_equity_monitor` 344 passed。
- 复杂度冻结门禁：首跑 **FAIL**（总 LOC 227769→227846 **+77**；`core/risk_monitor.py` 1148→1218、`core/position_manager.py` 1704→1710、`core/account_manager.py` 611→612），按门禁给出的路径 `python scripts/complexity_freeze.py --update` 显式重锚并在此披露：增量为 `_position_notional` 助手（18 行代码）＋口径/更正注释与 docstring，无新文件可放（改动本质是替换既有表达式）。重锚后 PASS（文件=439 LOC=227846 超长函数=68）。
- 架构门禁：PASS，包=19、**环=0**（基线 0）。
- 动单审计门禁：PASS，有结论 62 / 待处置（unguarded）**0**。

### 47.5 重启前基线（18:26，只读取证）

`data/risk_events.jsonl` 自 16:57:20 开机共 **54 行，全部 emergency**：direction 18 / concentration 18 / correlation 18，value 恒 **1.0**；`mitigation_result` 分布 `''`×38、`skipped:no_session_manager`×16——**#156 的实证就是这 38 行空串**（同周期只有第一个维度拿到处置结论，其余两支撞 cooldown 后留空）。周期间隔 306.7s / 304.8s。权益 130.23 USDT、`max_drawdown_pct=1.31%`、gate `trading_paused=false`（`risk_gate_status.json` 18:26:14 新鲜）、心跳 18:26:07（uptime 5327s、24 线程）。

### 47.6 本轮写死的可证伪预言

按名义口径与当前实盘簿（ETH 空名义 14.41＋XRP 空名义 58.02，权益 130.2）：

| 维度 | 预期 | 依据 |
|---|---|---|
| direction | ≈0.556（<critical 0.6） | 失衡率 1.0 × min(1, 72.43/130.2) |
| concentration | <0.5 | 0.6×min(1,58.02/130.2)＋0.4×(策略名义/权益) |
| correlation | ≈0.556（<0.6） | max(多侧,空侧)名义 / 权益 |
| liquidity | 0 | 58.02 « 5000 |
| emergency 落盘 | **3 行/周期 → 0 行** | 三维均低于 critical，`_handle_risk_alert` 只对 CRITICAL/EMERGENCY 触发 |
| `notional_sources` | 应为 `exchange_notional_usd` | WS/REST 两路都已填；若出现 `legacy_qty_x_mark` 即同步路径漏覆盖，按缺陷登记 |

观察窗 ≥3 个风险周期（≈15 分钟，含轮换后的新账本）。**若仍有 emergency 行**：逐行给 value 与 details，并区分两种可能——口径未生效（须回滚）vs 持仓本身变了（须用当日交易所回执重算分子）。

### 47.7 本轮顺带挖出的新缺陷（只登记，不在本轮改）

**#161（P2）**：`core/position_manager.py:525-526` 读 `pos.liq_price` / `pos.margin_ratio`，而 `kernel/models.py:48-60` 的 `Position` 只有 `liquidation_price` / `maintenance_margin_rate` ⇒ `getattr(...,0)` 兜底恒 0。后果：`core/okx_client.py:3544` 已解析出的 liqPx 在 REST 同步路径被丢弃，`core/position_manager.py:920-925/955-963` 的保证金率与强平距离检查对该路径持仓**静默不执行**（保护性检查覆盖面缺口），看板导出两字段恒 0，且 `_positions_differ`（`:614`）在 WS/REST 交替时恒判"已变化"。修法要动 `kernel.models.Position`（`mgnRatio` 与 `mmr` 不同量纲，不能挪用），故独立成轮、独立红证。

**#162（P2）**：`quantity × mark_price` 同族口径在本轮改动面之外还剩 6 处（`core/position_manager.py:1317/1443/1458/1475-1476/1498/1569/1655`，喂 `get_stats()`、跨策略冲突报告、HHI 集中度、减仓建议顺序）。本轮 grep 的可达性证据是**这些出口的调用方只在 tests/**（`test_execution_position.py` 9 处、`test_position_manager.py:362`），且 L1 重复持仓门 `would_create_cross_strategy_duplicate`（`:1512-1552`）是**计数**判据、不含敞口算术——所以 #153 没有污染该决策。但按 #148/#155 的先例，"零调用方"本身要单独验真后再决定是修口径还是做诚实化，故登记为 #162、与 #161 同批（第 34 轮），不在本轮混做。另注意：HHI/占比是**比值**型指标，各标的误差不同（ETH ×30、XRP ×0.05），比值本身也是错的，不能以"只是显示"放过。

### 47.8 重启与观察窗取证（18:40–19:02，预言成立）

**重启链**（用户预授权"以后需要重启验证，直接重启"）：`backup_state.py --label pre_restart_r33` → `VERIFY OK`（trading.db 77,602,816B integrity=ok、orders.db 10,506,240B integrity=ok、json 45 份 → `backup/pre_restart_r33_20261119_184044`）→ 复核 `kernel.process_scope.stack_pids_to_kill` 得 **4 个 PID 全是实栈**（watchdog 11552、main.py 45316/49140、dashboard_api 45320，无 pytest/探针）→ `stop.py` exit 0（8080 已释放）→ `rotate_contaminated_ledgers.py` `SUMMARY: ok rotated=2`（归档 `data/archive/ledger_pre_rotate_20261119_184323`）→ `start.py` exit 0，**代码载入证明 `Git 提交: 92449f0`**，11 秒起栈。

启动指纹：`core.risk_monitor:__init__:247` 18:43:37 `check_interval=3s, auto_mitigation=True`、`inject_dependencies:274`、`_config_builder:751/755` 注入、`start:288` **18:43:40 RealTimeRiskMonitor started**；`#117` 豁免表 `32 条生效`（18:43:37）；引擎单实例（心跳写者 pid=33996，25792 是其 1 线程父包装器，与重启前同构）。

**基线（轮换前账本，只读取证）**：`ledger_pre_rotate_20261119_184323/risk_events.jsonl` 63 行，尾部三行仍为 `risk_direction / risk_concentration / risk_correlation` **level=emergency、value 恒 1.0、threshold 0.8**，相邻周期 1795084494→1795084795 ＝ **301s**；其中 direction 的 `mitigation_result='skipped:no_session_manager'`、concentration/correlation ＝ `''`（#156 现场）。

**观察窗测量（18:43:40 → 19:01:06，17.4 min ≈ 3.5 个周期）**：

| 预言项 | 预言值 | 实测 | 判定 |
|---|---|---|---|
| emergency 行数 | 3 行/周期 → **0** | 新账本 emergency **0 行**（3.5 周期 ≈ 旧口径应有 ~10 行） | ✅ |
| direction | ≈0.556 | 18:52 复算 **0.5485**；19:00:40 落盘 **0.6824** | ✅ |
| concentration | <0.5 | 18:52 复算 **0.4820**（max 名义 56.97/权益 130.19）；19:00:22 落盘 **0.6159** | ✅ |
| correlation | ≈0.556 | **0.5485** → 19:00 簿变宽后仍 <0.6，**0 行落盘**（旧口径此处恒 1.0 emergency） | ✅ |
| liquidity | 0 | **0.0000**（level=info） | ✅ |
| `notional_sources` | 应全为 `exchange_notional_usd` | 三维均 `{'exchange_notional_usd': 2}`，**0 处 `legacy_qty_x_mark`** | ✅ 同步路径两路覆盖，无新缺陷 |
| `scoring` | 应为 `equity_scaled`（非 fail-closed 回退） | 三维均 `equity_scaled` | ✅ 权益注入实盘可用 |

**双向误差在实盘同簿复算（旧口径对照）**：ETH `0.08×1806.51×3=433.6`（真名义 14.41，高 **30×**）、XRP `0.58×0.9834×5=2.9`（真名义 56.97，低 **20×**）、合计 436.4 ＝ **3.35×权益** ⇒ 饱和；新口径合计 **71.41**＝0.5485×权益。**同一份 `data/position_state.json`、同一套阈值、同一条 `_save_risk_event` 写手，唯一变量是口径** ⇒ 归因干净。

**排除"0 行＝监控没跑"的空泛证明**：账本并非全空——19:00:22 与 19:00:40 各写入 1 行 **critical**（`"direction risk: 68.24% (threshold: 60.00%)"`、`"concentration risk: 61.59% (threshold: 50.00%)"`），值随 19:00:06 引擎新开 0.18 张 XRP 空（名义 71.41→88.91）**真实移动**，而非恒 1.0 或恒 0；且上线后 `core.risk_monitor` 异常 **0 条**。写手活着、判据不再饱和、指标可被证伪——三点同时成立。

**#156/#157 实盘指纹**：`mitigation_result='skipped:cooldown'`（19:00:40，替代旧空串）与 `'no_op:not_wired'`（19:00:22，reduce_position 仍未接）；`core.account_manager:_update_pending_orders:277 - Failed to update pending orders: TimeoutError:`（19:00:20，异常类型可见，52 条/日归因缺口关闭）。

**资金安全核对**：权益 130.2781（重启前）→ **130.2953**（19:00:51），无异常损耗；`kill_switch.enabled=False` 未被新告警触发、`risk_gate.trading_paused=False`（未因口径变更产生新关闸路径）；watchdog 重启 **0** 次（18:48/18:53/18:58 三次心跳均 "running"）、心跳连续（uptime 1051s）；上线后 ERROR/CRITICAL 全部属既有族（patrol 挂单超时 4、position sync 超时 4、account risk 2、alert 投递 4、pending orders 1），无新增族；事件循环停摆 2 次（19:00:06 lag 2.39s）属 #140 既有面。

**取证限制（新登记 #163）**：`_save_risk_event` 落盘字段只有 event_id/event_type/level/dimension/message/value/threshold/mitigation/mitigation_result/timestamp，**不含 `details`** ⇒ `notional_sources`/`scoring` 这两个本轮新增的口径标记在实盘账本里看不到，只能靠"读实盘 `position_state.json` + 用上线代码在 tmp 沙箱复算"取证（本节 18:52 那组数字即此法）。这与 #156 的诉求同源：处置结论可审计，取数口径也必须可审计。

**观察窗附带观察（不构成本轮改动后果，归 #71/#111 口径）**：19:00:06 引擎在 XRP-USDT-SWAP 自开 0.18 张空（`evt-mwnfu6cz-00010`，成交价 0.9814），SL 0.9985 与分段 TP 均 `reduceOnly sz=0.18`（仅自身增量）；该 symbol 在手动豁免白名单内、净模式下与既有手动仓合并为 0.76 张，且止损恢复显式跳过白名单持仓（`_recover_stop_losses_after_restart:386 - P2: 跳过 XRP-USDT-SWAP short 的止损恢复——手动开单白名单持仓`）。本次未触及用户仓，但"引擎增量与手动底仓在 net 模式下合并"仍是 #71/#111 未决口径的活样本。

**判定**：#153/#154/#156/#157 结案，**#160 验收门通过**；**#126-b/#159 的接线前置（禁止在饱和判据上接线）正式解除**——下一步 #126-b 只需补 `session_manager` 注入（`_config_builder.py:740-754`）、按维度分冷却，并把 `REDUCE_POSITION` 从 `no_op:not_wired` 变成真实减仓动作。

## 四十八、第三十四轮：#126-b 缓解链真正接线（EMERGENCY→L0 KillSwitch，REDUCE→已接线未上膛）

### 48.1 本轮要解的死结

第 33 轮解除饱和判据后，`#126-b/#159` 的最后一块拼图是**处置动作本身**。接线前的实盘事实是：`data/risk_events.jsonl` 里今日 40 行的 `mitigation_result` 只有 `no_op:not_wired`（18）、`skipped:cooldown`（18）、`skipped:hourly_limit`（4）三种——**没有任何一条风险告警真正落地为动作**。第 26 轮 #126 只是把"假 executed"改成诚实回执，防线本身仍是空的。

死结在于**接错目标比不接更危险**。原 `EMERGENCY_STOP` 的落点是 `TradingSessionManager.trigger_emergency()`，它 `asyncio.create_task(_drain_positions())` 市价排空**全部持仓**，且 `strategy_name="session_drain"` 不在 `ACCOUNT_RISK_STRATEGIES` 内 ⇒ 绕过 #124 的提交出口归属复核 ⇒ 会吃掉用户手动仓（含豁免表白名单）。这条与本账户的实盘形态（ETH/XRP 两笔净持仓都是与手动仓 net 合并的）直接冲突，登记为 **#164**，本轮**刻意不接**。

### 48.2 实施（提交 `89df4ae` ＋ 自纠 `723d745`）

1. **新模块 `core/risk_mitigation.py`（330 行）**：`RiskMitigationMixin` 承载全部处置分派逻辑，`RealTimeRiskMonitor` 改为 `class RealTimeRiskMonitor(RiskMitigationMixin)`。之所以必须新文件：复杂度门禁 `[B]` 冻结存量文件行数，且"算风险分"（改判据→影响告警）与"风险算出来之后做什么"（改处置→影响下单）变更频率与风险等级不同。**唯一真 `MitigationAction` 枚举也搬到这里**，`core/risk_monitor.py` 反向 import——历史上两处同名 Enum 会导致 `action == MitigationAction.X` 恒假、分派静默退化成 `notified_only`（已单测钉死 `MitigationAction is MA2`）。`risk_monitor.py` 净 **−81 行**（1218→1137）。
2. **EMERGENCY_STOP → `risk_gate.enable_kill_switch()`**：只冻结新开仓，平仓/减仓/止损/止盈一律穿透；状态 `data/kill_switch_state.json` fail-closed 持久化、重启保持、需显式解除（不会"冷却期一到自动放行"）；变更告警回调已在 `_config_builder.py:693`（#101）注册。**去抖**：`emergency_stop_min_hits=2`／窗口 600s，回执 `deferred:debounce_n_of_m`；已冻结则 `noop:already_frozen`。
3. **REDUCE_POSITION → `global_risk.reduce_position_for_mitigation()`**（`risk/global_risk.py:1096`）：只动名义最大的一笔，归属与下单安全全部复用既有口径（`_is_manual_override` 豁免表 → order_executor 五层 → #124 提交出口复核），本模块**不另起一套归属判据**——#96/#98/#115/#124 的教训就是重复口径必然漏。顺带修 `_reduce_position` 的兜底 except 由 `return True`→**`return False`**（异常不得伪装成"已减仓成功"）。
4. **接线注入**：`_config_builder.py:750` 的 `inject_dependencies(..., global_risk=self.global_risk)`，顺序已核——`global_risk` 在 `_init_risk_controls`（`_scheduler.py:37`→`_config_builder.py:302`）构造，早于 `_init_risk_gate_and_positions`（`_scheduler.py:51`→`:743`）。缺注入时回执 `skipped:no_pause_target` / `skipped:no_reduce_target`，绝不再记 executed。
5. **按维度冷却**（`per_dimension_cooldown: true`）：实盘 19:00:22 concentration 处置吃掉全局 60s 一窗，19:00:40 direction 被误判 `skipped:cooldown`——一个维度的处置遮蔽了另一个维度。全局每小时上限 10 保留不动。
6. **自纠：减仓接好线但默认不上膛**（`723d745`）。取证于 18:43:31 开机至本轮重启前的频次：critical 的 concentration/direction 各约每 5 分钟一次，冷却 60s/维度 + 每小时上限 10 ⇒ 上膛等于**每小时对最大一笔下最多 10 张 20% 市价减仓单**；本账户只有 ETH 空 0.08 张（≈14 USD）与 XRP 空 0.54 张（≈53 USD）两笔，一两小时就能削平一条腿且每笔付吃单费，而 61.6%/68.2% 只是略过 60% 阈值的**常态值**、不是急性事件——与"长线持仓深化/防收割"冲突且会亏真钱。故生产 `reduce_position_enabled: false`，回执 `skipped:reduce_disabled` 并累计 `would_fire` 次数；EMERGENCY→KillSwitch 相反（今日 EMERGENCY 级 0 条、且永不下平仓单）默认上膛。两个默认值**刻意不对称**，缺配置一律走更保守的一侧。

### 48.3 三个刻意不做的事

- **不接 `TradingSessionManager`**（见 48.1，#164）。`PAUSE_STRATEGY/PAUSE_ALL/DRAIN_POSITION` 仍走 session_manager，生产未注入 ⇒ 诚实回执 `skipped:no_session_manager`，本轮不改这三条的落点。
- **不在上膛减仓前先跑一个"减仓比例优化"**：先取证频次再决定，避免用想象中的风险换真钱。
- **不把冷却上限做成按维度独立**：每小时 10 次是防刷屏/防反复停栈的全局闸，本轮只拆"跨维度遮蔽"，不放大总开火次数。

### 48.4 测试与门禁

- 新增 `tests/unit/test_mitigation_wiring_126b.py` **23 项**，**改前实测红**：对未接线代码跑出 `21 failed`；接线后 23 passed。上膛/未上膛各自钉死：`test_reduce_position_is_wired_but_disarmed_by_default`（裸配置 → `_reduce_position_enabled is False`、回执 `skipped:reduce_disabled`、`global_risk.calls == []`）、`test_disarmed_reduce_counts_would_fire`（2 次派发 → `_reduce_disabled_would_fire == 2` 且 WARNING 含 `would_fire=2`）、`test_production_config_arms_emergency_only`（直接 `yaml.safe_load(config.yaml)` 断言 `reduce_position_enabled is False` 且 `emergency_stop_target == "kill_switch"`）。
- **自纠批次改前必红**：对 `89df4ae` 运行得到 `4 failed / 49 passed`，改后 74 passed。反证过程踩坑一次：先前用 `git stash push -- tests/` + `git checkout HEAD --` 组合做反证，把**未提交的自纠编辑覆盖掉了**（`grep reduce_position_enabled` 又见 `True`），重做并改用显式临时副本法；教训是反证不得与在制品混用 stash/checkout。
- `tests/unit/test_mitigation_honesty.py`：`test_reduce_position_mitigation_admits_it_did_not_trade` 显式置 `_reduce_position_enabled=True` 才能走到 `skipped:no_reduce_target`，并新增 `test_disarmed_reduce_position_is_also_honest`。
- 复杂度冻结门禁：`227846 → 228099（+253，抽取新模块）→ 228117（+18，上膛取证注释）`，两次均以 `--update` 显式重锚并在此披露；措辞修正阶段先触发 `[A]+2 / [B] risk_mitigation 330→332` FAIL，改为压缩注释至 LOC 中性后 PASS（文件=440、**LOC=228117**、超长函数不增）。
- 架构门禁：PASS，包=19、**环=0**（`risk_mitigation.py` 对 `RiskEvent` 只用 `TYPE_CHECKING` 前向引用，避免与 `risk_monitor.py` 成环）。
- 动单审计门禁：PASS，有结论 62 / 待处置（unguarded）**0**。

### 48.5 重启前基线（20:5x–21:0x，只读取证）

`data/kill_switch_state.json` **3952 字节、mtime 2026-11-17T18:34、`enabled=False`**（reason `dashboard_web`）——本轮不得让它变化，除非出现真实 EMERGENCY。`data/risk_events.jsonl` 今日 **40 行**（18 `no_op:not_wired` concentration、18 `skipped:cooldown` direction、4 `skipped:hourly_limit`），最后一行 20:37:14 direction value=68.19% critical。簿面：权益 **129.7689 USDT**（`isoEq=14.9432`）、ETH-USDT-SWAP 净 **−0.08** @1799.14（mark 1805.01、upl −0.04696、margin 4.7977）、XRP-USDT-SWAP 净 **−0.54** @0.9815554（mark 0.9887、upl −0.3858、margin 10.6008）。

### 48.6 本轮写死的可证伪预言

| 预言 | 判据 | 失败含义 |
|---|---|---|
| 启动指纹 | 日志出现 3 行 `#126-b mitigation policy:`，值须为 `emergency_stop->kill_switch (min_hits=2, window=600s)`／`reduce_position=False ratio=0.20`／`per_dimension_cooldown=True` | 配置未读或 mixin 未生效 |
| 减仓未上膛 | 新落盘行 `mitigation_result="skipped:reduce_disabled"` 且 WARNING 的 `would_fire` 递增，**`orders.db` 无新增本系统减仓单** | 上膛判断写反＝真金亏损 |
| 冷却不再跨维度遮蔽 | 同一周期内 concentration 与 direction **不再**出现"一支 executed、另一支 skipped:cooldown"的成对形态 | 按维度分窗没接上 |
| KillSwitch 静默 | 今日 EMERGENCY 级 0 条 ⇒ `kill_switch_state.json` 仍 3952 字节、`enabled=false`，且 0 行 `executed:kill_switch_frozen` | 若变化＝判据回潮或误触发冻栈 |
| 资金安全 | 权益漂移仅来自行情/upl，无计划外平仓/减仓；`trading_paused` 仍 false；watchdog 重启 0 | 处置链越权 |
### 48.7 重启与观察窗取证（21:11–21:2x，预言全部成立）

**重启链（每步真实退出码 0）**：全量回归先落地——`SUMMARY: 6198 passed, 45 warnings in 389.40s`、脚本按汇总行退 0（首行 `exit=` 为空是 #137 已披露的已知噪声，背书依据是汇总行＋脚本自身退出码，不是那个空字段）。随后 `backup_state.py --label pre_restart_r34` → **VERIFY OK**，`backup/pre_restart_r34_20261119_211105`（trading.db 77,946,880B→77,996,032B integrity=ok、orders.db 10,588,160B/13,213 行、json 45 个）→ 停栈前用 `kernel.process_scope.stack_pids_to_kill()` 复核＝**4 个 PID 全实栈**（watchdog 51564／main 25792＋33996／dashboard 50876，无 pytest/探针）→ `stop.py` 全部退出、8080 释放、`app.lock`/`heartbeat.json`/`startup_status.json` 清理干净 → **本次刻意不轮换账本**：`data/risk_events.jsonl` 停在 40 行、回归期间未增长 ⇒ 无测试污染，保留全天连续性比"干净起点"更有取证价值 → `Start-Process … start.py -WindowStyle Hidden` 起栈，10s 内 `phase=running / main_ready / dashboard_ready`。

**代码加载证明（本轮踩出的一条运维事实）**：`logs/start_run.log` mtime 停在 11-12、里面最后一条 `Git 提交: 4eea159` 是 18:43 那次开机的——**隐藏窗口启动时 start.py 的 `Git 提交` 回显进了那个不可见的控制台，没有任何文件捕获它**（`main_stdout_*.log` 只有 `21:12:20 RESTART` 横幅）。所以改用"只有 HEAD 才存在的日志行"证明：21:12:25.961 `core.risk_monitor:__init__:256` 打出三行 `#126-b mitigation policy:`（`emergency_stop->kill_switch (min_hits=2, window=600s)`／`reduce_position=False ratio=0.20`／`per_dimension_cooldown=True`），同刻 `_config_builder.py:752` 打接线指纹，`:281 inject_dependencies`、`:295 start`、21:12:27.950 `RealTimeRiskMonitor started`。行号与 HEAD 文件一致，`git rev-parse --short HEAD`＝`17e95f7`。#117 的 `豁免表已加载: 32 条生效` 仍在。

**预言核对**：

| 预言 | 实测 | 结论 |
|---|---|---|
| 启动三行策略指纹 | 全部命中，值与 `config.yaml` 一致 | ✅ mixin 生效、配置读通 |
| 减仓不上膛、不下单 | 21:12→21:21 `orders.db` 新增 **0** 笔（最后一笔仍是 20:46:53 ARB rejected）；`/api/health` `restart_count=0` | ✅ 无越权动作 |
| KillSwitch 静默 | `data/kill_switch_state.json` 仍 **3952 字节、enabled=False**；0 行 `executed:kill_switch_frozen`；`risk_gate_status.json` `l5.emergency_triggered=false`、`last_data_age=1.0`、`l4.trading_paused=false` | ✅ 未误冻开仓 |
| 资金安全 | 交易所 `totalEq` 129.7689（重启前基线）→ **129.8274**（21:14 只读 drift 工具，`fills_since_baseline.total=0`、`closed_positions_since_baseline=[]`、`pending_orders=[]`、residual 0.0585 全为盯市）→ 本地 `account_risk.total_equity` 129.8988（21:18） | ✅ 漂移＝行情，非交易 |
| 冷却不再跨维度遮蔽 | 观察窗内**被动不可见**（见下方限制），改由生产形态回放证明 | ✅ 以回放＋23 项单测背书 |

**观察窗的诚实限制**：开机后簿面名义 XRP 空 0.54 张 53.34 ＋ ETH 空 0.08 张 14.43 ＝ 67.77，权益 129.90 ⇒ direction 52.2%（<critical 60%）、concentration 41.1%（<50%），**两维都掉到阈值之下**，所以 `data/risk_events.jsonl` 自 20:37:14 起再无新行——本轮最想要的 `skipped:reduce_disabled` 指纹这次**不可能被动出现**。这是第 33 轮"0 行不等于没跑"教训的反面：0 行确实可能只是风险真的低了。

**补齐办法——生产形态回放**（`config.yaml` 原样载入、持仓取自实盘 `data/position_state.json`、`system.data_dir` 指到 tmp，跑完 `os.listdir(tmp)==[]` 且生产 `data/` 分毫未动，`risk_gate`/`global_risk` 用假对象，绝不可能对交易所下单）：

- `EMERGENCY_STOP` concentration 第 1 次 → `deferred:debounce_1of2`，第 2 次（越过 60s 冷却）→ **`executed:kill_switch_frozen`**，`enable_kill_switch` 调用 **1 次**，`reason="realtime_risk risk_concentration value=0.9000 threshold=0.6000 level=emergency"`、`by="risk_monitor:concentration"`，第 3 次 → `noop:already_frozen`。⇒ 单周期毛刺冻不住栈、连续两周期才冻、冻了不重复冻。
- 同周期内 `EMERGENCY_STOP` direction 也拿到自己的 `deferred:debounce_1of2`（而不是 `skipped:cooldown`）⇒ **按维度分窗真的分开了**；再发同维度 DRAIN 才见 `skipped:cooldown`——遮蔽只在同维度内发生，符合设计。
- `REDUCE_POSITION` correlation／liquidity 两笔 → 均 `skipped:reduce_disabled`、`global_risk.reduce_position_for_mitigation` 调用 **0 次**、`would_fire=2`，WARNING 文案带 `（#126-b 已接线未上膛）`。⇒ 上膛判断没写反，未开火也不假装开火。
- 重启后又单跑 `test_mitigation_wiring_126b + test_mitigation_honesty` **53 passed**（1.8s，只写 tmp）。

**既有防线未被本轮改动破坏**：21:13:00 两条 `[manual-override-scope] 黑名单强制平仓 已跳过 ETH-USDT-SWAP / XRP-USDT-SWAP：手动开单白名单持仓` CRITICAL 属 #98/#124 既有门禁的正常表态（跳过＝保护），与 #126-b 无关。

### 48.8 本轮顺带挖出的新缺陷（只登记，不在本轮改）

**#166（P1，比 #164 更紧急：这条在生产已 armed 且有真金成交史）**。取证链：`_scheduler.py:242-244` 把 `close_all_cb=self._emergency_close_all` 注入 `risk_gate.set_emergency_callbacks` ⇒ L5 `_trigger_emergency`（`core/risk_gate.py:1465`，**同步调用、不 await**）⇒ `_task_infra.py:70` 遍历 `okx_client.get_positions()` 的**全部交易所持仓**，逐笔派发 `strategy_name="system"、signal_type="emergency_close"、priority=999、reduce_only=True、quantity=整仓`。关键点：`"system"` **不在** `kernel/manual_override_scope.ACCOUNT_RISK_STRATEGIES`（只有 risk_l3/global_risk/profit_lock/correlation_risk/blacklist/agi_profit_take），故 `is_unowned_risk_order()` 直接返回 False ⇒ **#124 的提交出口归属复核对这条链完全不设防**，豁免表也从未被问过。触发面两条：`config.yaml:354 network_timeout_threshold: 300`（数据断流 5 分钟；且 `_has_active_positions()` 查询失败 **fail-closed 视为有持仓**——这个方向上的 fail-closed 等于"是的，全平"）与 `black_swan.emergency_full_close_pct: 0.12`（闪崩 >12%）。**实盘成交史**：`logs/trading_2026-11-10.log:17311+` 13:46:49.102 `紧急熔断触发 原因: [network_disconnect] 网络断开 305秒` → `ORD00000006 strategy=system sell 19.0 SUI-USDT-SWAP` → validation→executing→pending→**filled 13:47:03.486，`cl_ord_id=None`**（无 okxqt 前缀，无法事后证明这 19 张是谁的仓；当时豁免表内亦无 SUI）。同秒第二次派发死于 `Error closing … no running event loop`（`_register_task`＝`asyncio.create_task` 需运行中的循环）——**这个 bug 有时替本账户挡住了一次全平，绝不能把它当防线**。收口建议（第 35 轮）：按 6 处既有站点的同一口径，在派发前逐笔 `is_protected_symbol(symbol, "L5 emergency close_all")` 跳过并 CRITICAL 留痕；不在表内新增 "system"（那会连带挡掉策略自有出场）。**须用户定的政策问题**：网络断流 300s 是否仍应"市价全平"？看不见行情时发市价单，最糟的恰是价格；交易所侧 SL/TP 是服务端挂单、断流期间仍有效。建议改为断流→只冻开仓（与本轮 EMERGENCY_STOP→KillSwitch 同口径），闪崩→按引擎自有仓减仓。

**#167（P2）**：`/api/dashboard/risk` 对 129.86 USDT 的账户报 `年化波动率 308607.1%`（max=200、danger=120 ⇒ 恒红）与 `cvar_95_daily=48310.05`（370× 全账户）——两条都不可能成立，属 #145/#154/#132 的"不可证伪指标"族；须查计算层与消费方（若参与判据则升 P1）。

### 48.9 判定

**#126-b/#159 结案**：缓解链第一次真正接到了能落地的目标，且**接的是不花真钱的那一侧**——EMERGENCY→L0 KillSwitch（只冻开仓、穿透平仓、需人工解除、两周期去抖）已上膛并经生产形态回放证明三级回执；REDUCE→`global_risk` 已接线但按实测频次刻意不上膛，回执 `skipped:reduce_disabled`＋`would_fire` 计数让"没开火"同样可审计；`PAUSE_*/DRAIN` 继续诚实报 `skipped:no_session_manager`。第 26 轮 #126 解决的"假回执"和第 34 轮解决的"真动作"合起来才是防线：**回执必须说真话，动作必须不越权**。

**判据链已闭合到可决策**：#153/#154（口径）→ #145（恒真）→ #126-b（接线）→ 新暴露的 #166（唯一仍在生产 armed 的无归属全平出口）。第 35 轮默认动作为 #166 的归属过滤（保护性收紧，方向与 #96/#98/#115/#124 一致），政策侧（断流是否仍全平）等用户一句话。

---

## 四十九、第三十五轮：#166 紧急全平链加归属门禁（不再吃手动仓）

### 49.1 事故链精确化（11-10 的真实两次触发，一次成、一次败）

第 34 轮登记 #166 时对 `logs/trading_2026-11-10.log` 只做了一行摘要。本轮把 13:46:46–13:47:03 整段拉出来逐行核对，机制比登记时更清楚，也更难受：

| 时刻 | 线程/事件 | 事实 |
|---|---|---|
| 13:46:49.102 | `core.risk_gate:_trigger_emergency:1462`（在事件循环线程上，由 `_position_risk_monitor_loop:399` 的 L5 检查发起） | `!!! 紧急熔断触发 !!! 原因: [network_disconnect] 网络断开 305秒` |
| 13:46:49.291 | `_task_infra:_emergency_close_all:104` | `Emergency close dispatched: SUI-USDT-SWAP qty=19.0000` |
| 13:46:49.365 | `execution.order_queue:add_order:136` | `Order added: ORD00000006, strategy: system, priority: 3` |
| 13:47:03 | 交易所回执 | **成交**，19 张 SUI 市价卖 |
| 13:46:49.427 | 同一次网络故障的**第二个**触发（`evt-mwa9kbln-00153`，risk_gate 同步线程，冷却期内升级 level=1） | 再次进入 `_emergency_close_all` |
| 13:46:50.043 | `_task_infra:_emergency_close_all:106` | `Error closing SUI-USDT-SWAP in emergency: no running event loop` |

三点更正与澄清：

1. **"no running event loop" 只挡住了重复的那一次全平，第一次是真成交的。** 登记 #166 时我写的是"该 bug 有时替本账户挡住一次全平"，方向对但会让人低估危害——它不是"挡住了全平"，而是"挡住了第二次全平"。同一线程上下文里如果循环还在，它就是全额成交。
2. **`_trigger_emergency` 有两个不同线程的入口**（事件循环线程的 `_position_risk_monitor_loop` 与 risk_gate 同步线程），后者没有运行中的循环 ⇒ 这条链在生产里是**半概率执行**的：同一故障，可能平、可能只留一行 ERROR。不可预测的保护等于没有保护，这对策略和对用户都是坏消息。
3. 今日（11-19）`EMERGENCY CLOSE ALL` 出现 **0 次**，`risk_gate_status.json` 的 `l5.emergency_triggered=false`/`cooldown_seconds=300`/`last_data_age=3.0`（21:34:51 快照）——本轮修的是**未触发的武装态**，不是止血。

### 49.2 实施（三处判据 + 一条出口复核 + 一份回执）

归属口径沿用第 19 轮起的同一把尺子（`kernel/manual_override_scope.is_protected_symbol`，symbol 粒度，豁免合约整体不碰）：

1. `orchestration/scheduler/_task_infra.py:_emergency_close_all` —— 逐仓先问 `is_protected_symbol(position.symbol, "L5 紧急全平 close_all")`，命中即 `skipped_protected += 1; continue`。这一处同时覆盖三个生产入口：`_scheduler.py:242` 的 `close_all_cb`（L5 熔断）、`_signal_pipeline.py:251` ContractRiskAnalyzer 的 `on_emergency_close`。
2. `orchestration/scheduler/_signal_pipeline.py:_on_risk_reduce_size` —— 同族站点（`strategy_name="system"`、`reduce_ratio=0.3`、数量同样取自 `get_positions()`）在冷却判定**之前**加同一句门禁；门禁放在前面是为了让豁免合约不消耗 `_last_reduce_size_ts` 状态，豁免解除后仍按原节奏处置。
3. `kernel/manual_override_scope.py:ACCOUNT_RISK_STRATEGIES` 追加 `"system"` —— 使 #124 的"提交出口重问归属"真正覆盖这条链。原表内六个名字都是 `risk_*`/`global_risk` 这类显式风控策略名，而全平/缩仓这两条链的署名是 `"system"`，**不在表内 ⇒ `is_unowned_risk_order()` 恒 False ⇒ 出口复核对这条唯一会"平掉整个交易所持仓"的路径完全不设防**。判定与提交实测隔 13s（#124 原始证据），只在决策点问一次不够。
4. `_emergency_close_all` 现在打一条**可对账回执**：`Emergency close_all receipt: dispatched=N skipped_protected=N skipped_no_loop=N skipped_unavailable=N of M exchange positions`。旧代码在这点上是**说谎的**：`logger.critical("Emergency close dispatched: ...")` 写在 `if hasattr(self.order_executor, 'handle_signal')` 之外——没有出口也照打"已派发"；收尾那句 `dispatched: {len(positions)} positions` 把零仓、豁免仓、异常仓全算进派发数。这与 #126/#156 是同一类缺陷（结论与事实脱钩），本轮一并修掉，测试 `test_close_all_never_claims_dispatch_without_executor` 钉死。
5. **无循环＝显式 fail-closed**：`_has_running_loop()` 在派发前问一次，没有循环就打 `Emergency close NOT dispatched for X: no running event loop (fail-closed，不另起循环去市价平仓)` 并计入回执，而不是让 `asyncio.create_task` 抛异常、被宽 except 吞成一行 ERROR。

### 49.3 三个刻意的不做

- **不把"无循环时派不出去"改成"另起循环也要平掉"。** 技术上很容易（`asyncio.new_event_loop()` 或 `run_coroutine_threadsafe` 持一个主循环引用），但那是把 11-10 的偶然事故面变成确定成交面。当前这条链的正确性不该由缺循环来保证，所以把它做成**显式、带回执、有单测**的不动作；真正的补救是 §49.6 的决策项。
- **不改触发阈值**（`risk.network_timeout_threshold: 300`、`black_swan.emergency_full_close_pct: 0.12` 原样）。本轮只回答"要平时平谁的仓"，不回答"该不该平"。
- **不给看板显式全平加门禁**：`execution/manual_intervention.py:_execute_emergency_close_all` 是操作者显式指令的独立实现（自带 `_fetch_positions_safe` fail-closed + `close_position`），按 `manual_override_scope` 模块口径"显式干预不走这里，但要看得见被豁免的仓位"，本轮不碰。

### 49.4 测试与门禁

新 `tests/unit/test_emergency_close_all_166.py` **9 例**，对**改前 HEAD** 实测 **7 failed / 2 passed**——两条 pass 是刻意放的"反向控制"（`test_strategy_owned_closes_still_pass_exit_recheck`、`test_reduce_size_still_works_for_our_position`），用来证明我没把门禁做成"一律不动手"：

| 用例 | 钉死的判据 | 改前 |
|---|---|---|
| `test_close_all_skips_manual_override_symbol` | 豁免仓不派发、回执 `skipped_protected=1`/`dispatched=1` | FAIL（两仓都派发） |
| `test_close_all_protects_everything_when_all_whitelisted` | 实盘今日形态（ETH/XRP 空单也在豁免合约上）⇒ 整条链不动手 | FAIL |
| `test_close_all_never_claims_dispatch_without_executor` | 无出口时不得打"已派发"，回执 `dispatched=0` | FAIL（假回执） |
| `test_close_all_without_running_loop_is_fail_closed` | 线程无循环：不派发 + `skipped_no_loop=1` + 不把异常抛回熔断链 | FAIL（只有 `Error closing ...` 且靠事故） |
| `test_close_all_dispatches_inside_running_loop` | 同一段代码在有循环时**必须真派发**（防"恒不派发"式假安全） | FAIL（无回执） |
| `test_system_strategy_is_covered_by_submit_exit_recheck` | `"system" in ACCOUNT_RISK_STRATEGIES` 且出口对豁免合约判越权 | FAIL |
| `test_reduce_size_skips_manual_override_symbol` | 缩仓 30% 不吃手动仓 | FAIL |

配套跑 `tests/unit/test_l3_manual_override_race.py`（#124 原有 7 例）确认加 `"system"` 没有破坏既有出口复核语义：**16 passed**。

四道门禁：

- 复杂度冻结：`228117 → 228159`（**+42**，`_task_infra.py` 150→185、`_signal_pipeline.py` +4、`manual_override_scope.py` +3），`--update` 显式刷新并在此披露。本轮不新建模块的理由：新增的是**判据调用与计数**，把它拆出去会让"平谁的仓"这条口径散在两个文件里，而资金安全代码的可读性优先于 LOC 曲线。超长函数计数不变（68）。
- 架构指标：**19 包 / 0 环**（`orchestration.scheduler` → `kernel.manual_override_scope` 是既有方向的边，`_adaptive_orphan_positions`/`_signal_handling`/`black_swan_protection` 早就 import 过它）。
- 动单审计：**有结论 62 / 待处置 0**（未新增未受保护的 place/cancel 站点；本轮是把两个既有站点从"无结论"变成"有结论"）。
- 全量回归：BelowNormal，见 49.6。

### 49.5 重启前基线（21:29–21:37，只读取证）

| 项 | 值 |
|---|---|
| HEAD（改前） | `b399722`（第 34 轮文档收口） |
| `orders.db` 总行数 / 21:12:25 起栈后新增 | 13216 / **3** |
| 3 笔新增的真相 | 全是 `SUI-USDT-SWAP buy` `status=rejected` `reject_reason=rejected_by_cost`（21:27:39、21:28:21、21:29:18），`order_id`/`cl_ord_id` 均 None ⇒ **交易所侧没有任何单子**；防收割成本闸（#45/#46）连续三次拒开仓，且 `reject_reason` 落库＝#142 在实盘生效 |
| `risk_events.jsonl` | 40 行（与第 34 轮收口时同一份，未增长） |
| `position_state.json` | `XRP-USDT-SWAP:short 0.54 / 53.30U`、`ETH-USDT-SWAP:short 0.08 / 14.41U`，strategy 均为 `grid` |
| 豁免表 | 32 个 key → **24 个 symbol**（含 `ETH-USDT-SWAP`、`XRP-USDT-SWAP`） |
| `risk_status.json` | `current_equity=129.9555`、`is_paused=false` |
| `kill_switch_state.json` | 3952B、`enabled=false`、mtime **2026-11-17 18:34:44**（未被任何新告警改动） |
| `risk_gate_status.json` | `l5.emergency_triggered=false`、`cooldown_seconds=300`、`last_data_age=3.0`、`l4.trading_paused=false`（21:34:51） |
| 今日 `EMERGENCY CLOSE ALL` | **0 次**（本轮修的是未触发的武装态） |

代码加载证明（隐藏窗口起栈下 start.py 的 `Git 提交` 回显不可见，改走行号指纹）：

| 日志站点 | 改前实盘 | 改后预期 | 性质 |
|---|---|---|---|
| `_task_infra:set_loop_intervals` | `:128`（今日 2271 条） | **`:163`** | HEAD-only，起栈后数秒内必现 |
| `_signal_pipeline:_contract_risk_scan_loop` | `:321` | **`:325`** | HEAD-only |
| `_task_infra:_bind_cpu_cores` | `:66` | `:66` | 对照组（插入点之前，不应变） |
| `_task_infra:_setup_signal_routing` | `:29` | `:29` | 对照组 |

本轮写死的可证伪预言：

1. 起栈后 `Loop intervals updated` 的行号必须是 **163**；若仍是 128 ⇒ 新代码没加载，本轮判失败并回滚。
2. `#117 豁免表 32 条生效` 必须继续出现（本轮没动加载路径）。
3. 观察窗内 `Emergency close_all receipt` / `EMERGENCY CLOSE ALL` / `manual-override-scope ... L5 紧急全平` **应当一条都不出现**（无故障即无动作）；若出现 `EMERGENCY CLOSE ALL` 而 `skipped_protected=0`，说明门禁没咬住 ⇒ 判失败。
4. `kill_switch_state.json` 的 mtime 必须仍是 11-17 18:34:44；`l5.emergency_triggered` 必须仍 false。
5. `orders.db` 新增只允许是 `rejected_by_cost` 一族（成本闸拒单，不动钱）；出现任何带 `order_id` 的新行 ⇒ 立刻停栈排查。
6. 生产形态回放（真豁免表 + 真持仓簿 + 假 executor，只读）已先行给出结果：**场景 A（有循环、真实豁免表）`dispatched=0 skipped_protected=2`；场景 B（清空豁免表＝改前语义）`dispatched=2`（XRP buy 0.54、ETH buy 0.08）** ⇒ 门禁是唯一起作用的部件，且它没有把"能平"变成"恒不平"。

### 49.6 重启与观察窗取证（21:42–21:54，窗口 11.1 分钟）

停栈—起栈链一次通过（授权重启批，无需逐次确认）：

| 步骤 | 结果 |
| --- | --- |
| 停栈前备份 | `backup/pre_restart_r35_20261119_214206` **VERIFY OK**（`trading.db` 78,057,472B、`orders.db` 13,216 行、45 个 json） |
| 杀进程预检 | `stack_pids_to_kill()` 预览 6 个 PID，逐个核为实栈子进程（#102 的判据本轮零误杀） |
| `stop.py` | rc=0，`[4/4] 端口 8080: 已释放` → `系统已停止` → `[OK] 可以安全启动`；`data/.lock`/`trading.lock`/`startup_status.json`/`heartbeat.json` 全部确认已移除 |
| 账本轮转 | **刻意跳过**：`risk_events` 40 行全是 18:43 后的真记录，回归期间一行未增（#61 的测试守护仍然有效），没有需要挡在起栈之前的测试伪造 CRITICAL |
| `start.py` | 隐藏窗口启动；`startup_status.json` = `phase:running / start_time 21:42:52.796 / main_ready:true / dashboard_ready:true / elapsed 11s`，8080 在听，6 个 PID |

六条预言逐条判定（`scripts/ops/_probe_166_after_restart.py`，只读）：

| # | 预言 | 实测 | 判定 |
| --- | --- | --- | --- |
| 1 | `set_loop_intervals` 必须 `:163`、`_contract_risk_scan_loop` 必须 `:325` | `:163`（20 条）、`:325`（1 条） | **通过** ⇒ 新代码已加载，不回滚 |
| 2 | `#117 32 条生效` 继续出现 | `21:42:51.307 豁免表已加载: 32 条生效`；`21:42:51.613 #126-b mitigation policy: reduce_position=False ratio=0.20` / `per_dimension_cooldown=True` / `_config_builder:752 RealTimeRiskMonitor initialized and dependencies injected (#126-b mitigation)` | **通过**（首轮误报 NO HIT，见下方探针缺陷） |
| 3 | 观察窗内 `EMERGENCY CLOSE ALL` / `close_all receipt` / 本轮两个 skip 站点**一条都不出现** | 四项全 NO HIT；`l5.emergency_triggered=False` ⇒ 无故障即无动作，符合预期 | **通过** |
| 4 | `kill_switch` mtime 仍 11-17 18:34:44、`l5.emergency_triggered` 仍 false | 3952B / mtime `2026-11-17 18:34:44` / `enabled=False`；l5 `emergency_triggered=False` `cooldown=300` `last_data_age=1.0` | **通过**（本轮没让 L0 上膛动作过一次） |
| 5 | 新增只允许 `rejected_by_cost` 一族 | 11.1 分钟**新增 0 笔**，总数仍 13216 ⇒ 交易所侧零单、零花费 | **通过**（比预言更强） |
| 6 | 回放结论：有循环+真表 `dispatched=0 skipped_protected=2` | 单元/回放层已证；实盘观察窗内该链未被触发，故无新鲜回执可对 | **部分**，见局限性 (a) |

三处必须如实记下的偏差，都不是代码故障：

1. **对照组口径写错**（49.5 表格第 3、4 行）。我把 `_bind_cpu_cores:66` 与 `_setup_signal_routing:29` 登记为"插入点之前、不应变"，但它们和 `set_loop_intervals` 同在 `_task_infra.py`，而我在文件头新增了 2 行（import + 空行）⇒ 正确预期是 **+2**。实测 `:68`、`:31` 恰好 +2，反而是新代码加载的第二个独立佐证。预言原文不改，此处更正。
2. **探针窗口起点定义太晚**。首次以 `startup_status.start_time`（21:42:52.796）为起点，预言 2 报 NO HIT；交易进程实际从 **21:42:51.307** 就开始写日志，两条指纹都落在起点之前 1.5 秒。改用 21:42:50 复测后全部命中（上表）。`_probe*` 是一次性脚本，不入仓。
3. **观察窗内出现了 6 条 `is_protected_symbol` CRITICAL**，来自 `_risk_gate_sync.py:208` 的**既有**站点（标签"黑名单强制平仓"，今日历史 269 次）：`21:43:28.286 已跳过 ETH-USDT-SWAP / XRP-USDT-SWAP`。它不是本轮新增行为，但它把 §49.7 那个政策问题从"我的推演"变成了"新鲜实盘证据"——**symbol 粒度豁免正在让引擎对自己的 ETH/XRP 空单连续拒绝风控处置**，每 5 秒一轮。

ERROR 面（全部为网络/REST 超时，非代码异常）：`21:48:45` 巡检 `fetch_open_orders` 10s 超时 + `order_api_patrol_failed` 告警送出（#105 的送达回执在位）；`21:48:49` `Recovery circuit open for position_rest: 3 consecutive failures`；`21:52:39–43` `order_synchronizer._perform_reconciliation` / `_full_sync_positions` / `position_manager._sync_positions` 三连 `TimeoutError`。**这个形态正是 11-10 13:46 触发 L5 全平的前兆**（REST 抖动 → 数据陈旧计数上升），差别是本轮它在场的是加过门禁的链，且 60 秒内自愈（`last_data_age=1.0`）。另记一处同源缺陷：`_perform_reconciliation:484` 用 `f"...: {e}"` 打 `TimeoutError()`，`str(e)` 为空 ⇒ 日志尾部空白，是 #63/#157"空消息异常"家族的**第三个站点**，已登记为新条目 **#169**。

局限性（不粉饰）：

- **(a) 真门禁没被真故障验过。** 观察窗内 L5 未触发，所以"断网时门禁确实挡住手动仓"的证据链仍是**改前必红的 9 个单测 + 生产形态只读回放**，不是实盘新鲜回执。要拿到那种证据只能等下一次真断网，或授权我做一次停栈态的注入实验——两者都不在本轮授权范围内。
- **(b) 11 分钟窗口不能回答"这条链历史上会被触发几次"**，因此 §49.7 的量级判断（值不值得为自救做 #166-c）仍需更长观察窗或历史 `risk_events` 统计支撑。
- **(c) 隐藏窗口起栈没有 `Git 提交` 回显**，代码加载证明只有行号指纹这一条路（本轮 +2 对照组让它变成了双签）。
- **(d) `reduce_position` 仍刻意解除**（第 34 轮决定：2 仓簿上 10×20%/小时减仓过重），所以本轮之后"缩仓30%"站点在实盘依然不会动钱——加门禁是必要的，但它守的是一条当前没上膛的链的一部分。

**结论：本轮不回滚，`753eb68` 留在 HEAD 上运行。**

### 49.7 决策项（须用户定，本轮不动）：门禁之后，这条链还剩什么保护？

加上归属门禁后，用**今天的实盘簿**推演：`manual_override_positions.json` 生效 32 条，其中含 `ETH-USDT-SWAP:short`、`XRP-USDT-SWAP:short`，而引擎自有仓位恰好就是这两笔（ETH 空 0.08≈14.41U、XRP 空 0.54≈53.30U）。symbol 粒度豁免 ⇒ **L5 断网全平与黑天鹅全平对本账户一律 `skipped_protected=2, dispatched=0`**。也就是说：

- 用户手动仓从此安全（这是目的）；
- 但引擎自己的仓在"断网 300 秒"或"-12% 闪崩"时也**不再被自动市价平掉**，只剩交易所侧 SL/TP 条件单与 L0/L4 停开仓在守。

三个候选口径，成本和风险各不相同：

1. **保持现状（本轮已落地的口径）**：断网/闪崩 → 只冻开仓（KillSwitch，#126-b 已上膛）+ 依赖交易所侧 SL/TP。理由：断网 300 秒≠行情崩了，因网络抖动市价平掉自己的仓是本系统第 12 次"用错误的动作表达正确的告警"。
2. **按引擎自有量平仓（#166-c）**：数量口径从 `get_positions()`（交易所全量）换成 `position_state.json` 里 `strategy_name` 属于引擎的仓位（今天就是 0.08 ETH / 0.54 XRP），这样既不碰手动仓又保留闪崩自救。改动量中等，需要新的归属映射与平仓量裁剪验证，属于"改资金动作的量"，风险高于本轮。
3. **把断网触发的全平降级、只保留闪崩触发的全平**：`network_timeout_threshold` 走 KillSwitch，`emergency_full_close_pct` 走 #166-c 的引擎量平仓。语义最贴合风险来源，但要同时改 1 和 2。

我的建议是 **3**（先 1 后 2 分两轮做），理由：断网期间下的市价单本身可能已经打到交易所（11-10 那次 13:46:49 派发、13:47:03 成交，中间 14 秒正在断网），"用一条可能通得了的通道去平所有仓"不是保护，是赌博。等您定口径，我按批准的方案做 #166-c。

**起栈后补充（21:43:28）**：这个代价不必等未来才发生——`_risk_gate_sync.py:208`（黑名单强制平仓，#98 批次加的同一判据）今天已用 symbol 粒度跳过了 **269 次**，其中起栈后 36 秒内就连跳 ETH/XRP 两轮。也就是说"引擎自有仓拿不到风控处置"在今日实盘已经是既成事实，只是目前跳的是黑名单平仓而非全平。这把选项 ① 的实际含义说清楚了：**① 不是"只冻开仓"，而是"凡是命中豁免表的标的，所有账户级处置（黑名单平仓／缩仓／全平）都不做"**——如果这个口径您接受，①就到此为止；如果只愿意让它豁免"手动仓"，那必须做 ②。

### 49.8 判定

**通过，第 35 轮闭环。** 依据：`753eb68` 已在实盘加载（行号指纹 :163 / :325 + 对照组精确 +2 双签）；六条可证伪预言 5 条直接命中、1 条因"观察窗内无故障"取证不到（已如实限定，不冒充通过）；起栈后 11.1 分钟 `orders.db` 新增 0 笔、`kill_switch` 状态文件未被触碰、`l5.emergency_triggered=false`、`risk_events` 仍 40 行、equity 129.9555→129.7696（两笔空单的盯市漂移，无成交）；心跳 0.0s 新鲜、dashboard 就绪 11s。回归 **6207 passed / 0 failed**（BelowNormal，`SUMMARY:` 行背书，6198+9 精确对上）。

本轮资金安全面是**纯收敛**：把最后一个已武装、且数量取自交易所全量持仓的下单出口（L5 紧急全平 / 黑天鹅全平 / 合约缩仓30%）纳入归属判定，并让 `"system"` 走进 #124 的提交出口复核；同时修掉两条会说谎的旧回执。没有新增任何下单能力。

遗留：#166-c（引擎自有量平仓口径）与 §49.7 三选一**等您定**，未定之前这条链对豁免表内标的一律 `skipped_protected`；`reduce_position` 保持刻意解除；新登记 **#169**（`order_synchronizer:484` 空消息异常，#63/#157 家族第三站点）。剩余授权队列继续推进：#164、#167、#161、#162、#163、#129 正解A、#155、#158、#62、#59、#132、#140、#130、#139、#104、live_owned。

---

## 五十、第三十六轮：#164 会话排空链闭环 + #167 波动率可证伪化（含实盘首次真发射的完整归因）

时间窗 22:03–22:40。本轮原计划只做两件事：#164（`TradingSessionManager` 隐患收敛）与 #167（看板波动率不可证伪）。22:16:47 生产第一次真发射缓解链，实盘资金安全优先级压过收尾，因此本轮多出一整节归因取证——这也是第 34 轮接线以来第一次拿到"链路端到端可用"的实盘证据。

### 50.1 #164：会话排空链走正门（提交 `006d668`）

`TradingSessionManager` 在生产**零构造**（`risk_monitor._session_manager=None`、`_config_builder` 从不注入），所以本轮是纯收敛，不改任何在跑的行为，只把"万一被接上就会市价排空整簿"这条链收进与其它风控链同一套闸门：

- `_drain_positions` 不再调用私有的 `_executor._execute_order`，改走 `handle_signal` 正门——排队、去重、关闭信号守卫、#124 提交出口重问归属一次性全部生效；没有正门时 fail-closed 留痕，不再静默下单。
- 每笔持仓先过 `is_protected_symbol(symbol, "会话排空 close_session/drain")`，手动开单仓不吃排空。
- `"session_drain"` 纳入 `ACCOUNT_RISK_STRATEGIES`，让 #124 的提交出口复核覆盖这条链（此前的审计盲区）。
- `emergency_auto_drain` 默认 `False`；回执词汇 dispatched / skipped_protected / rejected / failed，不再有无回执的"已执行"。
- 刻意不动数量口径（合约张数/币数属 #153/#136 家族，兜底 `_cap_close_qty_to_exchange` 保留）。

### 50.2 #167：波动率改回日线口径，VaR/CVaR 加本金物理上限（提交 `1ab19c0`）

改前在实盘 `trading.db` 上只读复现，症状比登记时更难看：风险面把**分钟下采样**权益曲线（502 个点，其中 27 个点权益 < 1 是 stale 快照）年化 ×√365，最大相邻收益 2511.67 倍，算出**年化波动率 308266.80%**、VaR95=34461.98——对一个 129.84 USDT 的账户物理不可能；而同文件的 `get_historical_performance` 用的是正确的出入金调整日线口径，于是**同一块看板上挂着两个自相矛盾的波动率**。CVaR 还写死 `1.4 × VaR`，无出处。

- 新增 `_flow_adjusted_daily_returns` 作为全看板唯一波动率口径，风险面与历史面共用；删掉 `get_risk_dashboard` 里已死的 `get_equity_curve` 调用（每轮冷算少读一条 10 万行曲线）。
- VaR95/99/CVaR95 上限＝总权益，触顶时 `var_capped=true` 明示；CVaR 常数改正态尾部推导值 φ(1.645)/0.05/1.645 = **1.254**。
- 载荷新增 `volatility_basis` / `volatility_samples` / `volatility_daily`；日线样本 < 5 时波动率取 0，不再回落分钟曲线凑数。

### 50.3 测试与门禁

- `tests/unit/test_trading_session_drain_164.py` 11 条（改前红：走私有出口）；`tests/unit/test_dashboard_risk_metrics_167.py` 11 条（改前 10 红 + 1 条控制绿：`test_risk_score_does_not_consume_volatility` 证明本轮纯展示面、总风险分不变）。
- 三门禁（HEAD 上复跑，真实退出码）：复杂度 `PASS 文件=440 LOC=228223（基线 228223）`、架构 `PASS 包=19 环=0`、动单审计 `rc=0 有结论 62 / 待处置 0`。
- 全量回归 BelowNormal：**6229 passed / 0 failed / 386.93s**（6207 + 11 + 11 精确对上）。背书取子进程自身 `SUMMARY:` 行；`--output` 指定的文件消失、只拿到 launcher `exit=0`——**#146 再次复现**，本轮靠 launcher 控制台捕获恢复证据链。

### 50.4 轮内实盘事件：22:16:47 缓解链生产首次真发射

```
22:16:47.901 concentration = 80.90% [emergency] -> emergency_stop
22:16:47.901 _mitigate_emergency_stop:222 → kill_switch:enable:133
           ⛔ Global KillSwitch ENABLED（新开仓已禁止，平仓照常）
           value=0.8090 threshold=0.5000
22:16:47     correlation = 84.38% [critical] -> reduce_position
           Mitigation NOT executed：reduce_position_enabled=false（#126-b 已接线未上膛），would_fire=7
22:16:47     [alert-delivery] CRITICAL 告警无投递通道（provider 未配置）
```

`data/kill_switch_state.json` 落盘 `enabled=true / enabled_by=risk_monitor:concentration / triggered_at=22:16:47.901885`。同分钟起 `⛔ RiskGate BLOCKED signal | layer=L0_kill_switch | action=freeze`、`[RESTRICTED-EXEC] kill_switch active, reject autonomous reallocate`、`[FreezePolicy] ema_trend 触发冻结（high_drawdown），进入观察期 60min`。

### 50.5 真阳性归因（逐位复算，不是指标饱和）

用 22:25:01 的 `data/position_state.json` 与权益 129.80 复算 #145/#153/#154 之后的口径：

| 维度 | 复算 | 账本落盘 |
|---|---|---|
| concentration | XRP 117.76/129.8=0.907 ×0.6 ＋ grid 142.6/129.8=1.099→封顶 1.0 ×0.4 = **0.9442** | 0.9441 / 0.9449 / 0.9457 |
| correlation | 空头 (117.76+14.47)=132.23/129.8=1.019→封顶 | **1.0000** |
| direction | (132.2−10.4)/142.6 = **85.4%** | 0.8543 / 0.8547 / 0.8549 |

三条互相自洽，且都指向同一个事实：**这个 129.8 USDT 的账户名义敞口 110% 权益、91% 权益押在 XRP 一个币、100% 集中在 grid 一个策略、方向失衡 85%**。冻结新开仓在语义上站得住——所以本轮明确写死一条判定：**#173 是阈值语义/重复计入的重标问题，不是"误报"，任何人不得据此解除冻结**。解除冻结属恢复交易，须您下令（先例 #72/#103）。

### 50.6 重启与观察窗取证（22:30:50–22:40）

链：`backup_state.py --label pre_restart_r36` → `VERIFY OK`（`backup/pre_restart_r36_20261119_223050`，两库 integrity=ok，45 个 JSON）→ `stop.py`（端口 8080 已释放、无残留）→ `rotate_contaminated_ledgers.py`（`rotated=2`，归档 `data/archive/ledger_pre_rotate_20261119_223108`）→ `start.py`（总耗时 10 秒，**回显 `Git 提交: 1ab19c0`**＝最强代码加载证明，本轮无需行号指纹）。

观察窗判据（全部命中）：

- `22:31:18.761 core.kill_switch:_load:75 - KillSwitch restored as ENABLED from disk (fail-closed): ... value=0.8090`——重启**没有**让冻结失效，也没有任何自动复活。
- `22:31:18.777 #126-b mitigation policy: emergency_stop->kill_switch (min_hits=2, window=600s) / reduce_position=False ratio=0.20 / per_dimension_cooldown=True`。
- 起栈健康：`startup sync: local=0 exchange=0 dirty=0 ok=True` → `trading gate OPENED` → `OrderPatrolService started`；心跳 5.1s 新鲜；8080 可服务。
- 轮转后新账本首 3 行处置回执为 **`noop:already_frozen`**（第 34 轮定义词汇，实盘首次出现）：已冻结时不再重复上膛、不刷 history（history 仍 25 条），也不谎记 executed。
- 资金面：`orders.db` 自启后新增 **0** 笔；equity 129.44–129.66（两笔空单盯市漂移，无成交）。
- #167 实盘指纹（带 Bearer 的 `/api/dashboard/risk`）：`volatility_annual 2.1473`、`volatility_basis=flow_adjusted_daily_close`、`volatility_samples=21`、`volatility_daily=0.112358`、`var_capped=False`、`var_95 23.89 / var_99 33.78 / cvar_95 29.96`（比值 29.96/23.89=1.254）；`/api/dashboard/historical` 同批请求波动率 **2.1473 ＝ 2.1473**，两个面板终于同源。年化从 308266.80% 降到 214.73%。
- #164 的排空日志本轮不出现属预期（生产零构造 + 默认关自动排空），其证明面是 11 条单测与审计面（`session_drain` 进 `ACCOUNT_RISK_STRATEGIES`），不冒充"实盘已观察"。

### 50.7 本轮新登记（只登记，不在本轮改）

**#172（P1）看板独立进程把反极性 margin_ratio 写进主进程的资金账本列。** 写点定位到行：`_maybe_persist_snapshot`（`dashboard/engine.py:1963-1989`）把 `snapshot.margin_ratio` 直接 INSERT 进 `account_history.margin_rate`，节流 300s，且不检查本进程有没有 OKX client。**极性冲突可算术闭合**：主进程 `account_manager.py:215` / `okx_client.py:3556` 定义 `margin_rate = used/equity`（越高越危险），看板 `engine.py:459/2018` 定义 `margin_ratio = (equity−used)/equity`（字段注释 line 62 自陈"越高越安全"）——同一行 22:31:20.078164：1 − 30.902/129.441 = **0.76126** 落盘为 0.7613，而主进程同期 11 行全在 0.2307–0.2333。**最坏一次可把 24% 使用率读成 76%。**今日 4048 行里 281 行 `margin_rate>0.5` 且严格 300s 等间隔（0.7616/0.7967/0.8243/0.8443/0.8811），与主进程的 0.199–0.234 互相矛盾却混在同一张表。**重启后 5 秒复现：22:31:20.078164 一行 margin_rate=0.7613、total_equity=129.44、used_margin=30.90**，同期主进程 11 行全在 0.2307–0.2333；T+301s 的 22:36:21.720065（0.7604）二次命中，节拍吻合。消费面已逐条核查以限定危害：**`risk/_adaptive_health_monitor.py:117-126`（0.85 warning／0.95 critical 保证金使用率告警）读的是 `okx_client._parse_account_info` 的实时账户对象、不读该列 ⇒ 未被污染，今日没有因反极性而误报或漏报的强平告警**；`scripts/daily_check.py:141-148` 用 `ORDER BY timestamp DESC LIMIT 1` 读该列打印"保证金率"，会随"谁最后写"间歇显示反值。所以现网是**账本污染＋报表口径风险，尚非执行路径故障**——但任何新增消费者都会静默继承这个歧义。另需披露：我本轮的只读探针也经这条路径写过一行（22:17:13.401961，margin_rate 0.7616），该行刻意保留作为证据、未回滚——探针只是触发者，路径本身在生产。修复是写路径变更（只在来源可信时落盘 / 独立进程关闭 persist + 启动可见性断言 / 统一极性为 used÷equity 并落盘带来源标记列），须自带门禁与决策。

**#173（P1）集中度综合分把同一笔名义在 symbol 与 strategy 两项重复计入。** 一笔 XRP 仓位最多能把综合分推到 1.0×(0.6+0.4)；且 `strategy_ratio` 在"名义 ≥ 权益"时恒封顶 1.0，于是综合分带 0.4 的常量地板，配置的 0.3/0.5/0.7 实际退化为"单币名义 ≥ 权益的 0% / 17% / 50%"——阈值不再表示它声称的意思。第 32/33 轮（#145/#153/#154）只改了分母，没处理两项重叠。叠加"单策略账户结构性吃满 strategy 项"，冻结成为默认态而非例外态；且发射后无法自愈（203 次/日 `skipped:cooldown`，后续 `skipped:hourly_limit`），而 CRITICAL 告警"无投递通道"（#148 实盘后果）。要求：改前先出只读试算（按候选公式重放过去 7 日账本，给各档触发时长占比），阈值属安全语义，须签字后才上膛。

### 50.8 决策项（须您定，本轮不动）

1. **KillSwitch 现处上膛态**：新开仓全禁、平仓照常，`⛔ RiskGate BLOCKED | layer=L0_kill_switch` 每个信号一条。解除＝恢复交易，等您下令。
2. **#166-c 与本簿的死锁**：重启后 `黑名单强制平仓 已跳过 ARB/ETH/XRP`（`_risk_gate_sync.py:208` 在匹配前就 continue），加上 `reduce_position` 刻意解除——**当前 3/3 持仓没有任何自动减仓路径**，账户级风险只能靠人。这正是 #166-c 三选一的实盘注脚。
3. **#173 阈值重标**、**#172 写路径修复**：均涉安全语义/资金账本，出方案待批。

### 50.9 判定

**通过，第 36 轮闭环。** #164 与 #167 已提交（`006d668` / `1ab19c0`）并在 22:31:10 重启后确认加载（start.py 回显 `Git 提交: 1ab19c0`）；#167 的修复在生产端点上可证伪地成立（basis/samples/daily/capped 四个键只可能来自新构建，两面板波动率一致 2.1473）；#164 的收敛由 11 条改前红单测与审计面覆盖，生产无观察面已如实说明。轮内实盘首次真发射经逐位复算判定为**真阳性**，冻结保持不动，归因与两个新缺陷（#172/#173）已入台账。回归 6229/0，三门禁全绿，备份与账本轮转齐备。

资金安全面仍是**纯收敛**：本轮没有新增任何下单能力，#164 反而把最后一条未走正门的排空链纳入归属判定与提交出口复核。遗留：#166-c / #173 / #172 待您定；#163 新增实盘证据（账本 schema 无 `details`，0.9457 只能靠外部复算自证）；剩余授权队列继续推进：#161、#162、#129 正解A、#155、#158、#62、#59、#132、#140、#130、#139、#104、live_owned。
