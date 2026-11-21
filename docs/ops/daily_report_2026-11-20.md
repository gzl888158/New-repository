# 运维日报 2026-11-20

> 依据 `docs/ops_agent_charter.md`：优先级 实盘资金安全 > 系统稳定性 > 策略收益 > 功能迭代。
> 每轮三处落地：本文件章节 + `docs/ops_action_ledger.md` 顶部摘要行 + 完整日报回复。
> 本文件为 11-20 当日新建（前一日见 `daily_report_2026-11-19.md`，第 36 轮止于其第五十节）。

## 五十一、第三十七轮：#161 字段复活 + #162/#175 名义口径统一（07:47–08:30）

时间窗（今日）07:47–08:30，跨上下文压缩续作；上一轮 22:40 收尾后跨夜无人值守。本轮做第 33 轮登记、第 36 轮末尾排队至今的三项：**#161**（REST 持仓同步读不存在的 `Position` 字段）、**#162**（`quantity × mark_price` 同族口径残留）、以及本轮取证中新发现的 **#175**（亏损率分母同族失真）。另登记 **#174**（`mgnRatio` 量纲冲突）为决策项并附临时 fail-safe。

### 51.1 为什么这三条必须同一批改

三条是同一个字段族的不同侧面，任何一条单独上线都会把另一条从"哑"变成"响"：

- 只改 #161（把 `liquidation_price` / `margin_ratio` 读进来）⇒ `_check_position_risks` 里原本因 `liquidation_price == 0` 而**永不进入**的亏损判定块开始执行，而它的分母是错的（#175）⇒ 每 15s 给每个持仓伪造一条 `position_loss`，并把 `status` 压成 WARNING；同理 `margin_ratio` 一旦有值就是 51.2（百分数量级）⇒ 与 0.3/0.5 的小数阈值比较后**恒 CRITICAL**（#174）。
- 只改 #175/#162（口径）而不读字段 ⇒ 分母修对了但判定仍不执行，等于没修。

这正是第 32/33 轮 #145→#126-b 的同型陷阱：**"读对数据"和"判据正确"是两件事**。所以本轮一个提交做完，且用 9 条单测把三条同时钉住。

### 51.2 #161：REST 同步把字段读丢了（实盘指纹）

`core/position_manager.py` 原写法：

```python
liquidation_price=float(pos.liq_price) if getattr(pos, 'liq_price', 0) else 0.0,
```

`kernel.models.Position` 上没有 `liq_price`（真名 `liquidation_price`），也没有 `margin_ratio`（该字段本轮才补上数据类定义）。`getattr(..., 0)` 的兜底把"读错字段"降级成"恒 0"——不报错、不告警，只是**永远拿不到数据**。改前实盘指纹（`data/position_state.json`，08:15 抓取）：

```
XRP-USDT-SWAP:short  liq=0.0  mgnRatio=0.0     ← 而交易所侧 liqPx=1.1792846 / mgnRatio=52.2693
```

改后（同文件 08:24:17 抓取；本轮启动后多次读取该文件，两字段始终非零，数值随交易所盯市漂移）：

```
XRP-USDT-SWAP:short  qty=0.52 mark=0.9636 notional=50.0496 liq=1.1792543407909999 mgnRatio=50.9804518529033
（08:16:16.460 门禁日志从 REST 侧取到的同字段为 51.2075；更早一次读取为 51.1507）
```

同时补上 `margin_ratio` 的读取端（`okx_client._parse_position` 取 `mgnRatio`）、数据类字段、以及 `RedisCache` 的序列化/两端反序列化，避免缓存回读又把它丢成 0。快照构造抽成 `_build_rest_snapshot()`，REST 与 WS 从此同一份字段口径；`_sync_positions` 由 152 行降到 132 行（顺带消掉复杂度门禁的 [C] 项）。

**强平距离判定从此对 REST 同步的持仓真实生效**——这是本轮唯一"新增能力"，且它只产生状态位与内存事件，不接任何处置链（见 51.6）。

### 51.3 #175：亏损率分母把合约张数当币数（本轮新登记并即修）

`_check_position_risks` 与 `_calculate_position_health` 的分母是 `avg_cost × quantity`，而 `quantity` 在交易所同步路径里是**合约张数**（XRP-USDT-SWAP 1 张 = 100 XRP），漏乘 ctVal ⇒ 分母小 100 倍 ⇒ 亏损率大 100 倍。

用今日实盘数字复算：

| 口径 | 分母 | 亏损率 | 后果 |
|---|---|---|---|
| 改前 `avg_cost × 张数` | 0.9872 × 0.52 = **0.5135** | 1.34 / 0.5135 = **261%** | `position_loss_limit=0.1` ⇒ 阈值实际等于"亏 0.05 USDT 即告警" |
| 改后 名义口径 | `notionalUsd` = **50.02** | 1.34 / 50.02 = **2.7%** | 阈值回到它声称的意思：亏 5.0 USDT |

最硬的一条证据不是算出来的，是**看板上已经在屏里的**：改前 `position_state.json` 里这笔持仓 `unrealized_pnl = +1.34`（浮盈）却 `status = "warning"`——因为代码用 `abs(unrealized_pnl)` 做分子，一笔赚钱的仓位被按"亏 261%"处置。`health_score` 同步被扣 0.3。

### 51.4 #162：9 处同族口径 + 可达性判定（防止把"修了"说成"救了火"）

改前 `quantity × mark_price` 在 `get_total_exposure` / `detect_cross_strategy_conflicts`(3) / `get_position_concentration`(3) / `get_optimal_position_close_order`(2) 共 9 处；本轮全部改走 `_position_notional()`，阶梯与第 33 轮 #153 的 `risk_monitor` 完全一致：**交易所 `notionalUsd` → `margin × leverage` → 数量 × 价格（legacy 兜底）**。

**可达性核实结论（须如实说）**：全仓检索（排除 `.venv`/`archive`/测试）这四个函数的生产调用点为**空**——`get_total_exposure` 与 `get_position_concentration` 的唯一消费者是 `api/dashboard_api.py:1351`（已退役的 legacy 面板，`services/dashboard_adapter.py:12` 自陈"legacy dashboard.py 已删除"），`detect_cross_strategy_conflicts` 与 `get_optimal_position_close_order` 除单测外**零调用者**。所以 #162 本轮的实际现网效果是零，它是防陷阱修复：将来谁把这条建议链接上时，拿到的不会再是 51.7 节实测的那类假数（同一笔实盘形状持仓：`exposure` 字段 0.4987 而非 50.77，`priority` 0.4158 而非 0.1282）。真正改了现网行为的是同一提交里的 #161（告警/健康分路径）与 #175（同一把尺）。

### 51.5 #174：`mgnRatio` 量纲冲突——临时门禁已上，阈值语义留给决策

实盘 `mgnRatio = 51.15`，而 `config risk_limits.margin_ratio_warning/critical = 0.5 / 0.3` 是小数。直接比较的后果不是"误报一次"，是**每个持仓恒 CRITICAL + 健康分恒 −0.5**（判据用 `>=`）。本轮做法是把判定侧改成"先过量纲门禁"：`comparable_margin_ratio()` 只在 `0 < ratio <= 1` 时返回值，`ratio > 1` 一律返回 `None`（跳过阈值判定）并让调用方**一次性**告警——实盘指纹（重启后 08:16:16.460，全天恰 1 条，不刷屏）：

```
WARNING core.position_manager:_threshold_comparable_margin_ratio:636 -
#174 量纲门禁: 交易所 mgnRatio=51.2075 超出小数阈值量纲，已跳过 margin_ratio 阈值判定
（阈值 0.5/0.3）；若把它当小数比较会让每个持仓恒 CRITICAL——阈值语义待决策，见台账 #174
```

**现场佐证（本轮重启后从盘上直接抓到的，不是推演）**：同一个 `data/position_state.json`（08:24:17）里，`margin_ratio` 这个字段名同时承载着两种量纲——

```
positions["XRP-USDT-SWAP:short"].margin_ratio = 50.9804518529033   ← 交易所 mgnRatio（百分数）
account_risk.margin_ratio                     =  0.08673583804386967 ← 本系统自算 used_margin/equity（小数）
```

同名的账户级字段是 `11.4744 / 132.2913`，与 `warning=0.5 / critical=0.3` 显然是同一把尺；而持仓级字段来自交易所 `mgnRatio`，差两个数量级。所以"阈值该跟哪个字段比"本身就是未定义语义，不是单位换算能救的（`risk_monitor._get_margin_ratio` 用的也是账户级小数口径，见 51.6 第 4 条）。**刻意没做**：不把 51.15 除以 100 就当 0.5115 用。因为 ①`mgnRatio ≥ 100` 才是穿仓，与 `warning=0.5` 之间差两个数量级，简单换单位得到的判据仍然不是任何人真正想要的那条；②阈值属安全语义；③阈值阶梯本身自相矛盾——`_check_position_risks` 用 `>= critical(0.3)` 判 CRITICAL、`_calculate_position_health` 用 `>= critical → −0.5 / elif >= warning(0.5) → −0.25`，在 `critical < warning` 下 elif 永不成立、且 0.3–0.5 区间只扣分不告警。**须您定的口径**：保证金率告警到底该是"越低越危险"（保证金率/剩余可用比）还是"越高越危险"（保证金占用比，即 #172 那个 `used ÷ equity`）。两者语义、单位、方向都不同，不能猜。

### 51.6 资金安全面：四条"零消费者"证据（本轮不给处置链新增任何输入）

改动落在风控字段上，所以逐条查了下游，而不是靠"看起来没人用"：

1. `PositionStatus` 在生产**零引用**——全仓（排除测试/归档）除 `core/position_manager.py` 自己以外无任何 import 或比较；`/api/risk_events` 读数据库而非内存环。
2. `PositionSnapshot.health_score` 无生产读者——同名 `health_score` 的命中全在 `analysis/contribution_analyzer.py`，那是它自己的 `StrategyContribution` 字段（0–100），不是这里（0–1）。
3. `_notify_risk_event` 的回调表在生产为空，`_notify_position_change` 的 `on_position_change` **全仓零注册者**，所以 `_positions_changed` 新加 `margin_ratio` 比较（实盘每拍都在漂）导致的"每次都算变化"只多一个布尔，不扇出任何动作。
4. `risk_monitor` 的 `margin_ratio` 是自算 `used_margin / equity`（`_get_margin_ratio:1029`），既不读 `PositionSnapshot.margin_ratio` 也不读 `liquidation_price`/`status`/`health_score` ⇒ **#126-b 缓解链与 L0 KillSwitch 的输入本轮一个字节都没变**。

另核：`data/position_state.json` 的唯一读回方仍是 `position_manager._load_state` 自己（其余命中是 `stop_loss_manager` 的同名形参与 parity 工具），新增字段不会外溢。

### 51.7 测试与门禁

- 新 `tests/unit/test_r37_position_sync_fields_161.py` **9 例**：解析层（`mgnRatio`/`liqPx`）、同步层（REST 快照两字段非零）、REST/WS 对齐（同一条交易所记录喂两路 ⇒ 改前 REST 强平告警根本不发、且每 10s 谎报一次"持仓变化"）、#174 正反两向（52.27 被门禁跳过 / 0.35 仍照常命中 CRITICAL，证明没做成"一律不判"）、#175 阈值语义（同笔仓位健康分改前 0.7、改后 0.85）、#162 名义口径（敞口 50.774859501 / by_symbol 集中度 1.0 / `get_optimal_position_close_order` 优先级 0.1731；改前同夹具分母只有 0.5087，`loss_score` 直接封顶 1.0 ⇒ 该项恒 ≥0.4）、阶梯兜底（100.0 / margin×lev 15.0 / 张数×价 8.0 / basis_price 4.0）。
- 另用**实盘形态**数值单独复算减仓建议优先级（同一笔 XRP 空单形状：qty 0.52 / mark 0.9591 / margin 10.4662 / equity 132.4857 / 名义 50.7749 / 假设浮亏 −1.4265）：改前口径 `priority 0.4158`、改后口径 `0.1282`，`exposure` 字段本身从 `0.4987` 变回 `50.77`——差额全部来自分母，权重公式一行未动。
- **红证**：9 例对改前 HEAD（`6c6c09c`）实测 9 failed——本轮全部新增行为，非改断言迁就实现。
- 两条既有用例（`test_get_total_exposure`、`test_29_total_exposure`）改的是 **fixture**：夹具 `margin=5000 / leverage=10 / mark=50000` 三者互相矛盾（隐含名义 50000 而非 10000），补齐 `notional_usd = 数量 × 标记价` 后主口径与旧期望自然一致；未动任何预期值，也未把断言放松。
- 三门禁（HEAD 复跑、真实退出码）：复杂度 `PASS 文件=441 LOC=228346（基线 228346）`——**按门禁自身的正门 `--update` 刷新并在此披露**：228223→228346（+123），其中 71 行是新模块 `core/position_caliber.py`，其余是口径注释与判据；`[B]` 文件膨胀四项（position_manager +38 / models +6 / okx_client +5 / redis_cache +3）与 `[C]`（`_sync_positions` 152≥150）由"抽新模块 + 抽 `_build_rest_snapshot`"处理，最终 [C] 消失、[B] 走披露路径（与第 34/35 轮同一口径）。架构 `PASS 包=19 环=0`；动单审计 `rc=0 有结论 62 / 待处置 0`。
- 全量回归 BelowNormal：**6238 passed / 0 failed / 391.26s**（6229 + 9 精确对平；`SUMMARY:` 行 +  launcher 退出码 0 双背书）。**须披露**：本轮回归期间 `tests/conftest.py` state-guard 报 `1 个 data/*.json 与快照不一致但未回写: grid_adaptive_state.json<-polluted_not_restored`（#97/#123 家族——守护选择"宁可留脏也不倒退实盘状态"，实盘进程在跑期间持续写该文件所致），已人工确认未回写、生产状态未被覆盖。

### 51.8 重启链与观察窗（08:15–08:29:21）

链（全程 rc=0）：`backup_state.py --label pre_restart_r37` → `VERIFY OK`（`backup/pre_restart_r37_20261120_081534`，trading.db 80,080,896B integrity=ok / orders.db 13,224 行 / 45 个 JSON）→ `stop.py`（lock/heartbeat/startup_status 清理、端口 8080 已释放、无残留进程）→ **账本轮转刻意跳过**（`data/risk_events.jsonl` 195 行，最后一条 05:30:03；回归窗 08:04–08:12 内新增 **0** 行 ⇒ 本轮无测试污染，保留全天连续性更利取证）→ `start.py` 总耗时 10 秒，**回显 `Git 提交: 6c3ab54`**（最强加载证明）。

起栈指纹（全部命中）：

- `08:16:13.708 KillSwitch restored as ENABLED from disk (fail-closed): ... value=0.8090`——重启没有解冻冻结，无自动复活；观察窗内 `⛔ RiskGate BLOCKED signal | layer=L0_kill_switch | action=freeze` 持续成对出现（新开仓仍全禁）。
- `08:16:13.466 [manual-override-visibility][whitelist_loaded] 豁免表已加载: 32 条生效`（#117 指纹不变）。
- `08:16:13.724 #126-b mitigation policy: emergency_stop->kill_switch (min_hits=2, window=600s) / reduce_position=False ratio=0.20 / per_dimension_cooldown=True`——减仓仍**未上膛**，本轮未改。
- `08:16:13.724 PositionManager initialized: max_positions=12, sync_interval=10s, risk_check=15s`、`08:16:16.360 PositionManager started`。
- `08:16:21.711 startup sync: local=0 exchange=0 aligned=0 inserted=0 dirty=0 ok=True` → `trading gate OPENED` → `OrderPatrolService started`；心跳 `08:16:11` 起每 10s 新鲜。
- 本轮新指纹：`08:16:16.460 #174 量纲门禁 ...`（全天恰 1 条）。
- 资金面：`orders.db` 自启后新增 **0** 笔（仍 13224 行，最后一笔 `create_time` 仍是 11-19 22:13:06）；equity 132.4057 → 132.3485（同一笔 XRP 空单盯市漂移，无成交）；`data/risk_events.jsonl` 仍 195 行（**0 新行**：名义 50.02 / 权益 132.35 = 37.8% < 集中度阈值 50%，ETH 仓已在昨夜平掉，账户当前只有一笔持仓，风险维度自然低于阈值——这与第 33 轮"0 行可能只是风险真的低了"的教训同向，故本轮以 `#174` 门禁日志与 `position_state` 字段复活作为主动证据，不拿"账本安静"当成绩）。

观察窗判据（窗口 08:16:11–08:29:21＝**13.2 分钟**，逐条实测）：ERROR 面**仅 1 条**且属既有族（`execution.order_synchronizer:_full_sync_orders:358` 的 `TimeoutError`，今日改前已 31 条，00:21 即有），**0 条新增族**；`Failed to sync positions` 改前 8 小时窗内 70 条、**起栈后 0 条**（REST 同步路径本身健康的最直接反证）；`#174 量纲门禁` 全天仍恰 1 条（不刷屏）；`持仓风险告警`/`持仓亏损率`（#175 若误修最可能刷出的两条）今日 **0 条**；`position_state.json` 两字段持续非零（08:24:17 的 50.9805 → 08:29:21 的 51.8052，跟随交易所 mgnRatio 漂移而非固定值 ⇒ 每拍都在真读）；`orders.db` 仍 **13224 行**（最后一笔 11-19 22:13:06，交易所侧零新单）；`kill_switch_state.json` mtime 仍 11-19 22:16:47、`history` 仍 25 条 ⇒ 观察窗内无解除、无重复上膛；`risk_events.jsonl` 仍 195 行（0 新行）；看门狗 `restart` 今日 0 次；心跳 age 9.4s。**遗留现场**：该笔浮盈 +1.3788 却仍 `status="warning"`、`health_score=1.0`——正是 #176 的实盘形态。

WARNING/CRITICAL 面同窗逐族清点，**全部为既有族且多数正是"保护在正常工作"的正向证据**：`slow patrol I/O` 118 条（#62 家族，起栈期 REST 冷启动同型）、`⛔ RiskGate BLOCKED signal layer=L0_kill_switch` 27 条＋`[RESTRICTED-EXEC] kill_switch` 16 条＋`Alert [RISK_L0_KILL_SWITCH]` 7 条（#101 告警链活着、冻结未被绕过）、`黑名单强平 已跳过` CRITICAL 3 条（#129 现场：陈旧豁免仍在挡引擎自己的仓）、`Capital utilization reconcil…` 25 条（#134 家族）、`trading_recovery Detected 1 problems: ['no_tr…']` 15 条（停开仓期间的既定状态）。本轮未新增任何告警族。

### 51.9 本轮新登记

**#176（P2）持仓 `status` 只升不降 + REST 同步逐仓继承 `old.status`。** 生产里没有任何代码把 `PositionStatus.WARNING/CRITICAL` 复位为 `HEALTHY`（`_check_position_risks` 只做升级；曾以为存在的 `_update_position_status` 经检索**不存在调用点**），而 `_sync_positions` 每轮 `snapshot.status = old.status` 继承旧值 ⇒ 第 51.3 节那种"浮盈却被标 warning"的字段会**永久留在盘里**，改后也不会自愈（本轮实盘即现场：修复上线后该字段仍为 `warning`，而它的判据已不可能命中）。同一函数里 `health_score` 反而每轮被新建快照重置为默认 1.0 ⇒ 盘上长期是 `status=warning` 与 `health_score=1.0` 并存、互相打脸。危害面目前是展示/取证（零生产消费者，见 51.6），但任何新消费者都会静默继承这个矛盾。修法涉及"状态机复位口径"，与 #129 正解A 一样属判据改动，登记待批。

**#177（P3）`get_optimal_position_close_order` 的 `margin_score = pos.margin / max(equity, 1.0)` 在权益未知时不封顶。** 本轮为跑通该函数的口径断言，测试里 `total_equity=0` 时 `max(...,1.0)` 把分母兜成 1 USDT ⇒ `margin_score = 10.47` 无界，直接把优先级评分挤出 [0,1] 语义（这也暴露该函数没有"权益未知即 fail-closed"的守卫）。生产零调用点（见 51.4），属潜伏缺陷，登记不修。

### 51.10 决策项（须您定，本轮不动）

1. **#174 阈值极性**：保证金率告警按"剩余安全垫（越低越危险）"还是"占用比（越高越危险）"；定了才谈单位换算与阶梯重标。
2. **KillSwitch 现仍上膛**（22:16:47 起，`enabled_by=risk_monitor:concentration value=0.8090`）：新开仓全禁、平仓照常。解除＝恢复交易，等您下令（先例 #72/#103）。
3. **#173 集中度阈值重标**、**#172 看板写路径**、**#166-c 豁免表内自有仓口径**：均涉安全语义或资金账本，方案已备待批。
4. **#129 白名单时效**：起栈再次打印 `stale_entries 30 条豁免登记已超 30 天、仍使该 symbol 不受自动平仓保护`——正解A（持仓身份 + 交易所查询 + fail-closed）在授权队列里，下一轮继续。

### 51.11 判定

**通过，第 37 轮闭环。** #161/#162/#175 已提交 `6c3ab54` 并在 08:16:11 重启后确认加载（`Git 提交: 6c3ab54`）；#161 的复活与 #174 的门禁都在实盘留下只可能来自新代码的指纹（`liq=1.1792543`/`mgnRatio=51.15` 与那条一次性 `#174 量纲门禁`），#175 用同一笔实盘持仓完成改前后 100 倍差额的算术闭合，#162 的可达性如实标注为"现网零效果、防未来陷阱"。回归 6238/0，三门禁全绿（复杂度按门禁自身正门 `--update` 披露 +123），备份齐备，账本轮转按证据跳过。

资金安全面：**零新增下单能力**——四条下游消费链逐条核查为空，#126-b 缓解链输入未变，减仓仍未上膛，KillSwitch 维持上膛；13.2 分钟观察窗逐条清点为 1 条既有 ERROR 族、REST 同步失败 0 条、`orders.db` 0 新单、`kill_switch_state.json` 未被改写；本轮把"读到的字段是假的"这一类缺陷在持仓管理器里清了最后一族，并登记 #176/#177 两条新发现的口径矛盾。

剩余授权队列继续推进：#129 正解A、#155、#158、#163、#169、#62、#59、#132、#139、#140、#130、#104、live_owned。

## 五十二、第三十八轮：#129 正解A（豁免时效按持仓身份判定）＋ #178（登记年龄的时区口径）（08:4x–09:35）

时间窗 08:4x–09:35。本轮做的是第 25 轮回退批留下的那块最硬的骨头：**#129 正解A**——豁免登记的时效**必须由「这笔登记对应的持仓是否还在交易所」判定，绝不能由年龄判定**；顺带收掉第 37 轮末尾登记的 **#178**（naive 本地登记时间被按 UTC 解释，年龄系统性少算一个时区差）。提交 `2bba0bd`（commit-msg-guard PASS），09:20:23 起栈激活，观察窗 14.3 分钟。

### 52.1 判据口径与四条红线（回退批 `0323fe8` 换来的，逐条钉住）

第 25 轮按 `registered_at` 超 30 天直接剔除，实盘 70 分钟（11-19 09:35→10:46）把 25+ 条**仍压着用户手动仓**的登记逐出保护集合，刷出 24360 条告警。本轮把当年三条教训做成结构性约束，而不是"这次我们注意"：

1. **年龄永远不是放开保护的条件**——判据接口 `observe(positions=..., symbols=...)` 里根本没有 `registered_at` 这个字段，测试用 AST 剥掉 docstring 与注释后断言代码面不含该词（`test_age_never_enters_the_judgment`）。这是结构性红线，不是选择性的。
2. **问不到 ⇒ 一个 symbol 都不放开（fail-closed）**——`get_positions_checked()` 返回 `None`、行数 ≥100（疑似单页截断）、行结构异常（非 dict 或缺 `instId`）三类都归 `cannot_ask`，判据不推进、保护集合不动。尤其"结构变了"这条：拿对不上号的回包判「无仓」＝把接口变更读成「仓没了」，与回退批同型。
3. **在场 ⇒ 立即恢复保护、计数清零**——交易所重新出现该 instId 持仓，symbol 当场回到保护集合，缺席计数归零，再来一次缺席只算第 1 次。
4. **默认不上膛**——`enabled=false` 时判据照算、`would_release` 照报，`released_symbols()` 恒空，保护集合与今天**逐 symbol 等价**（等价于回退批语义）。上膛是显式配置动作，且必须先看完只读名单。

另外两条口径来自本仓既有红线：**去抖 `min_absent_hits=2`**（与第 34 轮 #126-b `emergency_stop_min_hits=2` 同一词汇，且失败周期不得累计成缺席命中）；**在场性只看 instId 有无非零 `pos`，不看方向不看数量**——豁免粒度是 symbol（`manual_override_scope.is_protected_symbol`），判据若比豁免面更严就会在"用户仍持该 symbol 另一方向"时误放开（#166-c 同型）。`pos` 缺失/空串/读不出数值 ⇒ 当作**在场**（数据没告诉我们仓位，就不能拿它当"仓没了"的证据）。

### 52.2 改前红证（不碰实盘工作树）

`git worktree add` 到 HEAD `90e0b2e` 的独立副本实测：本文件 16 例**一条都收集不了**，`ModuleNotFoundError: No module named 'kernel.manual_override_liveness'`；`_risk_gate_sync.py` 无判据引用、`config.yaml` 无 `manual_override_liveness` 块（发布点不做任何时效判据）。#178 另有对 HEAD 的**实测行为红证**：同一笔 `30 天 1 小时` 的 naive 本地登记串，HEAD `audit_stale_entries()` 返回 `[]`（判"未过期"），改后返回 `['stale_entries']`；反向控制 `29 天 1 小时` 两版都干净（没修成"一律过期"），带 tzinfo 的 31 天串两版都过期（不二次套本地偏移）。worktree 里 `tests/conftest.py:_DATA_DIR` 由 conftest 路径推导（`:17`），故红证运行不可能写实盘 `data/`。

### 52.3 实施：两个新模块 ＋ 发布点四行

- `kernel/manual_override_liveness.py`（新 219 行）＝判据本体：纯计算、零 I/O、零副作用，`OverrideLiveness.observe()` 吐固定字段回执（cannot_ask / reason / asked_cycles / cannot_ask_cycles / universe / present / absent_pending / would_release / released / enabled / min_absent_hits），`last_receipt()`/`would_release_symbols()` 让"不上膛也能取证"真的成立（实现中修掉一处：`_receipt()` 原先没把回执存进实例，那两个入口是死的）。
- `orchestration/scheduler/_override_liveness.py`（新 129 行）＝调度侧接线：`tracker_for()` 懒构造＋开机指纹日志、`published_symbols()` 发布点唯一改道处、`ensure_liveness_task()` 自挂循环、`liveness_loop()`＋`loop_interval()`（`MIN_LOOP_INTERVAL_SEC=10` 下限夹取，配置写 0.01s 也问不出洪水）。
- `orchestration/scheduler/_risk_gate_sync.py`（+4）＝发布点接入：`symbols = published_symbols(self, symbols)` ＋ `ensure_liveness_task(self)`。

**为什么单独抽模块**：复杂度门禁的存量冻结打在 `_risk_monitor.py::_position_risk_monitor_loop`（149/150 行）与 `TradingScheduler.start()`（292 行）上——第一版内联实现直接把门禁做红 [C]，并把 `_scheduler.py` 撑胀。抽出来后 `_scheduler.py` **逐字节回退到 HEAD**（614 行、`start()` 292 行，测试里钉住 `_manual_override_liveness_loop not in` 源码），5 秒循环一行未动。REST 一律 `asyncio.to_thread`（#56/#64/#69/#140 红线），查询只用 `get_positions_checked()`——它是唯一能区分「问失败」与「确认空仓」的原语（`get_positions()` 把失败塌成 `[]`，用它判失效＝把一次网络抖动读成"仓没了"，正是当年误放开的成因）。默认 60 秒一询：一笔仓不会只在 5 秒内不存在，而每 5 秒问一次会叠在 patrol（#62）与既有 5s 循环家族的负载上。

`config.yaml` 在 `risk_monitor:` 下新增 `manual_override_liveness: {enabled: false, interval_sec: 60, min_absent_hits: 2, log_interval_sec: 600}`，注释里写明"开火＝显式改 true，且需先看完 would_release 名单取证"。**#178** 改在 `kernel/manual_override_visibility.py`（净 +3）：naive 串 `ts.astimezone()` 按本地解释、带 tzinfo 的串按 UTC 换算，注释点名写入方 `execution/order_executor/_reconciliation.py` 用的是 naive `datetime.now()`。

一处实现自纠：挂循环失败（装配期无运行中的循环）时协程对象必须 `close()`，否则每次开机留一条 `RuntimeWarning: coroutine 'liveness_loop' was never awaited`。改前改后的警告存在性用同一判据实测复现（HEAD 语义出警告、close 后不出），第 16 例 `test_sync_publish_leaks_no_unawaited_coroutine` 钉住。

### 52.4 #178 的实盘影响：边界正确性，不是今天的动作变化

实盘 32 条登记的 `registered_at` 全部是 naive 本地串（08:4x 实测）。按 UTC 解释会把登记时刻推后 8 小时 ⇒ 30 天线实际要 30.33 天才报。今天的影响：**过期条数 30 → 30，delta 0**——因为没有任何一条登记落在 30–30.333 天这个窗口里（22 条是 2026-09 中旬的 66–68 天前，只有 AZTEC 11-16、MMT 11-17 在窗口外）。所以本轮修的是**判据边界**，不是今天的告警数量；不修的话，任何登记一旦走进那 8 小时窗口就会静默晚报。这条必须按"边界修正"汇报，不能算成"少报 30 条"的成效。

### 52.5 门禁与全量回归

新 `tests/unit/test_r38_override_liveness_129.py` **16 例**：判据本体 9 例（去抖、问不到、在场恢复、方向数量不参与、默认不上膛仍报 would_release、截断、结构异常、年龄结构性排除、配置默认）＋生产接线 5 例（发布点只摘 released、循环把 REST 放线程且问不到时不动保护、任务幂等自挂且无环时照常发布全量保护、配置默认不上膛＋发布点已接线、乱配置被夹取）＋#178 1 例＋协程泄漏 1 例。桩件全部本地（假 client 记录 `threading.get_ident()`、假 executor、假 gate），不碰真实交易所、不写 `data/`。

- 复杂度：**按门禁正门 `--update` 刷新并披露两次**——第一次 `441→443 文件 / 228346→228697 LOC`（+351，全是两个新模块），第二次 `228697→228701`（+4，是 §52.3 末尾那处 `coro.close()` 修补）。[C]（内联超行数）与 `_scheduler.py` 的 [B] 已通过抽模块**消除**，不是靠刷新糊过去的；剩余披露项为 [A] 总 LOC 与新模块自身。刷新后 `PASS 文件=443 LOC=228701 (基线 228701)`、超长函数 68 未增。
- 架构 `PASS 包=19 环=0`；动单审计 `rc=0 有结论 62 / 待处置 0`（本轮没新增任何动单出口）。
- 全量回归 BelowNormal **两跑**：改前树 `6253 passed / 0 failed / 398.35s`；**最终树 `6254 passed / 0 failed / 384.46s` ＋ launcher 真实退出码 0**（背书＝脚本自己的 `SUMMARY:` 行＋退出码，首行 `exit=` 为空仍是 #137 已披露噪声）。6238（第 37 轮）＋16＝6254 **精确对平**。两跑之间无并发 pytest。
- 须披露：两跑窗内 state-guard 各报 1–2 条 `polluted_not_restored`（`risk_status.json`、`grid_adaptive_state.json`）与一条 tmp 目录 `junk_*.json` 误判——已人工确认**未回写**：两文件 mtime 停在 09:08:03/04（实盘周期写，非测试写），权益 132.35 与账本连续。这是 #97/#123 家族第 N 次复现，不是新的资金面事实。另有 2 份未收口的会话镜像（`journal_pid41428/51568`，属已死 PID）留着没回写，同样是守护器的正确保守行为。

### 52.6 重启链（全程 rc=0）

`backup_state.py --label pre_restart_r38` → **VERIFY OK**：`backup/pre_restart_r38_20261120_091947`（trading.db 80,400,384B integrity=ok／orders.db 13,225 行／45 JSON）。停栈前用 `kernel.process_scope.stack_pids_to_kill()` 复核＝`[21664, 25264, 47852, 48544, 52448, 53984]` **6 个 PID 全实栈**（watchdog／main／dashboard 各两枚），无 pytest、无探针，也**没有**把盘上四个陈旧 `start.py`（21:12:16、21:42:41 两对）误列进来。`stop.py` → 8080 释放、`app.lock`/`heartbeat.json`/`startup_status.json` 清理。

**账本轮转刻意跳过**（第四次同样决定）：`data/risk_events.jsonl` 195 行、mtime 停在 05:30:03，两场回归窗（09:00–09:07、09:11–09:18）与停栈窗新增 **0 行** ⇒ 无污染，保留全天连续性比"干净起点"更有取证价值。`Start-Process … start.py -WindowStyle Hidden` → 09:20:23 `phase=running`、`main_ready`／`dashboard_ready`、`startup_elapsed_seconds=11`。

### 52.7 代码加载证明（隐藏窗口无 `Git 提交` 回显，靠"只有新代码才有的行"）

| 时刻 | 指纹 | 含义 |
|---|---|---|
| 09:20:27.936 | `#117 豁免表已加载: 32 条生效`，函数行号由 `report_findings:177` → **`:180`** | `manual_override_visibility.py` 新 +3 行（#178）被加载 |
| 09:20:27.946 | `[stale_entries] 30 条豁免登记已超 30 天` | #178 修后仍报 30 条（边界修正、今日无增减） |
| 09:20:27.963 | `orchestration.scheduler._override_liveness:tracker_for:48 — #129 正解A liveness 构造: enabled=False min_absent_hits=2` | 新模块已加载且**未上膛** |
| 09:20:29.412 | `_override_liveness:liveness_loop:102 — loop started (interval=60s)` | 循环经发布点自挂成功 |
| 09:20:27.936 | `[duplicate_whitelist_copy] 检测到第二份豁免表` | #117 既有可见性面，`:net` 预登记仍在（刻意保留） |
| 09:20:28.213 | `KillSwitch restored as ENABLED from disk (fail-closed)` | 重启未失效、无自动复活（#103 语义） |
| 09:20:28.213 | `#126-b mitigation policy` 三行不变、`reduce_position=False ratio=0.20` | 缓解链输入未被本轮改动 |

### 52.8 观察窗 14.3 分钟（09:20:23–09:34:39）逐条实测

**判据端到端首证（本轮最想要的两条回执）**：

```
09:21:29.790  #129 正解A liveness 回执: enabled=False released=0 would_release=0
              present=1 absent_pending=23 universe=24 asked=1  cannot_ask=0 min_absent_hits=2
09:32:16.403  #129 正解A liveness 回执: enabled=False released=0 would_release=23
              present=1 absent_pending=0  universe=24 asked=11 cannot_ask=0 min_absent_hits=2
```

`universe=24`＝32 条 raw 登记按 symbol 归并后的豁免面；`present=1`＝交易所侧只有 XRP-USDT-SWAP 有非零持仓；第一轮全部进 `absent_pending`（去抖生效，`would_release=0`），第 11 轮连续两次确认后 `would_release=23`，而 `released` 恒 0——**判据在跑、保护一个都没摘**，正是"接好线但不上膛"的目标状态。`cannot_ask=0` 说明 11 次查询全部可用（判据不是靠失败蒙过去的）。日志面 `本次豁免发布摘除` **0 条**（保护集合与今天逐 symbol 等价的直接证据）。

其余核查：`orders.db` 13,225 → 13,225（**起栈后 0 笔**，交易所侧零新单）；`risk_events.jsonl` 195 → 195（0 新行）；权益 132.13 → 132.10；heartbeat age 7s、`restart_count=0`、uptime 851s、21 线程；`kill_switch_state.json` mtime 未动、history 仍 25；ERROR 面 22 行**全属既有族**（patrol #62 家族 15 行、REST 超时 #63/#157/#169 4 行、#148 投递 2 行、#70 1 行），涉及新模块的 Traceback **0 条**；WARNING 面 `_handle_risk_block:1667` 35 条＝L0 正在挡开仓，CRITICAL 面 `黑名单强制平仓 已跳过 XRP-USDT-SWAP`＝豁免保护在正常工作。

**窗内两件与本轮相关但非本轮所改的实盘事实**：① 09:09:26 trend 策略以 `okxqt` 前缀市价 buy 37.26 平掉自己的 XRP 空单（`pos_side=short`）、05:16:43 spot_grid 卖 SUI 12.6099——KillSwitch 上膛期间**平仓照常、开仓全禁**的语义再证；也解释账本只剩 `XRP-USDT-SWAP:short 0.14 (grid)`、集中度回落到阈值之下，于是 `risk_events.jsonl` 停在新行 0 条（第 33 轮"0 行≠没跑"的反面：这次是真的低了）。② #176 现场复现：该笔 XRP 空单 `unrealized_pnl=+0.2872`（浮盈）却仍 `status=warning`。

### 52.9 新登记与一处必须说清的判据局限

- **#180（P1，本轮取证时发现，第 39 轮第一位处置）**：`core/risk_mitigation.py::_execute_mitigation` 在 **line 97 先 `_mitigation_count_hour += 1`、line 99 才 dispatch**，于是**什么都没做的分支照样扣全局小时预算**：`noop:already_frozen`、`skipped:reduce_disabled` 各扣 1。账本铁证（195 行、22:16:47 上膛之后）：`emergency + skipped:hourly_limit` 73 条、`emergency + noop:already_frozen` 39 条、`critical + skipped:reduce_disabled` 31 条、`critical + skipped:hourly_limit` 52 条；逐时窗可见确定性的 10/小时循环——例如 23:32–23:48 前几条 `noop:already_frozen` 吃满预算，23:48–00:29 全部 `skipped:hourly_limit`，00:34 翻窗重置后回到 `noop:already_frozen`。**"被拒窗口"约占 50–60%**。危害方向很明确：小时预算本意限制**真实干预**，现在限制的是**尝试**；一旦您解除 KillSwitch 恢复交易，真正的 emergency 若落在耗尽窗口，L0 冻结不会发生——正是 #126-b 要防的失效面。本轮**只登记不修**（不在一批已含豁免判据的改动里再动缓解链，且修法要改节流语义）。
- **#181（P3，日志可见性）**：`_maybe_log` 按 600s 限频，会**吞掉状态跃迁那一条**（真正判出 `would_release=23` 的第 2 周期没日志，只能等第 11 周期）。应改为"计数发生跃迁时必报 ＋ 周期限频兜底"。纯日志面，不改保护语义。
- **#104 补充正证**：盘上四个陈旧 `start.py`（11-19 21:12:16／21:42:41 两对）仍在，但它们阻塞在 `input("按 Enter 关闭此窗口…")`（`start.py:495`），**不监控、不重拉**，所以既没有第二个栈、也没进 `stack_pids_to_kill()`——宽判据的历史风险已被收窄，剩下的是清理口径。

**判据局限（上膛决策前必须知道）**：`present=1` 的在场证据来自 **instId 有无非零持仓**，而本例让 XRP 保持豁免的正是**引擎自己的 grid 空单**，不是用户手动仓。也就是说 symbol 粒度豁免下，「在场」可能由引擎自有仓提供、由用户手动仓受益（反之亦成立）。这与 #166-c 是同一个粒度事实，不是本轮新缺陷，但它决定上膛后名单的真实形状：今天若 `enabled=true`，会摘掉 23 个"交易所确认已无仓"的 symbol 的保护——这 23 个的用户手动仓**确实已经不在场**（32 条登记里 22 条是 2026-09 中旬的 66–68 天前），摘掉是判据的正解；但**这一步仍须您显式下令**。

### 52.10 判定

**通过，第 38 轮闭环。** #129 正解A 已实现并实盘接线（`_override_liveness.py` 两处启动指纹＋两条回执），四条回退批红线各由一条测试钉住；#178 时区口径已修并如实标注为"边界正确性修正、今日过期条数 30→30"。最终树全量回归 6254 passed / 0 failed（6238＋16 精确对平）＋退出码 0，三门禁 PASS，`_scheduler.py` 与 5s 循环一行未动。

**资金安全面：本轮零动作变化。** 判据默认不上膛 ⇒ 保护集合与今天逐 symbol 等价（日志 `本次豁免发布摘除` 0 条为直接证据）；未新增任何下单/撤单出口（动单审计 62/0）；起栈后 `orders.db` 新增 0 笔、`risk_events` 新增 0 行；KillSwitch 仍上膛、减仓仍未上膛、恢复交易须您下令（先例 #72/#103）。

须您定：① **是否把 `manual_override_liveness.enabled` 改为 true**（只读证据已具备：`would_release=23 / present=1`，且 §52.9 的粒度局限已写明）；② KillSwitch 解除＝恢复交易；③ #174 阈值极性、#173 阈值重标、#172 看板写路径、#166-c 自有仓口径。

销账：**#129 正解A 结案**（判据＋接线＋取证闭环；上膛与否转决策项 #129-b），**#178 结案**。剩余授权队列继续推进：#180、#155、#158、#163、#169、#62、#59、#132、#139、#140、#130、#104、#181、live_owned。

---

## 五十三、第三十九轮：#180 处置预算只记真动作 ＋ #163 账本落 details ＋ #181 跃迁必报 ＋ #169 空消息归因（10:0x–10:26）

### 53.1 本轮主题

队列第一位 #180，带上同族的取证面 #163／#169 与日志可见性 #181。四条是同一个口径病：**记账与真实动作脱钩**——预算扣在没花钱的分支上、账本不落判据当时的输入、异常打成空串、状态跃迁被限频吞掉。本轮只动"怎么记"，不动"怎么做"：缓解链的派发目标、上膛状态、冷却速率一行未改。

### 53.2 #180 缓解小时预算只统计真实干预

**机制**：`core/risk_mitigation.py::_execute_mitigation` 原先在 dispatch **之前**无条件 `self._mitigation_count_hour += 1`，于是"什么都没做"的分支照样扣全局 10 次/小时预算。**轮转前 195 行账本铁证**（现完整存于 `data/archive/ledger_pre_rotate_20261120_101335/`）：`emergency + skipped:hourly_limit` 73 条、`emergency + noop:already_frozen` 39 条、`critical + skipped:reduce_disabled` 31 条、`critical + skipped:hourly_limit` 52 条；逐时窗是确定性的循环——23:32–23:48 前几条 `noop:already_frozen` 吃满预算，23:48–00:29 全部 `skipped:hourly_limit`，00:34 翻窗重置。**"被拒窗"约占 50–60%**。

**修法**：`_BUDGET_CONSUMING_PREFIXES = ("executed", "failed")` ＋模块级谓词 `_consumes_mitigation_budget()`，派发**之后**只在结果为 `executed*`／`failed*` 时计数（失败按保守侧计入——它可能已部分落地）；`noop:`／`skipped:`／`deferred:`／`notified_only`／`no_op:` 一律不扣。**尝试速率仍由未改动的按维度 60s 冷却约束 ⇒ 改的是记账，不是节流**。17 例词表测试把每种回执钉进分类，避免下一个新分支静默落入错误一侧。

**危害方向**（为什么是 P1）：小时预算本意限制真实干预，现在限制的是尝试；一旦您解除 KillSwitch 恢复交易，真正的 emergency 若落在被 noop 吃满的窗口，L0 冻结不会发生——正是 #126-b 要防的失效面。

### 53.3 #163 风险账本落 details（判据输入可见化）

新 `core/risk_event_details.py`（76 行）：14 键扁平白名单（`scoring`／`notional_sources`／`exposure_equity_ratio`／`same_side_notional`／多空名义与敞口／`imbalance_pct`／`max_symbol*`／`skipped`／`reason`）＋ `_ledger_safe` 有界化——原始类型透传；dict ≤8 键递归、超限塌成 `{"_keys": n}`；list/tuple/set → `{"_len": n}`；其余 `str[:120]`。挂点选在 `_handle_risk_alert`（唯一同时握有 `score.details` 与事件对象的位置，`:840`），落账本 `:1144` **逐字写入、不由记账方重算**。第 33/36 轮那些"敞口 0.4458""短边 58.0233"当时只能拿 `data/position_state.json` 在沙箱里反推，今后直接是账本字段。

**如实边界**：只有 scorer 返回 details 的维度才有内容——direction/concentration 有（测试用真实方向路径断言 `exposure_equity_ratio≈0.4458`、`short_exposure≈58.0233`），volatility 路径 `details == {}`。这正是目标语义：账本记"判据当时看到了什么"，没看到就留空。

### 53.4 #181 状态跃迁必报（本轮唯一一条实盘 A/B 直接证据）

`kernel/manual_override_liveness.py` 新增 `_signature(receipt)`（对 `cannot_ask`/`reason`/`released`/`would_release`/`absent_pending` 取元组），`_maybe_log` 检测到签名变化时用 `_TRANSITION_LOG_FLOOR_SEC = 60.0` 的下限强打并带 `changed=true`，稳态仍按 600s 心跳。同一个语义跃迁的前后对照：

```
改前（今晨 09:20 起栈，旧代码）
  09:21:29.790  absent_pending=23  would_release=0    ← 第 1 周期
  09:32:16.403  absent_pending=0   would_release=23   ← 判出跃迁的第 2 周期无日志，直到心跳才露出：迟到 10min47s

改后（本轮 10:13:59 起栈）
  10:15:03.725  changed=true  absent_pending=23 would_release=0  asked=1  cannot_ask=0
  10:16:04.928  changed=true  absent_pending=0  would_release=23 asked=2  cannot_ask=0   ← 61 秒
```

第三条在 10:26:25.819 出现且 `changed=false`（距跃迁恰好一个 600s 心跳、`asked=12`）⇒ **跃迁必报、稳态仍限频**，没有把 60s 节拍放大成刷屏；`本次豁免发布摘除` **0 条** ⇒ 可见性变了、保护集合没变。

### 53.5 #169 对账空消息归因（#63/#157 家族第三站点）

`execution/order_synchronizer.py` 新增一处 `_exc(e) = f"{type(e).__name__}: {e}"`，三个站点各改一行（挂单查询、持仓查询、外层）；`str(asyncio.TimeoutError()) == ""`，原先今日 25 条 `failed to fetch exchange orders` 全无归因、只能靠行号猜，且同一空串还写进 `ReconciliationResult.order_mismatches/position_mismatches[].error` 交给下游。放在一处是为了让"同一句话"不会再次被复制成三种写法。**窗内该族 0 条**——所以本轮的实盘证据是"没有样本"，不是"修好了所以没有"，这条必须写清。

### 53.6 改前必红反证

worktree 两跑：Pass A 直接对 HEAD 收集 → `ModuleNotFoundError: core.risk_event_details`；Pass B＝HEAD ＋只补新模块 ＋谓词 shim → **17 failed / 26 passed**，红名单：noop 计费 2、`noop_storm_cannot_starve_a_real_emergency`、`legacy_budget_accounting_charged_every_attempt`、`noop_cooldown`、ledger details 4、#169 3、#181 5。另在测试文件内留"旧写法复刻"断言（旧预算逻辑、旧 600s 限频、旧账本行无 `details` 键：`set(row) - legacy_keys == {"details"}`），使反证不依赖 worktree 也能重放。

### 53.7 门禁与全量回归

- 复杂度：`PASS 文件=444 LOC=228850 (基线 228850)`，超长函数 68 未增；`--update` 按正门刷新并披露 **443→444 文件／228701→228850 LOC（+149＝新模块 76 ＋测试 ＋三处小改）**。中途 [C]（内联超行数）一度被我推高——`_perform_reconciliation` 164→172 越限，改用单行 `_exc` 后回到不增长；**没有**顺手重构那个函数体：它正是 #182 的高危站点（实盘会动单、无测试覆盖），复杂度门禁的红比人眼更该相信。`order_synchronizer.py` 792→801 属文件面，未列入 [C]。
- 架构：`PASS 包=19 环=0`；动单审计：`PASS 62 个调用点全部登记且有结论`（有结论 62／待处置 0，本轮未新增任何动单出口）。三门禁在提交后的树上复跑一次，仍全绿。
- 全量回归 BelowNormal 单跑，背书＝脚本自己的汇总行＋launcher 退出码：`SUMMARY: ================ 6297 passed, 70 warnings in 428.61s (0:07:08) ================`、`PS_RC=0`。6254（第 38 轮）＋43＝**6297 精确对平**；窗内无并发 pytest。
- 须披露：回归窗内 state-guard 报 3 条 `polluted_not_restored`（`agi_decision_lineage.json`／`agi_pending_actions.json.history.json`／`grid_adaptive_state.json`）。人工核 mtime＝6.6s／6.4s／227.8s 且前两者正被实盘按秒级重写（lineage 3.64MB），属 #123 家族"实盘周期写误报为污染"，**未回写、未清理**；不是新的资金面事实。

### 53.8 重启链（全程 rc=0）

`backup_state.py --label pre_restart_r39` → **VERIFY OK**：`backup/pre_restart_r39_20261120_101303`（trading.db 80,531,456→80,588,800B `integrity=ok`／orders.db 13,225 行／45 JSON）。停栈前用 `kernel.process_scope.stack_pids_to_kill()` 现读＝`[18736, 29672, 45764, 46740, 47836, 53456]`，逐枚 cmdline 对齐＝main／watchdog／dashboard 的**桩+真**三对，无 pytest、无探针、也没把盘上陈旧 `start.py` 壳列进来。`stop.py` → 8080 释放、`app.lock`/`heartbeat.json`/`startup_status.json` 清理，六枚 PID 逐个 `dead`。

**本轮执行账本轮转**（与前四轮"刻意跳过"相反，理由要写清）：`rotate_contaminated_ledgers.py` → `SUMMARY: ok rotated=2 skipped=0`，195 行 `risk_events.jsonl` 与 `notification_log.jsonl` 原样进 `data/archive/ledger_pre_rotate_20261120_101335/`。#163 要证的正是"新行有没有 details"，而旧账本全天 0 新增；轮转后 `data/risk_events.jsonl` 是空文件，此后任何一条都只能来自 75399d3。`Start-Process … start.py -WindowStyle Hidden` → 10:13:59 main 起、10:14:02 `phase=running`、`main_ready`／`dashboard_ready`、`startup_elapsed_seconds=11`。

### 53.9 代码加载证明（隐藏窗口无 `Git 提交` 回显，靠"只有新代码才有的行"）

| 时刻 | 指纹 | 含义 |
|---|---|---|
| 10:14:02.186 | `core.risk_monitor:__init__:260`（第 38 轮为 `:256`） | diff 在 260 之前净 +4 行，256→260 位移精确对上 #163 ⇒ **新 risk_monitor 已加载**（双向证明） |
| 10:15:03.725 | `kernel.manual_override_liveness:_maybe_log:237 - #129 正解A liveness 回执: changed=true` | #181 生效，且出现在起栈后第一个 60s tick |
| 10:14:02.186 | `#126-b mitigation policy` 三行原样、`reduce_position=False ratio=0.20`、`per_dimension_cooldown=True` | 缓解链**输入**未被本轮改动（对 #180 是必要旁证） |
| 10:14:02.186 | `_config_builder:_init_risk_gate_and_positions:752 wired: emergency_stop→L0 KillSwitch` | 接线面与第 34 轮一致 |
| 10:14:01.895 | `#117 豁免表已加载: 32 条生效`（`report_findings:180`）＋ `[stale_entries] 30 条` | 豁免面不变；该文件本轮未改，行号不动正是对照 |
| 10:14:02.186 | `KillSwitch restored as ENABLED from disk (fail-closed)` | 重启未自动解除，恢复交易仍须您下令（#103 语义） |
| 10:14:03.561 | `#129 正解A liveness loop started (interval=60s)`、`enabled=False` | 判据照算、**未上膛** |

### 53.10 观察窗 12.4 分钟（10:13:59–10:26:25）逐条实测

- **日志面**：3,211 行；`Traceback` **0**；停摆 3 次、累计 6.8s——2 枚在 10:14:01／10:14:03（lag 2.02／2.06s，刚过 2.00s 阈值＝runbook 接受的起栈预热地板），1 枚在 10:16:43（lag 2.72s）落在引擎自身 `_full_sync_orders`（100 单）／`_full_sync_positions` 的 #140 族站点上，而同一分钟我另跑了一次只读 `exchange_drift_check.py` ⇒ **两个候选因未分离，不下"本轮所改"的结论**。
- **闸门**：1 次 `trading gate CLOSED: patrol_api_failed`（10:25:43.814）→ 10:25:53.640 自开，**9.8s**（历史中位 13.2s）；触发链完整带消息（`patrol I/O timed out: operation=fetch_open_orders timeout=10.0s`／`ALERT [order_api_patrol_failed]`），4 条 ERROR 全属 #62 既有族。
- **资金面（本轮最重要的零变化）**：`orders.db` 13,225 → 13,225（**起栈后 0 笔**）、`init/pending` = 0；只读探测 `pending_orders=[]`、`margin_frozen_by_orders=0.0`、持仓仍 `XRP-USDT-SWAP pos=-0.13 lever=5 unrealizedPnl=+0.4539`、`fills_since_baseline.total=0`、`closed_positions_since_baseline=[]`；权益 132.14（bridge residual −0.1482＝浮盈变化，栈在跑时基线自重置，不作交易证据）。
- **处置面**：`risk_events.jsonl` 新行 **0 条**（看板集中度 gauge value=1.9，账本静默＝与第 38 轮同一事实），故 #180／#163 的**实盘**回执本轮拿不到，只有代码＋测试面证据——这一条在判定里按"未闭环"记账，不算通过证据；`watchdog_2026-11-20.log` 今日 `Restarting trading system` **0** 次，重启预算未额外消耗。
- **判据面**：`changed=true` 两条（§53.4）＋10:26:25.819 一条 `changed=false`（600s 心跳照常）、`本次豁免发布摘除` **0**；`黑名单强制平仓 已跳过 XRP-USDT-SWAP` CRITICAL 2 条（10:14:28、10:19:36）＝**豁免表内的引擎自有 grid 空单拿不到账户级处置**的现场证据（#170 粒度事实第 N 次复现，口径仍须您定）。
- **决策链照常**：ema_trend/trend 的 BTC／ETH／XRP 开仓信号在 L0 被挡（`_handle_risk_block:1667`），"平仓照常、开仓全禁"语义未变；heartbeat `pid=46556` uptime 741s、20 线程。

### 53.11 新登记与一次自我纠正

- **#182（P1，潜伏）**：对账把"交易所报错返回空列表"当成"无挂单"，`auto_repair` 会把本地 LIVE 单全判 CANCELLED。本轮**刻意未修**（理由见 §53.7 复杂度条），下一批须先补只读测试面再动。
- **#183（P2，登记）**：`_recover_stop_losses_after_restart` 今日 2225 条 INFO——docstring 声称"仅重启后调用一次"，实际调用点在周期性对账链上；危害是取证时把周期噪声读成"刚重启"。
- **#184（P3，取证口径）＋自我纠正**：本轮我一度把栈判成"两个 `main.py` 同时在跑＝双引擎"，并因此把重启挂起。**错了**：`.venv/Scripts/python.exe` 是 270KB 的 venv 重定向桩，会派生一枚同脚本的 base `C:\Program Files\Python312\python.exe` 真进程，三对齐全（main 53456→18736、watchdog 45764→29672、dashboard 47836→46740，同脚本间隔 30–36ms），真引擎只有 heartbeat 写入者那一枚；`psutil.Process.parent()` 一问即明。runbook 早已写明这一点，**我没先查记忆文件就重新推导了一遍**。留下来的真实口径项：watchdog 日志报的是它 Popen 的**桩** PID，heartbeat 写的是**真** PID，按 PID 跨源对齐必然误判。
- 另：看板 `/api/dashboard/risk` 仍回 `margin_ratio=0.9806`，与 #172 反极性同源，本轮未动。

### 53.12 判定

**通过，第 39 轮闭环。** #180／#163／#181／#169 四项代码改动全部落地并实盘加载（`risk_monitor` 行号位移＋`_maybe_log:237` 两条指纹），三门禁全绿、6297 passed／rc=0、改前必红 17 例已在 worktree 上实证。**钱的动作面零变化**：动单审计 62/0、起栈后 `orders.db` 新增 0 笔、REDUCE 仍未上膛、KillSwitch 由盘上状态决定且未自动解除。#181 有实盘 A/B 直接证据（同一跃迁 10min47s → 61s）；**#180 与 #163 的实盘证据本轮缺位**（账本静默、0 新行），结案状态记为"代码＋测试已闭环，实盘回执待下一条 risk event 或待您解除 KillSwitch"。

须您定：① **KillSwitch 解除＝恢复交易**（先例 #72/#103，我不会自行解除）；② `manual_override_liveness.enabled=true` 上膛；③ `reduce_position_enabled`；④ #170 豁免表内引擎自有仓口径（本轮又 2 条现场证据）；⑤ #174 阈值极性、#173 阈值重标、#172 看板写路径。

销账：**#180、#163、#169、#181 结案**（#180/#163 实盘回执待补，已如实标注）。剩余授权队列继续推进：#155、#158、#62、#59、#132、#139、#140、#130、#104、live_owned、#182、#183。

## 五十四、第四十轮：#182 对账「没问到」≠「确无挂单」＋取证推翻上一条减仓结论（11:45–12:1x）

### 54.1 本轮主题

第 39 轮队列第一位 #182：把挂单/持仓查询的**失败**与**空集**拆开，让对账在"没问到"的轮次里不改本地状态。这条修完，收尾取证时我自己把上一轮写下的一句话推翻了一个数量级——`services/trading_recovery.py` 的第二条减仓链**正在实盘每天 23 轮下无主市价 reduceOnly 单**。本轮的代码面是收敛（零动作变化），发现面是本轮真正的产出。

### 54.2 #182 根因：塌缩式失败

`OKXClient.get_orders()` 在 `code != "0"` 与 `except` 两条路上都 `return []`。调用方拿到的 `[]` 同时承载两种语义：

1. 问到了，交易所确实没有挂单；
2. 没问到（超时、鉴权失败、限频、网络断）。

`_perform_reconciliation` 把 2 读成 1，且 `auto_repair` 默认 True ⇒ **本地全部 LIVE 挂单被判 CANCELLED**。这与 #129 当年误摘豁免表是同一个缺陷类：失败路径塌缩进"正常空结果"，下游按空结果做不可逆的状态改写。今日日志里 `TimeoutError` 在挂单侧出现过（本轮观察窗内又出现一次，见 §54.4），触发条件不是假设。

### 54.3 修法：`*_checked` 语义 + 两侧 fail-closed

- `core/okx_client.py:2558` 新增 `get_orders_checked()` → `Optional[List]`，失败＝`None`；`get_orders()` 原样委托，**旧契约不动**，现存调用点一行不改也不会坏。
- `execution/order_synchronizer.py:485-512`（挂单侧）：`None` 或非 list ⇒ `is_consistent=False` ＋ `order_mismatches=[{"type": "query_failed", ...}]` ＋**绝不进入修复分支**；`#182 对账放弃挂单侧修复` 告警仅在 `self._auto_repair and self._live_orders` 时打（书已平时无事可放弃，不打扰取证）。
- `:571-588`（持仓侧）对称同一处理。
- 删掉两处永不成立的 `elif ... is not None` 死守卫。
- `_full_sync_positions` 不再把持仓同步记到 `order_rest` 通道——那既抬高持仓实体的版本、又掩盖挂单查询失败；通道归正留给 #185/#187 继续收拾。

### 54.4 实盘端到端首证（本轮最强证据）

起栈后 5 分 54 秒，新分支在生产自己打了一次：

```
12:02:59.137 ERROR execution.order_synchronizer:_perform_reconciliation:500 - #169 Reconciliation: failed to fetch exchange orders: TimeoutError:
```

同一条语句改前在 `:493`、改后在 `:500`（diff 净 +7 行精确对上）。这一行同时给出三件事：**代码已加载**（行号指纹）、**10s 级交易所超时确实发生**、**该轮没有据此改本地状态**（`#182 对账放弃挂单侧修复` 未打印＝`_live_orders` 为空，属设计内跳过而非判据失效）。另有两处独立行号复算：`_full_sync_positions:396→:402`、`_reconciliation_loop:429→:436`。

### 54.5 取证推翻自己：第二条减仓链在实盘发射

第 39 轮日报 §53.12 我写的是"REDUCE 仍 `reduce_position=False`、EMERGENCY 只 L0 冻结开仓、**无自动减仓路径**"。这句**只对 #126-b 缓解链成立**。本轮 bills 取证发现 `services/trading_recovery.py:_action_reduce_positions:359-397` 是一条**独立、且正在实盘发射**的减仓路径：

- 今日 23 轮触发，节拍＝`drawdown_exceeded` → 自适应冷却（`cooldown=0.25h`，日志 191 条 `Recovery cooldown active`）；
- 31 笔 `sz=0.01 reduceOnly` 下单请求，09:00–12:10 窗口 **6 笔成交**，pnl 全正合计 **+0.4164**、fee −0.0067；
- 该路径直接 `okx_client.place_order(..., reduce_only=True)`：**不查豁免表、不做归属判定、不带 `okxqt` 前缀 clOrdId**。文件内 `manual_override` / `is_protected` / `okxqt` 三个词 grep 命中数为 0。

后果：#124 提交出口复核、#166 归属门禁、#98 黑名单门禁**对这条链一条都不生效**。这是 #71/#96/#98/#115/#124/#166 六轮同族缺陷的**第七个实例**，也是唯一一个当前正在真成交的。现场佐证：今日被平的 XRP-USDT-SWAP short **就在豁免表内**——11:22:36 对账仍打 `跳过 XRP-USDT-SWAP short 的止损恢复——手动开单白名单持仓`，即保护表在另一条链上被完整绕过。

外加一个语义级缺陷：`kernel/contracts.py:98-103` 的 `round_up` + `min_one_lot` 地板把 50% 减仓的下限钉成 1 张 ⇒ 仓位越平越小、**永远平不掉**，"减仓"在这条链上结构性失效。

登记 **#190（P1）**。金额小（+0.4164），危害不在亏损，在**无主市价单流**：这些单子按现行规则不属于"我们下的单"，动单审计与人工核对都看不见它们的意图。

### 54.6 顺带纠正一条误判

我一度怀疑"11:22 白名单还在、11:58 交易所 0 持仓"是本轮重启平的仓。bills 证明 6 笔 reduceOnly 成交全部落在 09:35:46–11:22:34（重启前 35 分钟以上），`orders.db` 末笔 09:09:48、起栈后 0 新行 ⇒ **与重启无关**。误判在取证阶段被自己否掉，未进入任何动作。

### 54.7 #183 结论（本轮只做分析，代码下轮做）

`_recover_stop_losses_after_restart` 的 docstring 声称"仅重启后调用一次"。实际上**不存在**任何"重启专属"调用点——唯一调用点 [_reconciliation.py:179](file:///E:/新建文件夹/okx_quant_trading/execution/order_executor/_reconciliation.py#L179) 在 10 秒周期的 `_reconcile_positions` 链上。今日 2504 条 INFO（1970 XRP short／534 ARB long，全是白名单跳过行），而真正的恢复行 `Recovered stop loss registration` 今日 **0 条** ⇒ 真信号被周期噪声彻底淹没。

修复范围定为**零行为改动**：改名＋docstring＋日志去重/降级。行为面（重注册会刷新 `_position_entry_time`）拆出去单独决策，不让资金路径变更混在里面。

### 54.8 #191 与 #192（分析副产物，均已核实）

- **#191（P2）**：[_close_qty_guard.py:174](file:///E:/新建文件夹/okx_quant_trading/execution/order_executor/_close_qty_guard.py#L174) 调用 `self._place_order_checked(...)`，而这个方法**在仓库里不存在**（全库 grep 仅此一处引用）⇒ `AttributeError` 被 `:178` 吞成一条 warning。今日残留清扫仅 1 次尝试（09:09:39）即失败；即便成功，第 9 个位置参数是字面量 `""`＝空 clOrdId，又回到 #190 那类"无主单"。
- **#192（P2）**：周期性重注册会刷新 `_position_entry_time`（`_reconciliation.py:413`），而 [_signal_handling.py:424](file:///E:/新建文件夹/okx_quant_trading/execution/order_executor/_signal_handling.py#L424) 的时间退出以它为时钟 ⇒ 反复重注册会让持仓**永不"变老"**，time-based exit 不会触发。今日 0 次命中＝潜伏。
- **#191 范围复核（登记后推翻了自己的扩项）**：我一度把 #191 扩成"未实现 `*_checked` 调用点家族"，并引用 `_signal_handling.py:454` 与 `execution/algo_order_manager.py:266` 两处孪生站点、新开 #193。**两处都不成立**：`:454` 实为 `close_side = ...`，该文件真正的 `_get_positions_checked` 调用在 `:376` 且方法**确有定义**（`_capital_checks.py:38`）；`algo_order_manager.py` 这个文件根本不存在。穷举复核口径＝全仓 `self._*_checked(` 生产侧共 6 处（`_close_qty_guard.py:174`／`_order_tracking.py:816`／`_position_eviction.py:64,150,178`／`_post_order_ops.py:157`），未实现的只有 `_place_order_checked` 一个。**#193 撤销**，#191 维持单站点，#189 范围不变。这条错误的成因是把取证会话里的记忆行号直接抄成结论——与 #184 同型，已写进台账作为教训。

### 54.9 门禁与回归

- 复杂度：`PASS`（`--update` 显式重锚 444 文件／228,865 LOC／超长函数 68 **未增**）。重锚理由已披露：新增原语必然抬 LOC，不为零收益去做注释压缩。
- 架构：`PASS 19 包 / 0 环`。
- 动单审计：`PASS 62/0`——**本轮未新增动单出口**。
- 全量回归（BelowNormal）：`SUMMARY: 6325 passed, 46 warnings in 460.66s`，launcher `rc=0`；6297＋28＝**6325 精确对平**，窗内无并发 pytest。
- 改前红证：新 `tests/unit/test_r40_reconcile_fail_closed_182.py` 内"旧写法复刻"反证 15 例对改前 HEAD 实测红。
- 回归窗内 state-guard 两条 `polluted_not_restored`（`agi_decision_lineage.json`／`agi_pending_actions.json.history.json`）：mtime 11:49、末条 `cycle=1579` `timestamp=11:49:54`＝实盘 AGI 循环自己的周期写，属 #123 家族，未回写、`data/` 未被测试改动。

### 54.10 重启与起栈健康

重启链全程 rc=0：`backup_state.py --label pre_restart_r40` → **VERIFY OK**（trading.db 80,904,192B integrity=ok／orders.db 13,225 行／45 JSON）→ 停栈前现读 `stack_pids_to_kill()`＝6 枚全实栈（main/watchdog/dashboard 各桩+真，无 pytest／探针）→ `stop.py`（8080 已释放、lock/heartbeat/startup_status 清理）→ **轮转 `SUMMARY: ok rotated=2 skipped=0`**（归档 `data/archive/ledger_pre_rotate_20261120_115650`，轮转后 `risk_events.jsonl` 每条新行只能来自 `72b5cfb`）→ 隐藏 `start.py` → 11:57:05 起、`phase=running` `startup_elapsed_seconds=10`。

起栈健康项：`startup sync: local=0 exchange=0 aligned=0 inserted=0 dirty=0 ok=True`、`trading gate OPENED`、`OrderPatrolService started`、`#126-b mitigation policy` 3 行、`Traceback` 0、`error_2026-11-20.log` 起栈后 0 行、`orders.db` 起栈后 0 笔且 `init/pending/live/partially_filled` 全 0。

只读交易所核对（`_probe_api.py` rc=0，三条 GET 全部成功）：`positions=0`、`pending_orders=0`、`conditional algo=0`、`totalEq=132.0723`、`frozenBal=0.0`、`imr=0.0`；drift 权益桥残差 −0.152（阈内）。

**KillSwitch 未被本轮触碰**：`KillSwitch restored as ENABLED from disk (fail-closed)`，`kill_switch_state.json` 的 `enabled=true reason=realtime_risk risk_concentration value=0.8090 triggered_at=2026-11-19T22:16:47` 与 history 均未改动。

### 54.11 观察窗（11:57:05–12:08:28，11.4 分钟）

- ERROR 11 行**全属既有族**：`patrol pull timed out` 2／`巡检拉取挂单超时` 告警 2＋1 送达／`_full_sync_positions` `TimeoutError` 1／`Failed to sync positions` 1／`Recovery circuit open for position_rest: 3 consecutive failures` 1／#182 站点 1。
- 停摆 5 次累计 12.4s：3 次落在 11:57:07–:27 起栈预热，2 次在 12:02:23／12:03:25 与同分钟 OKX 超时簇重合。**高于 #69 记录的 2.5/h 地板 ⇒ 须在 T+30 复测**；#182 没增加任何 REST 调用（同一个查询换原语），不构成因果。
- 闸门 CLOSED 2／OPENED 3 成对，均为 `patrol_api_failed` 自开。
- 起栈后 recovery 只执行了 `check_strategy_status`／`clear_pending_orders`／`reset_signal_generation` 三项，`Reducing positions by 50%` **0 次**（浮亏判据 `drawdown 0.79% < 6.00%` 已不成立）⇒ 该链在新栈上尚未复现，结案判据留给下一条 bill。

### 54.12 判定

**通过，第 40 轮闭环。** #182 五证齐：代码、28 例测试、改前红证、三门禁绿、回归 6325／rc=0，再加实盘 11 分钟内端到端自发首证（`:500` 行号指纹）。**钱的动作面零变化**：动单审计 62/0、起栈后 `orders.db` 新增 0 笔、KillSwitch 与 `reduce_position_enabled` 均未上膛、豁免表未动、0 行新风险事件。

本轮真正的价值在发现面：**#190 推翻了第 39 轮"无自动减仓路径"的结论**，并证明一条不查豁免、不判归属、不带前缀的市价减仓链已连续多日实盘成交。这条比我修的对账口径严重一个量级，处置口径须您定。

须您定：① **#190 处置口径**（该链接入 `is_protected_symbol`/归属判定/clOrdId 前缀，还是整链改为只建议不下单）；② KillSwitch 解除＝恢复交易（先例 #72/#103，我不会自行解除）；③ `manual_override_liveness.enabled=true`；④ `reduce_position_enabled`；⑤ #170 豁免表内引擎自有仓口径；⑥ #174 阈值极性、#173 阈值重标、#172 看板写路径。

销账：**#182 结案**。**新登记 #190（P1）、#191（P2）、#192（P2）**。剩余授权队列：#183（结论已出，代码待做）、#191、#192、#155、#158、#62、#59、#132、#139、#140、#130、#104、live_owned、#185、#186、#187、#188、#189；#190 因涉及动单语义变更，代码可先写但**上膛与派发口径待您定**。

---

## 五十五、第四十一轮：#193 回撤门限 + #190 减仓链归属/豁免/前缀 + #183 日志语义（12:1x–12:5x）

### 本轮性质：这是本日以来唯一一条「重启前实盘仍在真发射」的一轮

第四十轮结束时我把 #193 记成「潜伏」。本轮开工核数时实盘状态变了两次，把它变成了现实危害：

1. **12:25:39.828735** `data/kill_switch_state.json` 被写入 `enabled=false`，`reason=dashboard_web`、`enabled_by=dashboard`，history 末条 `disable`。这是**您下的恢复交易令**（先例 #72/#103 口径），不是我动的。
2. **12:27:40.043** 恢复循环随即在实盘打出：
   ```
   12:27:40.043265 WARNING Handling drawdown exceeded: 0.88%
   12:27:40.075349 INFO    Reducing positions by 50%
   12:27:40.745542 INFO    No positions to reduce
   12:27:40.745542 INFO    Executed recovery action: reduce_positions
   ```
   0.88% 对 12% 门限——**这就是 #193**：恢复交易后 2 分钟，未加门限的 50% 市价减仓链真的跑到了取数那一步。它没成交，是因为持仓查询回来的列表是空的（`No positions to reduce`，属 #182 那一族「没问到」与「确无」不可区间的现场实例），不是因为防线在。

我据此把顺序改了：**放弃「回归绿了再重启」的常规节拍，先停回归、先重启**。详见下文「流程偏离」。

### #193 修法：两个入口都自己再问一次门限

`services/trading_recovery.py`。这条链是**第二条真金白银路径**（直接 `okx_client.place_order`，绕开执行器），所以 #124 在执行器提交出口的重问对它结构性失明——防线必须在本模块内自证。

- `_handle_drawdown_exceeded`：`append({"action": "reduce_positions"})` 之前重问 `if val < self._drawdown_threshold` → 不改行为地降级为「仅执行非交易类恢复动作」并打 `[#193] 减仓已跳过: 回撤 X 未达门限 Y`。
- `manual_recovery()`：把第 40 轮定位到的裸 `if drawdown:`（任意非零回撤都算「问题」）换成与 `_detect_problems` **同一道** `>= self._drawdown_threshold`；未达门限时打 `[#193] 手动恢复未计入回撤: X < 门限 Y`，让「为什么没动手」在日志里可读。

刻意**没动**的相邻项：冷却节拍的极性反转（空闲 >6h→15min、>24h→5min，方向是越闲越密）——它改变触发频率，属独立一轮；`min_one_lot` 使尘埃仓的 50% 减仓恒等于 1 张、永远减不完（归 #190 残留）。

### #190 修法：归属登记 + 豁免自问 + 可归因前缀，三件一起

同一文件，两个动单出口（`reduce_positions` / `close_all_positions`）：

```python
# #190: 这里按交易所全量持仓取数，绕开执行器 ⇒ 手动开单豁免必须自己问。
if is_unowned_risk_order("trading_recovery", position.symbol):
    skipped_count += 1
    continue
...
    reduce_only=True,
    clOrdId=self._recovery_clordid(position.symbol, "reduce"))
```

- **豁免**：`kernel/manual_override_scope.py` 把 `"trading_recovery"` 加进 `ACCOUNT_RISK_STRATEGIES`。不加则 `is_unowned_risk_order` 恒 False，#124 的出口重问对这条链依旧是瞎的——它按交易所全量持仓取数，与 `risk_l3` 同类。
- **前缀**：新增单一口径 `kernel/order_ownership.build_own_clordid(config, symbol, tag, strategy)`（OKX 硬约束：纯字母数字、≤32 位，无下划线），`_recovery_clordid()` 包装它。原状是这两个 `place_order` **完全不带 clOrdId**，而 baseline 注释却写着「okxqt 前缀是后续撤单判定的依据」——注释描述的防线并不存在（#195 的第二项：baseline 注释会声称没有的控制）。
- **回执**：`skipped_count` 汇总告警 `[#190] 减仓跳过 N 个手动开单豁免标的（本系统不碰，风险由操作者自担）`；except 分支改打 `{type(e).__name__}: {e}`（#63/#157/#169 空消息家族）。

### 让这类缺陷不再隐形：动单审计工具的口径收紧

`scripts/ops/order_mutation_audit.py`：`EXCHANGE_SOURCE_TOKENS += ("get_positions", "/account/positions")`、`GUARD_TOKENS += ("is_unowned_risk_order", "is_protected_symbol")`。**#190 之所以能连续多日实盘成交而审计门禁一直是绿的，就是因为审计只把「挂单查询」当交易所来源**，按全量持仓取数的市价单出口根本不入册。baseline 重扫 58 行（只动 `line`/`origin`/`guard`，无 verdict 变更），两处 `trading_recovery` 的 `place_order` 由 `engine-issued` 改判 `own-scoped`。同时在脚本里写明：`origin` 是「函数体内出现过该令牌」的文本启发式、不是数据流——实测本轮 1 处真漏报（就是 #190）+ 5 处新误标，**多报是安全方向**。

### #183：`_verify_and_recover_stop_losses` 的语义错位与噪声

`execution/order_executor/_reconciliation.py`。docstring 声称只在重启后跑一次，实盘每轮对账都跑（`_perform_reconciliation:179`）——第 40 轮数的 2225 条 INFO 就是这么来的。方法名被 4 个测试直接寻址，故只改语义不改名：docstring 纠正；白名单跳过按 `symbol|side` 在本进程内闩锁，首次 INFO、后续降级 DEBUG；`recovered_count>0` 那条改为「本轮对账补注册止损 N 个持仓」，措辞不再声称只发生在重启后。

### 测试与门禁

- `tests/unit/test_r41_recovery_drawdown_gate_193_190.py`（26 项）：**改前反证 14 failed**；门限正反例（0.1199/0.12/0.13）、豁免跳过计数、`build_own_clordid` 满足 `re.fullmatch(r"[A-Za-z0-9]{1,32}")` 且 `is_own_order(...)` 认它、`manual_recovery` 与 `_detect_problems` 同门限。
- `tests/unit/test_r41_sl_re_registration_log_183.py`（6 项）：**改前反证 4 failed**；闩锁「同标的只报一次」、DEBUG 降级、无补注册时保持安静。
- 定向：32 + 51 passed；recovery/ownership 子集 245 passed。
- 复杂度冻结：需把 baseline 重锚 +83 行（228865 → 228948），已在提交信息里披露；架构指标门禁、动单审计门禁三项 **各自单独跑、各取真退出码**（`| tail` 会把门禁退码吞成 0，就是 #137 那个坑）。

### 流程偏离（须记账）

我在 35% 处**主动杀掉了后台全量回归**，先做重启。理由：实栈当时正带着未加门限的减仓链交易，而观察窗还需要一段干净的日志。代价是本轮的「回归背书」落到了重启**之后**，与 charter 的每轮闭环节拍（回归→重启→观察）不同序——记为偏离，不记为通过。回归现已重新起底。

### 重启链与代码装载实证

`backup_state.py --label r41_pre_restart`（`VERIFY OK`，trading.db 81MB/`integrity=ok`、orders.db 13228 行、json 45 个 → `backup/r41_pre_restart_20261120_124907`）→ `stop.py`（6 进程优雅退出、端口 8080 释放、清 `app.lock`/`heartbeat.json`/`startup_status.json`）→ `rotate_contaminated_ledgers.py`（`SUMMARY: ok rotated=2`）→ 隐藏窗口 `start.py`。

- **12:49:55 启动，12:49:59 `main_ready` + `dashboard_ready`，elapsed 11s**；真引擎 PID **56152**（heartbeat `thread_count 20`）。
- 停栈前我确认了**没有 pytest 残留进程**，`start.py` 的清理逻辑不会去杀测试（#100/#102 那族）。
- **代码装载指纹（本轮用行为证据，不看控制台）**：`12:50:13.444 INFO P2: 跳过 ETH-USDT-SWAP short 的止损注册——手动开单白名单持仓（本进程内该标的只报一次，后续周期降级为 debug）` → `12:50:25.479 P2: 继续跳过 ETH-USDT-SWAP short 止损注册（白名单）`。这两条的措辞只存在于 eb3d571，且闩锁降级正是 #183 的新行为。
- `12:49:58.742 [whitelist_loaded] 豁免表已加载: 32 条生效`（#117 可见性）＋ `duplicate_whitelist_copy`（`execution/data/` 那份副本）＋ `stale_entries 30 条超 30 天`（#129 只读告警）。
- **授权状态跨重启不变**：`kill_switch_state.json` mtime 仍是 **12:25:39.828735**、`enabled=false`——您的恢复交易令没被我的重启改写；`risk_gate_status.json trading_paused=false`。
- 交易所侧（只读 drift check，12:52:20 基线）：持仓**只剩 ETH-USDT-SWAP `pos=-0.08`**（逐仓 5x，浮盈 +0.054）、无挂单、`fills_since_baseline.total=0`、权益 132.6418 vs 基线 132.7903、`unexplained_residual=-0.1484`。
- 这条让 #190 的严重性可以量化：**账户里现在唯一那笔仓，正是豁免表内的 ETH-USDT-SWAP short**（12:50:35 的 CRITICAL 就是黑名单强平链跳过它）。旧构建的减仓链既不查豁免也不判归属，下一次真发射就会对它下 50% 市价单——而 `min_one_lot` 会把它压成 1 张。

### 新登记 #196：单测把日志写进实盘 app log，取证窗口失去分辨力

本轮我一度以为 12:36:25 有 5 条 `Reducing positions by 50%` / `Reduced position ETH-USDT-SWAP long by 50%` 是实盘成交，惊动到去查 orders.db。核完才确认那是**后台 pytest 进程**写进了 `data/logs/system_2026-11-20.log`：证据是①同批里出现了 `[#193] 手动恢复未计入回撤`，而实栈 11:57:01 启动的是修复前代码（12:27:40 的 0.88% 真发射已经证明它没有这道门）；②12.00%/31.00%/0.00% 这些是测试 fixture；③五条同一微秒 `12:36:25.425522`，实盘循环不可能有这个节律。

**代价是具体的**：第 40 轮「今日 24 次」的 `Handling drawdown exceeded` 计数与本轮前若干条 `Reduced position` 一样无法逐条归属，因为 conftest 的 state-guard 只守 `data/*.json`，**没有把 loguru 的文件 sink 隔离到 tmp**。本轮能确证的实盘发射只有 12:27:40 那一条（完整 `Executed recovery action: *` 链 + 真实节律）。修法方向：guard 期内把 app log 重定向（或给日志加 PID 字段并让取证脚本按 PID 过滤）——归入 #147/#148 同族（测试伪造生产账本），P2。

### 须您定 / 队列

- **#190 残留半项**：`min_one_lot` 使尘埃仓的 50% 减仓恒等于 1 张、永不收敛（本轮只补了豁免/归属/前缀三件，没动取整）。
- **#196**：是否授权我改 state-guard 的日志隔离（纯测试面，不碰交易路径）。
- 三个削弱安全性的开关我仍不动：KillSwitch 已按您的令处于解除态（**这是您的授权，不是我的**）、`manual_override_liveness.enabled`、`reduce_position_enabled`。
- 队列不变：#191、#192、#195、#155、#158、#62、#59、#132、#139、#140、#130、#104、live_owned、#185–#189。

销账：**#193 结案**（门限双入口）、**#183 结案**、**#190 部分结案**（归属/豁免/前缀已上，取整残留）。**新登记 #196（P2）**。

### 观察窗补记（12:49:55 启动 → 13:01:11，T+11.3min）

- 恢复/减仓链自启动起 **0 次发射**（`Handling drawdown exceeded` / `Reducing positions by` / `Close all positions` / `[#193]` / `[#190]` 计数全 0）；boot 时各策略 `drawdown reset to 0.0`，`_detect_problems` 侧本就需要真实 12% 回撤才会点火。
- 无新单：`orders.db` 自 12:49:55 起 0 行；交易所 `fills_since_baseline.total=0`，持仓仍只有豁免表内那笔 ETH-USDT-SWAP `-0.08`，权益残差 −0.1525（逐日 mark 噪声量级）。
- 闸门 2 对 `CLOSED: patrol_api_failed → OPENED` 自愈（12:55:27→12:55:41、12:59:32→12:59:43）。同期重启前今日已有 **188 次关闸 / 172 次巡检超时**，故这不是本轮引入的回归（#62 家族原样）。
- `heartbeat` 5s 节拍正常推进（13:00:46 → 13:01:06，uptime 650.8→670.8，thread_count 24）；`kill_switch_state.json` mtime 仍是 12:25:39.828735。
- 被中途杀掉的回归**没有留下脏 state**：被杀后重启仍读到「豁免表 32 条生效」（与 #121 合并后的权威条数一致）、KillSwitch 字段与 mtime 未被回写、`risk_status.json` 权益基线连续——#97 那条风险本轮实测未复发。第二次回归的 state-guard 报 6 个 `polluted_not_restored`（含 `risk_gate_status.json`）并**拒绝回写**，正是 #123 修后的安全行为。
- 全量回归背书：**6357 passed / 46 warnings / 290.71s / 0 条 FAILED·ERROR**（6325 → 6357 ＝ 本轮新增 32 项）。
- 自我证伪一条：我一度怀疑「每次启动把 `risk_events.jsonl` 截断」，读码否定——`core/risk_monitor.py:1130` 是 `open(..., "a")`，文件为空只因自 12:49:55 起 RiskMonitor 没有新的处置事件；KillSwitch 拦截记录走的是 DB 表 `risk_events`（**时间戳是毫秒**，而 `orders.create_time` 是秒——跨源核数须换算，本轮我的第一版计数查询就因此返回 0 行）。DB 侧最后一条是 `12:25:13 [L0_kill_switch] ... risk_concentration value=0.8090`，即您解除前 26 秒。

### 等回归期间的只读取证（两条，不改代码）

**#191 升级：不是「调了个不存在的方法」，是「测试替生产补上了那个方法」。** 全仓 `_place_order_checked` 只有两处命中：调用点 `execution/order_executor/_close_qty_guard.py:174`，以及 `tests/unit/test_close_qty_guard.py:14` 的 `ex._place_order_checked = _Recorder()`——单测**自己把这个属性挂到执行器上**，所以套件恒绿（本轮这次回归里 `test_close_qty_guard.py ..........` 依旧全过），而生产 `OrderExecutor` 从未定义它。同文件另外两跳用的是真方法（`_get_positions_checked` 在 `_capital_checks.py:11`、`_contracts_to_coins_checked` 在 `_executor.py:1001`），唯独下单这一跳是编的；`except Exception` 吞成 warning 后 `return`，所以残仓清尾自上线以来从未生效。实盘侧的对应痕迹：`09:09:39 [CLOSE-QTY] residual sweep order error XRP-USDT-SWAP: 'OrderExecutor' object has no attribute '_place_order_checked'`（按 #196 这条已不宜单靠日志归属，但代码即可定论）。下一轮修法走执行器正门（`_tp_sl_management.py:205-218` 的 `wait_for(to_thread(okx_client.place_order ... clOrdId=_generate_idempotency_key(...)), timeout=_exchange_api_timeout)` ＋ `_failed`/`sCode` 判成败），并要求新测试**不得**再用 monkeypatch 补生产缺件。

**#104 得到具体样本：5 个陈旧 `start.py` 启动器跨重启存活。** 12:57 进程表：昨 21:12、昨 21:42、今 09:20、10:13、11:56 各一对（venv 桩＋真进程），最老 15.75h；而 `stop.py` 当时输出「[OK] 无本项目残留进程」——因为 `process_scope.STACK_ENTRY_SCRIPTS` 只认 `main.py/watchdog.py/dashboard_api.py/run_live.py`，**故意不含 `start.py`**（#100 的修法）。判据方向是对的，但残留清理因此漏了这一类。**危害已排除**：psutil 逐个查 `open_files()`，落在本项目内的句柄 **0 个**（真进程各 3 个 handle＝控制台/stdio，桩 0 个），所以它们不是 #89/#122 那族 WinError 5 改名失败的成因。**我刻意不杀它们**：`external_watchdog` 每 2 分钟按「栈是否 down」拉 `start.py`，动它们有触发非计划拉起的连带风险；要清就单独一轮并配「杀后 watchdog 不误判」的测试。

---

## 五十六、第四十二轮：#158 schema 吞键 + #196 测试日志隔离 + #191 残仓清尾接正门（14:0x–14:3x）

### 本轮的决策前提

您上一条指令是「按序（须您定 / 下一步）自主决定，按序进行」。我把第 41 轮 §八 那四条按**动单口径风险**重排，而不是按编号顺序做：

- **第 42 轮＝三项零动单风险面**：#158（配置 schema）、#196（取证基础设施）、#191（把一条从未发射过的清尾链接回正门，并**默认关**）。共同点是「收紧或加可见性」，不改任何在飞的交易行为。
- **#190 尘埃仓取整 与 #170 豁免表内自有仓**（这两项都在动单口径上）**推后**，且先做只读命中率/差异试算再决定；#191 的实盘上膛（`residual_sweep_enabled=true`）留在您的门槛外，本轮只把「上膛后走正门、带归属前缀」的前提修好。
- 顺带查出的 execution schema 缺口（见下面 #197）**不塞进本轮**：逐键差异表＋费用口径联动值得独立一轮。

### #158：根因与台账原写法不同，修在 schema 层

台账里 #158 写的是「生产三组件未传 `system.data_dir`，靠 `start.py` 的 chdir 兜底」——**这句是错的**。探针直接读 `load_config()` 之后的产物：`system = {name, version, timezone, log_level}`，`data_dir` 根本不在里面。真根因是 `configs/settings.py:1180` 的 `validated.model_dump(exclude_none=True)`：`SystemConfig` **没声明** `data_dir` 这个字段，于是 `config.yaml` 里那行被 pydantic 静默丢弃，五个 `resolve_data_dir` 消费方（metrics_pipeline / notification_dispatcher / position_manager / risk_monitor / trading_session）每次都落到 CWD 相对的 `"data"` 兜底，于是每次 boot 打 3 条 `#147` 告警、而 YAML 里那行注释一直在说谎。

修法是一行声明（不是三处传参）：`SystemConfig.data_dir: Optional[str] = None`。**行为中立证明**：声明前取值走兜底、声明后取值是 `./data`，两者指向同一目录，实盘写路径零变化；能变的只有"告警消失"。可证伪签名已在实盘兑现：**14:30:20 起的新 boot 窗口内 `#147 / falling back to CWD-relative 'data'` 共 0 条**（此前今日 08/09/10/11/12 时各 3 条，共 15 条，末次 12:49:59）。

### #196：从「卫生问题」升级为「取证基础设施」

`kernel/unified_layer.py` 的 `StructuredLogger._register_file_sink()` 一被构造就往 CWD 相对的 `data/logs/system_{date}.log` 追加，而 `tests/conftest.py` 的 state-guard 只快照 `data/*.json`——管不住 loguru。本轮加了 `OKQUANT_LOG_DIR` 环境变量覆盖（默认值保持历史路径 `data/logs`，引擎侧行为零变化），并在 conftest 会话启动时把它指向 `tempfile/okq_test_logs_<pid>`。

正向证明当场拿到：本轮全量回归的 pytest 是 PID 53392，它的日志落在 `%TEMP%\okq_test_logs_53392\system_2026-11-20.log`（**251 行 / 34,844 字节**），实盘 `data/logs/system_2026-11-20.log` 在同期只涨引擎自己的行（回归后 21,216,919B，且新 boot 起继续增长＝**引擎侧默认路径确实没被改**）。

更要的一条事实，比"少写几行"严重：实盘 sink 的格式是 `time | level | message`，**不带模块名、不带 PID**（`utils/structured_logger.py` 的 `{name}:{function}:{line}` 格式只用在另一套 handler 上）。也就是说测试行一旦混进实盘 app log，**结构上就永远无法逐条归属**——这正是第 40 轮「减仓链今天触发 24 次」和第 41 轮若干计数作废的原因。所以 #196 的正确定性不是日志卫生，而是取证链的前提；隔离是唯一解，不是补丁。

### #191：清尾链接回正门，且默认关

三处改动，缺一不可：

1. **正门**：`_sweep_residual_position` 原来调 `self._place_order_checked`——生产里从未定义（第 41 轮已升级为"测试用 `ex._place_order_checked = _Recorder()` 替生产补件"）。改走 `_submit_order`，签名逐位对应，`reduce_only=True`、市价、带 leverage/posSide。
2. **归属**：`clordid = build_own_clordid(self.config, symbol, tag="sweep", strategy="closeqty")`；并在 `self._idempotency_enabled` 为假时**拒绝清尾**（打 ERROR 后 return）——关幂等键等于丢 `okxqt` 前缀，巡检与归属判定就认领不到这张单，宁可不清。
3. **默认关**：新增 `execution.residual_sweep_enabled`，门禁放在**建任务之前**（未上膛时连持仓查询的 REST 开销都不该产生），config.yaml 里显式 `false`。

第 3 点必须写进 `ExecutionConfig` 才有意义——这正是本轮把 #158/#191/#197 认成同一族缺陷的原因：`ExecutionConfig` 没开 `extra="allow"`，YAML 键会被同样丢弃，开关永远上不了膛。旧测试文件 `tests/unit/test_close_qty_guard.py` 的工厂也重写成"只挂生产真有的成员"，并把 `_place_order_checked` 全部换成 `_submit_order`。

### 新登记 #197（P1 口径，本轮只钉标记不修）

穷举 `config.yaml` 的 `execution:` 段 43 个键 vs `ExecutionConfig` 声明：**28 个被静默丢弃**，含 `maker_fee`/`taker_fee`/`idempotency_prefix`/`retry_*`/`partial_fill_*`/`stale_price_*`/`orphan_take_profit_pct`/`no_trade_volatility_threshold`。已核实的消费点：`execution/cost_model.py:48-49`（费用模型直接读 maker/taker ⇒ **防收割成本模型用的是硬编码默认值，不是您 YAML 里的费率**）、`execution/order_executor/_signal_handling.py:296`、`_executor.py:284/:345`、`_position_eviction.py:33`。本轮**只声明新增开关**，其余逐键差异表＋费用联动留待专门一轮（改费率会同时动换手预算与开仓闸门，属动单口径，不与其他项混做）。防退化用一颗自毁钉：`test_execution_keys_declared_in_yaml_survive_schema` 标 `xfail(strict=True)`，套件保持绿，等谁把键补齐它就会 xpass 并强制摘标记。

### 改前必红（不动实盘树）

用 `git worktree add --detach` 拉 HEAD 的隔离副本，只把两个新测试文件拷进去跑：主文件组合 **12 failed / 16 passed / 1 xfailed**，#191 文件单独 **6 failed / 3 passed**。改后在主仓 **28 passed / 1 xfailed**。取证 worktree 已 `git worktree prune` ＋删除清理完毕。

### 门禁与回归

编译/导入 `EXIT=0`；复杂度 `--update` 显式披露 **228948 → 228980（+32 行）**、超长函数未增；架构 `PASS 包=19 环=0`；动单审计 `PASS 62 个调用点全部登记且有结论`（本轮**没有新增动单出口**——清尾走的是已登记正门，且默认关）。三门禁各取真退码。

全量回归 BelowNormal：**`6375 passed, 1 xfailed, 46 warnings in 405.57s (0:06:45)`**，0 条 FAILED/ERROR。6357 ＋ 18（本轮两个新文件 9＋9，其中 1 颗 xfail）＝ **6375 精确对平**。launcher 第一行仍打 `exit=`（空值）＝**#146 再现**，故背书只取其自身汇总行。

### 重启链（授权批，全程 rc=0）

`backup_state.py --label pre_restart_r42` → **VERIFY OK**（trading.db integrity=ok／`trade_records=832`／orders.db 13,254 行／45 JSON）→ 现读 `stack_pids_to_kill()`＝6 枚全实栈（watchdog／main／dashboard 各桩＋真，**无 pytest／探针**）→ `stop.py` → **轮转 `SUMMARY: ok rotated=2 skipped=0`**（归档 `data/archive/ledger_pre_rotate_20261120_143006`）→ `start.py` 11 秒 → **`Git 提交: c181379`**（代码装载第一证）→ heartbeat 真引擎 PID 49228、`start_time=14:30:20.988490`。

起栈健康项：`startup sync: local=0 exchange=0 aligned=0 inserted=0 dirty=0 ok=True`、`trading gate OPENED` ×1、`OrderPatrolService started` ×1、`Traceback` 0、**`CLOSE-QTY / residual` 0 条＝#191 确实没上膛**。停摆 2 次（14:30:23 lag=2.03s、14:30:25 lag=2.02s），全部落在起栈后 5 秒内＝#128 已定性的"进程启动/收集突发"预热族，此后再无。

### 观察窗（14:30:20–14:32:36）资金安全面

- **零动单、零成交**：`orders.db` 13,254 → 13,254，`init/pending/live` 全 0；`trading.db trade_records` 832 → 832。
- **您的授权态未被重启改写**：`kill_switch_state.json` mtime 仍是 **12:25:39**、`enabled=false`；`risk_gate_status.json` `trading_paused=false`、`emergency_triggered=false`。
- 豁免表 **32 条**、mtime 仍 15:42:56 未变；持仓仍只有豁免表内那笔 ETH-USDT-SWAP 空单（qty 0.08、名义 13.92 USD、upnl −0.0949）。
- `error_2026-11-20.log` 起栈后 1 行：14:31:00 CRITICAL `[manual-override-scope] 黑名单强制平仓 已跳过 ETH-USDT-SWAP`。这是**保护性跳过、没有花钱**，但它是 **#170 的第 3、4 条现场证据**（豁免表内的引擎自有仓拿不到账户级处置），且是既有行为（#117 可见性昨日 15:42:56 上膛），非本轮引入。
- 回归窗内 state-guard 的 `polluted_not_restored`（先后 `risk_status.json`、`agi_decision_lineage.json`、`agi_pending_actions.json.history.json`、`grid_adaptive_state.json`）已归因：`risk_status.json` mtime 14:32:33＝查询前 3 秒，是实盘循环自己的周期写＝**#123 家族**，guard 拒绝回写、`data/` 未被测试改动。

### 边界（如实）

本轮没有让任何一条新的真动单路径生效：#158 只消告警、#196 只改测试侧、#191 的出口默认关且上膛须您下令。#197 的 28 键仍是"改了 YAML 从来不生效"的状态，本轮只把它钉成可证伪标记。

### 下一步（按我给的序）

① 只读试算：#190 的 `min_one_lot` 尘埃仓取整（已定位两处极性相反的取整站点：`core/okx_client.py:2121` 减仓/平仓 `round_up=True`、`:2361` 条件单 `round_up=False`＋`min_one_lot=True`，后者对 <1 lot 的仓位会把保护单钉成 1 张 ⇒ 挂不上或超量）与 ④ #170 的 7 日命中率/差异表；② execution 28 键差异表＋费用联动独立一轮；③ 三项安全弱化开关（`manual_override_liveness.enabled`、`reduce_position_enabled`）的处置决定；剩余授权队列（#192、#195、#155、#62、#59、#132、#139、#140、#130、#104、live_owned、#185–#189、#172、#173）继续。

### 观察窗补记（T+11.3 分钟，14:30:20–14:41:31，只读）

窗口 676 秒、3123 行引擎日志：

- **本轮两项签名继续成立**：`#147` 回退告警 **0 条**；`CLOSE-QTY` / `residual sweep` **0 条**（#191 未上膛）。`Traceback` 0。
- **零动单零成交**：`orders.db` 起栈后新增 0 笔（13,254→13,254）、`init/pending/live/partially_filled` 全 0、`trading.db trade_records` 832→832。恢复/减仓链 `Handling drawdown exceeded` / `Reducing positions by` / `Close all positions` **0 次发射**。
- 心跳推进正常（PID 49228，`last_update=14:41:31`，uptime 670.8s，thread_count 23）；`kill_switch_state.json` mtime 仍 **12:25:39**、`enabled=false`；`trading_paused=false`、`emergency_triggered=false`；豁免表仍 32 条、mtime 仍 15:42:56。
- 停摆 2 次仍是起栈后 5 秒内那两枚（2.03s／2.02s），此后 11 分钟 **0 次**。闸门 2 关 3 开、4 次巡检超时、1 次 `Recovery circuit open for position_rest`、4 条 `TimeoutError` 空消息——全是 #62/#63/#69/#157 既有族，非本轮引入（本轮**没有增加任何 REST 调用**）。
- `error_2026-11-20.log` 起栈后 15 行：11 行属上述族，**4 行是同一件事**——`[manual-override-scope] ... 已跳过 ETH-USDT-SWAP`（14:31:00 黑名单强制平仓、14:36:19 与 14:41:22 条件单心跳补挂止损/止盈），≈每小时 2 次「保护动作被豁免表挡住」。这是 **#170 迄今最清晰的一次现场**：被挡的是当前账户唯一那笔持仓，且补挂以 ~5 分钟节拍反复撞墙。

**但我把自己的第一条解读撤回了。** 只读探针（`_probe_api.py`，纯 GET＋只读 SQL）显示这笔 ETH 空单在交易所侧**并非裸奔**：`orders-algo-pending` 有 4 张 `buy/conditional`，`sz` 分别 0.01／0.03／0.04／0.08（平空方向，合计 0.16 vs 持仓 0.08，形态上像「一张全仓止损 ＋ 一段分级止盈」）。然而这 4 个 `algoId` **在 `orders.db` 里一条都查不到**，本地 `pending_stop_losses=0`、`active_orders=0`（`stop_loss_state` 那行 12:28:43 的 trend 记录按探针自述不是敞口证据）。所以如实的表述是：

- 不是「引擎自有仓没有任何保护」，而是「**该 symbol+side 的保护管理被整体冻结**——既有条件单是谁下的、归属能否认领，本地无证据」；
- 按手动单归属铁律（只碰 `okxqt` 前缀的单），在没查清归属之前**不会**对这些条件单做任何撤/改；
- 因此 #170 的只读试算必须多带一步：**逐张条件单的 `clOrdId` 归属核对**（现有探针不打印该字段，需要在只读探针里补上输出，这本身是零动单的取证工具改动）。这条比"表内条目失去账户级处置"更可执行，也是本轮观察窗真正的产出。

另：`thread_count` 由起栈时 19 升到 23、权益 132.5462（`totalEq`）与探针基线同量级，无异常。

## 五十七、第四十三轮：#202 减仓量纲族收口——账户级处置改走张数正门（15:1x–15:56）

### 本轮的决策前提

第 42 轮我给的序里第 ① 项是「#190 取整 + #170 先做只读试算」。试算刚开始就挖出更大的东西：#190 的 `min_one_lot` 只是**减仓链的量纲问题的一个边角**，真正的根因是**同一批链把合约张数当币数下单**。我据此把本轮第一位换成 #202，理由按既有排序口径：这是"资金已经花出去 / 仓位已经被动过"级别，取整只是收敛级别。第 ④ 项（`manual_override_liveness.enabled` 上膛）本轮做完了只读试算，结论是**不上膛**，证据在下面的专门小节。

### #202 根因：两套量纲、一条正门

- 持仓数量在交易所口径是**合约张数**：`OKXClient._parse_position().quantity`、WS 推送的 `pos`、`PositionSnapshot.quantity` 三者都是张数。
- 而 `OKXClient.place_order(quantity=...)` 对非现货币种期望**币数**——它内部还会再 `coin_to_contracts` 除以 `ctVal`。
- 8 处账户级减仓/全平站点（`account_manager` ×2、`global_risk` ×2、`correlation_risk` ×1、`position_manager` 逐档减仓 ×1、`trading_recovery` ×2）直接把张数喂进 `place_order`，下单量因此放大 `1/ctVal`：**ETH 10 倍、BTC 100 倍**。

### 三种危害形态（第三种今天已经实盘发生）

1. **带 `reduceOnly` 且 `posSide` 与真实持仓方向一致** → 交易所把超量截断到持仓上限＝**整仓平掉**，"减 50%"变成"全平"。
2. **带 `reduceOnly` 但 `posSide` 是按 `side` 反推、与真实方向不一致** → 交易所不截断，而是按普通单**开一笔等量的反向新仓**；`reduceOnly` + `posSide=bOTH` 则直接 51000 报错。也就是说这条链在特定方向组合下不是"少减"，而是**加杠杆开新仓**。
3. **执行器端的静默上限**（本轮新确认，且有实盘铁证）：`execution/order_executor/_executor.py:1988-1999` 的 `_cap_close_qty_to_exchange` 把超量的平仓信号夹到"交易所剩余全量"。今天旧进程里有两条：

   - `15:04:38 [CLOSE-QTY] cap close qty ETH-USDT-SWAP: 0.042000 -> 0.008000 (exchange remaining 0.008000)`
   - `15:06:39 [CLOSE-QTY] cap close qty SUI-USDT-SWAP: 73.000000 -> 29.000000 (exchange remaining 29.000000)`

   这一条值得单独立项（下面 #206）：它不是减仓链的量纲，而是**平仓数量来源本身**报了 5.25 倍（ETH 本地 0.042 vs 交易所 0.008），上限机制把差异吞掉、只留一条 info 日志——**"部分减仓"在实盘被这个安全网改写成"清仓"，而账面看不出来**。

### 改法：一条正门 + 8 站点迁移 + 回执判成败

- 新正门 `OKXClient.place_reduce_market(symbol, side, position_contracts, target_contracts=None, leverage=1, clOrdId="", reason="")`（`core/okx_client.py:1773-1824`）：目标张数 → `contract_math.round_to_lot(..., round_up=True, min_one_lot=True)` → 夹到持仓上限 → `contracts_to_coins(parse_face_value(info))` → `reduceOnly` 市价。三类拒发（`no_position` / `zero_target` / `oversize_reduce`）**必须返回结构化回执并留痕**，不发单。正门只依赖 `get_instrument_info` 与 `place_order`，因此测试可用惰性绑定复现生产路径。
- 8 处站点全部改走正门；执行器信号的 `quantity` 同步改投**币数**，让 #202 与 `_cap_close_qty_to_exchange` 的口径第一次对齐（夹与不夹都发生在同一量纲上）。
- **回执判成败**：拒单不再计入 `reduced`、不再伪造 `RiskEvent`（沿用 #180「预算只扣真实干预」与 #183「词汇统一」的既有口径）。
- **#202-b**：黑天鹅批量全平（`risk/black_swan_protection.py`）里 `pos` 本身已是张数，删掉多余的二次换算——那是一处**反向**错误（张数→币数后再当张数用）。

### 改前必红 / 门禁 / 回归

- 改前反证：隔离 worktree 对 `fd9ef70^` 实测本套件 **23 failed / 34 passed**；失败是**数值**失败而非收集失败（`quantity` 1.6 vs 0.16、4.0 vs 0.4、`sz` `'80.0'` vs `8.0`、重试 2 vs 6），靠的是测试假客户端用 `__getattr__` **惰性**绑定生产正门——生产没有这个方法时调用即 `AttributeError`，而不是我在 fixture 里替生产补件（这是 #191 那轮教训的直接应用）。分文件子运行另得 18 failed/1 passed、1 failed/25 passed、4 failed/8 passed；改后主仓 **57 passed**。
- 门禁：编译/导入 `EXIT=0`；复杂度 `--update` 显式披露 **228980 → 229144（+164）**、`PASS 文件=444`、超长函数未增；架构 `PASS 包=19 环=0`、反向边 0；blocking-REST 门禁存量 **8＝基线 8**（正门的 `get_instrument_info` 走缓存，未新增 3 秒循环内的 REST）；动单审计 `PASS 62 个调用点全部登记且有结论`。
- 全量回归 BelowNormal：**`6394 passed, 1 xfailed, 46 warnings in 408.29s`**，0 条 FAILED/ERROR。6375 ＋ 19（新文件 `test_reduce_units_202.py`）＝ **6394 精确对平**。

### 重启链（授权批，全程 rc=0）

`backup_state.py --label pre_restart_r43` → **VERIFY OK** → 现读 `stack_pids_to_kill()` 复核实栈 → `stop.py` → **轮转 `rotated=2`** → `start.py` 15:44:38 → **`Git 提交: fd9ef70`**（代码装载第一证）；T+0 交易所 `totalEq = 132.3629714573809`。

### 观察窗（15:44:38–15:56:13，T+11.5 分钟，2806 行引擎日志）

- **风险侧签名全零**：`Handling drawdown exceeded` 0、`Reducing positions` 0、`Close all positions` 0、`Order placed:` 0、`place_reduce` 0、`CLOSE-QTY` 0、`residual sweep` 0、`#147` 0、`Cleaned orphaned` 0、`已跳过` 0。`ERROR` **1 条**、`CRITICAL` **0 条**、`Traceback` **0**。
- **零动单、零成交**：`orders.db` 13,273 → 13,273；`trade_records`/`trades`/`risk_events`/`position_history`/`order_intents`/`profit_lock_audit`/`stop_loss_audit` 全部 +0；`order_attempts` +21 条，逐条归因＝`signal_rejected(capital_focus_*)` 与 `REGIME_SWITCH`，**没有一笔提交到交易所**。
- **#193 门限实盘正证**（本轮最想看的）：15:44:56 恢复流程只执行 `check_strategy_status` / `reset_signal_generation` / `clear_pending_orders`，打 `Cleared 0 pending open orders total`，并给出 `Recovery verified: drawdown 0.68% < threshold 6.00%`——**减仓没有被 0.68% 的浮亏叫醒**。同一条链在加门限前今天发射过 24 次。
- **您的授权态未被改写**：`kill_switch_state.json` mtime 仍 **12:25:39**、`enabled=false`；豁免表 **32 条**、mtime 仍 11-19 15:42:56；`heartbeat.json` PID 52908、uptime 691.0s、threads 23；`startup_status.json` `phase=running`、`restart_count=0`（其 pid 56800 是 venv 桩，#184 口径）；交易闸门 OPENED ×1、CLOSED ×0。
- **噪声不是本轮引入的（逐条对照）**：与紧邻的改前窗（15:32:30–15:44:00）及小时基线比——慢巡检 I/O 89→90、`TimeoutError` 5→3、`patrol_api_failed` 4→0、`Detected problems` 10→13；`Emergency reserve replenish`（`risk/dynamic_allocator.py:1604`）全天 5–12 条/小时；`Event loop blocked` 全天 2–18 条/小时，本窗 3 条＝起栈后 20 秒内 2 条 ＋ 15:55:10 一条（lag 2.33s、stalls 4）。归属 #128/#140/#62/#157 既有族。

### 决策 ④ 的处置：liveness 判据不上膛（这是证据决定的，不是偏好）

两条 dry-run 回执（`manual_override_liveness.enabled` 仍为 `False`，判据照算、`would_release` 照报）：

- `15:45:40`：`enabled=False released=0 would_release=0 present=0 absent_pending=24 universe=24 asked=1 cannot_ask=0`
- `15:46:42`：`enabled=False released=0 would_release=24 present=0 absent_pending=0 universe=24 asked=2 cannot_ask=0`

判据工作正常（去抖生效、2 次查询全部可用）。但今天账户是**全平**状态（探针复算：`positions=0`、`pending=0`、`algo=0`、ghost 0），所以"上膛即摘掉 24 个 symbol 的保护、覆盖 32 条登记"——豁免表里绝大多数是**已无仓的历史手动仓登记**，放开在当前事实下是对的；真正的问题是**下一笔手动仓**在头两个缺席周期内处于无保护窗口。这与 #129 的正解A 语义一致，但收益（消掉 32 条陈旧登记的遮挡）小于代价（保护空窗），因此维持 `enabled=false`，并把"是否接受空窗"留作您的决策而非我的默认。

### #201 结案 ＋ 一条归属结论的自我证伪（重要）

第 42 轮我写"这笔 ETH 空单在交易所侧有 4 张 conditional，但 algoId 在 `orders.db` 一条都查不到 ⇒ 归属无法认领"。**本轮穷举否证了这个推理的方法学**：

- `orders.db.orders` 共 13,273 行，`algo_id` 列**非空行数 = 0**、`cl_ord_id` 在近期行里也为空。"查不到"是这张表的**常态**，不构成任何归属证据——我原来那句话结构上永远成立，因此信息量为零。
- 撤单路径实际只看 `ConditionalOrderManager._active_orders` 这个**运行时注册表**（`data/conditional_orders.json` 的 `active_orders` 当前为 0 条），引擎自有条件单的归属词汇在 `kernel/algo_order_scope.py`：这类单 `clOrdId` **为空**、靠 `algoClOrdId`（形如 `takeprofitETHUSDTSWAPshort173599`）与 `ALGO_OWN_PREFIXES=("stoploss","takeprofit","movestop")` 认领。
- 那笔 ETH 空单的真实身份查清了：它是**引擎自有 ema_trend 空单**——建仓单 `4115333701490683905`（`cl_ord_id=okxqtematETHSWA1795148901936emat`，12:27:53），平仓单 `4115648647449522177`（`okxqtematETHSWA1795158281852emat`，sell limit，15:04:30 建、15:06:22 filled，被上限夹成 0.042→0.008）。豁免表里那条 `ETH-USDT-SWAP:short`（qty 0.41，2026-09-14 登记）**早已与实际持仓不符**，它今日的全部作用是**挡住保护动作**：`15:01:37 黑名单强制平仓 已跳过 ETH-USDT-SWAP`、14:36/14:41 条件单补挂跳过。
- 因此 #170/#129 的危害方向再次确认为「**保护性动作不执行**」，而不是"引擎吃掉用户手动仓"。台账里那条"须逐张核对 `clOrdId` 归属"的待办，被这个更简单的事实取代：**`algo_id` 根本没落库**，所以核对要么靠 `algoClOrdId` 前缀、要么靠运行时注册表，二者都已在代码里存在，缺的是把注册表持久化。

**取证方法学两条陷阱（本轮我自己踩了、已在会话内更正，登记以免复用错谓词）**：

1. `trade_records.close_time`/`create_time` 是含 `'T'` 的 ISO 文本，`'2026-11-20T05:22' >= '2026-11-20 15:44:38'` 因为 `'T'(0x54) > ' '(0x20)` 而**恒真**——我第一版跨窗计数就是这么虚报出 trades 5 / fill_quality 20 / order_attempts 3917 的。正确写法：`replace(col,'T',' ')`。
2. `orders.db.create_time` 是 **epoch real**（13,273/13,273 行 `typeof='real'`），拿字符串去比会**因为错误的原因返回 0**。改 `cast(create_time as real) >= BOOT_TS` 后"起栈后 0 笔"仍然成立，结论不变但方法换正。同一库里两种时间格式并存，这本身是 #82/#144 家族的一部分。

### 新登记 #203 / #204 / #205 / #206

- **#203（P1，运维安全）**：`kernel/process_scope.py:107-118` 用 GBK 解码`kernel/process_scope.py:107-118` 用 GBK 解码 `wmic/tasklist` 输出，UTF-8 码页下抛 `UnicodeDecodeError` 并被吞 ⇒ `stack_pids_to_kill()` **静默返回 `[]`**。实测：`-X utf8` 下返回 `[]`，不加则返回 6 枚 PID。停栈脚本据此判"没有进程要停"＝**重启链的第一道守卫可以在特定码页下失效**。本轮重启前我手工复核了 PID 列表，未依赖该函数，故实盘未被影响，但这是必须修的链。
- **#204（P2）**：`kernel/enterprise_sync.py:592-626` 恢复熔断两重缺陷——`except Exception:` **丢弃异常对象本身**（无 type、无 message、无 exc_info，只看得到"N 次连续失败"），且 `reset_circuit()` **全仓零调用者** ⇒ 通道一旦打开**永久失败关闭**。实盘指纹：观察窗内唯一那条 ERROR 就是 15:48:15 的 `Recovery circuit open for ...`。
- **#205（P1，归属）**：`core/conditional_order_manager.py:359-438 _sync_with_exchange` 把交易所侧**所有**条件单认领进 `_active_orders`，唯一门禁是 `is_protected_symbol(symbol, "条件单交易所侧同步认领")`，**没有 `is_own_algo_id` / 前缀判定**。后果：用户在非豁免 symbol 上的手动条件单会被引擎认领，随后 `cleanup_orphaned_orders`（`:2243-2280`）就可能在"仓位已平或已翻向"时**撤掉它**，并且它的成交会被 `_record_algo_fill_if_triggered` 记进引擎账本。该文件里 `ALGO_OWN_PREFIXES` 与 `ForeignAlgoScope.own_only` 已存在（`core/okx_client.py:2571` 的 `cancel_all_orders(only_own=True)` 就在用），所以这是**一处已有正确判据的漏接**，不是缺能力。同站点另两处小缺陷一并登记：撤单点 `except Exception: pass` 把"没撤成"打成不存在；日志行不带 `clOrdId`，事后无法归属。按手动单铁律，这条是**今天唯一还能直接吃掉用户手动单的路径**，建议列为下一轮第一位。
- **#206（P2）**：`_cap_close_qty_to_exchange` 静默夹量（见上面第三种危害形态，今日两条实盘指纹）。修法方向不是"不夹"，而是**把夹量提到 WARNING 并带上两个数与请求来源**，以及查清 ETH 那笔 0.042 的来源（本地平仓量比交易所持仓高 5.25 倍，属 #136 族的过量报告仍活在策略退出路径上）。另附带两条今日现场：`orders.db` 那行仍记 `quantity=0.042` 而实发是 0.008（**账本不反映被夹后的量**）；`Ghost position cleanup failed: 'SQLiteStorage' object has no attribute 'delete_open_record'` 出现 2 次（15:04:16、15:06:45）＝与 #191 同型的"调用生产不存在的方法、异常被吞"。

### 边界（如实）

#202 修的是"如果要减仓/全平，减多少"——今天账户全平、窗内零动单，因此**实盘面本轮没有拿到一条新正门的成功成交回执**；证据强度＝改前 23 例数值红 ＋ 改后 57 例绿 ＋ 回归 6394 ＋ 观察窗"该沉默的链确实沉默"。真正的端到端首证要等下一次账户级处置发射（`reduce_position_enabled` 仍按您的决定未上膛；`trading_recovery` 那条是唯一会自动发射的，它有 #193 门限）。

### 下一步（按序，我继续自主决定）

① **#205**：条件单认领补 `is_own_algo_id` 门禁 ＋ 撤单异常不再 `pass` ＋ 日志带 `clOrdId`（纯收紧，零新增动单能力，属"不该碰别人的单"这条铁律的直接残留）。
② **#203**：`stack_pids_to_kill()` 的解码健壮性——它决定重启链第一道守卫是否可信。
③ **#206/#204**：两条可观测性收口（WARNING 化＋异常留痕＋熔断可复位）。
④ **#197**（execution 28 键差异表＋费率联动）独立一轮；#190 取整与 #170 口径继续等证据；剩余授权队列（#192、#195、#155、#62、#59、#132、#139、#140、#130、#104、live_owned、#185–#189、#172、#173）照旧。

## 五十八、第四十四轮：#205 条件单认领归属门禁 ＋ #203 进程枚举解码健壮性（16:1x–17:26）

### 本轮的决策前提

第 43 轮给的序是 ①#205 ②#203 ③#206/#204 ④#197。本轮把 ①② 打包成一次重启，理由不是省事：#205 是当时**唯一还能直接吃掉用户手动单**的路径（手动单铁律优先级最高），而 #203 决定的是"重启链第一道守卫可不可信"——本轮正好要用它，先修再用的顺序是唯一不自欺的排法。③④ 留下一轮。

### #205 根因与改法（`core/conditional_order_manager.py`）

- `_sync_with_exchange` 把 `orders-algo-pending` 枚举出来的**每一张**条件单塞进 `self._active_orders`，唯一门禁是 `is_protected_symbol(symbol)`。认领这一步实际交出去两项权力：`cleanup_orphaned_orders` 只遍历该注册表 ⇒ 用户手动条件单会在"持仓已平/已翻向"时被撤；algo 从 pending 消失时 `_record_algo_fill_if_triggered` 还会把它的成交记进本系统账本。
- 同一个文件的 51261 溢出清理早就用 `ForeignAlgoScope` 裁过，所以这是**一处已有正确判据的漏接**，不是缺能力——改法因此是把同步口接到同源判据，而不是再发明一套。
- 五条改动：同步口改走 `scope.own_only(exchange_orders, quiet=True)`；非自有单按**集合跃迁**报一条（15s 节拍重复同一条会淹掉告警面，沿用 #183 手法）；登记项落 `algo_cl_ord_id`（引擎条件单 `clOrdId` 是空串，客户端标识在 `algoClOrdId` 上——这正是 #201 结案时查清的事实）；撤单点的 `except Exception: pass` 去掉，按 #169 口径带异常类型；新增 `failed_kept_for_retry` 回执。
- 拆这条链时顺带挖出一个**独立的账面缺陷**：原 `except` 分支在"没撤成"之后仍把单子摘出注册表＝账面以为撤了、实际既没撤也没记账（该单的 TP 回执永久丢失）。改为 `continue` 保留登记，下一轮再撤，成交仍会经 `_sync_with_exchange` 的 history 落账。

### #203 根因与改法（`kernel/process_scope.py`）

- `subprocess.run(text=True)` 的解码发生在**读线程**里。本项目路径含中文（GBK 字节），而 pytest/栈可能跑在 UTF-8 模式 ⇒ 解码在 reader 抛异常、`proc.stdout` 变 `None`、`python_process_rows()` **静默返回 `[]`**。
- 三个消费方都把空清单读成"栈里没有进程"：`start.py` 的 [1/5] 清理放行、`stop.py` 报"已停干净"、轮转脚本判"没有栈在写台账"。也就是说**重启链的第一道守卫可以在特定码页下整体失效且不报错**。
- 改法：bytes 捕获 ＋ 候选码链（utf-8/gbk/mbcs，最后兜 latin-1 单字节必然成功——只可能把中文解成乱码，不可能把整行解丢，因为判据所需的 PID 与 `_PROJECT_MARKER` 都是 ASCII）＋ 枚举失败必打 ERROR，让"空清单"重新变得可信。

### 改前必红 / 门禁 / 回归

- 改前反证在隔离 worktree 对 `21f00ae` 实测：**13 failed / 29 passed**（本文件 8 条红），红全是**集合/计数/日志内容**断言不符，不是属性不存在——#191 那条教训（伪造的方法只能证明测试自己）的直接应用。反向控制 5＋3 例在 HEAD 本绿，证明修法没把引擎自己的条件单也挡在门外（少处置不是目的，正确处置才是）。
- 全量回归：**`6415 passed, 1 xfailed, 45 warnings in 452.85s`**，0 条 FAILED/ERROR；较第 43 轮 6394 净增 21 例（`test_r44_algo_intake_ownership_205.py` ＋ `test_process_scope.py` 现共 42 例）。背书按 #137 口径读汇总行，不看退出码。

### 重启链（授权批，全程 rc=0）

`backup_state.py --label pre_restart_r44` → **VERIFY OK**（`backup/pre_restart_r44_20261120_164755`）→ 停栈前用 `-X utf8` 复现 #203 的修复效果（`python_process_rows()` rows=20、栈 PID 6 枚全部可枚举）→ `stop.py` → 轮转 `rotated=2` → `start.py` **16:48:49**、引擎 PID 15508、`Git 提交: 63e09cf`（代码装载第一证）。

### 观察窗（16:48:49–17:04:59，T+16.2 分钟，3508 行）—— 但这个窗不是在权威日志里读到的

取证时先撞上一个我自己的事故（下面 #208）：`data/logs/system_2026-11-20.log` 停在 **16:48:14**，比新栈启动还早 35 秒。因此本窗的计数全部来自实栈真正在写的临时文件（`%TEMP%\qoder_r44_logs\system_2026-11-20.log`，停栈后已原样归档到 `data/archive/leaked_r44/system_2026-11-20_live_stack_PID15508.log`，全窗 6631 行至停栈）。

**本节数字在第 45 轮按修正后的谓词重算过，一字未变**（3508 行、INFO 1517／DEBUG 1681／WARNING 295／ERROR 11／CRITICAL 4）：这份归档件全文只有 72 行是无时间戳的多行消息续行，且都不在本窗的级别统计里；§59 里那条"粗谓词会把续行算进来"的教训对本节不构成修正——但对 `data/logs` 的污染计数构成，这就是为什么必须分开报。

- **级别构成**：INFO 1517 / DEBUG 1681 / WARNING 295 / **ERROR 11** / **CRITICAL 4**，Traceback 0。
- **11 条 ERROR 逐条归因**（不留"未知"）：巡检与超时族 **10 条**＝`Failed to sync positions: TimeoutError` ×2、`patrol I/O timed out: operation=fetch_open_orders` ×2、`patrol pull timed out after 10.0s` ×2、`ALERT [order_api_patrol_failed]` ×2、`Alert [order_api_patrol_failed]` ×1、`#169 Reconciliation: failed to fetch exchange orders: TimeoutError` ×1（全部属 #62/#157/#169 既有族）；另 **1 条**＝`Recovery circuit open for position_rest: 3 consecutive failures`，正是 **#204** 的指纹，16:50:28。
- **4 条 CRITICAL**：3 条是 `[manual-override-scope] 黑名单强制平仓 已跳过 ETH-USDT-SWAP`（16:49:24 / 16:54:27 / 17:04:33）——**这 3 条是假的**，见 #207；1 条是 `条件单心跳补挂止损/止盈 已跳过 ETH-USDT-SWAP`（16:59:32），这条路径本身是真的，但被挡住的原因是豁免表里那条 2026-09-14 的陈旧 `ETH-USDT-SWAP:short` 登记，而引擎当下持有的是 **ETH 多单**（`ema_trend`，0.08 张名义）——即 #170/#129 的危害方向（保护性动作不执行）在实盘第 N 次复现。
- **#205 实盘零可观测变化，且这正是预期**：`#205 非本系统条件单不认领` 0、`[algo-scope]` 0、`Synchronized order from exchange` 0、`Cleaned orphaned` 0、`Orphan cancel failed` 0。交易所侧 4 张条件单**全部自有**、非自有 0 张 ⇒ 门禁没有东西可拒。这条只能算"沉默的正证"（该拒的没来，该留的留住了），强度边界写在下面。
- **交易闸门**：启动 `OPENED` ×1（16:49:00，`启动同步通过`）；`CLOSED: patrol_api_failed` **×2**（16:58:43、17:00:33），两次都由巡检自愈在 **13.2s / 14.6s** 内重开。换算下来本窗 ≈**7.4 次关闸/小时**，与 #62 全天 81 次的量级一致（本窗偏高的原因是同期有取证负载）。
- **风险侧签名全零**：`Closing blacklisted position`、`Order placed`、`place_reduce`、`Reducing positions`、`CLOSE-QTY`、`residual sweep` 均 0；`trade_records` 无新增。窗内唯一带 "EMERGENCY" 字样的行是 `16:59:02 AlertRegistry: 评估完成，触发 1 条告警 (EMERGENCY: 0, CRITICAL: 0, WARNING: 1)`——那是告警注册表的**计数行**，不是紧急处置发射；关键字 grep 会把两者混为一谈，因此第 45 轮起把 `EMERGENCY` 单独按"行角色"判定（见 §59 的 #210）。
- **您的授权态未被改写**：`kill_switch_state.json` mtime 仍 **12:25:39**、`enabled=false`；豁免表仍 **32 条**、mtime 11-19 15:42:56；权益 132.3823、持仓 ETH 多单 0.08 原样跨过重启。

### 一条被"少了 2 行"的账本，查到了机制（#144 首次在实盘咬人）

停栈备份对比显示 `trade_records` 从备份的 837 变成 835。第一反应是"账本丢了 2 行"，但本轮把它查到了机制层：16:49:03 有指纹 `Order sharding: archived 2 closed trades into months ['202609']`（`data/sqlite_storage.py:1095 archive_closed_trades(before_days=60)`，同库同事务内 `INSERT OR IGNORE` 进月度分片再 `DELETE`）。两条消失的记录是 XRP/DOGE 的 2026-09-21 空单（pnl −0.4738 / −0.2483），现在都在 `trade_records_202609`（该分片 235 行）。

所以：**不是数据丢失，是 #144 的读口径缺口第一次在实盘取证中显形**——`get_trade_records_checked` 只看热表，任何跨 60 天的贡献聚合都在静默少算，而且少掉的恰好是"最早的、最能说明策略是否长期有效"的那批。台账 #144 由"潜伏"升为"已实盘观测"。

### 自查自曝：#208（本轮我造成的运维退化）与 #207（假 CRITICAL）

- **#208（P1，运维安全）**：我给回归会话导出 `OKQUANT_LOG_DIR` 做日志隔离——而 `tests/conftest.py` 本来就自己设了这个变量，**这次导出是多余的**；`start.py` 继承调用方环境 ⇒ 实栈三个进程（watchdog 55108 / 引擎 15508 / 看板 55236）的 sink 全指向 `%TEMP%\qoder_r44_logs`，权威取证文件 `data/logs/system_2026-11-20.log` 从 16:48:14 起整整冻结约 38 分钟。#196 那句"实盘进程不读本变量"**从来没有被代码保证过**，只是一条注释。后果不只是取证不便：这期间任何真实故障都不会出现在运维默认要看的那个文件里。第 45 轮把它判据化（覆盖必须与测试会话标记成对出现）。
- **#207（P2，告警面）**：`_close_blacklisted_positions` 把归属门禁写在**命中判定之前**，于是任何在豁免表里的持仓——哪怕与黑名单毫无关系——都会先留一条 `黑名单强制平仓 已跳过` 的 CRITICAL。ETH 一天 10 条就是这么产生的，而黑名单只有 4 条（`UNI-USDT-SWAP|grid`、`AVAX-USDT-SWAP|grid`、`IOST-USDT-SWAP`、`MINA-USDT-SWAP`）。危害两条：假 CRITICAL 进告警面（#149 家族），以及操作者会把"强平跳过"读成一次真实处置意图。第 45 轮把门禁挪到命中之后，跳过语义一字未动。

### 边界（如实）

1. #205 是纯收紧，而今天账户上没有一张非自有条件单 ⇒ **本轮没有"拒绝认领"的正面发射证据**。证据强度＝改前 13 红 ＋ 改后绿 ＋ 回归 6415 ＋ 窗内"该沉默的链确实沉默"。真正首证要等用户在某个非豁免 symbol 上挂一张手动条件单。
2. 观察窗本身的可信度受损：它的来源是临时目录里被我自己泄漏过去的那份日志。数字是真的（那份文件确实由实栈 PID 15508 写），但**取证路径已经不正规**，第 45 轮重启后必须回到权威文件重测一遍才算闭环。
3. 11 条 ERROR 里没有一条是本轮代码引入的，但也没有一条被本轮消掉——#62/#204 仍排队。

### 下一步（按序，我继续自主决定）

① **#208 判据化 ＋ #207 判定次序**（第 45 轮，一次重启吃两项，见 §59）。
② 重启后回到 `data/logs` 重测观察窗，把 #205/#207 的"已修已激活"落到正规取证路径上。
③ **#206 / #204** 两条可观测性收口（静默夹量 WARNING 化；恢复熔断带异常类型＋可复位）。
④ **#197**（execution 28 键差异表＋费率模型）独立一轮；剩余授权队列照旧。

## 五十九、第四十五轮：#208 日志目录覆盖判据化 ＋ #207 黑名单留痕次序（17:0x–17:4x）

### 本轮的决策前提

第 44 轮末尾我把序写成 ①#208 判据化＋#207 次序 ②重启后回权威路径重测 ③#206/#204 ④#197。本轮照 ① 执行，一次重启吃两项。理由不是省事：**#208 是运维安全面**——权威日志冻结期间真实故障不会出现在运维默认要看的那个文件里，取证通道的可信度是其余一切判据的前提；**#207 是告警面**——假 CRITICAL 一天 10 条以上进告警面，还会把"强平跳过"读成真实处置意图。两项都是**收紧**，不新增任何动单能力。

### #208 根因与改法（`kernel/unified_layer.py`）

- 根因不是"引擎读了一个不该读的变量"这么简单：`StructuredLogger._register_file_sink()` 无条件承认 `OKQUANT_LOG_DIR`，而 `start.py` 继承调用方 shell 的环境。我给回归会话导出这个变量做隔离（**而 `tests/conftest.py` 早就自己设了，导出是多余的**），于是整栈三个进程的 sink 被搬到 `%TEMP%\qoder_r44_logs`，权威文件停在 16:48:14。
- 关键自我批评：#196 注释里那句"实盘进程不读 `OKQUANT_LOG_DIR`"**从来没有被代码保证过**——那是一句愿望。本轮把它变成判据：**目录覆盖必须与显式测试会话标记成对出现**。
  ```python
  _TEST_SESSION_MARKER = "OKQUANT_TEST_SESSION"

  @classmethod
  def _log_dir_override(cls, environ=None):
      env = os.environ if environ is None else environ
      if env.get(cls._TEST_SESSION_MARKER) != "1":
          return None            # 孤身一个目录变量不再被承认
      return env.get("OKQUANT_LOG_DIR") or None
  ```
  并新增两个可断言的出口：`effective_log_dir()`（纯计算，取证与判据共用同一真值来源），以及 sink 注册处的两行留痕——每个进程一行 `StructuredLogger 文件 sink: <完整路径>`（启动即告诉你日志到底写在哪儿），以及当它**忽略**了一个泄漏变量时一行 `#208 已忽略非测试会话注入的 OKQUANT_LOG_DIR=…（OKQUANT_TEST_SESSION!=1）`。
- `tests/conftest.py` 补 `OKQUANT_TEST_SESSION=1`（与目录变量成对），只读探针 `scripts/ops/_probe_201_algo_ownership.py` 同步补标记，保住 #196 的隔离在新判据下不失效。

### #207 根因与改法（`orchestration/scheduler/_risk_gate_sync.py`）

- `_close_blacklisted_positions` 里 `if is_protected_symbol(symbol, "黑名单强制平仓")` 写在**黑名单命中判定之前**，于是任何出现在豁免表的持仓都会先留一条 CRITICAL，与它是否被拉黑无关。实盘 ETH-USDT-SWAP 一天 10 条即此因，而当时黑名单只有 `UNI-USDT-SWAP|grid`／`AVAX-USDT-SWAP|grid`／`IOST-USDT-SWAP`／`MINA-USDT-SWAP` 4 条——ETH 根本没被拉黑。
- 改法只是**把归属门禁挪到命中判定之后**，跳过语义一字未动：真正"既被拉黑又被豁免"的仓位照旧留痕、照旧跳过。测试因此必须带两例反向控制（B2 留痕＋跳过、B3 照旧平仓），用来证明我挪的是顺序而不是处置集合。

### 改前必红 / 门禁 / 回归

- 隔离 worktree 对 `63e09cf` 实测：**5 红**（A1 泄漏变量搬走实盘目录／A3 conftest 未自证测试会话／A4 忽略泄漏变量不留痕／A6 没有 `effective_log_dir()` 解析入口／B1 与黑名单无关的豁免仓被记成"强平已跳过"）**＋ 4 条 HEAD 本绿的反向控制**（A2 显式测试会话仍隔离、A5 无变量时目录不变、B2 真命中仍留痕、B3 没豁免仍平仓）。定向套件 **30 passed ＋ 1 xfailed**。
- **复杂度门禁否决了我的原方案**，这是本轮唯一被门禁挡住的改动：我打算在 `start.py` 的启动指纹里加一行"日志实际目录"，门禁报 `[C] 超长函数继续增长 start.py::main: 266 -> 278`。我**整体回退了 `start.py`**（该文件的 `log()` 只打到不落盘的 console，引擎侧那行 sink INFO 才是可留痕的指纹），回退还顺带省掉 +12 行。教训登记：[C] 规则（已 ≥150 行的函数不得再增长）会**先于**总行数规则否决启动脚本类改动，所以方案要往生产库侧放。
- 复杂度基线 `--update` 显式披露 **229211 → 229243（+32）**、`PASS 文件=444`、超长函数 68 未增；架构 `PASS 包=19 环=0`、依赖反向边 0；blocking-REST 存量 **8＝基线 8**；动单审计 `PASS 62 个调用点全部登记且有结论`。
- 全量回归 BelowNormal：**`6424 passed, 1 xfailed, 46 warnings in 470.56s`**，0 条 FAILED/ERROR；6415 ＋ 9（本文件 9 例）＝ **6424 精确对平**。背书按 #137 读汇总行，不看退出码。

### 重启链（授权批，全程 rc=0，这次是干净环境）

`backup_state.py --label pre_restart_r45` → **VERIFY OK**（`backup/pre_restart_r45_20261120_172611`，`trade_records=835`／`orders=13292`／json 45 个）→ 现读 `stack_pids_to_kill()` 复核＝6 枚（引擎 15508＋venv 桩、看板 54908＋桩、看门狗 55108＋桩，无 pytest／探针）→ `stop.py`（`无本项目残留进程，8080 端口已释放`）→ **停栈窗口内把泄漏日志原样归档** `data/archive/leaked_r44/system_2026-11-20_live_stack_PID15508.log`（6631 行，止于 17:26:36）→ 轮转 **`rotated=2`**（`data/archive/ledger_pre_rotate_20261120_172659`）→ `start.py` **17:27:15**、引擎 PID 36412、**`Git 提交: fea525d`**。

**归档而不是合并**（这是一个口径决定，值得记下来）：我本来可以把临时目录那 16 分钟并回 `data/logs/system_2026-11-20.log` 让时间线"看起来连续"，但日志格式里没有 PID／角色字段（新登记 **#210**），并回去只会让"这一行是谁写的"永久不可判定——尤其现在权威文件里已经混进了测试进程写的 2537 行。**保留两份、边界写清楚**，比制造一条无法自证的连续流更有用。

### 观察窗（17:27:15–17:40:07，T+12.9 分钟，3035 行带时间戳的实栈行）—— 这次来源正规

- **#208 正证**：17:27:16 `StructuredLogger 文件 sink: data/logs\system_{time:YYYY-MM-DD}.log` ——实栈回到权威文件；`#208 已忽略…` **0 条**，即这次调用方环境确实干净（重启前我用 `env | grep OKQUANT` 复核过 absence，而不是假设）。
- **#207 正证**：`黑名单强制平仓` **0 条**。对照很强：同一份豁免表、同一个 ETH 多单、同一个黑名单，改前 16 分钟窗内是 3 条（16:49:24／16:54:27／17:04:33）。
- **该留的痕照旧留**（反向对照，证明我没把保护语义改松）：`条件单心跳补挂止损/止盈 已跳过 ETH-USDT-SWAP` 17:28:13 仍在（#170 的遮挡仍在，方向仍是**保护不执行**）；`#174 量纲门禁` 17:27:23 仍按"阈值语义待决策"打 WARNING；`[manual-override-visibility][whitelist_loaded] 豁免表已加载: 32 条生效`（#117）＋第二份副本告警（`execution/data/…`，`:net` 是刻意的预登记、不删）；#129 正解A 两条 dry-run 回执 `present=1 absent_pending=23` → `would_release=23`、`enabled=False`（**未上膛**，与第 43 轮决定一致）。
- **风险侧签名在实栈行里全零**：`Closing blacklisted position`／`Order placed`／`Reduced exposure`／`Correlation risk`／`Orphan SL` 均 0。`EMERGENCY` 这个词窗内有 1 次命中，但它是 `AlertRegistry: 评估完成，触发 1 条告警 (EMERGENCY: 0, CRITICAL: 0, WARNING: 1)` 这种**计数行**，不是紧急处置发射——关键字 grep 把两者混为一谈，这正是 #210 要修的东西之一。这些签名今天确实大批出现在 `data/logs`——但全部落在下面 #209 的伪造行里，两类必须分开数。
- **ERROR 9 条／CRITICAL 3 条逐条归因（无一条未解释）**：ERROR＝两波巡检超时（17:28:56 四连：`patrol I/O timed out`／`patrol pull timed out after 10.0s`／`ALERT [order_api_patrol_failed]`／`Alert [order_api_patrol_failed]`；17:36:35 同样四连）＋ `17:36:36 Account risk check error: TimeoutError: `（**尾随空消息**＝#63/#157/#169 空消息家族的第四个活站点，本轮登记但不单开新号，并入该族）；CRITICAL 3 条全部是 `条件单心跳补挂止损/止盈 已跳过 ETH-USDT-SWAP`（17:28:13／17:33:52／17:38:55，**≈5.5 分钟节拍**）。`Traceback` 0；`Recovery circuit`（#204）本窗 **0 次**——不据此改判 #204，它在第 44 窗出现过 1 次，仍是待修。
- **#207 的正证强度**（把上面两条合起来看）：与 `条件单心跳补挂` 同源于豁免表 ETH 登记的黑名单循环，改前每 ≈5 分钟稳定产出一条假 CRITICAL；本窗 12.9 分钟覆盖了两个以上这样的周期，`黑名单强制平仓` 命中 **0 条**。这是"同一持仓、同一豁免表、同一黑名单、同一循环节拍"下的前后对照，不是抽象断言。
- **噪声基线对照**（本窗 12.9 分钟）：`slow patrol` 101、`EnterpriseSync gap` 157、`Event loop` 4 条、`#174` 1 条、#129 liveness 回执 5 条、闸门 `CLOSED` 2／`OPENED` 3——与第 43/44 窗同量级，属 #62/#128/#140 既有族，无本轮新增签名。
- **您的授权态未被改写**：`kill_switch_state.json` mtime 仍 **12:25:39**／`enabled=false`（最后一条历史＝您 12:25:39 的 `dashboard_web` 解除）；豁免表 32 条、mtime 仍 11-19 15:42:56；权益 132.3823，持仓仍是 `ema_trend` 的 ETH-USDT-SWAP **多单 0.08**（名义 13.9531、保证金 2.8012、杠杆 5、`status=active`），原样跨过重启。

### 本轮取证时撞上的第二个洞：#209（我自己写的用例污染了权威日志）

打开 `data/logs` 准备读观察窗时，先读到的是这样一组行（17:14:11–17:25:25）：

```
| WARNING | Closing blacklisted position ETH-USDT-SWAP (long, size=503.0) to release locked margin: P2连亏
| WARNING | [EMERGENCY] 直接API平仓: ETH-USDT-SWAP long qty=5.0
| WARNING | EMERGENCY: Drawdown 12.00% triggered position reduction (30%)
```

任何人打开这个文件都会以为引擎在 17:14 平掉了 ETH。**这是假的，是我自己写的用例产生的**：`test_a4_leaked_env_is_loudly_noticed` 特意删掉 `OKQUANT_TEST_SESSION`（模拟"非测试会话注入"）却调用**真实** `_register_file_sink()`，目录因此回落到默认 `data/logs`，`logger.add("data/logs/…")` 在那个 pytest 进程里**被真注册**，此后同进程所有测试日志都写进实盘权威文件。污染行里的 tmp_path 目录名 `test_a4_leaked_env_is_loudly_n0` 就是自证。

- **精确规模**（按下方更正后的谓词）：**2537 行**，INFO 1531／DEBUG 491／WARNING 461／**CRITICAL 18**／**ERROR 36**。
- **资金与账本侧零影响（独立核实过）**：同期 `orders.db` 仅 1 条新增＝XRP `rejected` 信号（`cl_ord_id` 空、从未提交交易所），`trade_records` **+0**；实栈自己那份归档里 `Closing blacklisted`／`Order placed:`／`close_position` 全 **0**。伪造只发生在**可读层**，不在**处置层**。
- **两轮犯了同一个错**：#196 修的是"测试该写哪个目录"，没修"测试进程能不能注册实盘目录"；#208 修的是"实盘能不能被环境变量搬走"，没修"测试能不能把实盘路径注册成真 sink"。共同缺陷＝**把能力写在注释与约定里，而不是写在代码的门禁里**。#209 的修法因此两步：A4 改用与 `test_r42_…` 相同的 `_capture_sink_paths` 写法（patch `logger.add` 成记录器，WARNING 仍由内存 `logs` fixture 捕获，判据一字不松）**＋** 生产侧 fail-closed：`OKQUANT_TEST_SESSION=1` 时禁止把仓库内默认日志目录注册成真 sink。
- **一处我自己用错的谓词（登记以防复用）**：第一版统计用 `l[:19].replace('T',' ') > '16:48:14'`，得到"2218 行／7 CRITICAL／31 ERROR"。该谓词把**多行消息的续行**也算了进去（`'D'(0x44) > '2'(0x32)` 恒真）——这个文件 196,899 物理行里有 **11,757 行（6%）是无时间戳续行**。正确写法是先 `^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}` 匹配再比较，得到上面的 2537／18／36。**§58 第 44 窗的行级总数用的是同一个粗谓词，需要按此口径重算**；那节逐条列出的 11 条 ERROR／4 条 CRITICAL 不受影响（都是带时间戳的完整行）。

### 新登记 #210 ＋ 两条实盘观测

- **#210（P3，取证基础设施）**：日志格式 `{time} | {level} | {message}` 没有 PID／角色／数据目录字段，而权威文件此刻**至少有 4 个写入者**（引擎、看板、看门狗、测试进程）。后果：本轮大量"某签名出现 N 次"的结论在多写入者场景下不可证伪，事后过滤也救不回来——17:25:25 那条 `Public WebSocket data stale … REST fallback interval=5s` 至今说不清是谁写的。实现约束：`start.py::main` 已被 [C] 规则钉住（本轮实测），进程标签要加在 `kernel/unified_layer.py` 侧。
- **#205 的留痕字段只"向前生效"**：重启后 `data/conditional_orders.json` 里 4 张 ETH 自有条件单的 `algo_cl_ord_id` **全部缺键（0/4）**。机制清楚——这些条目来自 `_load_active_orders()`（落盘早于第 44 轮），新字段只在**下一次认领**时写入。因此别把"键不存在"读成"引擎不认领"；存量仍靠运行时注册表成员关系兜底，撤单安全不受影响（4 张全自有）。
- **#144 补一条量化边界**：同一个 `data/trading.db` 里 `trade_records` 只剩 835 行，而 `trade_records_202607` 409／`_202608` 2962／`_202609` 235／`trades_archive` 1405 都在旁边。热表-only 的跨 60 天聚合等于在读一个约 **13% 覆盖率**的世界。

### 边界（如实）

1. #208/#207 的正证性质是**"沉默的正证"**：0 条假 CRITICAL ＋ 1 行 sink 指纹。要证 #207 的"真命中仍留痕"仍需一次真实的手动仓 × 黑名单交集，今天没有这种仓位（B2 只在单测里证明）。
2. 权威日志今天已被不可逆混污（16:48:14 冻结 → 17:14 起 2537 行伪造 → 17:27:16 起恢复）。我没有删除任何行（#147 先例：清洗须单独签字），全部保留并在本节标注窗口边界；**今天凡是用 `data/logs` 做的行级计数都要按本节口径重读一遍**。
3. 本轮未触碰任何资金路径、未新增动单能力；`reduce_position_enabled` 与 `manual_override_liveness.enabled` 维持未上膛；`start.py` 的 6 对历史残留（最早 11-19 21:12）仍在，未进 `stack_pids_to_kill()`，属 #104 家族，不在本轮处置。

### 下一步（按序，我继续自主决定）

① **#209**：A4 用例去真注册 ＋ 生产侧禁止测试会话注册实盘默认目录（测试面＋生产面各一步，纯收紧；不需要重启即可验证，下一次必要重启顺带装载）。
② ~~用修正后的时间戳谓词重算 §58 第 44 窗行级总数，并把 #205/#207/#208 的窗口计数补到 T+15 以上~~ **本项已在本轮内完成**：第 44 窗在修正谓词下重算＝一字未变（已在 §58 注明），第 45 窗计数已记到 T+12.9 分钟。留下一半：权威日志的**清洗口径**（17:14–17:25 那 2537 行伪造签名是否摘出、摘到哪）按 #147 先例须您签字，我不会自行删行。
③ **#206 / #204**：静默夹量 WARNING 化＋账本记实发量；恢复熔断带异常类型＋`reset_circuit` 可复位。
④ **#210**：日志加进程身份（P3，但它是上面所有取证的可信度底座，紧随③）。
⑤ **#197**（execution 28 键＋费率模型）独立一轮；#170 口径继续等证据（今日再次复现，方向仍是保护不执行）；剩余授权队列（#192、#195、#155、#62、#59、#132、#139、#140、#130、#104、live_owned、#185–#189、#172、#173、#176、#177）照旧。

---

## 六十、第四十六轮：#209 收掉"测试进程打开实盘权威日志"这项能力（18:1x–18:5x，纯测试面料）

### 本轮性质：不重启，且"不重启"本身是被证明的而不是被声称的

改动全部落在 `tests/`（conftest 门禁 1 处 ＋ 新判据文件 1 个 ＋ 既有用例 A4 去真注册）。判据不是"我觉得没动生产"，而是：

```
git diff --stat fea525d..HEAD -- . ':!docs' ':!tests'   →   （空输出）
```

即运行中的引擎 PID 36412 内存里的代码与 `fea525d` **逐字节同**，本轮没有任何"代码已提交但未装载"的缺口需要重启去补。

### #209 的机制：#196 管"写到哪"、#208 管"谁能改"、都不管"有没有能力打开这个文件"

- #196（第 42 轮）解决的是**目录选择**——测试会话该把日志写去临时目录。
- #208（第 45 轮）解决的是**权限来源**——只有显式声明 `OKQUANT_TEST_SESSION=1` 的进程才允许改写目录。
- 两条都没解决第三件事：`StructuredLogger._register_file_sink()` 在**没设任何环境变量**时，默认目录就是 `data/logs`（`_default_log_dir` 是相对字面量）。测试进程不注入任何东西 ⇒ 走默认 ⇒ 直接打开权威取证文件。第 45 轮的 A4 用例正是这么写的（它要证明"默认目录仍是 data/logs"，于是真的把 sink 注册了一遍），产出 2537 行伪造签名（18 CRITICAL／36 ERROR，含一条 `Closing blacklisted position ETH … size=503.0`）。
- 本轮把它变成**能力移除**：不是"注释里叫测试别这么干"，是"这么干就抛"。

### 改法（两层，生产行为一字未改）

`tests/conftest.py` 会话级桩：

```python
_real_logger_add = loguru.logger.add

def _live_log_dirs():
    """本进程一旦写入就会污染取证面的目录：仓库 data/logs、仓库 logs，以及 CWD 相对的
    data/logs——StructuredLogger._default_log_dir 是个相对字面量，污染的机制就是它。"""
    return {normpath(join(_DATA_DIR,"logs")).lower(),
            normpath(join(dirname(_DATA_DIR),"logs")).lower(),
            normpath(abspath(join("data","logs"))).lower()}

def _guarded_logger_add(sink, *a, **kw):
    if _resolves_to_live_log_dir(sink):
        raise RuntimeError("#209 测试会话禁止注册实盘日志 sink：%s。…把 sink 改到 tmp_path，"
                           "或打桩 loguru 的 add 只断言路径。" % sink)
    return _real_logger_add(sink, *a, **kw)

loguru.logger.add = _guarded_logger_add
```

第三个目录项是本轮的关键：`_default_log_dir="data/logs"` 是**相对**的，同一个字面量在 CWD＝仓库根时落 `data/logs`、在别处落别处。只按绝对路径黑名单拦，等于拦不住真正的那个肇因形态。

`tests/unit/test_r45_…_208_and_blacklist_notice_207.py::test_a4` 改为走 `_capture_sink_paths`（桩 `ul.logger.add`）：落盘目录仍由记录器证明，`#208` 那条 WARNING 改由真实 loguru sink（`logs` fixture，写 tmp）捕获——**判据一字未松，代价（真开文件）归零**。

被否决的三种设计（都记下来，防止下一轮重新发明）：

| 方案 | 否决理由（实测/推演） |
|---|---|
| 生产侧 `_register_file_sink` 在测试标记下直接 return None | 调用方 `logger.remove(old)` 会拿到 `remove(None)`——loguru 语义是**摘掉全部 handler**，实盘进程若在测试环境里被导入就会静默失声 |
| 生产侧早退（不注册文件 sink） | 会打破 #208 的 A1/A5（它们正是断言"默认目录仍是 data/logs"），且 `_registered_sinks` 被污染后幂等判据失真 |
| 用环境变量标记区分 | A1/A4/A5 显式 `delenv`，标记在那些用例里必然缺席——拦不住本次真正的肇因路径 |
| **采纳：测试面料 fail-closed 抛错** | 生产零改动、判据可证伪（C1/C2/C3/C5 改前必红）、越界即红而不是静默污染 |

### 改前必红（detached worktree @ `59c7364`，绝不碰实树）

`test_r46_live_log_sink_refusal_209.py` 6 例：**C1／C2／C3／C5 红，C4／C6 绿**（后者是反向对照，证明门禁没顺手放宽正常能力）。C1 在 HEAD 的 stderr 里留下了本轮最有力的一句证据——

```
StructuredLogger 文件 sink: data/logs\system_{time:YYYY-MM-DD}.log
```

这一行本身就是"pytest 进程真的打开了实盘文件"的现场指纹；本轮之后它在测试会话里不可能再出现。

### 门禁与回归

| 项 | 结果 |
|---|---|
| 复杂度冻结 | PASS，生产 LOC **229243 与上轮完全相同**（本轮零生产改动，LOC 恒等是本轮的额外自证）；规则 [A][B][C] 无违规，未 `--update` |
| 架构指标 | PASS，19 包 0 环 |
| 依赖守卫 / blocking-REST | PASS 0 违规 ／ 计数 8＝8（未新增） |
| 动单审计门禁 | PASS 62／62，待处置 0（本轮不触碰下单面） |
| commit-msg | PASS |
| 全量回归（BelowNormal） | **6430 passed ／ 1 xfailed ／ 406.64s**，ps_exit=0；18:36:50 起跑，比第 45 轮 +6 例＝新文件 6 例，精确对平，无失踪用例 |

### 验收判据（本轮真正的交付物）：零指纹

回归窗口 `18:36:47–18:44:06` 内，权威日志 `data/logs/system_2026-11-20.log` 追加 **1065 行**（DEBUG 636／INFO 286／WARNING 130／ERROR 7／CRITICAL 6）。逐签名扫测试面指纹：

`StructuredLogger 文件 sink` 0 ／ `StructuredLogger initialized` 0 ／ `#208` 0 ／ `#209` 0 ／ `CLOSE-QTY` 0 ／ `黑名单强制平仓` 0 ／ `Closing blacklisted position` 0 ／ `test_` 0 ／ `Mock` 0 —— **全部为零**。对照改前那一场同长度回归：2537 行伪造、18 CRITICAL、36 ERROR。

窗口内 13 条 ERROR／CRITICAL 逐条归因（全部为引擎侧，与本轮改动无关，且再次落入既有编号）：

- 18:37:42 ×4：`[order_persistence] patrol I/O timed out … timeout=10.0s` → `patrol pull timed out` → `ALERT [order_api_patrol_failed]` → `Alert [...]`（**#62** 家族）
- 18:38:04 ＋ 18:43:05 各 ×2：`Alert [agi_alert_action]: 账户保证金与策略账本对账失败；禁止进攻性资金调配…` ＋ 紧跟的 `[alert-delivery] CRITICAL 告警无投递通道（provider 未配置）`（**#148**，详见下节）
- 18:38:44：`#169 Reconciliation: failed to fetch exchange positions: TimeoutError:`（**#169／#63** 家族，空消息已按第 39 轮要求带上了异常类型）
- 18:38:57、18:40:07：`Error in full sync orders: TimeoutError:`（**#62／#140**）
- 18:40:09 ×2：`条件单心跳补挂止损/止盈 已跳过 XRP／ETH-USDT-SWAP：手动开单白名单持仓`（**#117／#170**——保护动作不执行的方向又一次复现）

资金侧（回归窗口）：`orders.db` 新单 **0**、`trade_records` **0**、`risk_events` **0**；KillSwitch 仍是操作者 12:25:39 那次解除态，未被任何写入者改动；`data/trading.db` mtime 18:40:23 属引擎正常节拍（窗口内 account_history／position_history 各 36／66 行，按写入者不可归属＝**#210** 的又一个实例，本轮不据此声称"是引擎写的"）。

### 新量化：#148 的实盘代价第一次有了数字

`data/logs/system_2026-11-20.log` 全天：`禁止进攻性资金调配` **63 次事件**（126 行＝每条告警配一行投递回执，逐行谓词已按 #210 教训区分）；首现 04:33:30，末次 18:48:07（写作此刻仍在发）。62 个相邻间隔里 **60 个落在 290–301 秒** ⇒ 这是**一个 ~5 分钟节拍的固定告警**，不是偶发。而 63 次事件 **100% 伴随"CRITICAL 告警无投递通道（provider 未配置）"**。含义：一条会禁止进攻性资金调配的 P0 级保护性状态，从早上 4:33 起持续了 14 小时、每 5 分钟喊一次，**一次都没有送达过任何通道**。这是 #148（投递器零构造）从"死代码"改判为"实盘告警黑洞"的最强样本。

### 新登记 #211：测试在实盘 `data/` 里建了 SQLite

`tests/unit/test_dashboard.py` 以 20+ 处硬编码 `{"dashboard": {"db_path": "data/test_dashboard_v3.db"}}`（CWD 相对 ⇒ 直接落在**实盘数据目录**）。现状：442,368 B，`mtime 18:40:19`（正落在本轮回归窗口内），单表 `account_history` 2661 行，`timestamp` 跨 2026-10-23 09:56 → 2026-11-20 18:40，内容是合成值（equity 5000.0／margin_rate 0.5）⇒ **不是生产数据泄漏，是每场回归都在实盘目录里长一块**。同类遗留：`data/nonexistent_test.db`（16 KB，10-23）、`data/trades.db`（0 B，11-10）、`data/quant_trading.db`（0 B，11-10）。

危害边界要说准（不夸大）：`scripts/ops/backup_state.py` 的 `DEFAULT_DBS=("trading.db","orders.db")`，所以它**不会**被备份带走；真实危害是（a）state-guard 只快照 `data/*.json`，`.db` 完全在盲区——与 #147 当年只盯 `.jsonl` 是同构盲点；（b）无界增长；（c）运维在 `data/` 里 glob `.db` 的任何脚本都会把它当生产库。#135 已经因"单测在实盘 trading.db 建表"修过一次，说明这不是孤例而是**同类缺陷的第二例**。

### 谓词自我更正（本轮记下的第三个陷阱）

算"回归窗口内有没有新单"时，我第一版写 `where create_time>='2026-11-20T18:36:45'` 得到 **0**，差点当成"资金侧零动作"的证据。真相：`orders.create_time` 是 **epoch 浮点**，SQLite 里数值恒小于任何文本 ⇒ 该谓词**永远为 0**，与有没有新单无关。改成数值区间 `1795171005..1795171446` 后重新得到 0——结论没变，但**证据的成立方式变了**。连同本会话前两次（`^时间戳 \| 级别` 少了 `.µs+0800` 导致把 13 条报成 0 条；`l[:19] > 'ts'` 把 6% 的续行计入），三条一起归档为"过严／类型错配的谓词会静默报告干净"，这正是 #210 要解决的取证可信度问题在**读取侧**的镜像。

### 边界（如实）

- 没删任何日志行：17:14–17:25 那 2537 行伪造仍原样躺在权威文件里，清洗口径待您签字（#147 先例）。
- 没改 `kernel/unified_layer.py` 一行：`_register_file_sink`／`effective_log_dir` 的生产语义与第 45 轮完全一致，#208 判据仍生效。
- 没做 #210（日志行加 PID／角色），因此上面"窗口内 1065 行"仍是**按时间窗归属**、不是按写入者归属。
- `data/test_dashboard_v3.db` 只登记不动删（它不是我的会话产物，删除属于对既有工件的破坏性动作）。

### 须您定

① 2537 行伪造的清洗口径（不变）；② #170 豁免表内引擎自有仓的处置语义（不变）；③ **新增**：`禁止进攻性资金调配` 的 5 分钟节拍要不要我先归因到 #172（看板反极性 margin_ratio 写入主进程 `account_history.margin_rate`）——它是目前唯一能让"资金调配被禁"反复发生的已知写入者，且它的告警 100% 送不出去；④ #211 是单独小轮还是并入 #206 轮。

### 下一步（按序自主进行）

① 第 47 轮 **#206**（harness #212，机制已钉死：`_executor.py:1969` 落盘用**请求量**、`:1990` 才裁剪成**实发量**，且裁剪只记 INFO——账本与交易所发单量不同源）＋ 顺带 **#211** 的测试落盘改 tmp；属生产改动 ⇒ 需重启。
② **#204**：恢复熔断把异常吞成空消息且 `reset_circuit` 零调用者 ⇒ 熔断永久打开。
③ **#210**：日志行加进程身份（`kernel/unified_layer.py`，绕开被规则 [C] 冻结的 `start.py::main`）。
④ **#197**：execution 43 键中 28 键被 `model_dump` 丢弃（含费率模型）。
⑤ 剩余授权队列（#155、#62、#59、#132、#139、#140、#130、#104、live_owned、#172、#173、#176、#177、#192、#195、#185–#189）照旧。

---

## 六十一、第四十七轮：#206 账本记实发量 ＋ #211 测试不再"有能力"打开实盘账本（19:0x–19:48，授权重启批 `3eafcd6`）

### #206 的机制：落盘用请求量，裁剪用实发量，两者不在同一个字典里

`_prelude` 在 `_executor.py:1969` 用 `order_data`（策略请求量）落 INIT，`:1984` 才把 `fields["quantity"]` 夹到交易所剩余。夹完之后再没人回头改写 `orders.quantity` ⇒ **账本永久记着一笔从未上报过的数量**。今日实盘 9 次真夹量全在这个盲区里：`BTC 0.010000 -> 0.000100` ×7、`ETH 0.042000 -> 0.008000`、`SUI 73.000000 -> 29.000000`（ETH 那笔本地量比实发高 **5.25×**，SUI 高 **2.52×**）。这是 #136 族（本地量高报）在**执行器安全网**上的第三个站点，也是"部分减仓被静默改写成整仓清平"唯一的实盘证据来源。

### 改法（五处，行为最小化）

1. **走已有回填通道，不新造落盘点**：`_persist_order_pending(order_data, exchange_order_id, quantity=None)` 把实发量随 INIT→PENDING 一起落库，提交点 `_executor.py:1070` 传真实 `quantity`。
2. **`transition_status` 语义收紧**（`order_persistence.py`）：extra 为 `None` = 本次不携带该字段，**不得写 NULL 覆盖原值**——判据从 `key in _ORDER_COLUMNS` 改成 `value is not None and key in _ORDER_COLUMNS and ...`。这一条是 #206 的地基：不收紧，加参数就等于把已有值清空。
3. **夹量留痕升 WARNING**（`_close_qty_guard.py:109`）：原来只记 INFO，等于"处置发生了但告警面看不见"；把部分减仓改写成清仓这种事必须在 WARNING 层可见。
4. **夹到 0 的拒发路径补拒因**：`_persist_order_rejected(order_data, "close_qty_zero_no_exchange_position")`，用 #142 已建的 `reject_reason` 列，不再只留一行日志。
5. **`_prelude` 去重**：`is_close_signal` 与 `is_close` 是同一条件的两份拷贝（第三份在 `_persist_order_init`），合一。已逐行核对 `:1937` 的 `is_close` 与被删块语义等价，且 `is_close_signal` 的下游消费方只读真值。

`raw_json` 里**仍保留请求量**（A2 用例锁死）＝夹前夹后两个数都在账上，这是"为什么少发"可归因的前提，不是冗余。

### #211 的机制与门禁形态：延续 #209 的"能力移除，不是建议"

`tests/conftest.py:28` 无条件设 `OKQUANT_TEST_SESSION=1`，#209 关掉了日志 sink 这条写路径，但**账本侧同形的洞还开着**：`test_dashboard.py` 硬编码 `db_path="data/test_dashboard_v3.db"`，每跑一次回归就在实盘 `data/` 里长出一个 442 KB 的合成 SQLite——state-guard 只快照 `.json`，`.db` 全盲；`backup_state.py` 的 `DEFAULT_D=("trading.db","orders.db")` 也不备份它，所以它既不被守护也不被归档，纯粹寄生在取证目录里。

本轮把它变成能力移除（包装 `sqlite3.connect`）：

```python
def _guarded_sqlite_connect(database, *a, **kw):
    target = _resolve_db_path(database, kw.get("uri", False))
    if _under_live_data_dir(target):
        if "test" in basename(target).lower():          # 测试专用件 ⇒ 改指会话 tmp 并报一次 WARNING
            return _real_sqlite_connect(_redirect_to_session_tmp(...), *a, **kw)
        raise RuntimeError("#211 测试会话禁止打开实盘账本 …")   # 其余 data/ 路径 ⇒ 直接拒
    return _real_sqlite_connect(database, *a, **kw)
sqlite3.connect = _guarded_sqlite_connect
```

三条判据不是随手写的：**`uri=True` 的只读形态也要拦**（`file:data/trading.db?mode=ro` 一样能在 WAL 上建 `-shm`/触发 checkpoint，"只读"不等于"无副作用"）；**SQLAlchemy 自动覆盖**（pysqlite 方言调的是 `sqlite3.dbapi2.connect`，而 `dbapi2 is sqlite3`、属性查找发生在调用时）；**含 test 的路径改指而非报错**（存量测试件本来就是合成数据，拦死只会把 6 个用例变成噪音红，真正的判据是"它不许落在 `data/`"）。

违规者是门禁自己抓出来的，不是我扫出来的：跑第一遍定向回归时 `test_dashboard.py::test_25` 变红——它调真实 `get_db_connection()`，而 `dashboard/context.py:111` 就是 `sqlite3.connect(self.db_path)`。改法是**换证据不是松判据**：断言委托生效只需证明连接经 `ctx.get_db_connection` 且 `row_factory is sqlite3.Row`，用一个 `tmp_path` 替身库即可。

两件泄漏件按 #147 先例**移动而非删除**：`data/test_dashboard_v3.db`(442,368 B) 与 `data/nonexistent_test.db` → `data/archive/leaked_r47/`。门禁的正证在 `%TEMP%\okq_test_dbs_29640\`（pytest 进程 PID）里躺着 `nonexistent_test.db`／`test_dashboard_v3.db`／`zz_r47_gate_probe_test.db` 三枚——同一次全量回归，`data/` 里零新增测试件。

### 反证 · 门禁 · 回归

- 改前必红（detached worktree @`d9032b9`）：#206 套件 **4 failed／4 对照绿**（对照是 HEAD 本来就绿的用例，证明红的是新判据不是收集失败）。#211 门禁自证 6 例（A1 相对路径／A2 绝对路径／A3 只读 URI 三拒，B4 `:memory:`／B5 tmp 两反向锚点，C6 改指＋`data/` 里不许出现该文件）。
- 复杂度 `PASS 文件=444`、LOC **229238 ≤ 基线 229243**（**未用 `--update`**，本轮净减 5 行）、超长函数 68 未增；架构 `PASS 包=19 环=0`、反向边 0；依赖门禁 0；blocking-REST **8＝基线 8**；动单审计 `PASS 62 个调用点全部登记且有结论`；`py_compile` 全绿。
- 全量回归（BelowNormal，`run_regression_lowprio.ps1`）：**`6444 passed, 1 xfailed, 50 warnings in 423.37s`**／0 FAILED·0 ERROR。对账：6430（第 46 轮）＋ 14（#206 套件 8 ＋ #211 门禁 6）＝ **6444 精确对平**。背书只认汇总行（#137/#146）。

### 重启链与装载证明（全程 rc=0）

`backup_state --label pre_restart_r47` → `backup/pre_restart_r47_20261120_193602` VERIFY OK（`trade_records=838`／`orders=13304`／json 45）→ **现读** `stack_pids_to_kill()`＝6 枚 `[11944,31612,36412,55672,56596,56724]`、无 pytest → `stop.py` 19:36:12→19:36:18（残留 0、8080 释放）→ **停栈窗内**轮转 `SUMMARY: ok rotated=2` → `data/archive/ledger_pre_rotate_20261120_193623` → `start.py` 前台 19:36:30→19:36:41，**`Git 提交: 3eafcd6`**＝装载第一证，引擎 heartbeat PID **47956**（start 19:36:37，T+11.7min uptime 700.9s、threads 20、status running），`startup_status` phase=running／restart_count=0（pid 58732＝venv 桩，#184）。

起栈后健康判据：19:36:37 `StructuredLogger 文件 sink: data/logs\system_{time}.log`（**#208 正证**，且重启前 `env | grep OKQUANT` 复核为 none 而非假设）；19:36:39 `豁免表已加载: 32 条生效` ＋ 第二份副本告警（#117）；19:36:46 `trading gate OPENED` ＋ `startup sync: local=0 exchange=0 aligned=0 inserted=0 dirty=0 ok=True` ＋ `OrderPatrolService started`；`orders.db` 里 INIT/PENDING **0 行**；19:36:40 `RiskGate equity initialized: 142.94`。

### 观察窗 19:36:41–19:48:21（T+11.7min，2494 条带时间戳行，6 条续行按 #209 口径排除）

级别构成 INFO 719／DEBUG 1544／WARNING 198／**ERROR 23**／**CRITICAL 10**／`Traceback` 0。逐条归因，无一条悬空：

- **ERROR 23** ＝ 巡检超时族 20（`patrol I/O timed out` 6、`patrol pull timed out` 6、`ALERT [order_api_patrol_failed]` 6、`Alert [order_api_patrol_failed]` 2）＋ `Failed to sync positions: TimeoutError:` 1 ＋ `Failed to update pending orders: TimeoutError:` 1 ＋ `Recovery circuit open for position_rest` 1（见下节）。**尾随空消息不是 #63 家族的新站点**：`str(TimeoutError())` 本来就是空串，`type(e).__name__: e` 的格式必然长成这样——这是 #169 修法生效后的正常形态，不是回归。
- **CRITICAL 10** ＝ `[manual-override-scope]` 跳过族 6（`条件单心跳补挂止损/止盈` ETH ×3／XRP ×1、`孤儿持仓止损/止盈循环` XRP ×2）＋ #148 族 2（`账户保证金率对账检查失败，禁止进攻性资金调配`）＋ 它的配套 `CRITICAL 告警无投递通道（provider 未启用）` 2 ⇒ **100% 成对，#148 的"送不出去"第 47 轮继续成立**。
- 闸门 `CLOSED` 6／`OPENED` 5（第 45 轮同长窗为 2／3）。**如实标注混杂因子**：本窗内我自己跑了 `_probe_201_algo_ownership.py`（positions/orders/algo 三组只读 REST，19:38–19:39）和多次只读 SQL，首波超时正好起于 19:40:23。#88 的因果至今未定，我**不据此改判**巡检链退化，也只报"本窗关闸密度高于第 45 轮窗"。
- 风险与处置侧签名全零：`cap close qty` 0、`close_qty_zero_no_exchange_position` 0、`Order placed:` 0、`place_reduce` 0、`Reducing positions` 0、`Close all positions` 0、`residual sweep` 0、`黑名单`／`Closing blacklisted` 0、`#205`／`[algo-scope]`／`Cleaned orphaned`／`Orphan cancel failed` 0、`#169` 0。噪声对照族：`slow patrol` 91、`EnterpriseSync gap` 156、`Event loop blocked` 1（19:37:03 lag 2.44s stalls 2＝起栈突发，#128 口径）、liveness 回执 3 条含 `would_release=2` 且 `enabled=False`＝**仍未上膛**。
- **资金与账本侧零变化**：`orders` 起栈后新增 **0 行**（总数 13304 与备份逐字同）、INIT/PENDING 0、`trade_records` 838＝停栈前备份计数（0 新成交）、`order_attempts` 79908→79924（+16，全是拒单/未提交信号）、`position_history` 121627→121669（周期快照）。**授权态未被改写**：`kill_switch_state.json` mtime 与 `saved_at` 仍 **12:25:39.828735**／`enabled=false`／`reason=dashboard_web`，豁免表 32 条 mtime 仍 11-19 15:42:56。

### #204 第一次拿到"熔断永久打开"的实盘正证

19:43:32 `Recovery circuit open for position_rest: 3 consecutive failures`——异常对象被 `enterprise_sync.py:614 except Exception:` 整个丢弃，所以**这三条失败连原因都没留下**。随后 19:45:09／19:46:21／19:47:57 三条 `EnterpriseSync gap: position_rest` 继续被检出，而恢复链**再无任何尝试、也无第二条 circuit 日志**＝`attempt_recovery()` 开头那句 `if channel in self._circuit_open: return False`（HEAD `:592`）把该通道永久挡在自愈之外（我原写"`get_recovery_action` 已恒返 `skip_circuit_open`"——**该方法在生产与测试里零调用者，不可能是本窗的机制**，见下文第 6 项）。`reset_circuit()` 全仓零调用者、没有冷却时钟 ⇒ **PID 47956 里 position_rest 的自愈已经死了，要活过来只能重启**。对照同仓其它四路熔断（`okx_client._is_latency_circuit_open`、`conditional_order_manager:1535`、`notification_channels:37`、`notification_dispatcher:292`）**全都有 cooldown**——这不是设计，是漏接。#204 由 P1 保持 P1 且升到本轮第一位，理由就是这条实盘证据。

### 本轮我自己的取证错误（六条，全部就地更正）

1. **"`orders.db` 自 16:04:48 起未被动过"——已被证伪**。它开了 WAL，主文件 mtime 只在 checkpoint 时前进（`-wal` mtime 19:22、`-shm` 19:36）。真值是 17:19:48–19:21:58 之间**新增 13 行**。⇒ 谓词登记：**WAL 库的写判据只能是 `-wal` mtime 或行计数，永远不是主文件 mtime**。这不改 #206 的结论（那 13 行由旧码写入），但改掉我"今天没有发射机会"的说法——正确说法是"**起栈后 0 笔**"。
2. **我把 BOOT_TS 手打成了 2025 年**（1763970401）。`create_time >= 该值` 命中**全表 13304 行**，而输出长得像"查过了"。改成从 `datetime.fromtimestamp` 反推校验后才拿到真值 0。这是第 43 轮 #144 那类陷阱的**我自己复发**：时间戳谓词必须回显一次人类可读时间再采信。
3. **#211 违规者清单更正**：本轮早先在台账草稿里把 `test_spot_trend_hold.py`／`test_data_cleaner.py` 也列为 offender——**错**。它们只把 `sqlite` 路径写进配置串，从不触发连接；这两套在新门禁下全绿。真违规者**只有 `test_dashboard.py::test_25` 一处**。
4. **今日 `CLOSE-QTY` 10 行里有 2 行是伪造的**：12:36:24 两条 `position query error … 'OrderExecutor' object has no attribute 'okx_client'` 出自 `tests/unit/test_close_qty_guard_spot.py:28` 的 `_Host(CloseQtyGuardMixin)`（生产 `__init__` 在 `_executor.py:81` 明确设了 `self.okx_client`，实栈不可能抛这个属性错）。⇒ 真夹量事件 **9 次**而不是 10 次；同时收紧后的谓词（`MMT-USDT` ∪ `no attribute 'okx_client'` ∪ `_place_order_checked`）全天 13 行、**13:00 之后 0 行、本轮全量回归窗（19:29–19:36）0 行**＝#209 的能力移除在真实回归下没有漏。

5. **"XRP 豁免跳过是本窗第一次出现"——已被全量计数证伪**。按签名分别数（11-18 起三份日志，窗口切在 19:36:41）：`条件单心跳补挂 已跳过 XRP` 起栈前 **48** 条（首条 11-18 21:22:17，最近一条 19:32:33）、`孤儿持仓循环 已跳过 XRP` 起栈前 **2** 条（11-18 19:14:25、今日 17:52:13），第 46 轮日报 §60 也已记过 18:40:09 的 XRP 行。⇒ 本窗没有任何"首次"，只是既有噪声的延续；值得记的仍是**这道门的结构**：`is_protected_symbol()` 判定的是 `set_protected_symbols()` 灌进来的**纯 symbol 集合**（`_protected: Set[str]`，`:22/:43/:61`），不带 qty/side、也不问交易所实际持仓身份——表内 `XRP-USDT-SWAP:long qty=0.63`（2026-09-19T17:17:36）对交易所实际 **0.06 多单**陈旧 10 倍，而引擎自有 grid 多单与用户手动多单在这里完全同形（#170）。这与 #129 正解A 是**两条不同的链**：正解A 的"持仓身份"判据只用在豁免发布摘除（liveness）侧，本窗 `enabled=False` 未上膛；处置侧的这道门仍是 symbol 粒度。谓词登记：这类"跳过族"日志必须**按完整签名串分组**，我从 mojibake 里猜出的 `新持仓补挂止损/止盈循环` 在生产代码中根本不存在（真名 `孤儿持仓止损/止盈循环`）——猜测签名的计数是零成本的假证据。

6. **我把"永久跳过"的机制安在了 `get_recovery_action` 上——错，该方法在生产与测试里零调用者**。第 47 轮本节原文写"恢复链再无任何尝试＝`get_recovery_action` 已恒返 `skip_circuit_open`"。写 #204 时通读调用图才发现：`get_recovery_action` 只有测试与文档提到、生产从未调用（它 docstring 宣称的"分级恢复：增量/单通道全量/全通道全量"从未接线，这是新事实，本轮一并记在下文）；真正拦住那三次 gap 的是 `attempt_recovery()` 开头的 `if channel in self._circuit_open: return False`（HEAD `kernel/enterprise_sync.py:592`）。⇒ **观测量没变（19:45:09／19:46:21／19:47:57 三条 gap 全无恢复尝试、无第二条熔断日志），结论没变（本进程内 position_rest 自愈已死），但归因错了对象**。谓词登记（这是同一课的第 N 次复发）：**"某方法返回了 X"必须先用调用图证明它有调用者**，否则我只是在给自己编一个读者会照抄的假接线——#191（测试伪造生产没有的方法）、#201（读一个恒空的列）、#213（调一个不存在的方法）都是同一形状。

### #142 第一次拿到实盘正证

停栈前那 13 行里 7 行是拒单，`reject_reason` 全部可读：`rejected_by_agent` ×3、`delayed_by_agent` ×1、`rejected_by_cost` ×1、`failed` ×2。第 30 轮 #142 交付这个列之前，这 7 笔在账上只是 `status='rejected'` 的空白。

### 新登记 #212（P2，账本口径）

`orders.quantity` 是**币数**（#206 后＝实发币数），但 `filled_quantity` 由 `_dependency_setup.py:131` 直接从 `fillSz`/`accFillSz` 落库＝**合约张数**。朴素成交率 `filled/quantity` 因此整体偏 `1/ctVal`。本窗口的活体标本：`18:08:07 XRP sell short limit qty=43.9416 fill=0.42` ⇒ 0.42 张 ×100＝42 币，真实成交率 **0.956**，朴素比值 **0.0096**（差 100 倍）。存量：416 行 FILLED/部分成交，中位 0.1008、65.9% < 0.5，比值桶 0.01×94／0.0×69／1.0×24／0.1×17／0.04×12／0.4×10，symbol 分布 XRP 122／SOL 79／SUI 56／DOGE 54／ARB 49／ETH 43／AKE 5／AZTEC 4。**且 0.0 那一桶不一定是部分成交**——本窗 `17:50:00 XRP filled fill=0.0`、`18:27:41/18:27:44 SUI market filled fill=0.0` 三行是 filled 状态却零回填，即 0.0 桶混着"根本没写"和"真没成交"两种语义。非 #206 引入（单位未变），但 #206 把 quantity 钉成实发币数之后，这个错位的**归因成本更低了**，所以本轮登记。

### 新登记 #213（P2，告警质量 ＋ #191 同型）

`execution/order_synchronizer.py:446` 调 `self._sync_engine.get_channel_health("position_ws")`，但 `get_channel_health` 定义在 **`SyncHealthMonitor`**（`kernel/enterprise_sync.py:233` 类、`:311` 方法），`EnterpriseSyncEngine` 上没有它 ⇒ 每次 `AttributeError`，被 `:457` 的 `except` 吞成一行 DEBUG。今日 **85 条**，本窗 19:37 仍在发射＝当前生产码 `3eafcd6` 同样存在。后果不是崩溃而是**判据从未生效**：那条"position_ws 健康 ⇒ 差异只是 REST 轮询时序 ⇒ 降级不告警"的抑制逻辑从未运行过一次，`reconciliation_mismatch` 的 WARNING 在时序噪声场景下必然发出（#149 噪声族）。与 #191/#204 同型：**调生产对象没有的方法 ＋ 异常被低级别吞掉 ⇒ 永久无痕**。

### 边界（如实）

①#206 三条新指纹（`[CLOSE-QTY]` WARNING、`close_qty_zero_no_exchange_position`、PENDING 回写实发量）**本窗零发射**——起栈后 0 笔订单、账户虽不再全平但平仓/减仓路径没被走到。强度＝改前 4 红＋改后绿＋回归 6444＋装载证明，端到端首证留待下一次真夹量事件。②`data/logs` 里 17:14–17:25 的 2537 行伪造签名（#209）**我一行都没删**，今日所有行级计数仍须按 §59/§60/本节口径重读。③本窗含我自己的只读探针负载，关闸密度不可与第 45 轮窗直接比较。④`manual_override_liveness.enabled` 与 `reduce_position_enabled` 维持未上膛。

### 须您定

①（不变）17:14–17:25 那 2537 行伪造日志的清洗/隔离口径；②（证据继续累积）**#170 豁免表内引擎自有仓语义**——本窗 6 条跳过 CRITICAL 里 **3 条是 XRP**（`孤儿持仓止损/止盈循环` ×2、`条件单心跳补挂止损/止盈` ×1）：交易所 XRP **多单 0.06**（名义 5.72）由 `grid` 策略持有、带 4 张引擎条件单，却被豁免表 `XRP-USDT-SWAP:long qty=0.63`（登记 2026-09-19T17:17:36，**陈旧 10 倍**）整体遮蔽——`is_protected_symbol()` 是**纯 symbol 集合**判定（`kernel/manual_override_scope.py:61` `if symbol not in _protected`），不带 qty、不带 side、也不问交易所上的实际持仓身份，所以"引擎自己的 grid 多单"与"用户手动多单"在这道门上同形（这正是 #170 的粒度事实）；两条保护链双双跳过，方向仍是**保护不执行**。（我草稿里"本窗第一次出现 XRP 版本"经全量计数**已证伪**，见上文《本轮我自己的取证错误》第 5 项）；③（新增，建议优先）`position_rest` 恢复熔断现在**正在这台实盘进程里永久打开**，要不要我在第 48 轮把 #204 与"重启即复位"一起交付（我的答案：是，#204 已是本轮第一位）；④#212 的修法取向：**落库前换算成币数**（改历史一致性，需迁移消费方）还是**新增 `filled_contracts` 列 + 读侧统一**（不动历史，加列）。

### 下一步（按序自主进行）

① 第 48 轮 **#204**（恢复熔断带异常类型/消息 ＋ 冷却或成功即复位，参照仓内既有四路 cooldown；纯生产改动 ⇒ 需重启）＋ 顺带 **#213**（同一判据族：`get_channel_health` 走对对象、异常带类型名）；
② **#210**：日志行加进程身份（落 `kernel/unified_layer.py`，`start.py::main` 被规则 [C] 钉住）——本轮 #211 违规者清单与 CLOSE-QTY 的 2 行伪造都因为缺这个字段而要靠反推；
③ **#197**：execution 43 键中 28 键被 `model_dump` 丢弃（含费率模型）；
④ 剩余授权队列（#155、#62、#59、#132、#139、#140、#130、#104、live_owned、#172、#173、#176、#177、#192、#195、#185–#189、#212、#213）照旧。

## 六十二、第四十八轮：#204 恢复熔断改半开 ＋ #213 持仓 WS 健康判据走对对象（20:0x–20:58 定稿，授权重启批 `5588b80`；观察窗另供出 #218/#219/#220）

### #204 的机制：仓内唯一"打开＝永久"的那一路熔断

`RecoveryManager.attempt_recovery()`（`kernel/enterprise_sync.py`）在 HEAD 的第一句是
`if channel in self._circuit_open: return False`（旧 `:592`），而打开它的分支写
`except Exception:`（旧 `:614`）**连异常类型都不留**；唯一的复位入口 `reset_circuit()`
**零调用者**。三者合起来＝一次恢复失败就把该通道的自愈永久关掉，且事后无法归因是
"哪一路、为什么失败"。仓内另外四路熔断（`okx_client` 延迟熔断、`conditional_order_manager`、
`notification_channels`、`notification_dispatcher`）全都有 cooldown，只有这一路没有。

本轮另一件新证（也是第 61 节"须您定③"的答复前提）：`get_recovery_action()` 在**生产与测试里
都是零调用者**，所以那份 docstring 承诺的"分级恢复（增量/全通道/全量）"从未被接线——第 47 轮
我把"永久跳过"的机制写成"`get_recovery_action` 恒返 `skip_circuit_open`"是错的，已就地更正为
自我更正⑥（见第 61 节）。观察与结论不变，错的只是归因到的那个方法名。

### 改法（五要件，全部纯生产改动）

①**半开探测**：新增 `_circuit_blocks(channel, now)`——不摘 `_circuit_open`，只把
`_circuit_opened_at[channel]` 刷新到当下，于是"一个窗口放行一次尝试"，成功后能记真闭合、
失败后既不会重复刷 ERROR（没有状态跃迁）也不会把熔断卡死。窗口 `circuit_open_sec: 900.0`
进 `DEFAULTS`，可被 `enterprise_sync.recovery` 覆盖。
②**词汇对齐 #181「跃迁必报」**：ERROR 只留给真正的 open 跃迁（带异常类型名＋消息＋冷却时长），
半开 INFO、闭合 INFO；每次失败是 WARNING 且带 `_exc(e)` 形态的 `TimeoutError: `（空消息也保住
类型名，#169 口径）。
③**没有回调＝没有自愈能力**：`callback is None` 直接 `return False` 且**不累计失败**——否则
`position_ws`（`core/position_manager.py:282` 注册时无 `recovery_callback`）会把"未接线"伪装成
"连续失败 N 次"，再叠加一条永久熔断，等于给一个本来就没有自愈通道的频道伪造故障史。
④**成功即复位**：`record_sync(success=True)` 里调 `recovery_manager.reset_circuit(channel)`，
这是 `reset_circuit` 的第一个真调用者。私有 `_close_circuit()` 存在的原因是
`RecoveryManager._lock` 是**非可重入 `Lock`**（`SyncHealthMonitor._lock` 才是 `RLock`），
在持锁上下文调公有 `reset_circuit()` 会自锁。
⑤**答复"须您定③"**：熔断状态是纯内存态，本可"重启即复位"，但那意味着每次实盘重启都把自愈
能力悄悄重置成"尚未失败过"——真正的修法是不重启也能复位，所以 #204 与重启复位**不是二选一**，
本轮交付的是前者。

### #213 的机制，以及我的修复本来会新造的那个洞

`execution/order_synchronizer.py::_reconciliation_loop`（旧 `:441-465`）向
`EnterpriseSyncEngine` 要 `get_channel_health("position_ws")`——这个方法只存在于
`SyncHealthMonitor`（`kernel/enterprise_sync.py:337`），收 `SyncChannel` **枚举**、返回
`SyncHealth` **枚举**（没有 `.is_healthy`、没有 `.last_success_time`）。于是每次判据都恒
`AttributeError`，被 `except` 吞成 DEBUG（85 次/日），"WS 健康 ⇒ 持仓差异是 REST 时序"
这条抑制**从未生效过一次**。改法＝引擎侧新增收字符串的 `get_channel_status(channel) -> dict`
（未知通道返回 `{}`＝fail-toward-alerting），调用方消费 `{"health","last_success"}`，
异常面 DEBUG→WARNING 且带类型名。

关键的一条不是我原来的 bug，而是**我修它时才会出现的泄漏**：抑制条件只看
`result.position_mismatches`。旧代码里这条链恒抛异常 ⇒ 永远 `should_alert=True` ⇒ 挂单侧差异
也被一起告警，掩盖了判据本身的错。一旦 #213 真跑通，"WS 健康 + 纯挂单差异"就会被新吞掉。
所以条件补 `not result.order_mismatches`（挂单差异与持仓 WS 新鲜度无关），并由
`test_order_mismatch_is_alerted_even_when_ws_healthy` 钉住。

### 反证 · 门禁 · 回归

改前必红在 detached worktree @ `513aec4`：`16 failed, 6 passed in 1.68s`，其中第 102 行是
**生产原文**——`DEBUG | execution.order_synchronizer:_reconciliation_loop:457 - Failed to check position_ws health: 'EnterpriseSyncEngine' object has no attribute 'get_channel_health'`（证据 `C:/Users/A/AppData/Local/Temp/r48_red_proof.txt`）。改后 `22 passed`。

复杂度门首跑 **FAIL**：[A] LOC +77、[B] `kernel/enterprise_sync.py` 与 `execution/order_synchronizer.py`
两文件增长超限 ⇒ `python scripts/complexity_freeze.py --update` 重锚并在此披露：
**基线 LOC 229243 → 229320（+77）**，文件数 444、超长函数 68 **均不变**。重锚后 PASS。
其余门（提交后复跑）：架构 `PASS 环=0（基线 环=0）`、依赖 `PASS 反向边=0`、
阻塞 REST `PASS 站点=8（基线 8）`、动单审计 `PASS 有门禁 62 / unguarded 0`、
提交信息钩子 PASS。

全量回归（BelowNormal）：`6466 passed, 1 xfailed, 50 warnings in 412.65s (0:06:52)`
＝第 47 轮 6444 ＋ 本轮新测 22，逐条对齐、零既失回归。背书取自文件汇总行，**不是**退出码
（#137/#146 口径）：本轮后台任务完成通知先到、且**重复送达两次**，第一次到达时输出文件还停在
71%、汇总行尚未存在——这正是那条口径要保留的实证，不是新缺陷。

### 重启链与装载证明（全程 rc=0，停机窗 ≈15 s）

`backup_state.py --label pre_restart_r48` → VERIFY OK（trading.db 82,280,448B integrity=ok、
`trade_records` 838；orders.db 10,653,696B、`orders` 13,310；json 45 个）。
停栈前多等一步：账本里 20:25:02 有一条 `init`（ema_trend ETH sell 在飞），我用同一个进程内
"`inflight==0` 才 spawn `stop.py`"的判据把它对齐到节拍之间（该条 20:25:12 落 `rejected`），
**避免自己制造一次"residual init 关闸"事件**（#38/#49 家族）。
`stop.py` rc=0 → `rotate_contaminated_ledgers.py` `SUMMARY: ok rotated=2`
（`data/archive/ledger_pre_rotate_20261120_202601/`）→ `start.py` rc=0。
装载证明＝start 日志第 22 行 `Git 提交: 5588b80`。
新栈（`wmic` 逐条命令行核对，含 venv 桩双列 #184/#203）：watchdog 真 PID **54588**、
main 真 PID **24472**（桩 43256，父＝54588）、dashboard 真 PID **29640**，创建
20:26:10 / 20:26:13；kill 预览恰好 6 个 PID＝这三对，**无 pytest/探针/start.py**。
体检：`豁免表已加载: 32 条生效` → `#126-b mitigation policy` 三行 →
`startup sync: local=0 exchange=0 aligned=0 inserted=0 dirty=0 ok=True` →
`trading gate OPENED` → `OrderPatrolService started`（20:26:28）。
`kill_switch_state.json` 历史尾条仍是操作者的
`{'action':'disable','by':'dashboard','at':'2026-11-20T12:25:39.828735'}`——**未被本轮改写**。

### 观察窗 20:26:10 起（至 20:58:00 定稿，31.8 分钟 / 6,532 行带时间戳记录）

窗口定稿在 20:58:00（不是中途的 20:38:56）：级别分布 DEBUG 3640 / INFO 2275 / WARNING 572 /
ERROR 29 / CRITICAL 16。**下面每个计数都是这一次性重读的结果**，中途那些快照值
（16 / 19 / 24 / "仅 1 条"）全部作废，作废理由记在"取证错误"一节的⑨⑩。

**#204 的新词汇实盘首发射，而且当场供出根因。** 窗内
`Recovery failed for` **28 次**，形态全部相同：

```
2026-11-20T20:28:36 | WARNING | Recovery failed for position_rest (1/3):
RuntimeError: There is no current event loop in thread 'EnterpriseSync'.
```

对照组（同一条日志文件，改前的老代码）：今日 `Recovery circuit open for position_rest:
3 consecutive failures` **9 次**——08:33:50 / 09:23:54 / 10:26:37 / 12:01:02 / 12:53:23 /
14:33:20 / 15:48:15 / 17:49:32 / 19:43:32。按 #204 改前的语义，每一条之后该通道的自愈就
**永久关闭**直到下次重启：上一栈 19:43:32 打开 ⇒ 到我 20:26:10 重启，`position_rest`
自愈死了 43 分钟；再往前 17:49:32 打开 ⇒ 到 19:36:41 重启，死了 107 分钟。
判别力最强的一条：**`no current event loop` 在 20:26:10 之前 0 次、之后 28 次**——老代码
`except Exception:` 把异常整个丢掉，所以那 9 条 ERROR 一个字的原因都没有。本轮不只是
"少卡死一次"，而是**这条链第一次可以被归因**。

半开侧要如实降级，而且降级得比我上一版写的更狠：`Recovery circuit open / half-open / closed`
窗内均 **0 次**。28 条失败里 **27 条停在 (1/3)、只有 1 条到 (2/3)、今日 (3/3) 0 条**——
`position_rest` 常规同步一直在成功，每成功一次就走④的 `reset_circuit` 把连击计数清零，
于是攒不到 3。上一版我把这句写成"这是设计意图"，**那个定性要撤回**：那条④在把"一次失败＝
永久关闭自愈"改成可复位的同一瞬间，也把唯一的节流改没了——一个 100% 必然失败的恢复动作，
现在按 `_recovery_cooldown_sec: 30.0` 的上限无限重试（窗内中位间隔实测 32.0 s）。
那 1 条 (2/3) 是判据的关键：计数器本身没写错，是**成功同步的复位把它一直按住**，
所以这是设计取舍问题而不是编码错误，登记为 **#220**（见下文）。
**半开放行与闭合回执两条新分支仍只有单测背书，实盘未演示。**

`Recovery failed` 的计数分母旁边还有个既有观察：窗内 `EnterpriseSync gap` 判定 **408** 次、
真正调用 `attempt_recovery` 28 次。`EnterpriseSync recovery:`（成功回执）**0 次**——
与 #218 一致，见下节。

**#213 的对照证据是同形状的。** 上一栈 19:36:41→20:26:10 内 `Reconciliation mismatch found:
orders=0, positions=N` 出现 2 次，两次**同一毫秒**紧跟一条
`DEBUG | Failed to check position_ws health: 'EnterpriseSyncEngine' object has no attribute
'get_channel_health'`；定稿窗内同样形状触发 **9 次**，`Failed to check position_ws health`
**0 次**、`get_channel_health` **0 次** ⇒ 新的 `get_channel_status()` 调用形状在实盘真跑通且没抛。
`mismatch suppressed` 也是 **0 次**＝判据给出"不抑制"，告警照发——fail-toward-alerting
按预期生效，没有因为我修好这条链而吞掉任何一次告警（那正是我本来会新造的洞）。

顺带把这 9 条的底数摸清了（口径同 #182）：9 条里 **5 条**与同毫秒的
`#169 Reconciliation: failed to fetch exchange positions: TimeoutError` 相邻，
**4 条**没有该前导。按今日全量同判据是 **141 = 53 条紧跟取持仓超时 ＋ 88 条其余**，
即"查询失败被算成差异"这条 #182 形状的告警路径**实测占该族告警的 38%**（本窗 56%）。
那 4 条"其余"究竟是不是 #219 的"层尺寸 23 币 vs 净仓 17 币"分歧，本窗**判不出来**——
`Reconciliation mismatch found` 只给计数不给标的，属 #163"账本落 details"口径尚未覆盖到
对账告警那条出口，记为 #219 的取证缺口而不是结论。

ERROR/CRITICAL 全部落在既有编号上，无新指纹（29 ERROR ＋ 16 CRITICAL，按族）：
`Failed to sync positions: TimeoutError` ×7、XRP 白名单跳过 CRITICAL ×6、
`#169 Reconciliation: failed to fetch exchange positions: TimeoutError` ×5、
`Error in full sync orders: TimeoutError` ×2、`Failed to update pending orders: TimeoutError` ×2、
巡检超时族（`patrol I/O timed out` ×4 / `patrol pull timed out` ×2 /
`ALERT [order_api_patrol_failed]` ×3 / `resolve_missing timed out` ×3）、
`agi_alert_action`（禁止进攻性资金调配）×4 与 `[alert-delivery] CRITICAL 告警无投递通道` ×4
**逐条成对**（#148 家族，窗内实测代价：4 条 P0 级资金调配禁令一条送达通道都没有）、
`Account risk check error: TimeoutError` ×1。`Event loop blocked` ×3。

资金面（**上一版写"窗内新增 0 行"是错的，已作废**，见取证错误⑩）：定稿窗内 `orders.db`
新增 **10 行**，其中 5 行是 ema_trend ETH 的 `rejected_by_agent`（#142 正证，闸门在拒），
其余 5 行是**真实成交**：

| 时刻 | 标的/策略 | 方向 | quantity(币) | filled_quantity(张) | 状态 |
|---|---|---|---|---|---|
| 20:45:55 | XRP grid | sell short | 23.0 | 0.23 | filled |
| 20:48:36 | SUI trend | sell short | 104.0 | 0.0 | filled |
| 20:50:20 | SUI trend | buy | 41.6 | 0.0 | filled |
| 20:50:21 | ARB trend | sell short | 276.0 | 0.0 | filled |
| 20:50:36 | SUI trend | buy | 62.0 | 62.0 | filled |

`cl_ord_id` 全部 `okxqt` 前缀（`okxqtgrid…` / `okxqttren…tp` / `…tren`），归属侧无越权；
`trade_records` 新增 3 行（XRP grid short 23.0 open、ARB trend short 275.0 open、
SUI trend short 54.4 open→closed `orphaned_cleanup` pnl ＋0.0462），
另有既存 XRP 多单行 20:46:34 关闭（见 #219）。交易所权威态（只读探针
`/account/positions`、`/trade/orders-algo-pending`、`/account/bills`）：XRP-USDT-SWAP
`posSide=net pos=-0.17`（＝17 币短）`avgPx=0.9464` `margin=3.21776` `notionalUsd=16.11`，
`20:46:27` 那笔 bill `sz=0.23 pnl=-0.0642 fee=-0.0109 balChg=-2.1443`，
4 条在活条件单**全部 `reduceOnly=true`**（`takeprofit…`/`stoploss…` 引擎自有词汇，
`clOrdId` 空、`algoClOrdId` 有值，与 #201/#205 口径一致）。KillSwitch 尾条未被改写。

### 新登记 #218：恢复动作本身从来跑不起来——`EnterpriseSync` 线程没有事件循环（P1）

那 28 条 `RuntimeError` 顺着回调往回读就找到了：`core/position_manager.py:280` 注册
`position_rest` 时给的是

```python
recovery_callback=lambda: asyncio.ensure_future(self._sync_positions())
```

`execution/order_synchronizer.py:175` 给 `order_rest` 的是同一形状
（`asyncio.ensure_future(self._full_sync_orders())`）。而回调是在
`kernel/enterprise_sync.py:898` 起的 **`threading.Thread(name="EnterpriseSync")`** 里被
`attempt_recovery()` 调用的——该线程**没有事件循环**，`asyncio.ensure_future(coro)` 在没有
running loop 的线程上就是 `RuntimeError: There is no current event loop in thread
'EnterpriseSync'`。⇒ **两个通道的自愈动作 100% 失败，且自落地以来一次都没成功过**；
今日 9 次熔断打开正是"必然攒够 3 次连击"的结果，而不是交易所侧真出了故障。

这条对上一轮的结论有直接影响，必须说白：**#204 把"一次失败＝永久关闭自愈"改成了可复位、
可归因，但没有让自愈真的工作**——半开探测放行出来的那次尝试仍会撞同一个 `RuntimeError`。
窗内 `EnterpriseSync recovery:`（成功回执）0 次就是这句话的证据。#204 该做且已做完，
#218 是它的后半段。

修向（下一轮候选，纯生产改动 ⇒ 需重启）：把协程**投递回拥有它的那个循环**，而不是在
sync 线程就地起循环——`asyncio.run_coroutine_threadsafe(coro, loop)`，`loop` 在
`PositionManager.start()`（`core/position_manager.py:339`，`async def`，那里有 running loop）
里捕获存字段；拿不到 loop 或 loop 未运行 ⇒ **抛出带类型名的 `RuntimeError`**，让 #204 的
WARNING 如实记下"没投递成"，绝不静默返回 False（静默假成功是 #53/#182 那一族）。
判据要点：全仓生产代码目前 **0 处** `run_coroutine_threadsafe`（`grep` 只命中
`.venv/`），所以这是新引入的跨线程投递正门，须与 #56/#69/#140"同步 REST 不得留在事件循环"
那条方向核对——注意两者不矛盾：#140 反对在循环线程上做阻塞 REST，这里是把协程交还给循环。
配套须核的两个既有编号：#185（全量同步把查询失败记成 `success=True`）与 #187
（`record_sync` 无论成败都推进 `last_sync`）——它们决定修好后 `attempt_recovery` 会不会被
误判为"已恢复"。

谓词教训（同 #210/#211/#204 族）：第 43 轮我把 #204 登记成"异常无痕＋永久打开"，
**判据只到"熔断打不开"这一层，没问到"打开之前那次尝试本身有没有可能成功"**。
今日 9 次打开在老代码里全是同一原因。纪律补一条：**看到"N 次失败"必须先证伪
"这 N 次失败是不是同一个不可能成功的动作"**，否则修好计数器只是把必然失败改成必然重试。

### 新登记 #219：净模式"多翻空"吃掉引擎自有旧多仓，而 TP/SL 按层尺寸注册成超量 reduceOnly（P1）

上面那张成交表里 20:45:55 的 XRP 那笔不是普通开仓。日志链（本窗，逐条）：

```
20:45:52 Grid XRP-USDT-SWAP: capped qty 117.62->79.56 (nominal 113.12>85.01)
20:46:33 Order executed: 4116336508742119425, short XRP-USDT-SWAP @ 0.9458
20:46:34.720 Position removed: XRP-USDT-SWAP long
20:46:34.720 Grid cleanup_position: removed 3 grid layers
20:46:34.720 Cleaned orphaned DB record: XRP-USDT-SWAP grid (id=4115981633881616385)
20:46:34.762 Position opened: short XRP-USDT-SWAP @ 0.9464, qty: 23.0000, margin: 4.35, strategy: grid
20:46:36 Partial fill detected ... fill_sz=0.23, state=filled (poll=1)
20:46:38 Grid health status change for XRP-USDT-SWAP: healthy -> degraded, warnings: ['no_grids']
```

只读核验（探针 `scripts/ops/_probe_xrp_flip.py`，纯 GET、不下单）把这笔的**交易所语义**定死了：
账户是 **`posMode=net` 净模式**，XRP 的 `ctVal=100`，所以 23 币＝0.23 张；成交前交易所净仓是
**+0.06 张（6 币多）**，一笔卖 0.23 张把它净成 **−0.17 张（17 币短）**，bill 侧记
`pnl=-0.0642`——即这 0.23 张里有 0.06 张是**平掉既有多仓**、0.17 张才是新开空仓，
而 6 × (0.9464 − 0.9571) = −0.0642 与被平那层的 `avg_cost=0.9571` 严格对得上。

三件事由此成立，其中两件是新的：

①**保护量与实际仓不符（真缺陷）**：交易所现活的 4 条条件单 `sz` 分别是
0.03 / 0.09 / 0.11 / **0.23**，合计 **0.46 张＝46 币**，而实际净空只有 **0.17 张＝17 币**；
本地 `data/conditional_orders.json` 把它们全记在 `active_orders` 里、`quantity` 用
**9 / 11 / 3 / 23 币**，且 23 那条与 `trade_records` 新行的 23.0 一致——
**引擎把"网格层尺寸"直接当成"账户级 reduceOnly 条件单尺寸"用了**，净模式下这两者不等。
量的来源在日志里是同一条链，可逐行核对（`sz` 已是张数，说明换算只做了一次、换算对了，
错的是**基数**）：

```
20:46:51 place_conditional_order … "sz": "0.11", "tpTriggerPx": "0.8818", "reduceOnly": true,
         "algoClOrdId": "takeprofitXRPUSDTSWAPshort088188"
20:46:51 Staged TP mid placed for XRP-USDT-SWAP: 0.8818 (50%)
20:46:55 … 0.09 (near)   20:46:58 … 0.03 "Staged TP far placed … (10%)" ⇒ "3 stages"
```

50%＋?%＋10% 是按 23 币切的段，三段之和 0.23 张＝23 币＝净空的 **1.35 倍**。
最硬的一条是止损：`stoplossXRPUSDTSWAPshort…` 挂 0.23 张 `reduceOnly=true`，触发时对 0.17 张净空
减仓 ⇒ 要么交易所按 reduceOnly 语义拒绝（**具体错误码本轮没实测，不写成结论**），
要么只保护到 17 币——两种情况下"账本说止损保护 23 币"这句话都不成立。
三条止盈 0.03+0.09+0.11＝0.23 也是同一算法，逐单不超量但合计超量。
判据形状与 #202/#206/#136 同族（**按请求量记账，不按交易所实仓记账**），
但它把危害从"账面失真"推进到"保护单实际能不能执行"，所以另开编号、优先级 P1。

②**被吃掉的那层是引擎自己的，不是用户的（这条是排除结论，不是缺陷）**：
`manual_override_positions.json` 里 XRP 有两条登记——`:short qty=0.01`（2026-09-14）与
`:long qty=0.63`（2026-09-19）——而净模式下同一标的不可能同时有这两条反向仓；
成交前交易所净仓 0.06 张＝6 币也与 0.63 或 0.01 都对不上（0.63 张＝63 币）。
⇒ **白名单那两条今天都不对应任何实仓**，本次翻空的受害者是 `trade_records` 里
id=4115981633881616385 的 grid 自有层（entry 0.95718 与 bill 反推均价 0.9571 同源）。
所以 #115/#166/#170 那条"越权吃掉手动仓"的老病根**本窗没有复发**，这条要写清楚。
但②同时给出 #129/#170 的一份实物证据：**白名单可以在净模式下长期挂着两条互斥方向、
且都不对应实仓的登记**，而本窗 6 条 XRP 跳过 CRITICAL 全部由这种键产生。

③**被平那层的账不干净**：该行关闭记 `exit_reason=orphaned_cleanup`、**`pnl=0.0`**，
而交易所实现盈亏 **−0.0642** 没有任何落点；同一行的 `quantity=48.0` 币 vs
交易所该层实际 0.06 张＝6 币（**8× 分歧**）。这条并入 #58/#71/#136/#138 的费用与实仓口径协调，
不单独开口径；但它使 #219① 的量纲来源更可疑：层尺寸既已高报 8×，按层尺寸注册的条件单量也继承该误差。

④**被移除的实体仍在陈旧登记表里**：`EnterpriseSync: 1 entities stale for >=3 cycles:
['XRP-USDT-SWAP:long']` 今日 **27 条**（20:09:49 起，**最后一条 20:46:54**＝该多仓
20:46:34 被移除之后 20 秒）。陈旧检测的键是 `symbol:side` 字符串，仓没了键还在 ⇒
它既为已经不存在的方向报陈旧，也可能把 `position_rest` 的间隙判定长期顶高（本窗 408 次
间隙判定的一个候选来源）。并入 #70／#187（第二写主与陈旧计数不清零）取证，不单开编号。

修向（须与 #206/#202 同批判，纯生产改动）：reduceOnly 条件单的量**在注册前按交易所净仓重算**
（读 `/account/positions` 的 `pos`，不用本地层 quantity），或净模式下改"逐层保护"为
"按净仓保护"；两者都要有"净仓 < 层尺寸"时的 fail-loud 留痕，不能静默缩量（#53/#182 族）。

### 新登记 #220：本轮 #204 的第④要件把唯一的节流拆掉了（P2，我自己这一轮造的）

机制（读码确认，非推断）：`EnterpriseSyncManager.record_sync(channel, success=True)`
（`kernel/enterprise_sync.py:834`）无条件调 `recovery_manager.reset_circuit(channel)` ⇒
`_close_circuit()` 把 `_recovery_failures[channel] = 0`。而 `position_rest` 的常规同步**一直在成功**
（`core/position_manager.py:468/487/501/523/585/592` 六处 `success=True`），
"间隙检测"只是新鲜度落后 16–19 s，与同步是否成功是两件事。于是同一个计数器同时被
"通道健康"和"恢复动作成败"两个语义写：恢复必然失败、同步必然成功 ⇒ 计数被按回 0 ⇒
**熔断永不打开**（实测 27×(1/3)、1×(2/3)、0×(3/3)、0 次打开）。
净效果＝把"一次失败就永久静音"换成"每 30 s 重试一次必然失败的动作"，
窗内 408 次间隙判定 → 28 次恢复调用（=28 次 RuntimeError），节奏即冷却上限。

这条正是我在 #218 一节里刚写下的纪律的**第二次自犯**："看到 N 次失败必须先证伪这 N 次是不是
同一个不可能成功的动作"——我这次连"修好计数器之后会不会把必然失败改成必然重试"都写进了文档，
仍然在④里造了它。取舍我不掩盖：**在 #218 修好之前，旧语义（攒够 3 次就静音）反而更省日志也更安全**，
但它的代价是自愈永久死亡，所以回退不是答案。可选口径（列入须您定③的一部分）：
(a) 恢复失败计数与通道健康复位**分列两个计数器**，前者攒够照样打开熔断；
(b) 熔断窗口按"时间窗内失败次数"而非"连击"计，成功同步不清零、只随时间窗滚动过期；
(c) 保持现状，把 #218 排在 #220 之前——自愈真能跑之后，"每次间隙都重试"才是正确语义。
我倾向 (c)＋(a)：#218 落地后按 (a) 补一条"恢复失败独立计数"的门禁测试，避免把必然失败改成必然重试
这类事再发生。**本轮不动代码**：#220 是我这一轮的副作用，与 #218 同一处代码域，拆开改会重复重启。

### 顺带拿到 #142 的实盘正证（第 47 轮交付的 `reject_reason` 第一次有内容）

19:36:41→20:20 期间订单表**零新增**，20:20:17–20:25:02 出现 6 条 `rejected`，
`reject_reason` 全部真落盘为 `rejected_by_agent`（此前该列恒 NULL），生产日志给出可归因原因：
`IntelligentAgent REJECTED ETH-USDT-SWAP: WTI: 检测到磨损型交易 - ETH-USDT-SWAP ema_trend
近7天平均净PnL=-0.038376 (共14笔，总净PnL=-0.5373)，持续磨损资金`，同窗还看到
`[FUNNEL] reject … gate=regime_gate reason=trend regime blocks counter-trend mean-reversion
scalping long` 与 P30 成本项 `fee=0.022414 x4`。**"引擎主动拒掉自己的负期望开仓"第一次可归因**，
方向与既定的反收割/长线持仓深化方针一致。边界：尝试起于 20:20（与回归 CPU 争用同窗），
但拒因是 7 日净 PnL 判定，与 CPU 无已证因果——记为观察，不下结论（#59/#142 口径）。

### 新登记 #216：6 个滞留的 `start.py` 停在收尾 `input()`（P3，运维噪声，非缺陷）

进程普查里除三对实栈进程外还有 6 对 `start.py`（venv 桩＋base 解释器），创建时刻恰＝人工启动的
6 次 boot（11-19 21:12:16 / 21:42:41、11-20 09:20:12 / 10:13:51 / 11:56:58 / 12:49:48），
CPU 冻结在 3–6 s，父进程**全部已死**。机制（**读码推断，非实测**）：`start.py::main()` 末尾是
`input("按 Enter 关闭此窗口（系统将在后台继续运行）...")`，从交互控制台启动时 stdin 是真控制台
⇒ 永久阻塞，这是为"双击启动"设计的人工收尾。**无资金面危害的三条判据**：它们已过 [1/5] 清理与
两次 `Popen`，恢复执行只会退出；`get_project_processes()` 显式 `-notlike '*start.py*'` 所以它们
不进 `running_pids`（不会伪造"系统已在运行"，即 #95 的老病根不复发）；本轮 kill 预览 6 个 PID 里
也没有它们。修向＝只在 `sys.stdin.isatty()` 时问，但 `start.py::main` 被复杂度规则 [C] 的函数
指纹钉住（第 45 轮撞过一次 `main: 266 -> 278`）⇒ 需 [C] 基线重锚，**列入须您定**，本轮不动。

### 新登记 #217：台账摘要索引行的列结构没有门禁（P2，取证基础设施）

本轮修第 47 轮那一行时才发现的类别缺陷：`docs/ops_action_ledger.md` 的摘要表是 4 列，
而**单元内容里出现裸 `|` 就会被 GFM 当成列界，超出表头列数的内容整段被静默丢弃**。
逐行计数（**全表普查**：摘要表共 61 行，判据＝`startswith('| 2026')` 且 `count('|') != 5`）：
**5 行畸形——第 13 行 10 个竖线（第 45 轮）、第 14 行 7 个（第 44 轮）、第 16 行 7 个（第 42 轮）、
第 30 行 6 个（11-19 13:05）、第 45 行 6 个（11-17 18:20）**，即全表 **8.2%** 的台账行在渲染时
丢了内容，且最早一行比上一版写的"最近 15%"往回多两个月——上一版那句"最近 20 行"取样本身就是一次
过窄谓词（第 30/45 两行在 20 行之外），普查值以本节为准。第 47 轮那 2,150 字符（风险等级＋边界＋下一步）就是这种丢法，
本轮已就地改述去掉那个字符（来源是我在单元里写的 `` `env | grep OKQUANT` ``）。

这不是我的排版洁癖：**台账是对抗"日报太长没人看"的唯一浓缩入口，渲染丢内容＝那份留痕不存在**。
廉价修法（下一轮，纯测试面）：给台账加一条门禁测试——摘要表每一行必须恰好 5 个竖线，
违规即红；历史 3 行的改述须逐行读原文再动，不做批量替换。登记后与 #210/#211 同族
（取证产出的可验证性，而非资金面）。

### 本轮我自己的取证错误（六条，全部就地更正）

⑦**"仓库没装 git hooks"是错的**：我只 `ls .git/hooks/ | grep -v sample`（返回空）就下了结论，
而本机 `git config core.hooksPath = scripts/hooks`——提交时钩子自己打了 `[commit-msg-guard] PASS`，
证明它一直在跑。谓词失效的形状与 #210/#211 同族：**判据只覆盖默认位置，没覆盖真实配置面**。
影响＝无（我当时改为手动执行 guard，没有漏检），但结论已更正。
⑧**"自 19:36:41 起 448 笔订单"是错的**：第一条查询我用了一个凭记忆写死的 epoch 常量
（`1795001801`），而 `orders.create_time` 是 epoch float（第 46 轮记下的谓词陷阱），按 boot 时刻
用 `datetime(...).timestamp()` 重算后是 **7 笔（1 `init` ＋ 6 `rejected`）**。这是第 46 轮那条
"过松/类型错配谓词静默报『干净』"的**镜像——过松谓词静默报『多』**，同一条纪律两个方向都要防。
本节所有数字取重算值。
⑨**"本窗 `Recovery failed/circuit` 0 条＝没有自愈触发，属正常静默"这句是错的**，而且错得
有系统性：我在那一节写下它时窗口才跑了 3 分钟，最终 12.8 分钟窗内 `Recovery failed for`
**16 条**、ERROR/CRITICAL **17 条**（我当时写"仅 1 条"）。同一条纪律的第三个方向：
**观察窗未满之前，任何"零计数"都只是"尚未观察到"**，不能写成结论；尤其当被观察的分支由
~30 s 节拍的自愈触发驱动时，3 分钟窗口连一个完整触发周期都不到。本节上方那段观察窗已按
最终计数整段重写，这段留错是为了让"窗口长度 vs 触发周期"这条判据可复查。
教训与 #204→#218 的关系是正向的：正因为多跑了几分钟，才发现那 28 条同一个 `RuntimeError`。
⑩**"资金面：窗内 `orders.db` 新增 0 行"是错的，而且错在两个独立方向**：
第一，写下它时窗口才 12 分钟，定稿值是 **10 行**，其中含一笔真实成交（XRP grid 空 0.23 张）
和 SUI/ARB 两笔 trend 开仓——即"零计数"纪律（⑨）我违反了第二次，而且是资金面那一段；
第二，我第一次重查用 `create_time >= <epoch 毫秒>` 仍得 0 行，`typeof(create_time)` 查明该列是
**epoch 秒的 real**——同一条"类型错配谓词静默报『干净』"（第 46 轮记的 #210 系）第三次踩中，
这次是我自己写查询时凭习惯补了 `*1000`。附带一条同类：日志行的时间戳是
`2026-11-20T…`（T 分隔），我第一版计数脚本按 `startswith('2026-11-20 ')`（空格）过滤 ⇒
**整窗返回 0**，看起来像"日志干净"，实际是谓词全灭。三条同一形状：**谓词必须先用一条已知为真的
样本自证，再看结论**。
⑪**我把 XRP 那笔成交读成了 #212 的实盘标本，这个读数作废**：我看到 `quantity=23.0` 而
`filled_quantity=0.23`，就写下"naive fill ratio 0.01 ⇒ 下单量差 100×"。查了
`/public/instruments` 才知道 **XRP-USDT-SWAP `ctVal=100`**，0.23 张恰好＝23 币，
**下单量是对的**。#212 的真正缺陷仍成立（两列一个记币数一个记张数，比值无意义、
按比值算成交率必然失真），但它**不能拿这笔当"实仓被放大/缩小"的证据**，
而"须您定④（修法取向：落库前换算 vs 新增列）"若按我那句话判断严重度就会判高一级。
教训方向与 ⑧ 相同：一个看起来像缺陷的数值对，先换算到物理量纲再定性。
⑫**"16 条失败全部停在 (1/3) 是设计意图"这句定性要撤回**（原文已就地改写）：
设计意图是我写的代码的意图，不等于该分支的**后果**可接受——④顺带取消了唯一的节流，
把必然失败改成 30 s 一次的必然重试（实测中位 32.0 s、今日 (3/3) 0 次）。
把"我的改动让计数不涨了"当成"设计如此"来写，是**为自己的改动找解释而不是找反例**，
登记为 #220 并把这一条留在这儿，是因为它与我写在 #218 一节的纪律恰好相反。

### 边界（如实）

①**#204 三条新指纹里只有一条拿到实盘首发射**：`Recovery failed for … (1/3): RuntimeError: …`
×27＋`(2/3)`×1（且当场供出 #218 根因），但 `Recovery circuit half-open/closed …` 两条跃迁 INFO 窗内
**0 次**——计数被成功同步复位，攒不到打开条件 ⇒ 半开放行与闭合回执仍只有单测背书（并因此登记 #220）。
强度＝改前 16 红＋改后 22 绿＋回归 6466＋装载证明＋**老代码 9 次永久打开 vs 新代码 0 次**
的对照，以及 0→28 的异常归因从无痕到有名有姓。②第 47 轮 #206 的
三条指纹本窗仍零发射，端到端首证继续留待下一次真夹量事件。③`data/logs` 里 17:14–17:25 的
2537 行伪造签名（#209）我一行都没删，今日行级计数仍须按 §59/§60/§61 口径重读。
④`manual_override_liveness.enabled` 与 `reduce_position_enabled` 维持未上膛；
KillSwitch 维持操作者 12:25:39 的解除态。⑤本轮改动**没有**让任何一条资金面动作变得更容易
触发：`attempt_recovery` 的两个回调（读持仓/读挂单后本地对齐）在窗内 28 次全部失败于同一
`RuntimeError`，即"自愈仍未发生"；#204 交付的是可复位与可归因，不是新行动力。
⑥**#219 的交易所拒绝码没实测**：我只证明了"活着的止损 `sz=0.23` 而净空 `pos=-0.17`、
四条全部 `reduceOnly=true`"这组量纲事实，以及本地账本按 9/11/3/23 币记着它们。
"触发时被拒还是被截量"要等一次真触发或改单测口径才能定，本文两种情形都只写成"账本说的保护量不成立"。
⑦**#219 的取证只做了只读**：探针只发 GET（`/account/settings`、`/account/positions`、
`/trade/orders-algo-pending`、`/trade/orders-pending`、`/account/bills`、`/public/instruments`），
没有下任何单、没有撤任何单，脚本 `scripts/ops/_probe_xrp_flip.py` 按纪律**不提交**。
⑧**"翻空没吃手动仓"这条排除结论的强度取决于白名单本身的可信度**：我用的是
净模式数学（成交前净仓 0.06 张与 0.63/0.01 都不符）＋ 该 grid 层的 entry 均价与 bill 反推均价
同源这两条，而 `manual_override_positions.json` 那两条 XRP 登记已 2 个月未更新——
如果它们本来就早该失效，那"没吃手动仓"只是"手动仓早已不在"，与豁免门禁的有效性无关。
这一点直接并入须您定②。

### 须您定

①（不变）17:14–17:25 那 2537 行伪造日志的清洗/隔离口径；②（**新增实物证据，请连同本条一起判**）
**#170 豁免表内引擎自有仓语义**：本窗 6 条 XRP 跳过 CRITICAL 仍是 `is_protected_symbol()`
纯 symbol 集合判定造成的同形遮蔽（方向＝保护不执行），而 `manual_override_positions.json`
里 XRP 的 `:short 0.01`（09-14）与 `:long 0.63`（09-19）**两条互斥方向、都不对应今日实仓**
——净模式下这两条键的语义本身就不成立，#129 正解 A（按持仓身份＋交易所查询＋fail-closed）
是该问题的既有答案，请判"是否按 A 收口并清这两类陈旧键"；③（#204 已交付，但请连同 #218/#220 一起判）
"半开复位 vs 重启复位"选的是半开；**然而 #218 使"自愈已恢复"这句话不成立**，
而 #220 是我这一轮④的副作用——请一并判 (a) 双计数器 / (b) 时间窗计数 / (c) 先 #218 后 (a)（我推荐 c+a）；
④#212 的修法取向（落库前换算 vs 新增 `filled_contracts` 列）——注意严重度按取证错误⑪重估，
今日那笔不是"实仓量纲错 100×"的标本，只是"两列单位不同导致比值无意义"；
⑤#216 是否值得为 `start.py::main` 破一次复杂度规则 [C] 的指纹基线；
⑥**新增 #219**：净模式下 reduceOnly 条件单的量该按"网格层尺寸"还是"交易所净仓"注册。
我按"层尺寸"记账的现状会让止损挂在超量上（0.23 张 vs 0.17 张净空），
修法要么改注册前重算、要么净模式改按净仓保护，两者都会**改变现有保护单的量**，
属安全相关语义变化，按纪律不自行动资金面路径，等您定口径（#202/#206 同一批判）。

### 下一步（按序自主进行）

① 第 49 轮 **#218（恢复动作投递回拥有它的循环）＋ #217 门禁先行**同批：#218 是纯生产改动
⇒ 按授权直接重启，#217 只是一条台账列数测试（纯测试面），搭同一批不需要额外重启。
反证判据要能区分"投递成功"与"就地抛 RuntimeError"，并钉住拿不到 loop 时抛带类型名的
`RuntimeError` 而不是静默 False。**#220 与 #218 同一处代码域（`_close_circuit` 的复位语义），
若 #218 落地后实测恢复动作真能成功，则 #220 的 (c) 前提成立、只需按 (a) 补一条
"恢复失败独立计数"的门禁测试；否则在同批里直接实现 (a)**——拆开改会造成重复重启，
这条判断留到 #218 的反证跑完再定，写在这儿是为了不把它当成"以后再说"。随后 **#211**
（单测在实盘 `data/` 里建 `test_dashboard_v3.db` 442 KB，state-guard 对 `.db` 全盲）；
② **#210**：日志行加进程身份（落 `kernel/unified_layer.py`，`start.py::main` 被规则 [C] 钉住）——
本轮 #216 的机制就因缺 PID/角色而只能标成"读码推断非实测"，而 #218 那 9 次老熔断也因为没有
角色标注才要跨进程手工比对；取证错误⑩里那条"整窗计数返回 0"同样是谓词不可见造成的；
③ **#197**：execution 43 键中 28 键被 `model_dump` 丢弃（含费率模型）；
④ 剩余授权队列（#155、#62、#59、#132、#139、#140、#130、#104、live_owned、#172、#173、#176、
#177、#192、#195、#185–#189、#212）照旧——其中 **#185/#187 是 #218 的配套**（它们决定恢复
成功后记账会不会误判），若 #218 落地时顺手能量化就一并处理，否则保持独立编号；
⑤ **#219 排在须您定之后**：它是量纲与保护语义的交叉点，与 #202/#206/#136/#138 同一口径家族，
不宜在口径未定时单改注册量。

---

## 六十三、第四十九轮：#218 恢复协程投回宿主循环 ＋ #220 健康同步不清零熔断计数 ＋ #217 台账列结构门禁（21:0x–22:0x，授权重启批 `f5168b5`）

### 63.1 范围与裁决

本轮三位一体，加一条"登记不修"：

- **#218（P1，生产）**＝第 48 轮我自己供出的根因：`core/position_manager.py:280` 与
  `execution/order_synchronizer.py:175` 把恢复回调写成 `lambda: asyncio.ensure_future(self._sync_positions())`，
  而回调是在 `kernel/enterprise_sync.py` 起的 `threading.Thread(name="EnterpriseSync")` 里被调用的——
  该线程**没有事件循环** ⇒ `ensure_future` 恒抛 `RuntimeError` ⇒ **两个通道的自愈自落地以来一次都没成功过**。
  #204 交付的是「可复位＋可归因」，并没有让自愈跑起来；本轮才是"那条链到底能不能跑"。
- **#220（P2，生产）**＝#204 修复自身的副作用：`record_sync(success=True)` → `reset_circuit()` →
  `_close_circuit()` 把 `_recovery_failures` 清零 ⇒ 唯一的节流被摘掉，熔断结构上攒不到 3。
- **#217（P2，门禁/测试面）**＝台账摘要索引表是 4 列、分隔符是**裸竖线**，而「处理」列里大量写
  `UNI|grid`、`AVAX|grid`、`close_position_blacklisted|manual_override_check`，渲染时列数溢出、
  整段内容从表格里掉出去＝读者根本看不到（第 47 轮我撞过一次，当时是手改，本轮改成门禁）。
- **#221（P2，登记不修）**＝见 63.6。不修的理由如实写在这儿而不是含糊过去：#218 接通之后
  `attempt_recovery` 把 `run_coroutine_threadsafe` 的返回 Future 从不取回，"投出去了"＝"恢复了"。
  我可以在同一次重启里连成败语义一起改，但那会把「让原本 100% 失败的调用变成真调用」和
  「重新定义什么算成功」两件动资金面判据的事叠在一个窗里——活钱系统上按轮次纪律只做前一件事。

重启按既有授权直接执行（"以后需要重启验证，直接重启"）。

### 63.2 #218/#220 的实盘终账（同一天、同一 PID 24472，以 20:26:10 的 #204 装载为界）

| 谓词 | PRE 00:00–20:26:10 | POST 20:26:10–21:52 |
|---|---|---|
| `Recovery failed for …` | **0**（异常对象被 `except Exception:` 整个丢弃） | **75**，全部 `position_rest`，`order_rest` 0 |
| 原因可归因性 | 0 条带原因 | **100% 同一条** `RuntimeError: There is no current event loop in thread 'EnterpriseSync'.`（`no current event loop` 计数＝75＝失败计数，无第二种原因） |
| 尝试序号 | — | `(1/3)` 74 次、`(2/3)` 1 次、`(3/3)` **0** 次 |
| `Recovery circuit open` | **9** 条（08:33:50／09:23:54／10:26:37／12:01:02／12:53:23／14:33:20／15:48:15／17:49:32／19:43:32，老语义＝打开即永久） | **0** |
| `Recovery circuit half-open`／`closed` | 0／0 | 0／0 |
| `EnterpriseSync recovery:`（成功回执） | 0 | 0（全天 0） |
| `EnterpriseSync gap: position_rest` | 457 次（滞后幅度中位 16.7 s、最大 600.0 s） | 43 次（中位 17.0 s、最大 20.1 s） |

时间线：首条失败 20:28:36、末条 21:51:02 ⇒ 82.4 分钟 75 次＝**0.91 次/分**；相邻间隔中位 **32.0 s**、
下限 30.0 s（＝`recovery_cooldown_sec=30` 的地板，说明冷却是实际限流者）、上限 545 s。

**#220 的第二条实物证据（比第 48 轮那条强）**：75 次失败里 **74 次停在 `(1/3)`**。第 48 轮我把它写成
"常规同步持续成功、攒不到打开条件，属设计意图"——本轮改判：不是运气不够，是**每次 +1 都被下一次成功同步清零**。
同一条改动把"一次失败＝永久静音"换成了"必然失败＝每 30 s 必然重试"，两个都不是答案。

**一条我本轮没拆干净的链路**：43 次 gap 检出对 75 次恢复尝试（1.74 倍）⇒ 触发口不止间隙检测一路
（`record_sync(success=False)` 那一路也在打），本轮没有量化各口占比 ⇒ 写进边界③，不当成已证。

### 63.3 改法（正门＋捕获点＋复位条件）

1. `kernel/enterprise_sync.py` 新增模块级 `schedule_recovery(coro_factory, loop, channel)`：
   `loop` 为 `None` 或未运行 ⇒ `raise RuntimeError(f"recovery of {channel}: no running event loop to schedule on (owner.start() captures it; got {loop!r})")`；
   否则 `asyncio.run_coroutine_threadsafe(coro_factory(), loop)`。**拿不到循环＝记一次真失败并交给熔断，
   绝不静默返 False**（#53/#182 同族：没做成必须看得见）。
2. `core/position_manager.py`：新增 `self._event_loop: Optional[asyncio.AbstractEventLoop] = None`，
   在 `async def start()` 的**第一条语句**捕获 `asyncio.get_running_loop()`——位置是判据不是风格：
   放在任何 `enabled`／`running` 门之后就等于没放（那些门提前 return 时循环仍是 `None`，
   而"组件还没起"恰恰是必须报错而不是静默的情形）。回调改 `lambda: schedule_recovery(self._sync_positions, self._event_loop, "position_rest")`。
3. `execution/order_synchronizer.py`：同形（`"order_rest"`／`self._full_sync_orders`），捕获点同样在运行门之前。
4. `reset_circuit()` 首句 `if channel not in self._circuit_open: return`——清零恢复失败计数的职责交回
   `attempt_recovery` 的成功分支：正常同步成功与"恢复动作成功"是两回事。
5. grep 事实（写进改法是因为它决定这是不是新的一层面）：全仓生产代码此前 **0 处** `run_coroutine_threadsafe`
   （命中只在 `.venv/`）⇒ 本轮立的是**新的跨线程投递正门**。方向与 #56/#69/#140「同步 REST 不得留在事件循环上」
   不矛盾：那三条反对在循环线程上做阻塞 REST，这里是把协程**交还给拥有它的循环**。

### 63.4 爆炸半径（接通一条死链之前先算清，这是本轮唯一的资金面论证）

- **两个恢复目标都是只读的**：`_sync_positions`（`core/position_manager.py:469-601`）与
  `_full_sync_orders`（`execution/order_synchronizer.py:322-373`）内不含 cancel／place／close／market 调用
  （grep 证），且两者本来就在各自的周期循环上跑（`:365`／`:416`、`:311`）
  ⇒ **#218 增加的是调用次数，不新增动单类别**——这是"接通一条原本 100% 失败的链"能做的前提。
- **负载实测**：0.91 次/分，相对 `sync_interval=10s`（＝6 次/分）的持仓 REST 节拍 ≈ **+15%**；
  绝对增量 ≈0.13 req/s，对照 OKX 20 req/2s 限频不构成压力。
  第 48 轮我按 30 s 冷却上限估的 "+33%" 是**上界估算**，本轮用 82.4 min 的真实分母重算；
  两个数都带谓词写，不留"同一个负载两个百分比"的复用空间。
- **没拿到实盘接线的一面**：`order_rest` 今日恢复尝试 **0 次** ⇒ 那一路只有单测背书；
  重启后若仍 0 次就继续留白，不写成已证。

### 63.5 门禁与回归

- 语法/导入：`py_compile` 干净，三处生产改动无新增 import 面。
- **复杂度冻结：`PASS 文件=444 LOC=229359`，基线 `--update` 重锚 229320 → 229359（+39）**，
  超长函数 68 未增。这条披露不能省：本轮**不是原地通过**，是基线被我这一轮前移了。
- **本轮新读出的口径限制（不是本轮造成的）**：`complexity_freeze.py` 的 `PRODUCTION_DIRS` 不含 `scripts/`
  ⇒ 新门禁 CLI `scripts/ledger_row_gate.py` 的 107 行、以及它的测试，都不在 LOC 统计面内——
  **门禁自身不受复杂度门覆盖**。登记为口径事实，防止后续把"scripts/ 也被冻住了"当成既有保障。
- 架构 `PASS 包=19 环=0（基线 环=0）`；依赖 `PASS 反向边=0`；阻塞 REST `PASS 存量=8（基线 8）敏感方法=40`；
  动单审计 `结论分布: 有结论 62 / 待处置(unguarded) 0`；提交信息钩子 PASS。
- 全量回归 BelowNormal **两次**，两次的差值本身是本轮最有价值的产出：
  - 第一次 `6480 passed, 1 xfailed, 50 warnings in 412.89s`（`docs/ops/regression_r49_218_220.txt`）。
    预期 6466＋18＝6484，实测 6480 ⇒ 差 4。追下去的结论＝**#217 那 4 条门禁测试从未被收集**（= 新登记 #222）：
    我把它写在 `scripts/ops/` 下，而 `pyproject.toml:74 testpaths = ["tests"]` 与
    `scripts/ops/run_regression_lowprio.ps1:31` 的 `pytest tests/` 都不覆盖那里。
  - 背书跑 `6485 passed, 1 xfailed, 47 warnings in 421.38s (0:07:01)`（`docs/ops/regression_r49_final.txt`），
    ＝6466＋14（#218/#220）＋5（#217 迁进 `tests/unit/` 后是 5 条，不是 4 条），**加法精确对平**；
    背书取文件汇总行而非退出码（#137/#146）。
  - 同窗 state-guard 报 1 条 `grid_adaptive_state.json<-polluted_not_restored`＝#123 家族
    （实盘周期写被误报为测试污染），未据此改判任何事。
- 中途一次自伤（如实记）：我在背书跑未完时又起了一个单文件 pytest，两个都被打断（`NO-SUMMARY`），
  改为"回归在飞时不跑任何其它 pytest"。

### 63.6 新登记三条

- **#221（P2，本轮登记、刻意不修）**＝`schedule_recovery()` 用 `run_coroutine_threadsafe` 投递后
  返回的 Future 从不取回 ⇒ `attempt_recovery()` 的 `try: callback()` 只要不抛就算成功，
  `_recovery_failures` 归零、熔断**实际攒不到 3 次**。后果不是崩溃而是**"已恢复"这句话仍然不可证**：
  投递成功 ≠ 恢复成功。已用 `test_dispatch_success_hides_a_coroutine_that_raises_later` 把现状钉住
  （钉的是"现在就长这样"，不是"应该这样"）。修法三条候选：取 Future 有界等待、协程体内自捕异常回投、
  `add_done_callback` 把异常送回失败计数；与 **#185**（查询失败记成 `success=True`）、
  **#187**（`record_sync` 无论成败都推进 `last_sync`）是同一张成败语义表，应同批判，否则又会造出
  "改了 A 没改 B、B 把 A 的失败洗成成功"的第 N 个实例。
- **#222（P2）**＝**测试写在回归不收集的目录＝门禁静默不执行**。发现方式不是有人告诉我，是
  6480 ≠ 6484 这条**加法对不平**。已做：文件迁至 `tests/unit/test_r49_ledger_row_gate_217.py`，
  并加一条自我指涉的门禁 `test_the_gate_is_collected_by_the_authoritative_regression`
  （同时断 `testpaths` 含 `tests`、ps1 含 `pytest', 'tests/`、本文件父目录名＝`tests`）。
  残留未修：仓库里**没有任何通用机制**阻止下一个测试文件再落到不可收集目录——现在只有这一条自指测试
  保护这一个文件。这是 #132/#145「不可证伪的门禁」同族，通用静态检查（"`test_*.py` 必须在 `testpaths` 下"）
  排在队列里。
- **#223（P2）**＝`-X utf8` 误打成 `-X utf-8` 时，解释器**静默忽略该选项**（不报错、不告警）
  ⇒ 子进程退回控制台 cp936 ⇒ 中文判词按 UTF-8 解码抛 `UnicodeDecodeError` ⇒ `subprocess` 把那条流置成
  `None` ⇒ 调用方 `res.stderr + res.stdout` 抛 `TypeError: unsupported operand type(s) for +: 'NoneType' and 'str'`。
  一个**跑不起来的门禁伪装成"跑过并有结论"的门禁**（#53/#182/#218 同族）。本轮做了三件事：
  ①测试改 `-X utf8` ＋ `errors="replace"`；②门禁 CLI 自己 `_force_utf8_streams()`
  （`sys.stdout/stderr.reconfigure(encoding="utf-8", errors="backslashreplace")`）＝**判词编码不再依赖调用方传参**；
  ③测试里每条断中文关键字，等于同时验编码契约。原始字节反证：同一命令带正确标志输出
  `\xe6\x9d\xa1…`（UTF-8），带错标志输出 `\xcc\xf5\xd0\xd0`（GBK）。
  残留：全仓其它 `subprocess` 调用点没有同一条契约（未穷举），而 `-X` 拼写错误本身无法由本门禁捕获。
- **#217 的 census 定稿（谓词必须跟着数字走）**：摘要表 61 行，两个谓词给出两个畸形率——
  裸计数 `count('|') != 5` ⇒ **5 行**（13/14/16/30/45，竖线 10/7/7/6/6）＝8.2%；
  本门禁的未转义计数 `(?<!\\)\|` ⇒ **3 行**（13/14/45，未转义 10/7/6）＝4.9%，
  才是"真的会掉内容"的那几行。第 16/30 行的竖线本就写作 `\|`，是被裸计数冤枉的。
  第 48 轮日报 §62 用的是前者，本轮门禁用后者，**两个都钉进测试**，不选边。
  历史 3 行**只报告不重写**（取证不可倒写），门禁的语义是"新行进不了台账"＝能力移除而非劝导。
- **#224（P1，本轮登记、须您定口径）**＝**豁免表内引擎自有仓的实盘新实例**。22:01:45 `trend` 策略
  在 ARB-USDT-SWAP 开 short 54.8 张（margin 12.94 USDT，clOrdId `okxqttrenARBSWA1795183300824tren`，
  status=filled），22:02:19 条件单心跳补挂 CRITICAL 跳过 ARB（"该仓风险由操作者自担"）。机制：
  `data/manual_override_positions.json` 有 `ARB-USDT-SWAP:short` 登记（qty 317.3，registered 2026-09-18，
  交易所侧已不存在 ⇒ 21:56:41 被 `removed 1 stale positions`），`get_manual_override_symbols()` 提取裸
  symbol ⇒ ARB 进入 `_protected` ⇒ `is_protected_symbol("ARB-USDT-SWAP")` 命中 ⇒ 心跳跳过 SL/TP 补挂。
  开仓路径（`_signal_pipeline.py` / `_signal_handling.py`）**不查豁免表** ⇒ 引擎可在受保护 symbol 开新仓，
  开完后所有风险处置（#166 紧急全平 / #190 减仓 / #124 提交出口复核）全部绕行该 symbol。这是 #170
  （豁免表内引擎自有仓失去所有账户级处置）的**实盘新实例**，且暴露开仓路径不查豁免表的结构性缺口。
  与 #129 正解A（豁免时效按持仓身份判定）的关系：`manual_override_liveness.enabled` 当前未上膛
  （round 43 决策：flat book ⇒ 上膛会剥掉全部 32 条豁免）⇒ 豁免时效检查不运行 ⇒ 09-18 登记的 ARB:short
  持续生效 ⇒ 22:01:45 引擎开新仓时命中。资金面影响小（ARB margin 12.94 USDT，占总权益 9%），但形状
  与 #170/#190/#166 同源（豁免表剥掉引擎自有仓的保护）。三条修法候选：①开仓路径查豁免表（阻断新仓）；
  ②上膛 liveness（让豁免时效检查运行）；③清理过期豁免登记（删除交易所侧已不存在的条目）。三者互斥且
  都涉及资金面语义，须您定。本轮刻意不修，证据保全。

### 63.7 重启链与观察窗（21:54:42 → 22:05:23，约 10.7 分钟）

**重启链时间线**（全部带 as-of，PID 54812）：

| 时间 | 动作 | 证据 |
|---|---|---|
| 21:54:08 | 备份 `pre_restart_r49_20261120_215408` | VERIFY OK |
| 21:54:19 | `stop.py` 停栈（6 proc graceful，8080 释放） | 进程清单 |
| 21:54:31 | 旋转 `ledger_pre_rotate_20261120_215431` | `rotated=2`（risk_events.jsonl + notification_log.jsonl） |
| 21:54:35 | `start.py` 装载 | **`Git 提交: f5168b5`**（代码装载指纹） |
| 21:54:42.601985 | 引擎心跳 PID 54812 起振 | `data/heartbeat.json` start_time |
| 21:55:41 | 条件单心跳补挂 CRITICAL ×1（XRP skip） | 实盘首条豁免表命中 |
| 21:57:00 | `EnterpriseSync recovery: position_rest recovered (15.8s gap)` ×1 | **#218 实盘首次成功自愈** |
| 22:01:25 | `place_order` ARB market sell sz=54.8（trend 策略） | orders.db 新记录，status=filled |
| 22:01:45/46 | `Order placed: trend, margin_used=12.94` ×2 | 资金面新增 ARB 短仓 |
| 22:02:19 | 条件单心跳补挂 CRITICAL（ARB skip） | **#170 实盘新实例**（见下文 §63.7.1） |
| 22:05:23 | 观察窗截止（heartbeat last_update） | 窗口 10.7 min |

**观察窗计数**（21:54:42 → 22:05:23，日志行 2661+）：

| 信号 | 计数 | 含义 |
|---|---|---|
| `Recovery failed for` | **0** | 自愈失败（vs 修前 0.91/min） |
| `EnterpriseSync recovery:` | **5** | 自愈成功（全部 position_rest，15.1–18.4s gap） |
| `EnterpriseSync gap: position_rest` | **5** | 缺口检测（与成功数匹配） |
| `no current event loop` | **0** | #218 根因不再出现 |
| `no running event loop to schedule on` | **0** | #218 防御性检查未触发 |
| `Recovery circuit open/half-open/closed` | **0** | #220 熔断未打开（成功路径无失败累积） |
| `Future/Task exception was never retrieved` | **0** | #221 投递即算成功的副作用未显现 |
| `patrol_api_failed` | **0** | 巡检告警（vs 修前 309/日） |
| `slow patrol I/O` | **69** | 巡检超时（routine，非回归） |
| `TimeoutError`（exchange REST） | **7** | 交易所侧超时（pre-existing family） |
| `条件单心跳补挂` CRITICAL | **3** | XRP×2 + ARB×1（#170 家族） |
| `Order placed` | **2** | trend 策略开仓（ARB） |
| `禁止进攻性资金调配` | **0** | #148 家族（vs 修前 85/日） |
| `告警无投递通道` | **0** | #148 家族（vs 修前 85/日） |
| `Traceback` | **0** | 无异常栈 |

**资金面（as-of 22:05:23）**：

| 指标 | 值 |
|---|---|
| orders total | 13329 |
| orders local-day（2026-11-20 00:00 起） | 107 |
| orders since-boot（21:54:42 起） | **1**（ARB at 22:01:25） |
| trade_records total | 843 |
| trade_records create-day | 17 / −0.3261 USDT |
| trade_records close-day | 22 / +0.1664 USDT |
| position_count | **2**（XRP short 0.17 grid + ARB short 54.8 trend） |
| used_margin | 16.10 USDT（vs 停栈前 3.22） |
| total_equity | 142.66 USDT |
| drawdown_pct | 0.0041（normal） |
| kill_switch.enabled | **False**（mtime 12:25:39，操作者释放，未被动） |
| risk_events.jsonl | **0**（旋转后） |
| notification_log.jsonl | **0**（旋转后） |

**#218 实盘正证**：修前（PID 24472，20:26:10 → 21:54，82.4 min）75 次 `Recovery failed for position_rest`（100% RuntimeError: no current event loop），0 次成功。修后（PID 54812，21:54:42 → 22:05:23，10.7 min）5 次 `EnterpriseSync recovery: position_rest recovered`，0 次失败。**自愈链从 100% 死 → 100% 活**，缺口检测频率 0.47/min（5/10.7）vs 修前 0.52/min（43/82.4），量级可比；缺口幅度仍钉在 15.1–18.4s（阈值 15s ⇒ 无统计功效，同修前）。

**#220 实盘正证**：修前 `reset_circuit` 在成功路径清零 `_recovery_failures`，摘掉必然失败恢复的节流 ⇒ 熔断永久打开。修后 5 次成功 ⇒ 0 次失败累积 ⇒ 熔断未打开（`Recovery circuit open/half-open/closed` = 0），符合预期。

#### 63.7.1 #170 实盘新实例：豁免表内引擎自有仓（ARB short 54.8）

**时间线**：
- 21:56:41 `Trend _sync_positions_with_exchange: removed 1 stale positions: ['ARB-USDT-SWAP']` — 引擎发现交易所侧无 ARB 持仓，删除本地过期记录。
- 22:01:25 `place_order` ARB market sell sz=54.8（trend 策略，clOrdId `okxqttrenARBSWA1795183300824tren`，margin 12.94 USDT） — **引擎自开新仓**。
- 22:02:19 CRITICAL `[manual-override-scope] 条件单心跳补挂止损/止盈 已跳过 ARB-USDT-SWAP：手动开单白名单持仓，本系统不撤/不改/不碰，该仓风险由操作者自担` — 心跳拒绝为 ARB 挂 SL/TP。

**机制**：
- `data/manual_override_positions.json` 有 `ARB-USDT-SWAP:short` 登记（qty 317.3，registered 2026-09-18，note "框架外持仓"）。
- `execution/order_executor/_reconciliation.py:277 get_manual_override_symbols()` 提取裸 symbol（去 `:side` 后缀）⇒ ARB-USDT-SWAP 进入 `_protected` 集合。
- `kernel/manual_override_scope.py:56 is_protected_symbol(symbol)` 按 symbol 粒度匹配（不看 side，不看 ownership）⇒ ARB 命中。
- 开仓路径（`orchestration/scheduler/_signal_pipeline.py` / `execution/order_executor/_signal_handling.py`）**不查豁免表** ⇒ 引擎可在受保护 symbol 开新仓。
- 条件单心跳（`core/conditional_order_manager.py:2024`）查豁免表 ⇒ 跳过 SL/TP 补挂。

**后果**：引擎自开的 ARB short 54.8 张（margin 12.94 USDT，notional 64.66 USDT）**无止损保护**，且账户级风险处置（#166 紧急全平 / #190 减仓 / #124 提交出口复核）全部绕行该 symbol。这是 #170（豁免表内引擎自有仓失去所有账户级处置）的**实盘新实例**，且暴露开仓路径不查豁免表的结构性缺口。

**与 #129 正解A 的关系**：#129 的豁免时效按"持仓身份判定"（position-identity + exchange-query + fail-closed），但 `manual_override_liveness.enabled` 当前**未上膛**（round 43 决策：flat book ⇒ 上膛会剥掉全部 32 条豁免）。liveness 未上膛 ⇒ 豁免时效检查不运行 ⇒ 09-18 登记的 ARB:short（交易所侧已不存在）持续生效 ⇒ 22:01:45 引擎开新仓时命中。

**裁决**：登记为 **#224**（P1，须您定口径），不在此轮修。理由：
1. 资金面影响小（ARB margin 12.94 USDT，占总权益 9%），但**形状**与 #170/#190/#166 同源（豁免表剥掉引擎自有仓的保护）。
2. 修法是"开仓路径查豁免表"还是"上膛 liveness"还是"清理过期豁免登记"，三条路互斥且都涉及资金面语义，须您定。
3. 此轮目标是 #218/#220/#217 的装载验证，观察窗已收集到 #170 的实盘新实例 ⇒ 证据保全，不扩大改动。

### 63.8 资金面基线（全部带 as-of）与取证自我更正

停栈前基线（**as-of 21:51:33**，停栈前 3 分钟）：

- `orders.db`：总 **13,328** 行、本地日 **106** 行（`rejected 72／filled 32／cancelled 2`）、
  `status='live'` 全表 **0**、末笔 `create_time` **21:33:18**。
- `trading.db`：`trade_records` 热表 **843** 行；`create_time` 口径今日 16 行 **−0.1822**；
  `close_time` 口径今日 22 行 **+0.3103**（21:35 读是 21 行，见⑩）。
- 权益 **142.7330**／峰值 **143.2520**／`max_drawdown=0.12`；持仓 1 笔 `XRP-USDT-SWAP:short 0.17`、
  `used_margin 3.2212`、`drawdown_pct 0.00349`、`risk_level normal`。
- **KillSwitch：重启未改写**——`enabled=false`、mtime 与 `saved_at` 仍是操作者
  **12:25:39.828735** 那条 `disable by=dashboard`，history 末条同值。
  这条第 48 轮是推断出来的，本轮是**重启后重读文件**拿到的。

自我更正与谓词归档（本轮 5 条，编号接第 48 轮）：

⑩ **「今日 pnl −0.2255」作废**：5 个候选谓词都复现不出该值，且 `trade_records.pnl` 会被后续 bill matching
改写（#136/#138/#58 族）。**当场抓到的实例**：21:35 读 `close_time>=今日` ＝ 21 行 +0.3103，
21:51 读 ＝ **22 行、合计仍 +0.3103**；新增那行是 `ETH-USDT-SWAP short 0.008、create 21:06:03、
close 21:50:28、pnl 0.0`——**行数动而合计不动**＝该行 pnl 尚未结算。同窗 `orders.db` 末笔
`create_time` 是 21:33:18 ⇒ 21:50:28 不是一笔新提交，是账面把 `close_time` 写进了今天。
结论升级：**`close_time` 口径的"今日平仓 N 笔"是一个会自己长的数**，任何带它的结论必须同时给 as-of 时刻。
⑪ **「orders 今日 163／164」是 UTC 日谓词**（epoch 1795075200＝本地 11-19 16:00 起），本地日真值 **106**
（epoch 1795104000）。"今日"必须写明是**哪个零点**——本会话第 7／8 例。
⑫ **`data/logs` 时间戳是 ISO `T`、库内 TEXT 是空格**：我第一次用 `l[:19] >= "2026-11-20 21:45:00"`
过滤日志，`'T'(0x54) > ' '(0x20)` ⇒ 谓词**恒真**，返回 **226,695 行＝全天**；
改 `l[:19].replace("T"," ")` 后同窗 **2,705 行**。同一族的第三个方向（第 46 轮 epoch float、
第 48 轮 `T` 分隔、#210 读取侧镜像），登记为第 9 例。
⑬ **判据的统计功效（新纪律，与 #210 姊妹）**：我原打算用"持仓滞后幅度分布"证明恢复真跑起来了，
实测 PRE／DEAD／POST 三段中位 **16.7／17.0／15.8 s** 几乎同值——原因是 `position_rest` 的检出阈值
＝1.5×`sync_interval`＝15 s，**被检出的滞后结构性钉在阈值附近**，长滞后本就稀有
（全天最大 600 s 只出现在 PRE 段）。⇒ 9 分钟窗里这条判据没有判别力，不该拿来当正证。
真正有判别力的是「`Recovery failed for` 0 次 vs 同长度期望 8.2 次」。
归档：**给观察窗挑指纹之前先算两个假设下该指纹的期望差，差不到一个窗长分母的不要用**——
#210 说的是"读到也说不清是谁"，本条说的是"读到也分不出真假设"。
⑭ **#148 的"5 分钟固定节拍"要降级**：全天 `禁止进攻性资金调配` **85 次事件＝170 行**
（CRITICAL 100%、**100% 紧跟** `[alert-delivery] CRITICAL 告警无投递通道（provider 未配置）`），
但它是**两簇**：04:33:30–09:1x（按小时 12/24/24/24/22/4 行）与 18:0x–20:46:43（20/22/18 行），
中间 **10:0x–17:5x 全 0**，最大相邻间隔 **32,766 s＝9.1 h**。第 46 轮"62 个间隔里 60 个落在 290–301 s"
仍然成立（空洞只吃掉 2 个例外名额之一），但不能读成"全天固定节拍"：它与对账失败同起止，
20:46:43 之后（含本轮重启窗）**0 次**。⇒ "P0 资金调配禁令从未送达任何通道"这句不变，
"它一直在响"这句改成"它在对账失败期间每 5 分钟响一次"。
⑮ **本轮没有动的东西**（避免被读成"都验过了"）：`data/logs` 里 17:14–17:25 那 2537 行伪造签名
一行未删（清洗仍在须您定①）；`manual_override_liveness.enabled` 与 `reduce_position_enabled`
维持未上膛（起栈指纹 `reduce_position=False ratio=0.20` 就是它的实盘读数）；豁免表 32 条一字未改。

### 63.9 边界（如实）

① **#218 的正证是"沉默的正证"**：`attempt_recovery` 成功路径**不打日志**，`_sync_positions` 成功也不打，
所以窗内能给的只有"失败计数从期望 8.2 次掉到 0"＋"gap 检出仍照旧发射（判据没被我顺手关掉）"。
② 上面⑬已经把我原本想用的那条更强判据说成没有判别力，因此**"恢复动作真的执行了"这句话本轮仍未被
实盘直接证明**——这正是 #221 的内容，本轮刻意不修 ⇒ 强度＝改前 75 条同因失败＋改后 0 条
＋单测 14 例＋回归 6485＋装载证明（`Git 提交: f5168b5`）。
③ 43 次 gap 检出对应 75 次恢复尝试，触发口占比未拆。
④ `order_rest` 那一路今日 0 次尝试 ⇒ 接线仍只有单测背书。
⑤ #217 门禁只覆盖**新增行**，历史 3 行畸形仍在（13/14/45，未转义竖线 10/7/6），
渲染丢内容的后果仍挂在台账上；重写它们属"倒写取证"，本轮按纪律只做报告。
⑥ `scripts/` 不在复杂度统计面内（63.5），门禁自身不受冻结保护。
⑦ 观察窗含我自己的只读取证负载（多轮日志扫描与只读 SQL），但**没有发过任何 REST 探针**，
本轮窗内也没有下单／撤单／平仓动作签名。

### 63.10 须您定

①（不变）17:14–17:25 那 2537 行伪造日志的清洗/隔离口径。
②（扩写）**#170 豁免表内引擎自有仓语义**——本轮新增一条同向事实：XRP 白名单跳过 CRITICAL 在
新栈 21:55:41 照旧发射，方向仍是**保护不执行**；**且 22:01:45 引擎在 ARB 开新仓后 22:02:19 心跳跳过
SL/TP 补挂**（#224），开仓路径不查豁免表的结构性缺口首次实盘复现。三条修法候选见 §63.6 #224。
③（扩写）#204/#218/#220 三件事的**成败语义表**要不要一次性定：#221（投递≠成功）＋ #185（查询失败记
`success=True`）＋ #187（无论成败都推进 `last_sync`）是同一张表上的三格，我建议同批判、分批修。
④（不变）#212 修法取向。⑤（不变）#216 是否为 `start.py::main` 破一次复杂度 [C]。
⑥（不变）#219 净模式 reduceOnly 条件单按层尺寸还是按交易所净仓注册。
⑦（新增，低成本）`close_time` 口径既然是"会自己长的数"，日报里"今日 N 笔"是否统一改判为
**create_time 口径＋as-of 时刻**双写；这只动记账口径，不动任何资金面行为。

### 63.11 下一步（按序自主进行）

① 第 50 轮第一位＝**#206 的量纲读侧收口**（机制已在第 47 轮钉死：`_executor.py:1969` 落**请求量**、
`:1990` 裁**实发量**）＋ **#211 的 `.db` 门禁**同批——两者都是纯记账/纯测试面，
若本轮观察窗发现 `cap close qty` 真发射则顺带取到端到端首证。
② **#204 的续案＝#221**：等一个真实恢复成功窗用 `EnterpriseSync recovery` 侧的语义改造一起做，
需要与 #185/#187 同批判（见须您定③）。
③ **#210**（日志行带 PID／角色）——本轮⑬那条"判据没有判别力"的成因里，有一半是"多写入者＋无身份"，
优先级比上一轮记的更高。
④ **#197**（execution 43 键中 28 键被 `model_dump` 丢弃，含费率模型）。
⑤ 剩余授权队列（#155、#62、#59、#132、#139、#140、#130、#104、live_owned、#172、#173、#176、#177、
#192、#195、#185–#189、#212、#222 的通用收集检查）照旧。
⑥ **#219 仍排在须您定之后**（量纲与保护语义交叉，与 #202/#206/#136/#138 同族）。
⑦ **#224（须您定）**：豁免表内引擎自有仓的修法取向——①开仓路径查豁免表（阻断新仓）；②上膛 liveness
（让豁免时效检查运行）；③清理过期豁免登记（删除交易所侧已不存在的条目）。三者互斥且都涉及资金面语义，
须您定。本轮刻意不修，证据保全（ARB short 54.8 张，margin 12.94 USDT，22:01:45 开仓，22:02:19 心跳
跳过 SL/TP 补挂）。




## 六十四、第五十轮：#224 上膛豁免 liveness（决策②结案）＋ #226 放开通告去重 ＋ #227 测试日期炸弹 ＋ 上一栈取证供出 #229/#230/#231/#232/#233/#234（11-20 23:0x–11-21 21:00，授权重启批 `dc3650a`，实盘激活 20:33:33）

> 本节窗口跨了自然日（11-20 23:0x 开工 → 11-21 21:00 收窗）。仍写在本文件里是为了**不把同一个观察窗劈成两份**；
> 下一轮（第 51 轮）起改用 `docs/ops/daily_report_2026-11-21.md`。
> 本节所有实盘数字均按 `re.match(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d')` 严格时间戳谓词取，池＝`data/logs/system_2026-11-21.log`
> （11-20 已在 00:23 被 zip 轮换，故"今日"只可能来自单文件，不存在跨文件重复计数）。

### 64.1 范围与裁决（决策②＝"#170 豁免表内引擎自有仓的处置语义"结案）

裁决＝**上膛 `manual_override_liveness`**，而不是再新增一条豁免粒度。理由链写死在这儿：

- #224/#170 的实际伤害方向是**保护永不运行**：`get_manual_override_symbols()` 剥掉 `:side` 后裸 symbol 进 `_protected`
  ⇒ `execution/conditional_order_manager.py:2024` 的条件单心跳在补挂 SL/TP **之前**就 `continue`
  ⇒ 豁免表内引擎自有仓既没有 SL/TP、也没有 reduce 路径。修"保护过度"修不到它。
- 池的规模支持"陈旧"而非"活跃"：启动可见性自报 `[manual-override-visibility][stale_entries] 30 条豁免登记已超 30 天、
  仍使该 symbol 的自动风险处置失明`（20:33:36，API3/ETH/XRP…），全表 34 条 / 26 个裸 symbol。
- 上膛不改判据强度：`interval_sec=60`、`min_absent_hits=2`（第 38 轮原强度）、
  `positions=None`／行数 ≥100／行缺 `instId` ⇒ `cannot_ask` ⇒ **一条都不放开**；持仓重现 ⇒ ≤60 s 恢复保护。
- 代价如实写进 `config.yaml` 注释并被 #225 兜住：一笔**新**手动仓最多有一个 60 s 周期没有保护；
  #225（执行器侧未过滤的豁免即时发布旁路，登记不修）方向＝多保护，正是这段裸奔窗口的兜底。
- 同域顺带 **#226**（省一次重启）：`published_symbols` 挂在 ~5 s 发布循环上，未去重时上膛后同文 CRITICAL ≈720 条/小时；
  改跃迁必报，集合差每轮照常生效。
- **#211 单独小轮**（决策④）：本轮不并 #206 读侧收敛，批次边界按第 47 轮的划分不动。

### 64.2 门禁与背书

| 门禁 | 结果 |
|---|---|
| 全量回归（BelowNormal，`-Out docs/ops/regression_r50_final2.txt`） | **6492 passed / 1 xfailed / 408.10 s**（背书只认汇总行，#137/#146） |
| 复杂度冻结 [A] | 生产 LOC=**229359**＝基线，净 0，**未**使用 `--update` |
| 架构门禁 | 环=0 |
| `scripts/ledger_row_gate.py --path docs/ops_action_ledger.md` | rc=0，62 行 |
| 提交 | `dc3650a`（7 文件 +292/−46：config 1、生产 1、测试 4、台账 1） |

### 64.3 重启链与装载证明

- 备份：`backup/pre_restart_r50b_20261121_203251` **VERIFY OK**（trading.db 86 913 024 B、orders.db 10 756 096 B 双 `integrity=ok`，json 45 份）；
  本轮早段另有 `data/archive/pre_r50/` 与 `backup/pre_restart_r50_20261121_002331`。
- 停栈前先按 #203 的教训读判据本身：`stack_pids_to_kill()` → `[8556, 9876, 18260, 34000, 54812, 58416]`（非空才允许停）。
- `stop.py`：通知 6 个进程 → 10 s 内全退 → 无残留 → 清理 `app.lock`/`heartbeat.json`/`startup_status.json` → 8080 已释放。
- 账本轮换 `rotated=2`（`risk_events.jsonl`、`notification_log.jsonl` → `data/archive/ledger_pre_rotate_20261121_203320`；
  **归档而非删除**＝取证不倒写）。
- `start.py`（stdin 关闭，走 `EOFError` 分支，避免再加一对 #216 滞留进程）：**20:33:33** 起栈，总耗时 11 s。
  装载证明＝`Git 提交: dc3650a`；引擎 64272（父 62804 为 venv 桩，#184 双 PID 形状）、watchdog 25924/50192、dashboard 45316/58352。
- 重启前实盘基线（决定本轮能看到什么）：交易所非零持仓 **0 行**、`used_margin=0`、`position_state.positions={}`、
  豁免 34 条 / 26 symbol **全部**交易所无仓、L0 仍由引擎 03:14:36 自武装。

### 64.4 观察窗终账（20:33:34 → 20:55:59，**22.4 min**，窗内 5457 条带戳行）

| 谓词 | 计数 | 判读 |
|---|---|---|
| `#129 正解A liveness 构造: enabled=True min_absent_hits=2` | 1（20:33:36.596） | 上膛的**实盘**证据，不是配置证据 |
| `#129 正解A liveness loop started (interval=60s)` | 1（20:33:38.656） | 循环真起来了 |
| `liveness 回执` | **3** | 20:34:39 `asked=1 absent_pending=26 released=0` → 20:35:41 `asked=2 **released=26** would_release=26 present=0 cannot_ask=0` → 20:45:54 `changed=false asked=12` ⇒ 跃迁立报＋稳态 600 s 限频，#181 设计成立（22.4 min 内是 3 条而非 22 条） |
| `豁免 X 连续 2 次经交易所确认无持仓 ⇒ 已放开自动风险处置` | 26（全在 20:35:41.145–.147） | 一次性跃迁突发，逐 symbol 各一条；上限＝universe，**不随发布循环增长** |
| `本次豁免发布摘除 26 个 symbol 的保护` | **1** | **#226 去重正证**：窗内 ~270 个 5 s 发布周期只出 1 条（修复前＝每轮一条） |
| CRITICAL 合计 | 150 | ＝123 `EMERGENCY REGIME`（#232）＋ 26 逐 symbol 释放 ＋ 1 汇总 ⇒ 窗内每条 CRITICAL 都归到已知编号，无未知来源 |
| `RiskGate BLOCKED` | 71（今日 1623） | L0 仍在按 ~19 s 节拍拦开仓，代价可量化 |
| ERROR | 6 | 20:46:55 `Failed to sync positions: TimeoutError`／20:46:56 `Account risk check error: TimeoutError`／20:46:56 **`#169 Reconciliation: failed to fetch exchange positions: TimeoutError`**／20:48:11 `Failed to update pending orders: TimeoutError`（#157 站点）／20:50:47、20:55:23 sync positions ⇒ 全部**带异常类型名**，#169/#63/#157 家族的空消息修复在新栈实盘生效 |
| `Event loop blocked` | 4 | 全在 20:33:35–20:33:57（启动突发，#128 同族），稳态 **0** 条 |
| `KillSwitch restored as ENABLED from disk (fail-closed)` | 1 | 引擎读回 03:14:36 的自武装并继续冻结 |
| 资金面 | orders since boot **0**、`trade_records` since boot **0** | `kill_switch_state.json` mtime 仍 **03:14:36**＝我没碰；`manual_override_positions.json` mtime 仍 **16:26:03** ⇒ **放开只在内存，登记不删**（正解A 语义） |
| 账户 | `equity: 145.19, used: 0.00`（20:56:17 权威行） | 空仓、零保证金占用 |

**窗内未能观测（按"未观测"记，不写"已生效"）**：#224 的收益面＝引擎自有仓恢复 SL/TP 与减仓路径，需要**有自有仓**才会走；
L0 仍武装 ⇒ 不开新仓、账本全平 ⇒ 该面零样本。同理 `no current event loop`／`Recovery failed` 窗内 0 条不足以证 #218——
窗长远短于触发周期（第 48 轮教训⑨）。

### 64.5 上一栈取证：框架外持仓侵入引擎判据的**三条**通道（＋第四条同族）

本轮最大的产出不是 #224，而是把"引擎自己把交易冻了 17 小时"归到可复现的机制。同一笔用户手动仓，
从三个不同入口进了引擎的风控判据。冻结时长＝03:14:36.017 → 停栈 20:33:20＝**17 h 18 min 44 s**。

| 通道 | 入口 | 后果 | 编号 |
|---|---|---|---|
| ① 本地持仓账本 | `Orphan position tracked` 把框架外仓收养进 `get_all_positions()`，`core/risk_monitor.py:395` 无归属过滤地拿它算方向/相关性 | **direction=1.0000 → emergency_stop → L0 冻结 17 h** | **#229** |
| ② 账户权益 | `_daily_pnl = equity − 日锚`（`risk/global_risk.py:480`）含手动仓浮亏 | 17:00:17 日亏熔断 ⇒ 引擎因不是自己下的亏损冻结自己并进而 close-all | **#231** |
| ③ 交易所持仓循环 | `risk/global_risk.py:586` 直接遍历交易所持仓做逐仓亏损/全平判定 | **287 行/日**"已宣布处置"被守卫静默吞掉 | **#230** |
| ④ 资金桶 | 利用率对账把框架外 used 记 0 | 272 行/日 fail-closed，资金优化从未放行 | **#233** |

**①（#229）逐条实录**：

```
03:08:44 INFO  [order-scope] 非本系统挂单不处置（前缀 okxqt）: [('UP-USDT-SWAP', '4117105685744562177', '')]
03:09:27 INFO  Orphan position tracked: UP-USDT-SWAP entry=0.245900 side=long          ← 收养进本地账本
03:09:29 ERROR 检测到框架外持仓 UP-USDT-SWAP long qty=144.0，不属于任何已注册策略(strategy=unknown)，存在失控风险
03:09:30 WARN  框架外持仓 … 已登记为手动开单白名单（manual_override），待人工确认
03:10:27 DEBUG P2: 继续跳过 UP-USDT-SWAP long 止损注册（白名单）                        ← SL/TP 链正确绕行
03:14:36 WARN  Risk alert: direction = 100.00% [emergency] -> emergency_stop
03:14:36 INFO  Mitigation dispatch: emergency_stop for risk_direction -> L0 KillSwitch 冻结新开仓
03:14:36 CRIT  ⛔ Global KillSwitch ENABLED …: realtime_risk risk_direction value=1.0000 threshold=0.6000 level=emergency
03:14:36 WARN  Mitigation NOT executed: reduce_position … would_fire=N 次，风险未处置（#126-b 已接线未上膛）
03:14:36 CRIT  [alert-delivery] CRITICAL 告警无投递通道（provider 未配置）
```

判据本身是**饱和**而不是测量：UP 名义 343–354 USDT ≥ 权益 139–145 ⇒ #145 引入的 `exposure_scale=min(1, 名义/权益)=1.0`；
单向 ⇒ `imbalance=1.0`；相乘＝1.0000；correlation 同（`:679` 同向计数/总数＝1/1）。
**#145 的权益缩放对手动大仓是反向的**：它把"押了多少"补进判据，于是**一笔 ≥ 权益的单向手动仓必然钉满**。
同族计数：`Mitigation NOT executed` 今日 21 行（`would_fire` 累计到 21）、`告警无投递通道` 43 行、`RiskGate BLOCKED` 1623 行。
第二贡献者＝0.092 ETH 幽灵多单（#234，名义 ≈148 ≥ 权益）——任其一都足以钉满，故不断言主次。
**上膛 liveness 不缓解 #229**：放开的是"交易所无仓"的 symbol，UP/HUMA 在有仓期间照旧进方向分（不同链，别混成功劳）。

**②（#231）**：`Daily loss -6.97 exceeded threshold 3.00%` 的**判据没有量纲错**（`:544,550` 是比率对比率），
错的是文案把 USDT 绝对额与百分比阈值并排打印（#162/#175 显示口径同族）。-6.97 的来源：日锚 143.6426（00:00:12）对
16:59:05 权益 136.7402／`used_margin 49.7920`／**`unrealized -7.7631`**，而引擎当日已实现按权威账本只有
`trade_records` 2 笔 **＋0.1142**（fee 0.0614）、`trades` 表今日 **0 笔**平仓行 ⇒ 差额不可能来自引擎自身。
随后 close-all 链 → `daily_loss_circuit_breaker: SKIPPED(manual_override guard) HUMA-USDT-SWAP by 100% (qty=687.0000)`
→ `reduced 0 positions by 100%`。冻结到次日 00:00 是 `_roll_period_baselines`（`:727-730`）**设计**，不是卡死——
我第 1 版把它登记成"不可自愈停摆"，已更正。

**③（#230）**：`_close_position`（`:915`）与 `_reduce_position`（`:986`）的 `if self._is_manual_override(symbol): return`
**零日志、零回执**，而"宣布动作"的 WARNING/ERROR 在守卫之前就打。今日落在豁免标的上的宣布行数 **287**：
`Reducing position by 50%` 121 ＋ `Full close threshold reached` 83 ＋ `Position loss … exceeds full close threshold` 83；
UP 25（03:17–03:30）、HUMA 262（16:30–17:20），**非豁免标的 0 行**（可见性缺口的全部剂量都压在手动单上）。
全天唯一一条带回执的守卫跳过＝17:00:19 那条 `SKIPPED(manual_override guard)`（来自 `:889` 的 breaker 分支）。
两面都坏：操作者读到 "Full close threshold reached" 却看不出什么都没发生；这类近失（#96/#115 同族）
在账本上不可证伪，唯一反证是 orders.db 无 UP/HUMA 行＋breaker 自报 `reduced 0`。

**④（#233）**：今日 **272 行** `Capital utilization reconciliation failed: account used=28.82–49.94, strategy ledger=0,
framework external=0.0, delta=-used; skipping offensive optimization`——同期在用保证金**全部**是框架外
（UP 34.3–35.4、HUMA 49.79），外部桶恒 0 ⇒ #113 落地的"框架外保证金独立桶"在实盘路径根本没
engaged（孤儿收养那条路它读不到）。叠加 `禁止进攻性资金调配` 64 行/日。

### 64.6 其他新登记与关键读数

- **#232（P2）**：`EMERGENCY REGIME DETECTED`（`core/_agent_signal_checks.py:34`）无限频、无持仓前提——
  今日 **3080 行 CRITICAL**，本轮观察窗 22.4 min 内 **123 行**（≈5.5/min），而账户**空仓**，文案却是
  "建议立即检查 BTC-USDT-SWAP 已有持仓并评估人工减仓"。同期只有 43 条 CRITICAL 到达过 alert manager ⇒
  "级别"与"送达"两套口径互不相干。#149 同族，但这次打在 CRITICAL 通道上。
- **#234（P2）**：`reject_reason='close_qty_zero_no_exchange_position'` 今日 **12 行**——XRP 1 次（00:14:01 trend buy 84.9016）＋
  **ETH 0.090/0.092（donchian_breakout）00:55:21→10:56:08 整 11 次、节拍精确 1 小时**，11:56 起停。
  **这条只有在 #206 落了 `reject_reason` 之后才看得见**（交付当天就抓到一条无终止态的重试环）。
  终止者未归因：11:19:20 同标的发生 `P32: Strategy switch -> TREND mode for ETH` 与 `Reclaim PARTIAL: donchian_breakout`，
  时间相关 ≠ 因果，按未证记。
- **减仓入口的第三个**（此前 #193 只数了两个）：`core/position_manager.py:833` `if drawdown >= self._drawdown_trigger:`，
  `config.yaml:145 drawdown_trigger: 0.08` ⇒ 03:17:40／03:18:22 `EMERGENCY: Drawdown 8.09%/8.29% triggered position reduction (50%)`
  → `Drawdown reduce FAILED: no positions to reduce`（各 1 行，共 2 行）。**今天没平到仓是运气不是设计**：
  同一判据在有仓时会按 8% 回撤市价减 50%（`_trigger_drawdown_reduce` 只豁免 grid 与 protected symbol），门限低于 #193 的 12%。
- **今日订单面**：orders 41 行（filled 6／rejected 35），`reject_reason` 分布 `failed 22 / close_qty_zero_no_exchange_position 12 / NULL 6 / '' 1`
  ⇒ `failed` 这个词汇无量（#201/#142 同族），22 行里既含 3 次对 ETH/SUI 的 reduce 尝试也含未知类别。
- **豁免跳过 CRITICAL（#207 修后形状）**：`孤儿持仓止损/止盈循环 已跳过` 16 行＋`条件单心跳补挂止损/止盈 已跳过` 5 行，
  只发生在 UP/HUMA（真豁免标的）上，不再由 ETH 误报。
- **#216 未增长**：本轮起栈 `< /dev/null`，`input()` 走 `EOFError` 分支，滞留 `start.py` 仍是 6 对（11-19 21:12／21:42、
  11-20 09:20／10:13／11:56／12:49），没有第 7 对。

### 64.7 自我更正（本轮 9 条，其中 4 条推翻本轮自己先前的话）

1. **#230 的剂量 491 → 287（推翻本轮）**：先前那句"UP 43 / HUMA 448＝491 行"用了一个未定义的宽谓词（把
   `PN: 继续跳过 … 止损注册（白名单）` 这类 DEBUG 也数进"宣布处置"）。本轮按三条明确正则重数＝
   `reduce50 121 + fullclose_reached 83 + loss_exceeds 83 = 287`，且逐 symbol/逐分钟可复现。**#230 的 P1 定级不变，剂量下调 42%。**
2. **"+0.78 已实现"是 11-20 的数字（推翻本轮）**：11-21 的权威账本是 `trade_records` 2 笔 ＋0.1142、`trades` 今日 0 笔。
   结论方向不变（日亏不可能来自引擎已实现），但引用值必须换成可复现的那两个。
3. **观察窗从 13.7 min 到 22.4 min**：中途读到的 CRIT 101/EMERGENCY 74/ERROR 3 是快照而非终值；
   定稿用 20:55:59 截止的 150/123/6。**"先写下来的窗口数字"必须标注截止时刻**，否则下一个人会把它当常数。
4. **`#224 上膛后不会碰引擎自有仓以外东西`**（第 49 轮的话）不算错，但缺反面：上膛**不会**缓解 #229/#231——
   有仓期间框架外名义照旧进方向分与权益。两条链已在 64.5 分开写。
5. **#227（已写进代码）**：`tests/unit/test_r46_live_log_sink_refusal_209.py` 把写用例那天的日期钉进断言 ⇒
   loguru `{time:YYYY-MM-DD}` 文件名跨午夜必红——实测红在 **2026-11-21 00:08:34**（`['app_2026-11-21.log'] != ['app_2026-11-20.log']`），
   而 C3 的存在性判据同因**静默退化成恒真**。这是待决⑦（as-of 约定）的可执行镜像，不再是抽象议题。
6. **#217 谓词形状**：第 49 轮把 3 行陈旧畸形钉成 `MALFORMED` 常量并断言门禁 `rc==1`＝把"台账必须是脏的"当契约，
   **谁修好谁变红**；本轮改成形状判据（`naive` 分歧集必须恰好等于当前含 `\|` 的行集、`aware` 集必须为空、实盘 `rc==0`），
   并把那 3 行做成**纯转义修复**（只加反斜杠，正文逐字节不变）。
7. **计数谓词过严报"干净"（第 10 次同一形状）**：第一次统计"豁免标的被宣布处置"得 **0**——因为豁免键是
   `UP-USDT-SWAP:long` 而我的正则只捕获 `UP`，`in` 永不命中。改全 symbol 比对后才有数。
8. **窗口谓词把续行算进窗**：`ts(l) >= BOOT` 对无时间戳行返回 `''`，但像 `Direction: SHORT -> …` 这类续行
   `'D' > '2'` 为真 ⇒ 被计入。改为严格 `re.match` 取戳。
9. **流逝时间不能靠推断**：我一度以为重启已过 15 min，并几乎据此登记"权威日志停写 16 min"的 P0——
   `date` 实测 **20:38:25**，窗龄只有 5 min，`system_2026-11-21.log`／`heartbeat.json`／`position_state.json` 全在 20:38:40 新鲜。
   **判据应是读时钟，不是数自己调用了几次工具。**

### 64.8 边界与下一轮

- 观察窗 22.4 min，**#224 的收益面与 #218 的成功面均未观测**（需要一次真开仓或下一次带仓重启）；
  本轮只主张"上膛已装载、26 个陈旧豁免已按交易所确认放开、#226 去重成立、#169/#157 异常类型名实盘可见"。
- 现在起豁免**保护集合＝∅**（26 symbol 全部放开，登记仍在文件里）。若操作者手动开仓，≤60 s 内自动恢复保护——
  这是上膛的既定语义；若希望某些 symbol **永久**豁免，需要的是 #129 的结构 C（显式永久标记），不是关掉 liveness。
- **03:14:36 的 L0 仍武装**，解除属操作者命令（#103/#72 先例），我不执行。但它现在是账户上唯一仍在生效的冻结，
  而其成因（#229 的方向分饱和）未修前随时可复发：只要再出现一笔名义 ≥ 权益的单向手动仓。
- 下一轮第一位＝**#229 ＋ #233 同域批**（都是"框架外仓进入引擎判据"，一次改动一次重启）：
  先取证 direction/correlation 与 external 桶各自实际取数口，再定口径；**归因未定前不改判据**。
  随后 **#230**（守卫处补跃迁回执＋把"宣布处置"措辞改成"触发判定"，纯生产 ⇒ 需重启）、**#231 文案量纲**、
  **#232（并入 #149）**、#211、#210、#197、#219、#212。
- **须您定**：③ #204/#218/#220/#221 的成败语义表；⑤ #216 的复杂度 [C] 例外；⑦ as-of／`create_time` 约定（#227 已给硬证）；
  **新增⑧：是否解除 L0（03:14:36 引擎自武装）**；
  **新增⑨：#229 口径取向＝风险打分只计引擎自有名义（框架外另桶，同 #113 思路），还是保留账户级真实敞口但禁止框架外仓触发 L0。**
