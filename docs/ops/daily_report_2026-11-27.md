# 运维日报 2026-11-27

> 跨零点的第 95／96 轮（11-27 00:2x–01:32）正文仍在 `docs/ops/daily_report_2026-11-26.md` §二十七／§二十九；本文件从第 97 轮起笔。
> 依据 `docs/ops_agent_charter.md` §5.5：每轮结论三处落地（本日报 ＋ `docs/ops_action_ledger.md` 顶部摘要 ＋ 完整回复）。

## 一、第 97 轮：#415–#418 同族下线——把 16 个「跨 mixin 同步 REST／重计算」请出事件循环（07:58–08:13 背书，运行件仍 `90752d4`，**未装载**）

运营者令「继续」。队列头一位是 r96 抬级的 **#415/#416/#417/#418**（抬级理由：无回归空档也 7 次停滞，主源在盘上阻塞 I/O 而非回归代价），修法沿用 #400 方案。本轮只动调用点，不动任何阈值／护栏／签名。

### 1.1 为什么这件此前一直在盲区里

`scripts/blocking_rest_guard.py`（只看 async 函数体内对 `okx_client.<同步 REST>` 的**直调**）与 `scripts/blocking_rest_transitive.py`（规则 D：只把 **同一个类体内** 的 `self.` 调用展开一层）都报 PASS／存量=8，但病灶的两条关键特征恰好落在它们的视野外：

- **跨 mixin**：`strategies/grid_strategy/_grid_order.py` 里的 async 函数调 `self._get_existing_symbol_margin()`，而该 helper 定义在同包的 `_config_init.py`（另一个类体）⇒ 规则 D 不展开；
- **跨模块**：`_check_signals` → `_trend_base._calculate_quantity` → `_get_effective_capital` → `okx_client.get_account_info`，异步边界与真正做 REST 的同步 helper 分属三个文件。

所以本轮除了改代码，还补了一把常驻尺：`tests/unit/test_r97_blocking_reads_off_loop.py`（29 用例，表格化 16 站）。

### 1.2 今日（11-27 00:00–08:0x）实盘定量

`logs/trading_2026-11-27.log`：**145 次 `Event loop blocked`／累计 337.6 s／单次最长 3.03 s**。栈归属不能按「栈出现次数」算（dump 受 `dump_min_interval` 节流，一分钟可含多次停摆），本轮按 **分钟一对一**归因，覆盖 143/145 次事件、333.6/337.6 s：

| 归因 | 停摆分钟 | 事件次数 | 阻塞秒数 | 占比 |
|---|---|---|---|---|
| r97 已修（#415/#416/#417/#418） | 47 | 60 | 142.5 s | 43% |
| **新登记 #428（电池探测 subprocess）** | 5 | 36 | 82.9 s | 25% |
| 其余 19 个新站（见 §二） | 18 | 47 | 108.2 s | 32% |

栈顶帧分布另证一件事：73 份 MainThread 栈里 **37 次停在 `ssl.py:read`、16 次停在 `okx_client.py:_make_request`**——即全部停摆都是「循环线程上等网络」，不是纯 CPU。

### 1.3 交付内容（16 站，全在 `await` 侧包 `asyncio.to_thread`）

| 站点 | 调用点 | 被卸载的同步链 |
|---|---|---|
| #415 | `strategies/grid_strategy/_grid_order.py:277` | `_get_existing_symbol_margin`（定义在 `_config_init.py`） |
| #415 | `strategies/grid_strategy/_grid_strategy.py:719` | `_get_symbol_net_position`（内含 `time.sleep(0.1)` 重试） |
| #415 | `strategies/grid_strategy/_stop_loss.py:196` | `_get_symbol_side_position` |
| #415 | `strategies/grid_strategy/_trend_mode.py:68` | `_get_effective_capital` → `get_account_info` |
| #416 | `orchestration/quant_agi_orchestrator/_perception.py:187` | AGI `analyze` → `get_positions` |
| #416 | `orchestration/scheduler/_analysis.py:64/109` | `get_capital_reallocation_suggestions`、`persist_snapshot`（两份 JSON 落盘） |
| #416 | `analysis/intelligent_analysis_agent.py`（报告与优化报告两处） | `analyze_strategy_direction`、`get_capital_reallocation_suggestions`（无 snapshot ⇒ 内部 `analyze()` 打同步 REST） |
| #418 | `analysis/strategy_optimizer.py:275` | `analyze_all_strategies`（7 天全量重算，热点叶 `_calculate_max_drawdown`） |
| #417 | `ema_trend`／`donchian_breakout`／`momentum_rotation`(×2)／`sniper`／`bollinger_mean_reversion`／`oscillation_harvest` 的 `_check_signals` | `_calculate_quantity` → `_get_effective_capital` → `get_account_info` |

刻意保持不动的边界：helper 本体仍是同步函数（同步调用方与非 asyncio 路径不受影响，本轮另设 `test_helpers_stayed_sync` 钉住）；`_get_symbol_net_position` 的 2 次 `get_positions` ＋ 1 次 `sleep` 重试语义逐字保留（`test_grid_net_position_retry_semantics_untouched`）；判据一律用**线程 ident**（`ident != 事件循环 ident`），不用耗时阈值——#140 的教训是快机器会假绿。哨兵异常继承 `BaseException`，否则生产代码的 `except Exception` 会把它吞掉、探针就停不到目标行。

### 1.4 红证、门禁与背书

- **红证**：一次性 worktree `../_r415red` @ `a16c2b4`（＝改前树），测试文件与交付版逐字节相同，跑 **19 failed／10 passed**（过的 10 条全是「不得改变今天行为」类），原件 `docs/ops/_r97_red_blocking_reads.txt`。⚠ 该红证的失败文案有一处失真＝**#435**：`test_blocking_helper_call_is_offloaded` 先 `assert off` 再 `assert not direct`，于是「未卸载」被报成「站点表已过期」；两行断言换序即可，属测试面 .py，须与下批同批走。
- **门禁**：`complexity_freeze` 规则 A/B 报净 +5 LOC（4 处 `import asyncio` ＋ 1 处 `to_thread` 换行，零新逻辑）⇒ **已 `--update` 显式重锚并在提交说明里签字**（256,710 → 256,715，文件数 517、超长函数 101 不变）；`architecture_metrics` PASS（包=21／环=1）；`blocking_rest_guard` 存量=8 不变；`rule_gate_liveness` 仅 #143 既有 fail-open 项；台账结构行门禁 21 passed；读 `complexity_baseline.json` 的三份门禁 76 passed。
- **背书（三件套全过）**：`docs/ops/_regression_20261127_075820.txt` ＝ **7704 passed／0 failed／72 warnings／857.71 s**（起点 `2026-11-27T07:58:20`／marker commit **`b98be65`**／file_count 1,185；`descendants-demoted=6`；`.err` 0 B；优先级 BelowNormal）。复核：`py_mutation_guard check --marker` 独立跑 **CLEAN rc=0**；`git ls-files '*.py'` 反查「STAMP 之后被改的跟踪 .py」**＝ 0**；`git diff b98be65..HEAD` 仅新增取证件。用例数 7675 → 7704 ＝＋29，与新增门禁文件逐条对上。
- **顺序相关假失败已排除本轮责任（#436）**：`tests/unit/test_dashboard.py::test_07_equity_curve` 在 1,205 条 `-k` 批量里 `assert 0 > 0` 失败，但**在改前树 `a16c2b4` 的独立 worktree 里跑同一选择同样失败**（1 failed／1175 passed），单跑则绿 ⇒ #211 家族（`data/test_dashboard_v3.db` 跨文件残留），非本轮回归。

## 二、本轮新登记（全部**未修**，只举证）

### 2.1 #428 电池探测把 `subprocess.run` 压在事件循环上（今日 25% 停摆秒数，本族第一位）

`risk/notebook_fallback.py:101` 的 `async def _check_battery` 里 **同步**调 `self._is_laptop()`，而 `:355` 的实现在 Windows 上跑 `subprocess.run(["powercfg","/query"], capture_output=True, text=True)`。今日 6 份栈停在它、最深帧是 `threading.py:_wait_for_tstate_lock`（＝在循环线程上等子进程退出），**06:30–06:35 那波 64 次／146 s 的突发就是它**。另一半缺陷：`except: return True` 是 fail-open——探测异常时把台式机判成笔记本，从而**开启**电量降级逻辑。修法候选＝`await asyncio.to_thread(self._is_laptop)` ＋结果带 TTL 缓存（重启才会变），纯收紧；裸 `except` 收敛为具体异常需另判（改变降级方向，属护栏面）。

### 2.2 其余 19 站（今日各 1–4 份栈）

| 站点 | 定义位置 | 栈次数 | 备注 |
|---|---|---|---|
| #429 `_auto_recovery_loop → _reconcile_event_order_state → get_orders_checked` | `orchestration/scheduler/_monitoring.py:342`、`core/okx_client.py:2631` | 4 | 与 #140 同族：只收了 ghost 那处 |
| #430 `_position_risk_monitor_loop → _sync_risk_gate_positions → get_positions_async → _is_net_mode` | `orchestration/scheduler/_risk_gate_sync.py:52`、`core/okx_client.py:1868` | 2 | **名字带 `_async` 却在内部打同步 REST**，最易被误判为已卸载 |
| #431 巡检超时关闸普查（属 #397） | `execution/order_persistence.py:1090/1104` | — | 今日 `patrol I/O timed out … timeout=15.0s` **145 次**、`CLOSED: patrol_api_failed` **154 次**，锁死合计 **3,333 s ≈ 55.5 min（8 h 的 11.6%）**；中位 14.6 s／p90 44.2 s／max 100.9 s |
| #432 `_track_active_orders → _handle_partial_fill` 链停在 `ssl.py:read` | `execution/order_executor/_order_tracking.py:189` | 1 | 与 **#426** 同批做（成交分支 `accFillSz` 换算） |
| #433 `check_compute → psutil.cpu_percent(interval=…)` | `risk/contract_risk_analyzer.py:340` | 1 | `interval=` 语义就是「睡够再返回」，必然阻塞 |
| #434 `virtual_memory`×2、`compute_quality_metrics → numpy._unique1d`×1、`_get_tick_rest`／`get_kline_async → _make_request`×2、`_tighten_take_profit_conditional → update_take_profit`×1、`_collect_metrics`×1、websockets `decode`×1、`start → reconcile_all`×1 | `monitoring/metrics_collector.py:272`、`execution/algo_orders/execution_quality_monitor.py:361`、`strategies/spot_martingale_strategy.py:596`、`core/stop_loss_manager.py:839` | 9 | 长尾；`_tighten_take_profit_conditional` 那条其实已在规则 D 的存量 8 里（已知未修） |

**归因纪律**：#431 的关闸与停摆只是弱相关——156 次关闸里 32 次落在停摆分钟（基础率约 15%，实际 20%），且 patrol 走 `run_in_executor`（`queue` 最大仅 0.16 s＝执行器从不排队）⇒ **关闸主因是外部 OKX REST 延迟（`api_latency 8.9 s`、`fetch_open_orders` 今日中位 2.08 s／p90 6.58 s／max 32.42 s）而非事件循环被冻**。不得把 55.5 min 记到 r97 的功劳簿上；15 s 超时与 4 s 节拍的放宽属削弱护栏，**须签字**。

### 2.3 #420 的装载理由（今日再加一条硬链）

今日 `sCode=51006` 提交失败 **7 笔**（00:05:28、00:06:08、01:37:55、01:53:04、02:12:29、02:44:01、03:00:22），**每一笔**都在同一 `trace_id` 下伴随一次 `error_type=rate_limit` 的 `_retry_order`（`_reconciliation.py:34`，7/7 配对）——比 r96 的 2 样本强得多；`[PRICE_BAND]` 今日 **0 条**＝修未上盘的直接证明。

## 三、运行制度快照（08:0x，只读）

运行件仍 `90752d4`／pid 55404／boot 23:48:27；`equity 178.68`（peak 178.96）；`clock_skew 13,882 ms` **仍超 tolerance 10,000 ms**（rtt 1,014 ms），运营者 ⑧ 未做。今日账：`orders.db` 94 rejected／23 filled／10 cancelled；`order_attempts` 850 signal_rejected／469 REGIME_SWITCH／70 order_rejected／33 placed／24 filled／13 cancelled。装载后应见的样本：#407 `decision_validation:` 今日已有 13 条（首条 00:49:55 在 r94 窗）、#396 `below_min_notional_at_signal` 仍 0（名义 ≥5 路径可达性未变）、`Rejected micro-trade` 1 条。

**装载状态**：`b98be65` 已把 **#422（`9a653f3`）＋#420（`e7a5cc7`）＋r97** 全部收进同一条祖先链（`git merge-base --is-ancestor` 三者均为 `b98be65` 祖先；`git diff --name-only 90752d4..b98be65`＝24 个 .py）⇒ **一次 boot 即装载三件**，不再需要分两批。**重启链须运营者签字**，未签不动。装载后验证＝§27.7 四项 ＋ #420 两项（确定性拒绝不再出现 `error_type=rate_limit` 重投、`[PRICE_BAND]` 首见 WARNING）＋ r97 一项（停摆分钟数与 142.5 s 那一段应显著收缩；#428 的 82.9 s 与 #431 的关闸不会因本轮变化）。
