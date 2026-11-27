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

## 四、装载 `b98be65` 执行记录（08:54:41 boot，运行件 `8975cf2`／pid 90064）

「按序进行」理解为对上一节重启链的确认，按 runbook 验证过的批次链执行：链备份 → `stop.py`（`[0/4]` 打印在途 **0 笔**＋落 `data/stop_inflight.json{expected_selfheal_s:608.0}`）→ ledger rotate **2** → `start.py` **13 s** 起栈 → `start.py` 回显 `Git 提交: 8975cf2`。血统正证：`git merge-base --is-ancestor b98be65 8975cf2` 为真（**#422＋#420＋r97 三件同批上盘**）；`data/conditional_orders.json` 侧交易所面复核＝`active_orders 20 / pending_orders 0 / failed_orders 0`，20 条全带 `okxqt` 前缀、幽灵登记 0 条（未碰他方委托）。09:31 实况：heartbeat age 4.9 s、watchdog `noop/alive`、`restart_count 0`、equity 178.84。

装载后三项验证的结论必须写成「无样本」而不是「已通过」：

| 验证项 | 08:54:41 之后实测 | 判读 |
|---|---|---|
| §27.7 ① `[CAPITAL_LOCK_WIRING]` | **0 条** | 符合预期（该告警的语义是「还有一层没解析到」） |
| §27.7 ② `order_executor.locked_capital_usd` | 28 个样本**全 0**（08:56:03–09:25:16） | **无样本**：`active_orders` 表 0 行＝没有在途普通挂单可锁；不能读成「接线失效」也不能读成「已生效」 |
| §27.7 ③ `Locked capital discrepancy` | **0 条** | 同上，分母为 0 |
| §27.7 ④ 账本清空后池侧对账 | 未触发（boot 后账本未清空） | 待自然样本 |
| #420-a `error_type=rate_limit` 重投 | **0 条**（改前今日 7 条，且与 7 笔 `sCode=51006` 逐条同 trace 配对） | **无样本**：boot 后 `sCode=51006` 也是 **0 笔**＝没遇到，不是修好了 |
| #420-b `[PRICE_BAND]` 首见 WARNING | **0 条** | 同上，触发条件从未出现 |
| #407 `decision_validation:` 新词 | **3 条**（09:11:11／09:15:19／09:28:54，`churn_budget_bucket_day`） | 正证：三 sink 同一词在盘上生效 |
| **r97 停摆收缩** | **22 次／50.4 s**（vs 改前 00:00–08:0x 的 145 次／337.6 s），其中 6 份带栈 | **这是本轮唯一的硬正证**，见 §六 |

## 五、r98 交付（`5f77d2c`，已背书**未装载**）

六个调用点全部 `await asyncio.to_thread(...)`，helper 本体一律保持同步，零阈值／零护栏／零 config 改动：

- **#428** `risk/notebook_fallback.py`：`_check_battery` 改调新 helper `_laptop_probe_cached()`（类级 TTL **3600 s**），`_sleep_prevention_loop` 的 `_prevent_sleep()` 卸载。裸 `except: return True` 的 fail-open **逐字保留**——把它改成 fail-closed＝把台式机判成非笔记本＝关掉电量降级，属削弱护栏，须另签。
- **#429** `orchestration/scheduler/_monitoring.py:64/:606` 两处 `_reconcile_event_order_state(...)`。
- **#430** `core/okx_client.py` `get_positions_async` 内 `_is_net_mode()`（名字带 `_async` 却打同步 REST 的那半）。
- **#433** `risk/contract_risk_analyzer.py:770` `check_compute()`（`psutil.cpu_percent(interval=…)` 语义＝睡够再返回）。
- **#437** `risk/pnl_reconciler.py:266-268`：优先 `get_positions_checked`、getattr 鸭子取名（`blocking_rest_guard` 的 `RECEIVER_NAMES` 只认 `okx_client`／`_okx_client`，动态取名是它的盲区）。
- **#438** `core/okx_client.py` `get_kline_async` 的**同步回退支**——只在 `_async_make_request` 返回 `None` 时才走到，红证夹具必须让桩函数返回 `None`，否则测的是另一条路。
- **#435（自我更正）**：红证测试 `:141` 先 `assert off` 后 `assert not direct`，会把「未卸载」报成「站点表过期」（改前 19 条红全是后者）；两行换序后红证才指向真实病因。

门禁 `tests/unit/test_r97_blocking_reads_off_loop.py` 由 29 → **52 用例**（新增两行站点表指向此前两把尺都看不见的形态：动态取名、客户端类内部 `self.`；新增 6 项「线程 ident ≠ 事件循环 ident」实证与「helper 仍同步」「重试语义钉」）。红证＝worktree `_r428red` @ `8975cf2` 跑**逐字节相同**的最终测试文件：**16 failed／36 passed**（`docs/ops/_r98_red_blocking_sites.txt`，含 `tested-tree:` 自证行）。背书＝**7727 passed／0 failed／860.51 s**（`docs/ops/_regression_20261127_091509.txt`，marker STAMP 09:15:09／commit `5f77d2c`／file_count 1,185，`.err` 0 B）；三件套：guard **CLEAN rc=0**（`--marker` 传**文件路径**、`-X utf8`、不接管道）、跟踪 .py＋baseline mtime>STAMP **0**、`git diff 5f77d2c..HEAD` 空。定向回归 557 passed；`complexity_baseline.json` 重锚（517 文件／256,734 行／101 长函数）后三处读基线的门禁复绿。背书末条告警含 `[state-guard] clock_skew_status.json<-polluted_not_restored`，09:33 跑台账门禁的另一次运行又抓到 **`global_state.json`** 同形态＝#398 的第三个短会话误报文件（写主是引擎自写、比的是内容字节），仍是 warning 非 failed，**不得**为此把它塞进 `_NEVER_TOUCH`。

## 六、装载后停栈普查（08:54:41–09:31，只读）

6 份带栈的停摆，按「宿主协程帧 → 阻塞点」归族（`notebook_fallback` 那条最深帧仍是 `threading.py:_wait_for_tstate_lock`）：

| 时刻 | lag | 宿主 → 阻塞点 | 归属 |
|---|---|---|---|
| 08:54:43 | 2.02 s | `_config_builder.py:271 __init__` → `concurrent.futures.result` | boot 一次性，不进队列 |
| 08:55:19 | 2.70 s | `_monitoring.py:64 _start_monitoring_components` → `event_store.py:451 _read_file_into` | **#429（`5f77d2c` 已修，未装载）** |
| 08:59:53 | 2.81 s | `pnl_reconciler.py:267 _reconcile_open_positions` → `_make_request:1211` | **#437（已修，未装载）** |
| 09:04:37 | 3.12 s | `notebook_fallback.py:101 _check_battery` → `:359 _is_laptop` → `subprocess.run` | **#428（已修，未装载）**——盘上第三次抓到 |
| 09:05:08 | 2.09 s | `_grid_strategy.py:1182 _dynamic_adjust_loop` → `get_kline_async:1548` → `_make_request:1198` → `_probe_proxy_recovery` | **#438（已修，未装载）** |
| 09:21:37 | 2.36 s | `spot_grid_strategy.py:1045 _check_position_pnl` → `get_ticker_async` → `_on_network_success:506` → **`_cancel_all_orders_after_disconnect:529`** → `get_orders` → `_make_request` | **新登记 #441（未修）** |

**r97 的正证在这里**：改前全天两条最大的宿主线——`_trend_base.py:229 _calculate_quantity → _get_effective_capital`（**62.1 s／22 份栈**）与 `_grid_order.py:277 _trigger_grid_order → _config_init.py:191 _get_existing_symbol_margin`（**38.2 s／16 份栈**），装载后 **0 份栈**；第三大 `contribution_analyzer.py:233 analyze → _get_unrealized_pnl_by_strategy`（19.3 s）与 `_monitoring.py:606`（13.9 s）同样归零。合计 **133.5 s／56 份栈的族在盘上消失**，剩下的秒数全部落在 §五 那五个已修未装载的站点加 #441。样本量纪律：boot 后 22 次停摆只有 6 份栈（`dump_min_interval=30 s` 节流），所以「r97 族 0 份」＝**6 份栈里 0 命中**，配合总停摆秒数 337.6→50.4 一起看才成立，单看任何一条都不成立。

**代理外因**：09:04:32–09:05:03 与 09:18:21、09:21:34 共 4 波 `[NETWORK-DOWN]`（`ProxyError`/10054/10053，`proxy=http://127.0.0.1:7897`），今日 `DISCONNECT-CANCEL` **23 次**、`NETWORK-RECOVERED` 25 次。09:04/09:05 那 14 次停摆与这波**同时刻**，属外部网络而非代码；巡检关闸的归因仍按 r97 的更正走「外部 REST 延迟」。TCP 连 7897 现在返回 0（代理进程活着，上游在抖）——运营者面。

## 七、Dashboard 单侧失联事故（09:07–09:21，已恢复）＋ 新登记 #439/#440/#441

事实链：`ops_watchdog` 09:07:01 仍 `port_8080:true`，09:09:02 变 `false` 而 **`pid_alive:true`、heartbeat age 6.8 s**＝引擎侧全绿；09:11:02 判「stack down」并拉起 `start.py pid=74644`，09:13:38 报 `recovery FAILED`，09:17:02 又拉一次（pid 16644），09:19:39 再报 FAILED。引擎 90064 全程未重启（heartbeat `start_time 08:54:41.563373` 连续，uptime 一路涨到 1623 s）。我核过进程表：dashboard 那对 PID（87912/85180，venv launcher＋base python）**已从枚举里消失**，8080 拒绝连接。

`start.py` 不可能是凶手：引擎存活时 `live_stack_pids()` 让 `[1/5]` 清理根本走不到（`stdin=DEVNULL` → `input()` EOF → `choice="0"` → `sys.exit(0)`），内层 `watchdog.py` 只管 `main.py`，`external_watchdog` 只 spawn 不 kill，`data/control_audit.jsonl` 今日 09:0x 无人工命令。Windows 应用日志在 09:05–09:12 无任何 python 相关的 1000/1001 事件＝**不是原生崩溃**。结论只能写成：与 09:04–09:05 那波代理风暴同时刻死亡，**死因不可取证**。

- **#439（未修，举证面）**：`start.py:419/447` 用 `stdout=DEVNULL, stderr=DEVNULL` 拉起 watchdog 与 dashboard，而 dashboard 侧没有任何 loguru 文件 sink（`logs/error_2026-11-27.log` 今日只有 `pid=55404/90064` 两个引擎进程写过，`component="dashboard"` 0 条）⇒ **它怎么死的永远查不到**。修法候选＝stderr 落 `logs/dashboard_stderr_<日>.log`＋给 dashboard 装文件 sink；纯取证面，不动逻辑。
- **#440（未修，稳定性面）**：`external_watchdog.probe()` 的 `healthy = 心跳新鲜 ∧ port_8080`，于是「只有看板死了」会被判成整栈 down：本轮打了 3 条 CRITICAL 告警（`交易栈自动拉起失败`）并两次空跑 `start.py`，而引擎一直健康。更危险的镜像情形：若哪天 `main.py` 真死、8080 还活着，同一把尺会判 healthy＝**失明**。修法候选＝拆成 `engine_ok`／`dashboard_ok` 两栏，只有引擎侧异常才拉 `start.py`，看板侧单独重启。
- **#441（未修，资金安全级，下批队列头）**：`_async_make_request_inner:1076 → _on_network_success:506 → _cancel_all_orders_after_disconnect:529` 是**在 async 请求路径里直接调同步撤单**：先同步 `get_orders()`，再对每张本系统挂单**逐条同步** `cancel_order()`。今日 23 次触发，因 `active_orders` 为 0 只付了 `get_orders()` 一次（09:21:37 那份栈就是它，2.36 s）；一旦网格有 N 张普通挂单，按 #431 实测的 REST 分布（中位 2.08 s／p90 6.58 s／max 32.42 s）单次恢复事件就能冻循环 **N×2 s 量级**——而且冻的正是「断连恢复后撤单」这个保护动作本身。两把尺都看不见它：接收者是 `self`、且全在 `core/okx_client.py` 单文件内（规则 D 在类体内展开时会把它算进存量 8，不是新增）。修法候选＝`_cancel_all_orders_after_disconnect` 改异步＋整体 `to_thread`，并给撤单循环加并发上限；**改的是撤单时序，须红证＋签字**。
- **装载面偏差（记录，不是缺陷）**：09:21:45 我按 `start.py` 的原配方单独重启了 dashboard（`.venv/Scripts/python.exe dashboard_api.py`，DETACHED｜NEW_PROCESS_GROUP｜NO_WINDOW，4 s 内 `/api/health` 200，launcher 50780＋base 94196）。新进程读的是**工作树代码**（含 `5f77d2c` 的 r98 改动），而引擎仍是 boot 件 `8975cf2` ⇒ 两进程代码版本自此不同；看板侧只读 REST、不出单，故可接受，但装载判定一律以**引擎 boot 件**为准。

## 八、门禁自身的假失败（#442，登记未修）

`tests/unit/test_r49_ledger_row_gate_217.py` 的 `test_299_live_ledger_evidence_surface_is_closed` 用子进程跑取证脚本核对整本台账的点名引用，但**当它排在 `test_process_scope.py` 之前单独成对运行时**会把 **99 条**引用全报成 `missing docs/ops/_r55_regression_v2.txt` 这类根本存在的文件——`test_299_outside_scope_is_reported_while_staying_green` 同时红。**正证它与我本轮的台账行无关**：把台账回退到 `HEAD` 版本、用同一条命令（r49 在前）再跑＝同样 2 failed／48 passed；把顺序换成 process_scope 在前＝50 passed；只跑 r49＝21 passed；整轮背书全量＝7727 passed／0 failed。⇒ 这是「引用根目录靠某个先跑的测试副作用设定」的**假失败夹具**，与 #436（`test_dashboard.py::test_07_equity_curve` 顺序残留）同族：**判红前先跑一次全量或用 `-k` 复现，别拿一对文件的颜色当结论**；修法候选＝取证脚本自己从 `__file__` 反推仓库根，不依赖 cwd（纯测试面，但动 `tests/` ＝作废背书，须与下批 .py 同批）。

## 九、队列（r98 背书后）

**装载 `5f77d2c`＝#428/#429/#430/#433/#437/#438 六站＋#435 一次 boot（须运营者确认重启链；装载后应见＝§六 表格里那 4 行「已修未装载」归零，而 #441 与代理外因的秒数不变）** ＞ **#441**（撤单扇出，须红证＋签字）＞ **#439＋#440**（取证面＋探针拆分，纯收紧可同批）＞ **#434 长尾**（`metrics_collector.py:272`、`execution_quality_monitor.py:361`、`spot_martingale_strategy.py:596`、`stop_loss_manager.py:839`、websockets decode）＞ **#424**（接 `order_callback`，改成交探测时序，须红证）＞ **#426＋#432** ＞ #399（三签字现可给）＞ #421 ＞ #405 本体／#406／#410／#427 ＞ #398 ＞ #419 ＞ 未知码重投收紧 ＞ **#431 巡检 15 s/4 s 放宽（须签字）**。⑧ 运营者：w32tm 提权 → `refresh_measured_skew`；另需**看一眼代理 7897 的上游**（今日 4 波 NETWORK-DOWN）。注资后风险面另开一轮（equity 178.84，`high_value_equity_threshold=2000` 未达，`position_boost=2.0`／#250 与 L0 自武装判据要在新分母下重测）。
