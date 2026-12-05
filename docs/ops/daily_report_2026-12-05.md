# 日报 2026-12-05

## 一、结论摘要

全天主线是「跟单（copy trading）盈亏污染引擎风控」的处置闭环。上午跟单暴跌把账户权益从 ~727 拉到 ~665，触发多次熔断与 L0 自动武装（11:03、15:32、15:34、15:37），期间两度解除均被立即重新武装。下午实现并装载三层隔离：r116（#497/#499，已实现/未实现盈亏隔离）→ r117（#500，smtSyncEq 圈存权益并入调整量）→ r117c（4d41d49，修复 ring 与资金基准的过渡期幻影）。当前（17:47:39 起）引擎口径权益恒定 **577.48 USDT**（= cashBal），跟单圈存 147–158 USDT 摆动不再影响任何风控判据；空仓、无暂停、L0 关闭。

今日引擎自身成交 28 笔（14 笔平仓，`trade_records` 净 **−6.57 USDT**，全部发生在 14:48 之前）；跟单造成的权益波动不计入引擎口径。全量回归三套有效背书：r116b 8283P/1F、r117 8293P/2F（#498＋#501）、r117c 8295P/1F（#498 预存），mutation marker 三件套全部 CLEAN。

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

## 三、代码与红证

- **r116（#497，8a7ef6b）＋补丁（13a18af）**：`engine_attributed_equity = raw − foreign_upl − ext_realized`；周期基线锚在引擎口径；CircuitBreakers 调整量接口；SWAP fills 跟踪器（billId 去重；读不出来整段不隔离=fail-safe）。
- **r116b（#499，322b842）**：pydantic RiskConfig 显式声明 external_pnl_exclusion（schema 吞键根因）。
- **r117（#500，f12ba06）**：圈存权益 ringfenced（Σ smtSyncEq＋Σ spotCopyTradingEq）并入同一调整量；global_risk 引擎口径回撤＋engine_peak 持久化；EquityMonitor 同口径（`set_equity_adjustment`）；risk 包走鸭子取值不 import core；scheduler 接线。
- **r117c（4d41d49）**：ring 解析与 `_total_capital` 写点同处一个同步段（原写法在 `await get_positions_async()` 两侧各写一半，过渡读数=新 ring＋旧 raw → 幻影权益 0.93%）；AST 门禁保证两写点之间无 await。
- 红证：r116 2F/1P→18/18；r117 11F→12/12；r117c 1F（f12ba06 worktree）→12/12。证据：`_r116_red_proof.txt`、`_r116b_red_proof.txt`、`_r117_red_proof.txt`。

## 四、回归背书

| 证据集 | commit | 结果 | 说明 |
|---|---|---|---|
| `_regression_20261205_1456_chunked` | 13a18af | 8280P / 1F | 1F=#498 预存 |
| `_regression_20261205_1532_chunked` | 322b842 | 8283P / 1F | 1F=#498 预存 |
| `_regression_20261205_1606_chunked` | f12ba06 | **作废** | 带 PYTHONUTF8=1 → test_223 假红（环境变量被守卫子进程继承） |
| `_regression_20261205_1625_chunked` | f12ba06 | 8293P / 2F | #498＋#501 概率 flake |
| `_regression_20261205_1656_chunked` | 4d41d49 | 8295P / 1F | 1F=#498 预存；marker CLEAN |

- **#501（P3，新登记）**：`test_strategy_evolution_result_is_candidate_only` 概率性 flake（25 次单跑复现 2 次，~8%）：初始参数 >0.019 时首次上探超出上界 → `_build_candidate` 返回 None → 'rejected'。修法候选：初始参数钳制或上探越界不更新 best_params。与 r117 diff 无关（adaptive_learning 未动）。
- **#498（P2，未签）**：qbot/live_runner.py 第二写点，使 `test_r85_killswitch_disk_proof_375` 必红；qbot 为 NON_PRODUCTION 包。

## 五、订单与成交

- 今日 orders：filled 28、rejected 801、cancelled 1。14 笔平仓（`trade_records`）净 **−6.57 USDT**；最后一笔引擎成交 14:48:45。14:48 后仅拒绝，无新仓。
- 今日 attempts：regime 7179（extreme_volatility 6336 为主）、regime_gate 1696、intelligent_agent 707、risk_gate 219、signal_processor 216 等——引擎持续筛选，未停摆。
- r117 观察窗（16:48–17:47）：attempts 588 全拒绝；orders 表末行 16:51:05 亦 rejected——零新仓、零成交。
- r117c boot 后（17:47:39–17:52）：attempts 28 全拒绝（extreme_volatility 等）；空仓、无在途。

## 六、权益与跟单隔离

- 原始权益 raw = cashBal（577.46，恒定）＋ frozenBal（== smtSyncEq，147–158 摆动）；**引擎口径 = raw − ringfenced = 577.48 恒定**（2s 采样 60s 无抖动）。
- EquityMonitor：17:48 重锚峰值 577.19，trough 573.06（0.72% 边界过渡），mode=normal；重构前同幅 ring 摆动会推 engine_equity ±4.4 USDT 并棘轮峰值。
- `engine_peak_equity` 586.08 是 r117 观察窗幻影棘轮的遗留种子 → 引擎口径 ~1.47% 慢性回撤底噪（< tier1 10%，无行为影响；重置=动风控种子，须另行签字，已登记）。
- 未修改任何风控阈值、资金分配、杠杆、仓位模型、实盘状态或 API 密钥；除引擎自己的 risk_l3/orphan 平仓外无撤单/平仓/划转。

## 七、未决项（登记，未动）

- #498 qbot 第二写点（P2 未签）；#501 测试 flake（P3）。
- #502 候选（r117c 现场观察）：① risk_status 落盘 `current_drawdown`/`drawdown_basis` 仍按 effective_peak/raw 书写，与风险判据（engine_peak）两套分母；② EquityMonitor feed 与 risk 环调整量是两个采样时刻，ring 跳变边界 ~0.7% 过渡；③ engine_peak 遗留种子重置需签字。
- 队列不变：#496（须签字）＞#493 ＞#498 ＞#488 ＞#489 ＞#487 ＞#492 ＞#424 ＞#426+#432 ＞#399 ＞#421 ＞#405/#406/#410 ＞#398 ＞#419 ＞#453+#454（签字）＞#460/#459 余部 ＞#455 ＞#434 ＞#442 ＞#468 余部＋#465 ＞#472/#473 ＞#446/#463 ＞#469/#470-b ＞#470（签字）＞#491-b（签字）＞⑧ 运营者：w32tm 提权→`refresh_measured_skew(proxy="http://127.0.0.1:7897")`、#448。

## 八、当前状态（截至 18:0x）

- 盘上：4d41d49，pid 7432，boot 17:47:39；heartbeat running；gate OPENED；KillSwitch enabled=false；is_paused=false。
- 观察窗：21 min 被动采样进行中（30s 间隔），判定线=engine_equity 恒 577.48±0.10 / engine_peak 不棘轮 / 无暂停、无 L0、无 EMERGENCY。
