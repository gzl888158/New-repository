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
