# 实盘运行日报 2026-11-29

## 一、装载 #486（fail-closed 权益闸门）与 30 min 观察窗：负场景完整复现，处置面 0 动作，guard 0 样本；新登记 #490／#491

装载判据在动作之前写死（`docs/ops/_r486_load_pre_evidence.txt`），窗末复读
`docs/ops/_r486_window_run2.txt`。原件 `docs/ops/_r486_load_and_window.txt`。

### 1.1 装载前盘上实况（12:06 复读）

`30bf82a`／pid 36492 已连续在岗 17.9 h；`risk_status.is_paused=True`（'Max drawdown exceeded' 遗留）；
**L0 在 04:26:34 被 `risk_monitor:margin` 自动重新武装**（reason 含 `[UNKNOWN: 数据不可达、按上限保守处理]`＝#336 家族，
11-28 18:30 运营者解除之后又一次自动拉闸）；今日 orders.db filled 14／cancelled 4／rejected 47（末笔 05:34:31
ARB profit_lock）；权益 180.93／峰值 184.54＝真实回撤约 1.95%。

### 1.2 装载链（运营者授权「装载 #486（推荐）」）

backup `pre_restart_r486`（`trading.db` 96 MB integrity=ok／`orders.db` 14,096 行／JSON 51 件 VERIFY OK）→
只读预览进程（worker 36492＋venv stub 59776＋dashboard 66120/76612）→ `stop.py`
（**[0/4] 在途普查 0 笔**，落 `data/stop_inflight.json`；五进程退出、8080 释放）→ rotate 2 件 →
`start.py` rc=0（13 s）。boot 指纹 commit=**00a3f3c**（#486 代码件 `f4b8053` 为其祖先，`merge-base --is-ancestor` 语义）、
worker pid=**39316**、`dirty_py=[]`（dirty_count=4 全为 docs/未跟踪件）。

### 1.3 boot 时间线（今晨 REST 极差，#486 的负场景完整复现）

**三份独立权益预取全部 10 s 超时**（12:08:56.744／12:09:11.804／12:09:26.902，各带新判词
`(#486: unverified seed, not an account reading)`）⇒ 资金基准沿用 config **种子 52.00**：

- 12:09:28.000 `[BOOT-EQUITY-NO-ACCOUNT] capital_config`（新判词首跑）＋12:09:28.378 `_init_risk_controls`
  ＋12:09:43.631 `_init_risk_gate_and_positions`＝**三消费点全部言明**；
- 12:09:43.621 `CapitalManager initialized ... capital=52.00 USDT` 与 `Capital updated: 52.00 -> 52.00, pools rebalanced`
  （**事故同一枚种子**再次流入资金池）；
- 12:09:28.378 `[#372] 上一进程的暂停态未被本次 boot 承接`（#286 语义）；12:10:02.9 AccountManager started，
  12:10:15–12:11:42 `get_account_info` 连续 10 次返回 None；
- 12:10:53.452 **种子流入 EquityMonitor**：`withdrawal (equity=52.00, change=71.26%)` ⇒ 基线重锚 52（无任何交易动作）；
- 12:12:11.416 GlobalRisk 自己的 REST 读成功：`Initial equity: 180.93, Peak equity: 184.54`；
  12:12:11.417 `#354 权益基准重试成功，暂停保持（须运营者显式 global_resume）`；
- 12:12:22.304 `deposit (equity→180.93, change=247.95%)` 基线回归真实；`trading.paused=True` 至今；L0 仍武装。

### 1.4 四判据判定（判据原文 §2 装载前写死）

- **[1] boot 权益＝部分**：新判词三站点首跑（正样本），但预取三连超时 ⇒ `Updated trading.total_capital` 0 条，
  真实权益由 AccountManager 12:12:22 接手。全败不得记通过。
- **[2] fail-closed 行为＝0 样本（不得记通过）**：`#486 权益未可信` critical **0 条**⇒ 闸门分支**未被击中**。
  今晨时序是 `_equity_initialized=False`（REST 差）直到 12:12:11，此时 AccountManager 已 verified ⇒
  事故窗口（种子 52 参与 `_check_account_risk`）**没有出现**。处置面 `Max drawdown exceeded`／`TIER 3`／
  `emergency liquidation` 全 0。guard 的实证仍只有红证 7F／绿证 9。
- **[3] 事故签名＝字面判红**：`Capital updated: 52.00 -> 52.00` **再次出现**（12:09:43.621）。但该行属
  **CapitalManager**（资金池重平衡），#486 保护的是 **AccountManager→GlobalRisk 处置面**，两条链不同；
  处置面无动作。⇒ 字面判红、钱袋面 0 动作，种子流入非风控面登记 **#491**。
- **[4] 无回归对照**：6/6 策略 RUNNING（boot 后 114–226 s；r106 为 112.7 s 内，末位晚约 113 s，与 REST 差同向）；
  `database is locked` 0／persist 失败 0／`[SIZING-NO-ACCOUNT]` 0／`[STRESS-OPEN-BLOCK]` 0／orders **0**；
  **停摆 10 起 21.6 s**（vs r106 3 起 6.38 s／r105 2 起 5.11 s＝显著变差，不记通过），两帧已归因：
  12:09:39 dump＝`_config_builder:491→prefetch_fee→get_account_trade_fee→_make_request→proxy`（#483，代理差放大）；
  12:11:03 dump＝`_monitoring:74→_reconcile_stop_loss_states:89→get_positions:1972→_make_request`⇒ 新登记 **#490**。

### 1.5 新登记

- **#490**：`orchestration/scheduler/_monitoring.py:89 _reconcile_stop_loss_states` 在事件循环上同步调用
  `okx_client.get_positions()`（今日代理差时 2.49 s 挡循环，dump 实证）；修法候选＝`asyncio.to_thread`（r97 同族），须红证。
- **#491**：三份预取全败时**种子流入非风控面**：CapitalManager 池按 52.00 建库且 `update_capital` **生产调用点 0**
  （AccountManager 12:12:22 已 180.93，池仍 52.00＝两个分母并存）；EquityMonitor 亦吃到 52.00（71.26% 假取出后回归）。
  是否影响 sizing 分母**未证**；今日唯一保护＝L0＋暂停。方向未判。

### 1.6 现状与队列

`00a3f3c`／pid 39316；`trading.paused=True`（'Equity baseline unavailable; trading remains paused'）；L0 armed；
权益 180.91／峰值 184.54；解除暂停或 L0 均须运营者显式动作。窗内无新委托、无平仓。
**队列**：#490 ＞ #491 ＞ #480 ＞ #482 ＞ #483 ＞ #484 ＞ #485 ＞ #488 ＞ #489 ＞ #487 ＞ #424 ＞ #426＋#432 ＞ #399 ＞ …
（#486 已装载，移出队列）。

## 二、r108：#490 启动对账同步 get_positions 搬离事件循环；新登记 #492（环境性 1 红的反证）

### 2.1 修法（纯卸载，代码件 `daea703`）

- `orchestration/scheduler/_monitoring.py:74`：`self._reconcile_stop_loss_states()` → `await asyncio.to_thread(...)`。
  helper 本体仍是同步函数（同步调用方照常），判定／阈值／节拍／资金参数一字未动；complexity 注释压行保持净增 0。
- **盲区**：`orchestration/` 不在 `blocking_rest_guard` 的 PRODUCTION_DIRS ⇒ 两把旧尺对整目录失明；
  #490 站点钉进 `tests/unit/test_r97_blocking_reads_off_loop.py` 常驻表（站点参数化＋运行时线程探针＋stayed-sync 参数化，共 3 条）。

### 2.2 改前红证与绿

- worktree `../_r490red`@`aa348e7`，测试文件 md5 双向 SAME `09d261883493159b02992bc1e4366393` ⇒ **2 failed**（AST 命中 `:74` 直接调用；
  运行时探针线程=循环线程），原件 `docs/ops/_r490_red_proof.txt`。
- 修后：test_r97 全文件 **72 passed**；相邻 5 文件 86 passed；门禁 blocking_rest 8/8、transitive rc=0、complexity 257285、
  dependency 0、init_residue 0。

### 2.3 背书两次（run1 的 1 红＝环境性，带受控反证）

- run1 `_regression_20261129_124705.txt`＝**1F／7922P／781.89 s**；唯一失败
  `test_quant_agi_orchestrator.py::test_resonance_no_alert_single_decay`（与本轮改动面不相交）。
  单跑 1 passed；**受控反证**：同一测试体在临时 cwd 放两版 `data/agi_orchestrator_state.json`——
  win_hist `[0.4286,0.4167,0.4167]`→0 告警；`[0.55,0.5]`→resonance 1 条、decay_types 逐字等于失败现场
  `['health_deteriorating','win_rate_deteriorating']` ⇒ 机制＝`QuantAGIOrchestrator.__init__→_load_learning_state`
  读实盘在写的 `data/agi_orchestrator_state.json`（mtime 12:56，正在回归窗内）。登记 **#492**：`_resonance_orch` 未钉 `state_path`
  （同文件 `_max_drawdown_trend_orch` 已有钉法，共振 8 用例未采用）——未热修（改测试树＝换被测树，须另轮红证）。
- run2 `_regression_20261129_130116.txt`＝**权威 7923 passed／0 failed／840.21 s**，增量 3＝本轮新用例数逐条对上。
- 三件套：guard CLEAN rc=0（起点 13:01:16／`daea703`／file_count 1202）；`git ls-files '*.py'` 1201 件、晚于 STAMP 0；
  `git diff daea703..HEAD` 空。

### 2.4 #491 调查结果（入队下一轮；修法已定、未实施）

- `AccountManager._update_account_status` 在账户读为空时走 `_estimate_account_from_positions`，最终兜底
  `self._total_capital`（种子 52.00）；该估算值在 `:115-117` 把 `_equity_verified` **置 True** ⇒ **#486 闸门前提可被种子自己抹掉**
  （12:10:53 实测 verified 已 True；当时未酿处置只因 `_is_paused=True` 挡在所有 handler 前——#486 的「未验证⇒不动手」在该窗口实际是假的）。
- 同一值 `feed()` 进 EquityMonitor 造出假提现 71.26%／假基线重锚与 12:12:22 假充值 247.95%；
  `_check_account_risk` 的取值就是 `AccountManager.get_total_equity()`（种子分母）。
- 修法：只有原始载荷 `totalEq>0` 的真读数才允许升 verified／喂 EquityMonitor（三处单行收紧、净增 0 行）；
  `CapitalManager` 池接线（`update_capital` 生产调用点 0 → 52 vs 180.93 两分母）拆 **#491-b**，动 sizing 分母须签字。

### 2.5 现状与队列

盘上仍 `00a3f3c`／pid 39316／paused＋L0 双闸在位、零新单；装载 r108 须运营者确认（重启动作）。
**队列**：#491（含 -b 分项）＞ #490 装载待确认（代码已在库）＞ #480 ＞ #482 ＞ #483 ＞ #484 ＞ #485 ＞ #488 ＞ #489 ＞
#487 ＞ #492 ＞ #424 ＞ #426＋#432 ＞ #399 ＞ …（#490 代码件已交付，装载窗另开）。

## 三、r108-b：#491 种子不得升格已验证或喂入 EquityMonitor（代码 `348eefc`，背书 7928／0／843.35 s，未装载）

### 3.1 缺陷与修法

- §2.4 调查的落地：`_update_account_status` 两处单行谓词追加 `safe_float((account_info or {}).get("totalEq")) > 0`——
  ①`_equity_verified = True` 只认**原始载荷**真读数（种子沿 `_estimate_account_from_positions` 兜底进来也不许升格）；
  ②`equity_monitor.feed(...)` 喂入门同样只看原始载荷（堵住 12:10:53 假提现 71.26%／12:12:22 假充值 247.95% 的机制）。
- 纯收紧：`_estimate_account_from_positions` 本体、阈值／节拍／资金参数一字未动；`update_total_capital`（休眠 API、
  生产调用点 0）行为未改；`CapitalManager` 两分母拆 **#491-b**（待签字，本轮不碰）。

### 3.2 改前红证（worktree `../_r491red`@`cc9c3fe`）

测试 `tests/unit/test_r108_seed_not_verified_491.py`（md5 双向 SAME `b2196ea0…`）⇒ **3 failed／2 passed**：
①种子估算后 `is_equity_verified()` 仍 True（`assert True is False`）；②种子被 `feed()` 进 EquityMonitor；
③载荷真但 totalEq=0 仍升格。2 绿＝边界钉子（真读数照旧升格并喂入／零保证金的部分真读数仍算真）。
原件 `docs/ops/_r491_red_proof.txt`。

### 3.3 绿与门禁

新文件 5 passed＋#486 文件 9＋#341 相关 34＝48；邻域 7 文件 100 passed。门禁 blocking_rest 8/8、
complexity 257285 净 0、dependency 0 环、init_residue 0。

### 3.4 背书与三件套

`_regression_20261129_131941.txt`＝**7928 passed／0 failed／843.35 s（0:14:03）**，增量 5＝本轮新用例数逐条对上；
本窗一次即清、无环境性红。三件套：guard CLEAN rc=0（起点 13:19:41／`348eefc`／file_count 1203）；
`git ls-files '*.py'` 1202 件、晚于 STAMP 0；`git diff 348eefc..HEAD` 空。

### 3.5 现状与队列

盘上仍 `00a3f3c`／pid 39316／paused＋L0 双闸在位、零新单；r108 两件代码（`daea703` #490、`348eefc` #491）均**未装载**，
重启须运营者确认。**队列**：#491-b（待签字，sizing 分母）＞ #480 ＞ #482 ＞ #483 ＞ #484 ＞ #485 ＞ #488 ＞ #489 ＞
#487 ＞ #492 ＞ #424 ＞ #426＋#432 ＞ #399 ＞ …；装载面：`daea703`＋`348eefc` 待运营者一次重启。
**诚实边界**：guard 的行为实证仍靠 #486 红证 7F／绿 9——本次只堵「前提被种子抹掉」的旁路，不得据此记 guard 已被击中。

## 四、r109：#482／#483 boot 同步段搬离事件循环＋#480 停栈注释求真（代码 `2027827`＋基线 `52c5726`，背书 7937／0／843.96 s，未装载）

### 4.1 修法（纯卸载＋文档求真）

- #482／#483：`_init_smart_decision_engines` 里 `load_audit_chain()` 每次 boot 在事件循环线程上读 5,485,221 B／3,687 条
  并逐条构造（≈147 ms）；`_init_analysis_components` 里 `prefetch_fee()` 同步走 `get_account_trade_fee→_make_request→proxy`
  （#486-load 窗 12:09:39 停摆 dump 的栈叶；方法 docstring 本就写「启动阶段预取账户费率（在事件循环外调用）」）。
  两个调用点整体搬进 `TradingScheduler.start()` 首步 `await asyncio.to_thread(...)`（顺序 chain→fee，均在 `_health_check()` 之前）；
  `start()` 为 292 行冻结函数 ⇒「两空白行换两 await」保 span／文件 618 行不变；`_config_builder` 两处删行＝**−2**，本轮唯一 LOC 变化。
  helper 本体一字未改、保持同步（`test_helpers_stayed_sync` 新增 2 条钉子）。
- #480：`stop.py` [1/4] 旧文案「优雅关闭（通知进程自行退出）」「先用 Stop-Process（无 -Force），相当于发送关闭信号」→
  「请求退出（Windows 为硬终止）」＋单行 #480 注释（TerminateProcess＝硬杀不投递任何信号；main.py 优雅链跨 console 不可达、
  两日日志 0 条 `Received termination signal`；真实保护面＝[0/4] 在途普查＋[3/4] 文件清理＋启动自愈），stop.py 行数不变。

### 4.2 改前红证（worktree `../_r109red`@`50e9f8b`）

测试件 md5 双向 SAME（`0674192ec807e4e3d420a40d9f7acc30`／`9257e1a6cada1d1aef17862f5a5d5780`）⇒ **7 failed／74 passed**：
①#482 构造器钉（AST 行 984）②#482 运行时探针「start() 首步没有加载审计链（探针未被触发）」③#483 构造器钉（行 491）
④#483 探针「start() 没有预取费率」⑤#480『相当于发送关闭信号』仍在 ⑥⑦站点表 #482／#483 两行零命中（门禁不得静默空跑）。
原件 `docs/ops/_r109_red_proof.txt`。

### 4.3 绿与门禁

新文件 5＋test_r97 全文件 76（72＋4 新钉）＝81；邻域 71（r105／r106／r107／r108／symbol_param_guard）。
门禁 blocking_rest 8/8、complexity 257283（−2）、dependency 0 环、init_residue 0。

### 4.4 背书两次（run1 的 1 红＝#309 分母冻结棘轮，非环境性）

- run1 `_regression_20261129_133931.txt`＝**1F／7936P／843.41 s**：唯一失败 `test_309_census_denominator_equals_the_frozen_baseline`
  （普查 257283 ≠ 基线 257285）——坏因＝本轮合法净删 2 行，**不是环境性**。按 #309 设计走 `complexity_freeze.py --update`
  **审计例外路径**显式刷分母（`52c5726`：仅 generated_at／total_loc／`_config_builder` 1507→1505 三行，file_count 521 不动），
  test_r74 全文件 37 passed。
- run2 `_regression_20261129_135437.txt`＝**权威 7937 passed／0 failed／843.96 s（0:14:03）**，增量 9＝本轮新用例数逐条对上。
- 三件套：guard CLEAN rc=0（起点 13:54:38／`52c5726`／file_count 1204）；`git ls-files '*.py'` 1203 件、晚于 STAMP 0；
  `git diff 52c5726..HEAD` 仅 docs。

### 4.5 现状与队列

盘上仍 `00a3f3c`／pid 39316／paused＋L0 双闸在位、零新单；r109（`2027827`＋`52c5726`）与 r108 两件（`daea703`＋`348eefc`）
均未装载，一次重启装载须运营者确认。**队列**：#491-b（待签字，sizing 分母）＞ **#484** ＞ #485 ＞ #488 ＞ #489 ＞ #487 ＞ #492 ＞
#424 ＞ #426＋#432 ＞ #399 ＞ #421 ＞ #405 本体／#406／#410／#427 ＞ …
**诚实边界**：#482／#483 只证「搬线程」——审计链/费率失败的既有 warn 语义未变；#480 只改文案——Windows 停栈仍是硬终止，
优雅停机**仍不存在**（要真优雅须另立 CTF 级改动，不在本轮）。

## 五、r110：#484 栈抓取明示非原子证据契约（代码 `cb76a51`，背书 7945／0／775.10 s，未装载）

### 5.1 缺陷与修法

`kernel/loop_lag_monitor.py:dump_stacks()` 原先把 `sys._current_frames()` 与逐帧
`traceback.extract_stack()` 分成两步；目标线程可在两步之间继续运行，因此**行号与函数链不保证来自同一瞬间**。
纯 Python 在不挂起交易线程、不改进程全局线程切换间隔的前提下，无法把跨线程抓取变成真原子操作；
`faulthandler.dump_traceback()` 也不是安全替代（落文件且 C 层抓取可能持 GIL，反而放大正在观测的停摆）。

本轮不伪造原子性：`dump_stacks()` 先抓全部线程帧链再统一格式化，并在首行新增机器可解析回执——
`capture=non-atomic`、`authoritative=function-chain`、`line-numbers=advisory`、
`capture-order=inner-to-outer`、`frames=`、`capture-duration-us=`。原有
`--- thread ... ---` 与 `file:line in function` 行逐字保留，旧解析器仍可读；判定以函数名链为准、行号仅辅助。
监控仍只观测，不取消任务、不动闸门、不写库。

### 5.2 改前红证与绿

- worktree `E:\新建文件夹\_r110red`@`9223223`，测试文件 md5 双向 SAME
  `f3320a3272fbb2e31cdde4d983d9e46f` ⇒ **4 failed／4 passed in 0.85 s**，失败分别钉住
  「回执缺失」「旧行兼容」「帧数回执」「耗时回执」；4 绿＝既有 limit／日志／非挂起机制边界。
  权威输出 `docs/ops/_r110_red_proof.txt`。
- 修后新文件 **8 passed**；与 `tests/unit/test_loop_lag_monitor.py`、
  `tests/unit/test_r92_gate_attribution_400.py` 合计 **28 passed／2 warnings**；
  `tests/unit/test_r74_census_predicate_gate_309.py` **37 passed**。

### 5.3 门禁与复杂度

`blocking_rest_guard` 8/8、`dependency_guard` 0 反向边、`init_residue_guard` 0 违规。
首次 complexity 判红：生产 LOC +14（`kernel/loop_lag_monitor.py` 160→174）；按 #309 审计例外路径执行
`python -X utf8 scripts/complexity_freeze.py --update`，基线 `257283→257297`、file_count 521 不变，
随后 complexity PASS。代码与基线同提交 `cb76a51`，没有把分母刷新留到回归后。

### 5.4 抓取开销基准

同进程交错采样 1000 次（探针 `docs/ops/_r110_capture_bench.py.txt`，输出
`docs/ops/_r110_capture_bench.txt`）：旧实现 p50 **0.0514 ms**／mean **0.0577 ms**；
新实现 p50 **0.0980 ms**／mean **0.1058 ms**，约 **1.8×**。绝对开销仍亚毫秒，且只在停摆 dump 路径触发；
**不得记成提速**，代价是明确证据契约与统一格式化。

### 5.5 背书与三件套

`docs/ops/_regression_20261129_152811.txt`＝**7945 passed／0 failed／73 warnings／775.10 s（0:12:55）**；
增量 `7945−7937＝8`＝本轮新用例数逐条对上。三件套：

- `py_mutation_guard check --marker` **CLEAN rc=0**（起点 15:28:11／`cb76a51`／file_count 1205）；
- `git ls-files '*.py'` **1204 件／晚于 STAMP 0**；
- `git diff cb76a51..HEAD` **空**。

### 5.6 现状与队列

盘上仍 `00a3f3c`／pid 39316／paused＋L0 双闸在位、零新单；r110 未装载。
**诚实边界**：回执只是把非原子事实显式化，**没有让抓取变原子**；函数链可信、行号辅助，跨线程时序仍不可重建。
下一队列头 **#485**（无授权窗口时陈旧待授权信号不过期、占满上限挤掉新信号），其后
#488 ＞ #489 ＞ #487 ＞ #492 ＞ #424 ＞ #426＋#432 ＞ #399 ＞ #421 ＞ #405 本体／#406／#410／#427 ＞ …
#491-b 仍待签字（动 sizing 分母）；装载 r108＋r109＋r110 须运营者确认。

## 六、r111：#485 无授权窗口时有界清理陈旧待授权信号（代码 `cfb48a9`＋`fe23ff5`＋`438ed3d`，背书 7959／0／756.01 s，未装载）

### 6.1 缺陷与修法

`core/deferred_signal_queue.py` 原先把过期清理只放在 `due()`；`due()` 仅在授权窗口有效时被调用。
长时间没有授权窗口时，陈旧信号不会过期，永久占据默认 500 条容量上限，新信号只能写成
`voided_overflow`。r107 现场已见 955 条该类拒单。

本轮新增有界 `expire_stale(limit=10, now=None)`：按最旧优先清理，严格判据仍为
`age > max_age_s`，等于 120 s 阈值仍算新鲜；`limit=None` 只供 `due()` 消费前全清。
`push()` 先 `load()` 看见重启前的磁盘队列，再清理、去重、执行容量上限；授权链每个 tick
无论窗口是否有效，都先通过 `asyncio.to_thread(q.expire_stale, ...)` 卸载磁盘清理。
500 上限、120 s 阈值、10 条批量额度均未改变。

安全边界同时收口：窗口失效时先完成 L0 回武装，再尝试清理；清理异常不阻断回武装。
授权窗口有效但清理失败时直接返回，不调用 `due()`、不派发，新鲜度无法确认时 fail-closed。
单条过期状态写盘失败时恢复内存快照并回退计数，不把未落盘状态报成清理成功。

### 6.2 改前红证与改后绿

- 原始改前态 worktree `E:\新建文件夹\_r111red`@`223622a`：**10 failed／1 passed／8.03 s**；
  其中两条是 Windows `datetime.fromtimestamp(1100)` 测试夹具错误，不作为缺陷红。原始输出
  `docs/ops/_r111_red_proof.txt`。
- 首版修复后的安全边界改前态 `E:\新建文件夹\_r111edge`@`fe23ff5`：**3 failed／11 passed／8.50 s**，
  三红分别为「写盘失败仍报成功」「清理异常阻断 L0 回武装」「active 窗口清理异常后仍派发」。
  原始输出 `docs/ops/_r111_edge_red_proof.txt`。
- 最终 14 条契约在 `E:\新建文件夹\_r111contractred`@`223622a` 补跑，生产码保持改前态，
  仅 staged 测试文件：**13 failed／1 passed／9.34 s**。测试与主仓仅 CRLF／LF 差异，归一化后逐字相同。
  原始输出 `docs/ops/_r111_contract_red_proof.txt`。
- 改后安全边界聚焦测试 **87 passed／2 warnings／6.96 s**；complexity＋r111 **27 passed／3 warnings／7.93 s**。

### 6.3 门禁与复杂度

`blocking_rest_guard` 存量 8／基线 8、`dependency_guard` 反向边 0、`init_residue_guard` 违规 0。
生产 LOC 净增 **+16**，按 #309 审计例外路径把复杂度基线 `257334→257350`，
`core/deferred_signal_queue.py` 366→373、`orchestration/scheduler/_authorization_chain.py` 307→316，
file_count 521 不变；基线与代码同窗提交，最终 complexity PASS。

### 6.4 回归背书与三件套

- run1 `docs/ops/_regression_20261129_155730.txt`：**1 failed／7955 passed／72 warnings／799.87 s**。
  唯一失败是 `test_r107_evidence_face_batch.py` 仍按旧字面源码断言；改为 AST 检查严格
  `age > self._max_age_s` 与 `due()` helper 复用，并补 120 s 边界行为测试，提交 `fe23ff5`。
- run2 `docs/ops/_regression_20261129_161524.txt` 被 600 s 工具超时杀死，无 pytest 汇总，
  `.err` 为空；只记「未完成」，不作背书。
- 最终 `docs/ops/_regression_20261129_163500.txt`＝**7959 passed／0 failed／75 warnings／756.01 s（0:12:36）**，
  增量 `7959−7945＝14`＝本轮 14 条新用例逐条对上。
- 三件套：`py_mutation_guard check --marker` **CLEAN rc=0**（起点 16:34:21／`438ed3d`／file_count 1206）；
  跟踪 `.py` 1205 件、晚于 STAMP **0**；写 docs 前 `git diff 438ed3d..HEAD` **空**。

### 6.5 诚实边界与队列

盘上仍 `00a3f3c`／pid 39316／paused＋L0 双闸在位；最终回归起点后 orders 0、control_audit 0，
未重启、未恢复、未改资金、未动委托，r111 未装载。

新登记 **#493**：`_set_state_locked()` 在 `_append_line()` 失败时仍先改内存并推进计数。
#485 只在过期调用点回滚，没有静默扩修 `mark()`／`voided_overflow` 的通用持久化语义；
#493 保持 pending，另轮红证。下一队列头 **#488**，其后 #489 ＞ #487 ＞ #492 ＞ #424 ＞
#426＋#432 ＞ #399 ＞ #421 ＞ #405 本体／#406／#410／#427 ＞ …；#491-b 仍待签字。
装载 r108＋r109＋r110＋r111 须运营者确认。

