# 日报 2026-11-28

> 口径：本文件只写**实测**与**源码正证**；「0 样本」一律记「无样本」，不记「通过」。
> 取证三陷阱沿用：`order_attempts.ts` 是 ISO 文本（T 分隔）／`orders.db.create_time` 是数值历元／
> `logs/trading_<日>.log` 零点被 zip（跨零点须同时读 zip 尾＋新日文件）。
> `lag` 是「距上次 tick 的整个间隔」且 dump 有节流 ⇒ 归因是抽样，秒数不得读成「省下来的钱」。

## 一、r105 装载（08:54:02 → 08:54:58，每步 rc=0）

被装载件＝`fd5445d`（代码）／`dc76596`（docs，HEAD）；背书＝**7872 passed／0 failed／900.11 s**
（`docs/ops/_regression_20261127_193102.txt`）；红证＝**18 failed／67 passed**（run3，2 条结构性红单列）。
运营者授权＝AskUserQuestion「现在装载（推荐）」，范围＝backup→stop→ledger-rotate→start＋30 min 观察窗。
原件＝`docs/ops/_r105_load_and_window.txt`。

| 步 | 命令 | 实测 |
|---|---|---|
| 1 | `scripts/ops/backup_state.py --label pre_restart_r105` | trading.db 93,945,856 B integrity=ok／orders.db integrity=ok／json 51 件 → `backup/pre_restart_r105_20261128_085402`；**VERIFY OK** |
| 2 | 临杀前只读重读 `stack_pids_to_kill()` | `[64964, 71964, 82856, 84076, 86640, 92320]`，逐个 psutil 核命令行＝dashboard_api×2／watchdog×2／main.py×2，**无 pytest／探针混入** |
| 3 | `stop.py` | **[0/4] 在途单普查 0 笔（干净）**；6 进程全部退出；端口 8080 释放；落 `data/stop_inflight.json`（at=08:54:17，inflight_count=0，residue_count=0） |
| 4 | `scripts/ops/rotate_contaminated_ledgers.py` | `SUMMARY: ok rotated=2 skipped=0` → `data/archive/ledger_pre_rotate_20261128_085432` |
| 5 | `start.py` | `Git 提交: dc76596`／总耗时 13 秒／引擎 PID 93796（stub 侧）／Dashboard 可访问 |

**装载正证（四把尺，全部独立）**

1. lineage：`git merge-base --is-ancestor fd5445d dc76596` rc=0；`data/boot_fingerprint.json`
   commit=`dc76596`／pid=58380／recorded_at=`2026-11-28T08:54:45`／`tree_clean=True`／`dirty_py=[]`；
   `stop_inflight_count=None` ＝ **PASS 语义**（test_09 钉的），不是缺失。
2. 行为：08:54:54.165 `orchestration.scheduler._boot_equity:apply_boot_equity:27`
   `Updated trading.total_capital to actual USDT equity: 181.89 USDT`
   ——**该模块改前不存在**，且赋值早于首条策略 RUNNING（08:55:10.819）⇒ #471 顺序即资金基准的口径守住。
3. 行号（三处位移与 diff 逐行对得上）：

   | 判词 | 改前 `fd5445d~1` | HEAD | 盘上印 |
   |---|---|---|---|
   | #465 `Audit chain persisted to disk` | :1089 | :1091 | **:1091** |
   | #468 `VACUUM completed` | :1178 | :1177 | **:1177** |
   | #466 `initialized -> PREPARED` | :682 | :693 | **:693** |
   | #466 `started -> RUNNING` | :730 | :743 | **:743** |

   （#468 `starting VACUUM` 两侧同 :1165＝无鉴别力，不单独当正证；#464 无样本，不伪造行号正证。）
4. 节拍：#465 循环 08:55:19.615 起（interval=300 s）→ 首次落盘 09:00:20.153＝**300.538 s**，节拍未动。

## 二、装载前 overnight 基线（r104 盘上 19:30 → 次日 08:54:45，约 13.4 h）

取数＝`logs/trading_2026-11-27.log.zip` 尾（19:30 后 50,793 条）＋`logs/trading_2026-11-28.log`（124,343 条）。

| 量 | 值 | 解读 |
|---|---|---|
| `Event loop blocked` | **5** | 带帧 4 条全部落在 `core/okx_client.py:1245/1247 _make_request`（#415 同族余部，未修） |
| gate CLOSED／OPENED | 47／43 | #431 仍在（放宽须签字） |
| `patrol I/O timed out` | 19 | 同上 |
| `database is locked` | **0** | #468 卸载后不得 >0 的判据，改前基线也是 0 |
| `starting VACUUM` | 0 | `_last_vacuum_time` 进程内初值 ⇒ 只在 boot+45 s 付一次 |
| `Audit chain persisted to disk` | 161 | 13.4 h×3600/300≈161，节拍吻合 |
| `[SIZING-NO-ACCOUNT]` | 0 | 改前该串不存在，0 是应然 |

**由基线得出的诚实边界（装载前就写进判据解读，不事后放宽）**：本批五站点里 #471／#468／#466 是
**boot 窗**站点，30 min 窗能直接判；#464（账户取不到才走）与 #465（300 s 节拍）不是 boot 站点——
全夜 5 条 stall 无一落在它们身上，故「窗内 0 命中」对这两项只等于**无样本**。

**overnight 真实成交**：4 笔止盈平掉 XRP-USDT-SWAP grid short，本地 open 仓归 0。

| 时刻 | 方向/量 | 价 | 状态 | exchange_order_id | filled_quantity |
|---|---|---|---|---|---|
| 22:28:17 | buy 6.0 | 0.9636 | filled | 4136834944033599489 | 0.06 |
| 22:42:14 | buy 4.5 | 0.9476157419354839 | filled | 4136863647400701953 | 0.05 |
| 22:43:00 | buy 2.0 | 同上 | filled | 4136864460995014657 | **0.0** |
| 22:43:18 | buy 1.0 | 同上 | filled | 4136865219358732290 | 0.01 |
| 22:43:45 | buy 1.0 | 同上 | rejected | — | `reject_reason=duplicate_intent`（保护性去重，应然） |

⇒ **#426／#432 再次现形**：4 笔全有 `exchange_order_id`，`filled_quantity` 却 3 笔明显小于 quantity（含 0.0）。
四笔 `clOrdId` 全带 `okxqt` 前缀（`okxqtprof…`／`okxqtgrid…`）＝引擎自己的单，未碰他方委托。

**overnight 保护动作（方向正确）**：23:03:23 MINOR rapid drawdown 2.38%／1h → 23:03:27 熔断暂停；
23:04:17 MAJOR 2.59%／4h → 23:04:20 第二次熔断＋drawdown_acceleration(minor)；23:05:12 恢复
（`risk_status.json`：pause_time=23:03:27.921375／last_resume_time=23:05:12.608219／is_paused=false）。

**L0 现状（既有登记 #336，不是本轮引入）**：`data/kill_switch_state.json` enabled=true／
enabled_by=`risk_monitor:margin`／arm_class=`unknown`／triggered_at=`2026-11-27T15:05:37`，
reason 自述 `risk_margin value=1.0000 [UNKNOWN: 数据不可达、按上限保守处理，非实测值 / not measured] threshold=0.7000`。
08:54:56.997 `core.kill_switch:_load:153` **restored as ENABLED from disk (fail-closed)** ⇒ 新 boot 正确承接武装态。
后果＝新增开仓全被 L0 拦，故本窗 `[SIZING-NO-ACCOUNT]`／unified sizing 大概率 0 样本，按判据记「无样本」。
**解除武装＝削弱护栏，须运营者签字，本轮不动。**

## 三、新登记 #477：boot 路径上还有两处同步权益取数（未修）

本窗带帧 dump 抓到第一处：08:54:55.526 `lag=2.66s stalls=1 blocked_total=2.7s`，
deepest 业务帧＝`orchestration/scheduler/_config_builder.py:344 in _init_risk_controls`。

| 站点 | 源码 | 下游 | 盘上时间戳 |
|---|---|---|---|
| [a] | `_config_builder.py:344` `self.okx_client.get_account_info()` | :348 `profit_optimizer.update_equity`／:349 `_reanchor_profit_optimizer_if_verified` | 08:54:56.374 `ProfitOptimizer initialized with equity: 181.72` |
| [b] | `_config_builder.py:792` 同句 | :796 `_parse_account_info`／:797 `risk_gate.update_account_status(equity/available_margin/daily_pnl/…)` | 08:54:57.425 `RiskGate equity initialized: 181.72` |

⚠ [b] **只有源码正证**；08:54:57.574 那条 stall 是 `no-frames(throttled)`，不得把 lag 归因给它。
boot 窗三次权益取数＝三个不同快照：08:54:54.165→**181.89**（#471 循环外）／08:54:56.374→181.72／08:54:57.425→181.72。

**为何门禁没抓**：`scripts/blocking_rest_transitive.py` 只走 async→同步 helper→REST；这两个 host 都是**同步**方法，
由 `TradingScheduler.__init__`（同步构造）在 async `main()` 里调用，链路跨同步构造器 ⇒ 报告 8 条路径不含它们
（本窗实测 rc=1／8 条，与改前逐字节相同）。

**修法候选（下一批，须红证＋背书）**
- A（纯卸载，保三次独立快照）：`main.py` 里 `await asyncio.to_thread` 各取一次再注入两个 `_init_*`；
  REST 次数不变（3 次），只把取数时刻提前到构造之前——与 #471 已背书口径同一类。
- B（复用一份快照）：三处共用 `boot_account_info` ⇒ 少 2 次 REST，但 ProfitOptimizer/RiskGate 的权益基准
  由 181.72 变 181.89（含 available_margin/daily_pnl 同源）⇒ **资金面口径变化，须签字**，不得当纯收紧交付。
- ⚠ **方法教训（本轮新得）**：`executor.submit(fn).result(timeout=…)` **不是卸载**——调用线程就是循环线程，
  `future.result()` 照样把循环钉住。`_config_builder.py:293` 的遗留 executor 路径正是这个形状。
  判「是否离开循环」只看**谁在等**，不看活儿在哪个线程干。
- 边界：`{}` 哨兵（预取失败）时保持原路径或同一 fail-open 口径，不得就地重取。

## 四、新登记 #478：待授权队列的「500 条在等」是假积压（纯举证面，未修）

现场：08:55:18.084 ERROR `Alert [deferred_signals_waiting]: 待授权队列有 500 条信号在等（verdict=no_window，最旧 32005.3s）`。
只读普查 `data/deferred_signals.jsonl`（1,588,470 B；push 1277 行／state 777 行）：

- 终态分布：**queued 500／voided_overflow 777／dispatched 0／expired 0／denied 0**
- queued 500 条里**新鲜（≤`DEFAULT_MAX_AGE_S`=120 s）只有 1 条**；中位年龄 19,532.9 s（5.4 h）、最旧 31,872.9 s（8.9 h）

判词出处＝`orchestration/scheduler/_authorization_chain.py:257-261`：message 只印 `pending` 与
`oldest_pending_age_s`；metadata 虽带 `by_state`／`max_age_s`，但标题「500 条信号在等」读起来＝500 条可执行积压，
实际 **499 条早已过新鲜度、永不可能被放行**。两条后果（都是举证面失真，不是资金面）：

1. 运营者看到的积压量级被放大 500 倍 ⇒ 无法据此判断「开窗能放多少」；
2. `expired` 分支自队列建立以来 **0 次被走到**（只在 drain 时判新鲜度，而从未有窗口 ⇒ 从未 drain）
   ⇒ 与 #459「清账分支整条未被走到」同族。

修法候选：A（纯举证）message/metadata 增 `fresh_pending`／`stale_pending`，标题改「N 条在等（其中 M 条仍在新鲜度内）」；
B（纯收紧，可选）周期清扫把过期 queued 标 `expired` 并留行 ⇒ 标题自然诚实且让 `expired` 可达
（这些条目本来就不可能被放行，标 expired 不放松任何护栏，但改状态件语义须单独红证）。
⚠ **不得顺手调大 `max_entries` 或 `max_age_s`**（放宽护栏须签字）。
上游原因＝#336（L0 长期武装）；队列本身的交付轮次＝#389（判据原文 `core/deferred_signal_queue.py:17-25`）。

## 五、新登记 #479 ＋ 对 r105 #465 交付范围的**自我更正**

**更正**：r105 日报 §18 与台账行把 #465 写成「审计链落盘整段离开事件循环」。实测该 helper 全仓共 **3 个调用点**，
本轮只卸载了 1 个：

| # | 位置 | host | 状态 |
|---|---|---|---|
| 1 | `_decision_loops.py:1089` `await asyncio.to_thread(…persist_audit_chain)` | async `_audit_chain_persist_loop`(:1069) | **本轮已修** |
| 2 | `_decision_loops.py:717` `ide.persist_audit_chain()` | async `_decision_engine_loop`(:664)，interval=60 s、`persist_counter>=5` ⇒ 每 300 s | **仍在循环上** |
| 3 | `_scheduler.py:387` `…persist_audit_chain()` | async `shutdown`(:363) | **仍在循环上**，且属停栈死站点（见 #480） |

定义点＝`decision/intelligent_decision_engine.py:1320`。正确表述应为
「#465 卸载了 :1088 这一处；:717 同族未修，:387 属停栈死站点」。此前登记的余部只写了
`utils/atomic_writer.py:32`，**漏了 :717**，本窗补登。

[2] 的**可达性正证**（不是无样本）：08:55:19.613 `_decision_engine_loop:676 DecisionEngine loop started (interval=60s)`
⇒ 09:00:19 前后应已执行第 5 次循环的 :717；`ide` 非 None（[1] 同期落盘成功）；
`data/decision_audit_chain.json` mtime=09:00、**5,485,221 B（5.5 MB）**、`Audit chain persist error` 0 条。
⚠ :717 成功时**没有任何日志行**（只有 except 分支的 debug）⇒ 无法从日志面数它执行了几次；
这本身是举证面缺口，修它时应顺手补一条与 :1091 同形的 debug（纯举证）。

修法候选：:717 改 `await asyncio.to_thread(ide.persist_audit_chain)`（与 #465 同形，纯卸载）；
:387 待 #480 定性后再决定。不动 interval／不动阈值。

## 六、新登记 #480：`stop.py` 的「优雅关闭」在 Windows 上不是信号（未修）

源码＝`stop.py:113-117`：

```
# 先用 Stop-Process（无 -Force），相当于发送关闭信号   ← 这句注释与事实不符
kill_script = ";".join(f"Stop-Process -Id {pid} -ErrorAction SilentlyContinue" …)
```

Windows 上 `Stop-Process`（含无 `-Force`）走 `TerminateProcess`，**不给 Python 投递 SIGTERM/SIGINT**；
`main.py:321-326` 装的 SIGINT/SIGTERM/SIGBREAK 处理器因此永远不被 `stop.py` 触发。被跳过的整条链：

```
main.py:173 "Received termination signal…" → :174 _shutdown_event.set()
  → :408 await _shutdown_event.wait() → :411 await shutdown(scheduler)
  → :252 "Starting graceful shutdown..." → :254 await scheduler.shutdown() → :262 "Graceful shutdown complete"
  → _scheduler.py:363 async shutdown → :380 RiskGate executor shutdown／:387 审计链落盘／:395 ML 模型注册表 persist
```

**实测（两天日志里全 0，11-27 含多次停栈 ⇒ 结构性从未走到，不是单次偶发）**

| 标记 | 11-27 全天 | 11-28 |
|---|---|---|
| `Received termination signal` | 0 | 0 |
| `Starting graceful shutdown` | 0 | 0 |
| `Graceful shutdown complete` | 0 | 0 |
| `IntelligentDecisionEngine audit chain persisted` | 0 | 0 |
| `RiskGate executor shutdown` | 0 | 0 |

本轮停栈现场对照：`stop.py` 08:54:15 发通知 → 引擎最后一条业务日志 **08:54:18.239**
（grid ETH-USDT-SWAP sell signal rejected，正常交易行）→ **无任何关闭序列行**。

后果（方向＝持久化/资源面，不是护栏放宽）：停栈时审计链不落盘（丢失窗口 ≤300 s，靠周期落盘兜着）；
ML 模型注册表停栈不 persist；RiskGate 线程池不 shutdown；`main.py:248` 心跳收尾不写。
⇒ **[0/4] 在途单普查是停栈唯一真实保护**，本轮实测 0 笔并落 `data/stop_inflight.json`。

修法候选（须红证＋背书；纯收紧）：
- A（推荐）`stop.py` 先写 `data/stop_requested.json`（带 ts/pid），`main.py` 既有循环每 tick 检查并
  `set(_shutdown_event)` ⇒ 走真正的 graceful 链；`stop.py` 等完成标记或超时后才退回 `Stop-Process`。
  新增状态件须评估 conftest 守卫口径。
- B `ctypes GenerateConsoleCtrlEvent` 投递 CTRL_BREAK（需共享控制台，跨 stub/worker 两层脆弱）。
- C 只补举证：把那句注释改成事实，并在日报写明「停栈＝硬终止，收尾靠周期落盘」。
- ⚠ 不得用更强杀法「解决」，也不得因此跳过在途普查。

## 七、r105 装载后 30 min 观察窗（08:54:45 → 09:24:45）：§18.6 判据逐条判定

判据在装载前已声明（`daily_report_2026-11-27.md` §18.6），**未事后改尺**。探针原样输出见
`docs/ops/_r105_load_and_window.txt` §四／四-c；窗内日志 5,910 条，boot 后 120 s 内 1,473 条。

| # | 判据 | 实测 | 判定 |
|---|---|---|---|
| 1 | 权益赋值串恰 1 条且早于 RUNNING（0 条＝判红） | 1 条 08:54:54.165 ＜ 首条 RUNNING 08:55:10.819 | **通过** |
| 2 | 两站点从带帧 dump 消失 | 8 个已修站点命中全 0；但带帧 dump 仅 **1／3**（节流），那 1 条落在 #477 | **弱正证**（不单独记通过） |
| 3 | boot 窗 stall ＜4（基线 4） | **3**（08:54:55／57／59，blocked_total 6.8 s） | **通过，但收缩不全记本批**（3 条正压在 #477 上） |
| 4 | VACUUM 配对仍在且 `database is locked`＝0（＞0 判红） | 1.405 s 配对、89.6→89.2 MB（freed 352 KB）；locked **0** | **通过** |
| 5 | `[SIZING-NO-ACCOUNT]` ≈ 取数失败数 | 窄尺 **0**／宽尺 **2**（adaptive_controller）／margin 预检 **0** | **无样本** |
| 6 | 六策略 6/6 RUNNING 且旧串 0 | 6/6 于 08:56:42.939＝boot 后 **118 s**（r104＝124 s）；旧串 **0** | **通过** |
| 7 | 审计链仍每 300 s | **5** 条（09:00:20.153 起，间隔 300.538 s；第 6 条落窗外） | **通过** |
| 8 | 未动阈值／超时／节拍 | patrol timeout=**20.0s**／stress 词表 excellent=1.0／interval 300 s、60 s 均未动 | **通过** |

**合计：6 通过／1 弱正证／1 无样本，无一条判红。**

### 7.1 尺子自身出过一次错（留痕，方法教训）

首跑（09:25:10）宽尺 needle 写的是 `get account info`，而日志原文是 `Error getting account info`
⇒ 子串不匹配、宽尺印 **0＝假 0**，与窄尺 0 一起会被误读成「双 0＝无样本」。实际客户端层取数错误窗内 **2** 条
（08:57:51.532 ×2，调用方 `risk.adaptive_controller`，紧随 `[ALERT-CRITICAL] account_unreachable`）。
已改 needle 为 `Error getting account info` 并于 09:25:41 重跑同一窗（记录数 5,910 不变）。
**教训：「双 0」判据必须先验尺子能命中正样本**，否则两个 0 可能一个是真无样本、一个是尺子坏了。
首跑输出保留在原件 §四，不删（假 0 本身是证据）。

另：本节初次落盘时用 bash 双引号串传正文，正文里的反引号被 shell 当命令替换吃掉（多处判词变空）。
已截断重写，改用编辑工具落盘；`git status` 复核只有预期的三个 docs 件变动，无附带损伤。
**教训（Windows/Git-Bash 陷阱第 N 次）：含反引号的正文一律走编辑工具，不走 shell 字符串。**

### 7.2 明确未记通过的

- **尺二** `[STRESS-OPEN-BLOCK]`／`[STRESS-OPEN-RELEASE]`／`stress_gate_open_block` 本窗仍 **0 样本**
  ⇒ r104「尺二未记通过」状态延续；不人为造样本（造即改阈值）。
- **#464** 全批 0 样本（判据 5）；**#465** 的 `:717` 同族未修（#479）⇒「审计链落盘离开循环」只对 `:1088` 成立。
- **#399** 驱动源消失：overnight 4 笔止盈平掉现货仓 ⇒ 本窗 open 仓 0、`conditional_orders` 0/0/0、
  `Spot ghost kept open by cash balance` **0**＝无样本，不得记成「又验一次」。

### 7.3 资金面（本窗无动作可判）

`data/orders.db` 窗内**空**（0 新单）；`order_attempts` 82 条＝L0_kill_switch 51／range_bound 20／
trend_bullish 10／execution_gate `patrol_api_failed` 1。`[FUNNEL]` 19 条全 reject，gate 全＝`risk_gate`、
reason 全＝`risk_gate_blocked:L0_kill_switch`（scalping 12／spot_grid 4／grid 3）
⇒ **sizing 出得了尺寸，下游 L0 全拦**（#336 既有武装态，本轮未动）。本地 open 仓 0；权益 181.89 USDT；
skew **14,575 ms**（r104 窗 14,285）仍超 tolerance 10,000 ⇒ 运营者提权项未动。

### 7.4 #475-b 精化（本窗新证据，未修）

Unified sizing rejected **47**／OK **4**：47 条拒绝**全是 -SWAP 腿**（SUI-USDT-SWAP 33／XRP-USDT-SWAP 14），
判词一律 `below_min_notional: 0.0000 < 5.00`；4 条 OK **全是现货腿**（SUI-USDT／ETH-USDT／ARB-USDT ×2，
`spot_grid`，boost=1.00，notional=**10.00**，margin 3.33／2.00）。
⇒ r104「那 1,160 条不能读成钱不够」得到更强证据：**零名义是 swap 腿专属，同窗现货腿正常出 10.00**。
根因仍不可判，因为判词不带 allocation/price/balance——这正是 #475 要修的举证面。

### 7.5 巡检关闸（#431 未修，不得记本批功劳）

窗内 CLOSED 3／OPENED 4／`patrol I/O timed out` 1（timeout=20.0s）／`patrol_api_failed` 4。
三次关闸：09:02:36.463→09:02:52.292＝15.829 s；09:09:46.639→09:09:56.697＝10.058 s；
09:20:54.584→09:21:07.089＝12.505 s ⇒ 合计 **38.392 s＝30 min 的 2.13%**。
对照历史 8 h 窗 11.6%（#431 登记值）、overnight 13.4 h 窗 CLOSED 47／timeout 19。
本窗密度低是**背景波动**（r96 教训：写窗内密度 vs 背景密度，不写「某窗 0 次」式单样本断言）；
#431 本体未修，放宽超时/节拍仍须签字。

### 7.6 收口结论

r105 **已装载**（boot `dc76596`／08:54:45／pid 58380）。本批真实收益面＝**boot 窗**
（#471 取数离开循环＋赋值顺序守住、#468 VACUUM 离开循环、#466 只读预取），
**不是**全窗停摆秒数——全窗 3 条 stall 全在 boot 后 15 s 内，归因指向未修的 #477。
新登记 **#477／#478／#479／#480**，并对 r105 #465 交付范围做了一处自我更正（3 个调用点只修 1 个）。

**队列（r105 装载后）**：**#477＋#479（纯卸载，可一批背书）** ＞ #474／#475（含 -b）／#476／#478（举证面批）
＞ #480（停栈链，须红证＋运营者知情）＞ #424 ＞ #426＋#432 ＞ **#399** ＞ #421 ＞ #405 本体／#406／#410／#427
＞ #398 ＞ #419 ＞ #453＋#454（签字）＞ #460／#459 余部 ＞ #455 ＞ #434 ＞ #442
＞ #468 余部＋#465 同族（`atomic_writer.py:32`）＞ #472／#473（先串行化）＞ #446／#463 ＞ #469／#470-b
＞ #470 本体（签字）＞ ⑧ 运营者：#448（真投递仍 0）、w32tm 提权→`refresh_measured_skew(proxy="http://127.0.0.1:7897")`、
#336 L0 解除（须签字）、注资后风险面另开一轮。

---

## 八、第 106 轮（r106）：装配期权益取数与审计链落盘离开循环（#477／#479），并先给落盘加锁（新登记 #481）

方向＝**纯卸载＋纯收紧**。未动任何阈值／超时／节拍／评级词表／min_notional／资金基准共享方式。
代码件 **`f1d8b9b`**，改前举证与红证原件 **`ca0e6d7`**。

### 8.1 改了什么（6 个生产文件）

| 缺陷 | 站点 | 修法 |
|---|---|---|
| #477 | `_config_builder.py:344`（ProfitOptimizer）／`:792`（RiskGate） | `main()` 循环外预取**三份独立快照**后注入；两处装配方法统一走新 helper `resolve_boot_account_info` |
| #479 | `_decision_loops.py:717`（每 300 s 写 5.5 MB） | `await asyncio.to_thread(ide.persist_audit_chain)` ＋补一条成功 debug（填「成功无日志」缺口） |
| #481 | `intelligent_decision_engine.py` `persist_audit_chain` | `threading.Lock` 串行化「快照＋写入」整段 |

`_boot_equity.py` 新增 `resolve_boot_account_info(injected, okx_client, site)`：三态刻意分开——
非空 dict 直接用；`None`（未注入）走原 `okx_client.get_account_info()`；`{}`（预取过但失败）
**不就地重取**＋新告警 `[BOOT-EQUITY-NO-ACCOUNT]`。装配方法自身**零** `get_account_info` 调用点
（AST 用例按「零处」钉，比「只许在 else 支」更紧）。

### 8.2 #481 是本轮新登记，而且是 #479 的**前置**

`persist_audit_chain` / `_write_audit_json` 原先**无锁**，而 r105 的 #465 卸载已经造出
「循环线程（`:717`）＋ worker 线程（`:1089`）」两个写者。若本轮只卸载 `:717`，
两个写者就变成**真并行** ⇒ 那是在扩大一个已存在的危害。

离线竞态复现（`docs/ops/_r106_persist_race_probe.py.txt`，`threading.Barrier(2)`）：
两份快照**完全相同**时 **0/12** 损坏；差 **1 条**时 **8/12**；差 **40 条**时 **6/12**。
⇒ **一条通用教训**：并发写探针用**相同 payload** 是**假安全**——两个写者必须读到**分歧快照**，
否则交错根本看不见。（探针第一版就踩了这个坑，0/12 差点被读成「无危害」。）

同时必须说清：该危害当前**已武装但休眠**——审计链自 2026-11-27T15:23:13 起静止在 **3,687 条**
（L0 自 15:05:37 武装，#336），今日 115 次＋overnight 161 次落盘全成功、文件可 `json.load`。
**「0 损坏」不等于「竞态已消除」**，只等于「触发数据静止」。

### 8.3 红证与门禁

红证（worktree `_r106red`，detached HEAD `81035d3`，两份测试逐字节拷入 md5 双向核过，生产树全程未动）：
**14 failed / 72 passed in 5.90 s，rc=1** ⇒ `docs/ops/_r106_red_run2.txt`。
分类：**3 条结构性红**（`ImportError: resolve_boot_account_info`，只证明接口是新的，不算行为红证）
＋**11 条行为／AST 红**（预取实测 1 次应 3／`TradingScheduler` 与两个 `_init_*` 参数表缺项／
`:717` 仍坐循环／成功无 debug／无 `with` 锁／`__init__` 未建锁／**并发计数锁 enters=0 应 2**／常驻站点表新行）。
四条「不许变」边界钉子用例**改前即通过** ⇒ 它们钉的是边界，不是本轮功劳。
⚠ 自纠：首轮红证用的是旧版 AST 用例，实现时改成更紧的「统一 resolver」设计后**以最终提交件重跑**，run1 已删。

实现后：新测试＋常驻站点表 **86 passed in 6.77 s**；相关存量面 **124 passed / 7414 deselected**。
门禁：`blocking_rest_guard` **PASS 存量 8（基线 8）敏感方法 40**／`dependency_guard` **反向边 0**／
`init_residue_guard` **违规 0**／`order_mutation_audit` **有结论 62 / 待处置 0**／
`blocking_rest_transitive`（report-only）**仍 8 条、逐条同路径** ⇒ 侧面印证 #477 那两处
**门禁本来就看不见**（跨同步构造器），本轮靠 AST 用例补上。
`complexity_freeze` 先 FAIL（净增 **+41 LOC**，257164→257205，6 文件各自膨胀），
按门禁自述路径 `--update` **显式刷新**后 PASS（521 文件 / 257205 LOC）。

### 8.4 对 r105 装载窗结论的**自我更正**，并新登记 #482

§7.6 写「全窗 3 条 stall……归因指向未修的 #477」——逐行排时间线后**这句高估了**：

| stall | 时刻 | lag | 阻塞窗 | 归因 |
|---|---|---|---|---|
| #1 | 08:54:55.526 | 2.66 s | :52.87–:55.53 | **#477 站点 [a]，帧证成立**（`_config_builder.py:344 → get_account_info → ssl do_handshake`） |
| #2 | 08:54:57.574 | 2.08 s | :55.49–:57.57 | **时间线相容，无帧证**（窗内走完 [a] 落值 :56.374 → [b] 落值 :57.425） |
| #3 | 08:54:59.628 | 2.05 s | :57.58–:59.63 | **不是 #477**（两处取数 :57.425 已全部落值）；窗内是审计链 load ＋ ML/RL 模型 ＋ Dashboard 构造 |

⇒ **#477 可收缩的上限 ≈ 2 条 / 4.7 s，不是 3 条 / 6.8 s**。#2/#3 **无 dump**（节流）⇒ 归因只到时间线级。

**#482（新登记，未修）**：boot 循环上仍有约 2 s 同步文件／模型加载——
`_config_builder.py:978 load_audit_chain()` 读 `data/decision_audit_chain.json`
（实测 **5,485,221 B ＝ 5.23 MiB** / 3687 条）约 **147 ms**，其后 ML/RL/dashboard 吃掉其余。
与 #479 是同一份文件的两端（写 0.25 s / 读 0.147 s），但 boot 只发生一次 ⇒ 优先级低于 #479；
卸载时**必须仍在 IDE 交付给 SignalProcessor 之前完成**（顺序即审计链完整性）。

**尺子自纠（同族第三次）**：新探针 `_r106_window_probe.py.txt` 第一版把 #477 装配帧报成 **0 起＝假 0**，
因为 dump 里**第一个线程段是 heartbeat**，「取前 3 个非 loop_lag 帧」拿到的是 `_heartbeat_writer → wait`。
修法＝先定位 `--- thread MainThread` 再取段内帧；修后同一份日志立刻报出 1 起。
**「0 样本」必须先证明尺子能命中正样本。**

### 8.5 不许越界的那一半（本轮明确不动）

- **三份快照不得共享**（共享＝改资金基准，须签字）——已用 AST 用例钉死「三个注入必须是三个不同变量」。
- **赋值顺序不动**：`total_capital` → ProfitOptimizer → RiskGate，AST 用例按行号先后钉。
- **诚实的时序位移**：[a]/[b] 采样时刻前移约 **2–3 s**（卸载的必然代价，不是尺子变化）。
- **失败方向是保护性的**：`{}` 时跳过权益同步 ⇒ 权益留 0 ⇒「首次下单被误拦」，**不是放宽**。
- 其余三个入口 `live/runner.py:318`／`scripts/main.py:220`／`scripts/run_live.py:96` 实测只传 `config`
  ⇒ 走 resolver 原路径，行为逐字不变。
- **锁只盖写者不盖读者**：`load_audit_chain` 全仓一个调用点（装配期 :978，实测 08:54:57.622 完成），
  两个 persist 循环 08:55:19.61x 才启动 ⇒ boot 读与运行时写天然不重叠。用普通 `Lock`（无嵌套取锁）。
- `check_prelaunch_gate` 本体（守卫「故意留循环」）、`_scheduler.py:387`（停栈死站点，待 #480）均未动。

### 8.6 背书与完整性三件套

**7890 passed / 0 failed / 899.20 s（0:14:59）** ⇒ 原件 `docs/ops/_regression_20261128_094810.txt`。
增量对账：**7890 − 7872 ＝ 18 ＝ 17 条新用例（`test_r106_boot_equity_and_persist_lock.py`）
＋ 1 条常驻站点表新行（r97 文件 68→69）**，逐条对得上。

三件套（ BelowNormal 起跑，代码先提交 `f1d8b9b`／`ca0e6d7` 后才 stamp）：
1. `py_mutation_guard check --marker docs/ops/_regression_20261128_094810.txt.mutation-marker`
   ⇒ **CLEAN，rc=0**（起点 2026-11-28T09:48:10，commit=`ca0e6d7`）。
2. 自跑 `git ls-files '*.py'` 反查 mtime ⇒ **1199 件跟踪 `.py`，晚于 STAMP 者 0**
   （1198→1199 ＝ 本轮新增测试文件）。
3. `git diff ca0e6d7..HEAD` ⇒ 空（背书期间只改 docs，未提交任何代码）。

⇒ 被测树与 marker 逐字节相同。**本轮尚未装载**——实盘仍在 r105（pid 58380），
装载须运营者确认（活体重启）。

---

## 九、r106 装载与 30 min 观察窗（11:27:27 → 11:57:27）：四条预声明判据逐条判定

原件＝`docs/ops/_r106_load_and_window.txt`（§一–§五）、`docs/ops/_r106_window_run1.txt`（rc=0）；
尺子＝`docs/ops/_r106_window_probe.py.txt` 头部四条，**装载前写死、装载后未改**。
运营者授权＝「现在装载（推荐）」。

### 9.1 装载链（每步 rc=0）

`scripts/ops/backup_state.py --label pre_restart_r106`（trading.db 93,921,280 → 93,954,048 B
integrity=ok／orders.db 13,851／json 51 件／**VERIFY OK**）→ 临杀前只读重读
`stack_pids_to_kill()`＝**[2332, 16532, 58380, 93796]** 逐个 psutil 核命令行（无 pytest／探针混入）
→ `stop.py`（**[0/4] 在途普查 0 笔**）→ `rotate_contaminated_ledgers.py`（rotated=**2**）
→ `start.py`（**`Git 提交: 31122b5`**／23 s）。boot **11:27:27.156**，worker pid **47928**
（`start.py` 回显的 73676 是 venv stub，按它筛日志会得假 0）。

**正证**：lineage `git merge-base --is-ancestor f1d8b9b 31122b5` 与 `ca0e6d7 → 31122b5` 均 rc=0；
`data/boot_fingerprint.json` tree_clean=True／dirty_py=[]／stop_inflight_count=None（PASS 语义）。

### 9.2 四条判据

| 判据 | 判定 | 实测 |
|---|---|---|
| [1] #477 装配帧消失 | **PASS**（尺子已证能命中正样本） | 装配帧命中 **1 起＝08:54:55（装载前的 r105 正样本）**，装载后 **0 起**；今日 7 起停摆＝前 5／后 2，后 2 全在 boot 窗内 |
| [2] 三条 boot 权益 | **PASS** | 11:27:31 total_capital **181.91**／11:27:32 ProfitOptimizer **181.72**／11:27:35 RiskGate **181.72**；`[BOOT-EQUITY-NO-ACCOUNT]` **0 ⇒ `{}` 分支无样本** |
| [3] #479 落盘卸载 | **PASS** | 新 debug **6 条**（窗内 5，第 6 条 11:58:02 在窗外 35 s）；n=6 间隔 min **300**／中位 **300**／max **301 s**；停摆栈内 persist 帧 **0** |
| [4] #481 落盘锁 | **无损坏＋链已活化；交错仍 0 样本** | `json.load` OK／entries **3687→3690（+3）**／`Failed to persist audit chain` **0** |

**[4] 必须写清的那一半**：改前危害「已武装但休眠」（链自 11-27T15:23:13 静止 3687 条）；
本窗链**真的长了**（新增 3 条全 SUI-USDT：11:28:49.469627／11:34:53.236187／11:47:06.219235）。
但危害需要「新条目落在两个写者的快照→写入之间」——实测 6 对写者间隔
**0.655／0.537／0.898／1.080／1.314／1.509 s**，**3 条新条目全部落在对外的 5 min 安静段，
0 条落在任一对内**（逐条比对）⇒ **分歧快照交错 0 样本**。
故只记「文件无损坏 ＋ 审计链已活化」，**不得记「竞态已验证消除」**；
锁的正确性由改前红证承担（计数锁 `enters==2`／`max==1` ＋ Barrier 探针差 1 条 8/12、差 40 条 6/12 损坏）。

### 9.3 boot 停摆：诚实记账，不按上限记功劳

r105 **3 起／6.79 s** → r106 **2 起／5.11 s** ＝ 收缩 **1 起／1.68 s**，
**低于 §8.4 更正后的上限（2 起／4.7 s）**。装载后两起按**函数名链**归因：
11:27:33 lag 2.80 s ＝ `_init_analysis_components → prefetch_fee → get_account_trade_fee → _make_request`
⇒ **#483**；11:27:35 lag 2.31 s ＝ `<no-MainThread-section>` ⇒ **无归因**，不压给任何条目。
**#477 让开后，下一个循环上的 boot REST 立刻顶上来**——这是差额的原因。

### 9.4 新登记 #483／#484（#482 见 §8.4）

- **#483**：`_config_builder.py:485 prefetch_fee()` 仍在循环上（调用点唯一，有 `_fee_cache` ＋ 双门，
  失败只 warn）⇒ **方向未判**，不得自称「纯收紧」，修法须先判失败语义。
- **#484（方法论，影响此前所有轮）**：`kernel/loop_lag_monitor.py:62 dump_stacks` 用
  `sys._current_frames()` ＋ `traceback.extract_stack`，后者沿 `f_back` **由内向外逐帧读 `f_lineno`**
  ⇒ **非原子**：目标线程只在最内层阻塞，抓取途中它继续跑，外层帧报到的是**调用返回之后**的行。
  两步受控实验：静止阻塞链三层行号 **全 SAME**（尺子在静止栈上精确）；
  内层睡 0.02 s／外层返回后长阻塞 ⇒ **3/3 次**报出长阻塞行而非调用行（非原子性成立）。
  排除项都做了：源码 vs HEAD 逐字节同、`.pyc` 头全 VALID、**字节码自带行号表正确（485／221／2107）**、
  历史版本从未出现 224、无 assert-rewrite／settrace／legacy pyc／`PYTHONPYCACHEPREFIX`。
  **纪律**：帧归因一律以**函数名链**为准，行号只作辅助且须 `git show` 核对；最深业务帧最可信。
  本轮判据 [1] 用的是函数名 ⇒ 不受影响。

### 9.5 窗内其余对照（非判据）

**6/6 策略 RUNNING**，全部在 boot 后 **112.7 s** 内（11:27:47.744 donchian_breakout／:47.749 ema_trend／
:56.533 spot_grid／11:29:17.815 grid／:19.853 scalping／:19.858 trend）；
「压力测试门禁未通过」**0**、`[STRESS-OPEN-BLOCK]` **0**（#467 无样本）、`database is locked` **0**、
`[SIZING-NO-ACCOUNT]` **0**（无样本）、VACUUM **2**。

> **自我更正（12:0x，r107 开工时发现）**：本节初版写的「L0 #336 仍武装 ⇒ 窗内 0 新单、open 仓 0、
> conditional 0/0/0」**三条都不成立**——沿用了 r105 窗的盘上状态。实测：运营者在 dashboard 上
> **11:26:37.702 解除 L0**（`applied:proof_verified`，比 boot 早 49.5 s；今日 `kill_switch_toggle`
> 仅 2 条且都是解除），窗内本引擎自己下了 **3 笔现货单**（`okxqt` 前缀）：
> **11:28:50 SUI-USDT buy `filled`**（14.9075 @ 0.6708，spot_grid）／11:34:57、11:47:06 各一笔
> `cancelled`；窗内 `[FUNNEL]` **61 条**。审计链 3687→3690 的 3 条新条目与这三笔单**一一对应**
> ⇒ [4] 的「链已活化」是**恢复真实出单**所致（判定不变）。详见
> `docs/ops/_r106_load_and_window.txt` §六。教训：**跨轮沿用上一窗的盘上状态＝假证**。
> 顺带取得活体正样本：那笔 `filled` 的 `filled_quantity=0.0` ⇒ **#426／#432** 首次有实盘样本。

### 9.6 结论与队列

装载成立（lineage ＋ 行为 ＋ 节拍三尺）；三条卸载在生产按预期生效。
**诚实边界四条**：`{}` 分支 0 样本／#481 交错 0 样本／第二起停摆无归因／帧行号非原子（#484）。
**队列（r106 后）**：#474／#475（含 -b）／#476／#478（举证面一批）＞ **#480**（须红证＋运营者知情）＞
**#482** ＞ **#483**（先判方向）＞ **#484** ＞ #424 ＞ #426＋#432 ＞ #399 ＞ #421 ＞
#405 本体／#406／#410／#427 ＞ #398 ＞ #419 ＞ #453＋#454（签字）＞ #460／#459 余部 ＞ #455 ＞ #434 ＞
#442 ＞ #468 余部＋#465 同族 ＞ #472／#473 ＞ #446／#463 ＞ #469／#470-b ＞ #470 本体（签字）＞
⑧ 运营者：#448（真投递仍 0）、w32tm 提权 → `refresh_measured_skew`、#336 L0 解除（签字）、
注资后风险面另开一轮。

> **⚠ 队列更正（12:0x）**：上面 ⑧ 里的「#336 L0 解除（签字）」**已由运营者自行完成**
> （11:26:37.702，`applied:proof_verified`，`by=dashboard:sha256:306ca828`）⇒ 该条目作废。
> 注资后风险面另开一轮仍然有效，且现在**已经可达**（今日已有真实成交）。

---

## 十、第 107 轮（r107）：举证面一批（#474／#475 含 -b／#476／#478）

方向＝**只改「事后能不能回答」**。四处都不动阈值、节拍、超时、闸门判据、资金参数。
生产码 `7b27aac`（先提交代码，后起背书）。原件 `docs/ops/_r107_pre_evidence.txt`。

### 10.1 开工先重读盘上状态（上一轮的教训）

r106 收尾时把 r105 窗的「L0 武装／0 新单」搬进了结论＝伪证（见 §9.5 更正）。本轮先重读：
L0 **已解除**；`orders.db` 今日 `filled 2／cancelled 2／rejected 6`（12:07 时点，含 12:03:03
`SUI-USDT-SWAP sell filled grid`）；`control_audit.jsonl` 今日 **1849** 条、
`strategy_manager/audit.jsonl` 今日 **13** 条。

**epoch vs ISO 陷阱第三次**：探针首版把这两个 jsonl 的时间列当 ISO 筛 ⇒ 两个**假 0**。
`control_audit.ts` 是数值历元；`strategy_manager/audit.jsonl` 用 `event_type`（不是 `action`）。
假零原件 `_r107_pre_evidence_run1.txt` **留痕不删**，真值以 `_r107_pre_evidence_run2.txt` 为准。

### 10.2 #474：开仓封锁在三个持久面都看不见

改前实证：`stress_gate_result.json` 无 `opening_blocks`；`state.json` 顶层四键无
`stress_opening_blocks`；今日 13 条 `prelaunch_allow` 里含 `opening_blocked` 字样 **0** 条。
危害＝封锁表只活在引擎内存，**独立 dashboard 进程新建的 `StrategyManager` 恒空**
⇒ 看板永远显示「无封锁」，运营者据看板判断「可以开仓」时读到假空。
修法三处：状态文件落 `stress_opening_blocks`；prelaunch 审计行带 `opening_blocked=<bool>`；
看板为空时从 `state.json` 读回并标 `opening_blocks_source=persisted:state.json` ＋ `saved_at`。
**诚实边界**：本窗 `[STRESS-OPEN-BLOCK]`／`RELEASE`／`stress gate BLOCKED` 全 **0**
⇒ 只能证明「字段从不落盘」这一结构事实，**不能**读成「封锁生效」。

### 10.3 #475／-b：710 条拒绝只有一种判词，且不带入参

今日 rejected **710**／OK **49**；710 条判词**文本完全相同** `below_min_notional: 0.0000 < 5.00`，
**全是 `-SWAP`**（SUI 283／XRP 211／ETH 161／ARB 55），49 条 OK **全是现货**；
判词里 `allocation`／`price`／`balance` 各 **0** 次。
⇒ 零名义是 **swap 腿专属**，**不能**读成「钱不够」（权益 181.9，现货腿算得出 10.00 名义）。
修法＝拒绝 debug 附 `strategy/dir/px/bal/alloc/boost/notional/qty`（4 行）。
**本轮不判成因、不改配额**（资金面须签字）；OK 分支一字未动，由边界用例钉住。

### 10.4 #476：条件单 `placed_ts` 缺失（活体样本）

`conditional_orders.json`（12:07:38）5 条 active：2 条 SL 有 `placed_ts`，
**3 条 TP 没有** ⇒ `.get(...,0)` 渲染成 **01-01 08:00:00**。7 个建记录站点只有 SL 主路径写了该键。
修法＝TP 主路径／两处 51261 重试／`move_stop` 补 `placed_ts`，`_retry_order` 刷新为本次投递时刻；
交易所认领的单用**交易所自己的 `cTime`**，缺失／非法／在未来 ⇒ **不写该键**（不编造时间）。
**生产侧无 `placed_ts` 消费点** ⇒ 危害目前**只在举证面**，不得记成资金安全级。

### 10.5 #478：「500 条在等授权」是假积压，并新登记 #485

queued **500** 条按 drain 同一把尺（`age > 120 s`）：新鲜 **0**／陈旧 **500**，
年龄中位 **17,042.7 s**；今日 `deferred_signals_waiting` 告警 **362** 条，文案一律
「有 500 条信号在等…L0 仍在阻断开仓」——而此刻 L0 已解除、500 条全是几小时前的死信号。
修法＝`stats()` 增 `fresh_pending`／`stale_pending`（谓词与 `due()` 逐字同源），告警文案分列。
**阈值与 drain 谓词一字未动**（`DEFAULT_MAX_AGE_S=120.0` 由边界用例钉住）。

**新登记 #485（未修）**：`expired` 分支今日走到 **0** 次——定性只发生在 `due()` 里，而 `due()`
只在**窗口有效**时被调用。窗口从未下发 ⇒ 陈旧条目永远占着 500 上限，把后来的信号挤成
`voided_overflow`（今日 **955** 条）。即「过期」依赖一个运营者动作才会发生。
修法候选＝与窗口无关的定期清扫（纯收紧，须红证；本轮不做，避免把举证面批次扩成行为变更）。

### 10.6 红证、门禁与背书

**红证**＝worktree `../_r107red`（HEAD `708dc76`，生产码为改前态），测试逐字节拷入
（md5 双向 SAME `bf03a89abe59b9ea35e091a492e9a6bd`），借生产 `.venv`：
**19 failed／2 passed in 10.63 s，rc=1**（原件 `_r107_red_run1.txt`）。
19 红＝14 行为/AST ＋ 5 结构性 AttributeError；**2 条改前即绿的是边界钉子**
（OK 分支文案不许动／`DEFAULT_MAX_AGE_S==120.0` ＋ drain 谓词原文）——作用是防止本轮偷偷放宽护栏。
生产树全程未动。

**门禁**＝`blocking_rest_guard` PASS 8／40；`dependency_guard` 0 环；`init_residue_guard` 0；
`blocking_rest_transitive` 8 处，与改前 worktree 输出**逐行相同** ⇒ 本轮新增 **0** 条阻塞路径；
`complexity_freeze` 先 FAIL（压紧后仍 **+51 LOC**／6 文件膨胀／2 超长函数增长）
⇒ 按 r106 先例**显式 `--update`** 刷新（257205→257256／521 文件／101 超长函数）后 PASS，
理由＝四处都是既有函数内的判据字段，无新循环、无新闸门、无新线程。
委托改动审计（本轮动了 `conditional_order_manager`）**13 全绿**；相关既有面 **263 全绿**。
新增用例 `tests/unit/test_r107_evidence_face_batch.py` **21** 条（AST 口径，tmp 路径＋空审计，
不写仓库 `data/`）。

**背书**＝**7911 passed／0 failed／845.20 s（0:14:05）**，原件
`docs/ops/_regression_20261128_121803.txt`；增量 **7911 − 7890 ＝ 21 ＝ 本轮新增用例数**（无站点表新行）。
三件套＝guard `check --marker …_121803.txt.mutation-marker` **CLEAN rc=0**
（起点 12:18:04／commit `7b27aac`）＋`git ls-files '*.py'` **1200 件／晚于 STAMP 0**
＋`git diff 7b27aac..HEAD` **空**。

### 10.7 结论与队列

r107 四处举证面修复**已提交、已背书、尚未装载**（实盘仍在 r106 boot `31122b5`／pid 47928）。
装载窗四条判据已在 `docs/ops/_r107_pre_evidence.txt` §8 **装载前写死**，探针
`docs/ops/_r107_window_probe.py.txt` 只读、不写 `data/`。
**队列（r107 后）**：**#480**（停栈链，须红证＋运营者知情）＞ **#482** ＞ **#483**（先判方向）＞
**#484**（dump 原子性）＞ **#485**（队列过期依赖窗口下发）＞ #424 ＞ **#426＋#432（已有实盘正样本）** ＞
**#399** ＞ #421 ＞ #405 本体／#406／#410／#427 ＞ #398 ＞ #419 ＞ #453＋#454（签字）＞
#460／#459 余部 ＞ #455 ＞ #434 ＞ #442 ＞ #468 余部＋#465 同族 ＞ #472／#473 ＞ #446／#463 ＞
#469／#470-b ＞ #470 本体（签字）＞ ⑧ 运营者：#448（真投递仍 0）、w32tm 提权 →

## 十一、装载 r107 与 #486 实盘事故：首份权益预取超时 ⇒ config 种子造出假回撤 71.8% ⇒ 真实平仓；修 fail-closed（已背书，未装载）

### 11.1 装载链（运营者授权「现在装载 r107（推荐）」）

装载前复读 `30bf82a`（17:38 盘上复读件已先行入库）。链每步 rc=0：
backup `pre_restart_r107` → 只读重读 `stack_pids_to_kill()` **逐个核命令行** → `stop.py`
（**[0/4] 在途普查 0 笔**）→ `rotate_contaminated_ledgers.py`（rotate 2）→ `start.py`。
boot `30bf82a`／18:14:31／worker pid **36492**（`tree_clean=True`／`dirty_py=[]`／
`stop_inflight_count=None`＝PASS 语义）；lineage `7b27aac→30bf82a` `merge-base --is-ancestor` rc=0。

### 11.2 #486 事故（18:14:47 → 18:15:20，约 33 秒）

- [a] 三份**独立**权益预取（r106 #477 的装配期改造）中**第 1 份超时**：
  18:14:47.488 `fetch_boot_account_info_blocking` 10 s 超时（**恰 1 次**），资本基准沿用
  config **种子 52.00**（实盘 181.48），日志无 `Updated trading.total_capital`；
  18:15:03.476 `capital_manager Capital updated: 52.00 -> 52.00`（空更新，种子原样留着）。
- [b] **首次真实同步的竞态**：18:15:05.644 GlobalRisk 拿 52.00 与磁盘峰值 **184.54** 相减
  ⇒ TIER 3 **假回撤 71.82%**（同毫秒 AccountManager.start 才刚开始取真实读数）
  → 18:15:20 **市价卖 1.8 张 SUI-USDT-SWAP 成交**（ordId 4139224883182415873）。
  真实权益 181.48／真实回撤 1.74%；SUI 2.8→1.0、ARB 1.8 未动。
- `is_paused=True`（'Max drawdown exceeded'）保护了后续出单，但**暂停不跨重启**（#286）
  ⇒ 此刻若直接重启，种子-峰值的假回撤路径原样存在。

### 11.3 修法（fail-closed：数据不可信时**不动手**）

`AccountManager._equity_verified`（`__init__` False）＋`is_equity_verified()`；
仅在**首次真实读数**写入与显式 `update_total_capital` 时置 True。
`GlobalRisk._check_account_risk` 在 `equity<=0` 分支前加闸：未可信 ⇒ **整 tick 跳过
回撤/亏损处置**＋30 s 节流 critical（'equity unverified'）。三处「沿用 config 值」补
unverified 判词（含 `[BOOT-EQUITY-NO-ACCOUNT] capital_config`）。
**阈值、节拍、超时、资金参数一律未动。** 事故原件 `docs/ops/_r107_incident_486.txt`。

### 11.4 红证、绿证、门禁

**红证**＝worktree `_r486red`@`30bf82a`（生产码改前态），测试逐字节拷入
（md5 双向 SAME `236c96de…`）⇒ **7 failed／2 passed in 2.07 s**（原件 `_r486_red_run1.txt`）。
2 绿＝边界钉子（已验证后的减仓仍触发／阈值未动）——防本轮把「未可信」扩成「永不动手」。
**绿证**＝9 passed in 1.35 s（原件 `_r486_green_run1.txt`）。
**门禁**＝`blocking_rest_guard` 8/8、`dependency_guard` 0 环、`init_residue_guard` 0、
`complexity_freeze` 显式 `--update` 257256→257285（+29／4 文件；`_check_account_risk`
152→163，均为既有函数内加闸）；委托审计 **13 全绿**；相关选择 **172 绿**
（`test_dashboard::test_07_equity_curve` 为**改前即存在**的顺序依赖 flake，两树同现，如实记）。

### 11.5 背书四次尝试（run2 全红、run3 单红均为环境，run4 权威）

- run1 `_regression_20261128_182731.txt`：被工具 10 min 上限中止在 **74%**（无 summary）⇒ 作废留痕。
- run2 原始 7.2 MB（未入库）：**7920 errors／943.51 s 全红**＝conftest 首启
  `_pid_alive→int(pid)` 抛 `SystemError("<class 'OSError'> returned a result with an exception set")`
  （direct cause OSError 87）——`os.kill(dead_pid, 0)` 在 CPython 3.12/Windows 留下的
  pending error state 漏出保护。作废；collected 7920＝7911+9 交叉验证有效。摘要
  `_r486_run2_guard_crash.txt`。现场处置＝清空 `%TEMP%\okxqt_state_guard_mirror`
  （26 份死会话 journal＋2 镜像目录，含 run1 自身 pid93056）；**未改 conftest**
  （改 tests/＝换被测树须另轮红证）。登记 **#488**。
- run3 `_regression_20261128_185831.txt`：**1F／7919P／838.47 s**，唯一失败
  `test_338_check_reaches_the_persist_call_but_refuses_the_live_data_dir`＝实盘引擎自写干扰
  （三证：文件 19:05:50 内容 `source=scheduler.clock_skew_refresh`＋引擎日志 19:05:50.226 同刻写；
  单跑 1 passed；#486 改动面与该用例路径不相交）。登记 **#489**。
- run4 `_regression_20261128_191331.txt`＝**权威 7920 passed／0 failed／762.18 s**，
  增量 **9 ＝ 本轮新用例数**逐条对上。三件套＝guard `check --marker …191331.txt.mutation-marker`
  **CLEAN rc=0**（起点 19:13:31／`f4b8053`）＋`git ls-files '*.py'` **1201 件／晚于 STAMP 0**
  （1200→1201＝新增测试）＋`git diff f4b8053..HEAD` **空**。

### 11.6 装载窗四判据（§8 装载前写死）：2 通过＋1 部分＋1 无样本，0 判红

- [1] **部分**：state.json boot 后两版（18:28／18:44）含 `stress_opening_blocks`（dict 空）；
  prelaunch 装载后 6 条含 `opening_blocked=` 6 条（全 False；装载前 6020 含 0＝负对照）；
  **看板 401 未取到**（如实记）；`[STRESS-OPEN-BLOCK]／RELEASE／BLOCKED` 0／0／0＝**0 样本**
  ⇒ 只记「字段可落盘/可读回」，不得记封锁生效。
- [2] **通过（首次行为样本）**：装载后 rejected **31／[inputs] 31／八字段齐 31**；
  成因 **alloc_zero 31／bal_zero 0／px_zero 0** ⇒ 零名义＝**焦点配额 0（#405 家族）不是钱不够**
  （bal≈181.4）。只定性，未改配额；OK 分支 0 样本。
- [3] **0 样本**：窗内新建条件单 0 条；5 条旧 TP 仍无 `placed_ts`（不回填）。
- [4] **通过**：5 条分列告警 0+500／2+498／3+497 等式成立；装载前 182 条含 0（负对照）；
  `expired` 仍 0（#485 未修，不记本轮功劳）。

**无回归对照**：6/6 策略 RUNNING 18:15:28–18:17:00（57–149 s；r106 为 112.7 s 内，
末位晚约 36 s 如实在账）；`database is locked` 0；`[BOOT-EQUITY-NO-ACCOUNT]` **0 ≠ 未超时**
（超时已在 §11.2 实证＝装载版判词缺口，#486 未装载）；boot 停摆 **3 起 6.38 s** vs r106
2 起 5.11 s＝不收缩（预期，r106 只卸载了取数）；起 1 帧证
`_init_infrastructure→AgentLearningMemory._restore→EventStore.replay→_read_file_into`
（#482 家族），起 2/3 无 dump 不归因；窗内本引擎 orders.db **filled 1（事故平仓）＋
rejected 5（XRP sizing 拒）**，无他方委托。

### 11.7 窗内外部事件与新登记

运营者 18:30:25→18:30:36 经 dashboard **解除 L0**（`enable:false`／
`by=dashboard:sha256:306ca828`／`applied:proof_verified`／`disable_proof=sha256:c71a918…`／UA Edge）
＝**非本会话动作**。解除后 18:33:37／18:39:39 告警仍写「L0 仍在阻断开仓」⇒ 登记 **#487**
（`_authorization_chain.py:261` 硬编码短语，未修）。

### 11.8 结论与队列

#486 **已修、已背书（`f4b8053`）、未装载**；实盘仍 `30bf82a`／pid 36492 且暂停态。
**不装载 #486 就重启，假回撤风险原样存在**；装载决定待运营者。
**队列（r107-load 后）**：**#486（待签字装载）** ＞ **#480**（停栈链，须红证＋运营者知情）＞
**#482** ＞ **#483**（先判方向）＞ **#484** ＞ **#485** ＞ **#488** ＞ **#489** ＞ **#487** ＞
#424 ＞ **#426＋#432** ＞ **#399** ＞ #421 ＞ #405 本体／#406／#410／#427 ＞ #398 ＞ #419 ＞
#453＋#454（签字）＞ #460／#459 余部 ＞ #455 ＞ #434 ＞ #442 ＞ #468 余部＋#465 同族 ＞
#472／#473 ＞ #446／#463 ＞ #469／#470-b ＞ #470 本体（签字）＞ ⑧ 运营者：**#448**（真投递仍 0）、
w32tm 提权 → `refresh_measured_skew(proxy="http://127.0.0.1:7897")`、注资后风险面另开一轮。
`refresh_measured_skew`、注资后风险面另开一轮（**现已可达**）。