# 日报 2026-12-05

## 一、结论摘要

全天主线是「跟单（copy trading）盈亏污染引擎风控」的处置闭环。上午跟单暴跌把账户权益从 ~727 拉到 ~665，触发多次熔断与 L0 自动武装（11:03、15:32、15:34、15:37），期间两度解除均被立即重新武装。下午实现并装载三层隔离：r116（#497/#499，已实现/未实现盈亏隔离）→ r117（#500，smtSyncEq 圈存权益并入调整量）→ r117c（4d41d49，ring 与资金基准同一同步段）。**r117c 的「21 分钟无暂停」判定于 18:02 起被击穿**：18:02:09 rapid_drawdown(minor) → 18:06:39 Hourly max loss（19:00:08 按新周期自动解除，非运营者动作），engine_equity 漂到 545.0、engine_peak 棘轮至 727.58，18:05–18:06 risk_l3 市价减仓跟单名下 ETH 25.06 张（fillPnl −1.854）。根因 #503（跨 tick 混搭＋台账吸跟单仓）与 #504（白名单重保护滞后＋position_manager 裸权益回撤环）；修复 r117d（`3a01258`＋基线 `2c8f959`）已提交、红证 8/8、回归 8303P/1F（唯一 #498），**装载待签字**。

今日引擎自身成交 28 笔（14 笔平仓，`trade_records` 净 **−6.57 USDT**，全部发生在 14:48 之前）；跟单造成的权益波动不计入引擎口径。全量回归四套有效背书：r116b 8283P/1F、r117 8293P/2F（#498＋#501）、r117c 8295P/1F、r117d 8303P/1F（`2c8f959`），mutation marker 三件套全部 CLEAN。跟单已于 18:34–18:35 全平（smtSyncEq=0、空仓、cash 774.2836），但跟单已实现 ~159 USDT 无归因烘进引擎基准（**#505，须签字修正**）。

## 二、装载时间线与 L0 处置

| 时刻 | 事件 |
|---|---|
| 07:32:49 | 启动 f25ccb8（pid 8752，qbot 收口后的基线） |
| 10:19–11:03 | 多次 CircuitBreaker 暂停：rapid_drawdown(major)、EXTREME 3.68%、drawdown_acceleration |
| 11:03:35 | L0 自动武装：`auto_trip: equity_monitor_emergency`（跟单暴跌现场） |
| 13:16–13:28 | 跟单 ETH 空仓被引擎按 orphan 处理（`Orphan position tracked entry=1405.48 short`），L3 减仓 50%（risk_l3 两笔）、13:28:35 exchange_orphan 平仓 |
| 13:30:56 | L0 解除（dashboard_web，receipt `applied:proof_verified`） |
| 15:29:49 | 重装 13a18af（r116，#497）pid 18808 |
| 15:32:19 → 15:37:20 | drawdown 11.6% → L0；dashboard 两度解除（15:34:20、15:37:20）均被同秒重新武装（r116 口径未覆盖圈存通道） |
| 15:53:17 | 重装 322b842（r116b，#499）pid 28184；L0 从盘上恢复 ENABLED（fail-closed 正确） |
| 15:57:46 | 运营者令牌通道解除 L0（`request_id l0release-20261205_155656`，receipt `applied:proof_verified`） |
| 16:14:30 | EXTREME rapid_drawdown 3.50% → 暂停（force liquidation 空仓 no-op）——r117 修复对象 |
| 16:47:58 | 重装 f12ba06（r117，#500）pid 28832 |
| 16:56:41 / 17:05:39 / 17:16:54 / 17:18:28 | rapid_drawdown(minor/major) 反复＋Hourly max loss——r117 幻影过渡缺陷现场 |
| 17:47:39 | 重装 4d41d49（r117c）pid 7432；gate OPENED 17:47:52；暂停按 #372 不承接 |
| 18:02:04–18:03:39 | rapid_drawdown(minor) 2.14%/1h → 暂停；90 s 后自动清除恢复（18:03:39） |
| 18:05:14 | ring 141→122（跟单扩仓/重估）——#503 幻影起点 |
| 18:05:23–18:06:06 | L3「距强平 7.65%」→ risk_l3 市价减仓跟单 ETH 2.5055 ETH＝25.06 张 @1401.37（fillPnl −1.854）；18:05:42 第二单被 manual_override 拦下 |
| 18:06:14–18:11:14 | engine_equity 漂移 575.66→545.0；engine_peak 586.08→603.06（现 727.58） |
| 18:06:39 | Hourly max loss exceeded → 暂停 |
| 18:29:48 | external_flow：equity 711.18→765.51（flow +68.96），重锚日/时/周基线（跟单划入被记成外部注资，#505 同族） |
| 18:34–18:35 | 跟单全部平仓：smtSyncEq=0、frozenBal=0、无持仓、cash 774.2836 |
| 19:00:08 | `_release_loss_pause:1203`「Trading resumed: Hourly max loss pause released on new period」（自动，非运营者动作） |

## 三、代码与红证

- **r116（#497，8a7ef6b）＋补丁（13a18af）**：`engine_attributed_equity = raw − foreign_upl − ext_realized`；周期基线锚在引擎口径；CircuitBreakers 调整量接口；SWAP fills 跟踪器（billId 去重；读不出来整段不隔离=fail-safe）。
- **r116b（#499，322b842）**：pydantic RiskConfig 显式声明 external_pnl_exclusion（schema 吞键根因）。
- **r117（#500，f12ba06）**：圈存权益 ringfenced（Σ smtSyncEq＋Σ spotCopyTradingEq）并入同一调整量；global_risk 引擎口径回撤＋engine_peak 持久化；EquityMonitor 同口径（`set_equity_adjustment`）；risk 包走鸭子取值不 import core；scheduler 接线。
- **r117c（4d41d49）**：ring 解析与 `_total_capital` 写点同处一个同步段（原写法在 `await get_positions_async()` 两侧各写一半，过渡读数=新 ring＋旧 raw → 幻影权益 0.93%）；AST 门禁保证两写点之间无 await。
- **r117d（#503/#504，3a01258）**：`NON_ENGINE_STRATEGIES` 过滤无归属台账条目；`AccountManager` 在 `_total_capital` 写点同一同步段快照 `engine_equity`（`_equity_tick`）；`GlobalRisk` 优先账户 tick 快照（adjustment=`raw−am_engine+ext`，EquityMonitor push 0）；`_close_position/_reduce_position` 对只由框架外持有的品种跳过（`skipped:foreign_position`）；`position_manager` 回撤减仓跳过无归属持仓；开关关闭时旧行为逐字不变。
- 红证：r116 2F/1P→18/18；r117 11F→12/12；r117c 1F（f12ba06 worktree）→12/12；r117d 8/8 行为红（worktree `_r117d_red`，9efa30a＋常量 shim）→ 修复树 8/8 绿。证据：`_r116_red_proof.txt`、`_r116b_red_proof.txt`、`_r117_red_proof.txt`、`_r117d_red_proof.txt`。

## 四、回归背书

| 证据集 | commit | 结果 | 说明 |
|---|---|---|---|
| `_regression_20261205_1456_chunked` | 13a18af | 8280P / 1F | 1F=#498 预存 |
| `_regression_20261205_1532_chunked` | 322b842 | 8283P / 1F | 1F=#498 预存 |
| `_regression_20261205_1606_chunked` | f12ba06 | **作废** | 带 PYTHONUTF8=1 → test_223 假红（环境变量被守卫子进程继承） |
| `_regression_20261205_1625_chunked` | f12ba06 | 8293P / 2F | #498＋#501 概率 flake |
| `_regression_20261205_1656_chunked` | 4d41d49 | 8295P / 1F | 1F=#498 预存；marker CLEAN |
| `_regression_20261205_1834_chunked` | 3a01258 | 8301P / 3F | 2F=基线自伤（global_risk +3 行未随末次 --update 提交）、1F=#498；修复 2c8f959 |
| `_regression_20261205_1857_chunked` | 2c8f959 | 8303P / 1F | 1F=#498 预存；marker CLEAN（r117d 背书） |

- **1834 的 2F 归因**：`test_complexity_freeze` 与 `test_309` 同根——最后一次 `--update` 之后 `risk/global_risk.py` 又落 3 行诊断字段（2206→2209），基线滞后；mutation guard CLEAN 证明非运行期漂移。修法 `2c8f959` 刷新基线 262833（548 文件）。
- **#501（P3，新登记）**：`test_strategy_evolution_result_is_candidate_only` 概率性 flake（25 次单跑复现 2 次，~8%）：初始参数 >0.019 时首次上探超出上界 → `_build_candidate` 返回 None → 'rejected'。修法候选：初始参数钳制或上探越界不更新 best_params。与 r117 diff 无关（adaptive_learning 未动）。
- **#498（P2，未签）**：qbot/live_runner.py 第二写点，使 `test_r85_killswitch_disk_proof_375` 必红；qbot 为 NON_PRODUCTION 包。

## 五、订单与成交

- 今日 orders：filled 28、rejected 801、cancelled 1。14 笔平仓（`trade_records`）净 **−6.57 USDT**；最后一笔引擎策略成交 14:48:45。14:48 后仅拒绝，无新仓。
- 今日 attempts：regime 7179（extreme_volatility 6336 为主）、regime_gate 1696、intelligent_agent 707、risk_gate 219、signal_processor 216 等——引擎持续筛选，未停摆。
- r117 观察窗（16:48–17:47）：attempts 588 全拒绝；orders 表末行 16:51:05 亦 rejected——零新仓、零成交。
- r117c boot 后（17:47:39–17:52）：attempts 28 全拒绝（extreme_volatility 等）；空仓、无在途。
- 18:05:23 risk_l3 市价减仓 ORD00000004（reduceOnly 买平 ETH）2.5055 ETH＝25.06 张 @1401.37 成交（fillPnl −1.854）——本轮唯一非拒单成交；标的为跟单名下 ETH 空；18:05:42 第二单被 manual_override 拦下。
- 19:00:08 暂停自动解除后（19:00–19:22）：attempts 216 全拒绝（regime_gate / decision_validation 等），position_state 为空、orders.db 在途 0、无新仓。

## 六、权益与跟单隔离

- r117c 观察窗失败（17:50–18:11 采样，`C:/Users/A/AppData/Local/Temp/r117c_observe.log`）：18:02:09 rapid_drawdown(minor)（2.14%/1h）→ 90 s 自动恢复；18:05:14 ring 141→122；18:06:14 起 engine_equity 漂移 575.66→545.0；engine_peak 586.08→603.06→727.58；18:06:39 Hourly max loss，19:00:08 按新周期自动解除。
- 18:29:48 external_flow：equity 711.18→765.51（flow +68.96 USDT），重锚日/时/周基线——跟单资金划入被记成外部注资。
- 伤害：18:05–18:06 risk_l3 减仓跟单 ETH 2.5055 ETH（25.06 张）@1401.37，fillPnl −1.854；白名单重保护滞后窗口（18:05:42 第二单被拦）。
- 根因 #503（跨 tick 混搭＋台账污染）与 #504（重保护滞后＋position_manager 裸权益环）；修复 r117d，细节见 `docs/ops/_r117_load_and_window.txt`。
- **#505（须签字）**：跟单已实现 ~159 USDT 无归因烘进基准（Δeq +205.7 vs ext tracker 46.77；18:34 跟单全平：smtSyncEq=0、frozenBal=0、无持仓、cash 774.2836）。百分比门在绝对额上变松（3% 日亏 ≈23 vs ~17 USDT）；修正需持久外部账本＋签字。engine_peak 727.58 相应虚高。
- 未修改任何风控阈值、资金分配、杠杆、仓位模型、实盘状态或 API 密钥；除引擎自己的 risk_l3/orphan 平仓外无撤单/平仓/划转。

## 七、未决项（登记，未动）

- #498 qbot 第二写点（P2 未签）；#501 测试 flake（P3）。
- **#503（已修待装）**：跨 tick 归属幻影＋台账吸跟单仓（r117d）。
- **#504（部分修待装）**：白名单重保护滞后（18:05 窗）仍待修；减仓/平仓跳过无归属已随 r117d。
- **#505（须签字）**：跟单已实现 ~159 USDT 烘进引擎基准；修法=持久外部账本设计。
- #502 候选（r117c 现场观察）：① risk_status 落盘 `current_drawdown`/`drawdown_basis` 仍按 effective_peak/raw 书写，与风险判据（engine_peak）两套分母；② EquityMonitor feed 与 risk 环调整量是两个采样时刻，ring 跳变边界 ~0.7% 过渡；③ engine_peak 遗留种子重置需签字（现值 727.58）。
- 队列：**#496（须签字）**＞#493 ＞#498 ＞#501 ＞#502 候选 ＞#505（须签字）＞#504 余部 ＞#488 ＞#489 ＞#487 ＞#492 ＞#424 ＞#426+#432 ＞#399 ＞#421 ＞#405/#406/#410 ＞#398 ＞#419 ＞#453+#454（签字）＞#460/#459 余部 ＞#455 ＞#434 ＞#442 ＞#468 余部＋#465 ＞#472/#473 ＞#446/#463 ＞#469/#470-b ＞#470（签字）＞#491-b（签字）＞⑧ 运营者：w32tm 提权→`refresh_measured_skew(proxy="http://127.0.0.1:7897")`、#448。

## 八、当前状态（截至 19:2x）

- 盘上：4d41d49，pid 7432，boot 17:47:39；heartbeat running；gate OPENED；KillSwitch enabled=false；**is_paused=false（19:00:08 按新周期自动解除，非运营者动作）**；空仓（position_state {}）、orders.db 在途 0、equity 774.30；跟单已平（smtSyncEq=0、frozenBal=0、cash 774.2836）。
- 19:00–19:22 attempts 216 全拒绝（regime_gate / decision_validation 等），无新仓——解除后引擎仍在筛选、未成交。
- r117d（`3a01258`＋`2c8f959`）已提交、红证 8/8、回归 8303P/1F（唯一 #498）、marker CLEAN；**装载须运营者签字**（当前空仓、0 在途，属低风险窗口）。
- 观察窗判定线不变：engine_equity 恒 ±0.10 / engine_peak 不棘轮 / 无暂停、无 L0、无 EMERGENCY；r117c 窗因 #503 失败，r117d 装载后重新观察 ≥30 min。
