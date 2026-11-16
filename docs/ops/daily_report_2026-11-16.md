# 每日巡检报告 2026-11-16

> 生成时间：2026-11-16 09:55（Asia/Shanghai）｜依据 `docs/ops_agent_charter.md` 第 5.5 / 7 节
> 巡检窗口：2026-11-15 14:27（停栈时刻）– 2026-11-16 09:55
> 本轮性质：**只读巡检 + 零干预**。用户于 2026-11-15 14:27 下达「停止交易」并已执行（详见昨日日报第十节），本系统当前处于**预期停机态**。

---

## 一、系统概览

**总体结论：存在隐患（P1，非 P0）。系统本身已按指令完全停止且停得住，但「停止交易」只停住了本地进程，没有停住账户 —— 交易所侧在停栈后仍发生了 20 笔外部成交（+11.84 USDT）并遗留 1 笔未托管在途挂单。**

三条核心事实：

1. **本地侧：完全静止，符合预期。** python/pythonw 进程 0 个、8080 无监听、`OKXQT_ExternalWatchdog` 计划任务为 Disabled、无 `logs/*2026-11-16*` 任何日志、本地 DB 最后写入停在 2026-11-15 14:27:03。
2. **交易所侧：账户仍活。** 权益由停栈时 100.4421 → 当前 **114.3049 USDT（+13.86）**；停栈后新增 20 笔成交，全部 `clOrdId` 为空（本系统所有下单都带 clOrdId 前缀），确认为外部/手动渠道下单。
3. **重启门槛被实质抬高。** 当前有 1 笔 `SOL-USDT-SWAP buy 1.31 张 @ 65`（3x cross，state=live）在交易所挂单，本地无任何记录。直接恢复交易会同时触发 `dirty_orders` 关闸与 `_handle_orphan_positions` 框架外自动平仓（会平掉这笔手动单），因此**本轮不重启**。

---

## 二、巡检详情（按准则第 3 节顺序）

| # | 检查项 | 结果 | 证据 |
|---|---|---|---|
| 1 | 进程与就绪 | ⏸ 预期停机态 | `Get-Process python,pythonw` = 0 个；`Get-NetTCPConnection -LocalPort 8080 -State Listen` 无结果；`docs/ops_action_ledger.md` 2026-11-15 14:27 节已确认停栈并验证 T+90s / T+5min 双重 0 |
| 2 | 心跳与数据新鲜度 | ⏸ 预期停机态 | `heartbeat.json` / `startup_status.json` 已由 `stop.py` 清理（现存仅为 `*.bak_crash_20261010_*` 历史备份）；`risk_status.json` 最后写 2026-11-15 14:26:58；`position_state.json` 14:26:06；`global_state.json` 14:26:37 |
| 3 | 风控状态（停栈前最后快照） | ✅ 全绿 | `risk_status.json`：equity 100.1882、effective_peak 100.4831、current_drawdown 0.29%、`is_paused=false`、`consecutive_losses=0`、三档熔断均未触发、daily_pnl −0.2949；阈值 12%/3%/1%/8% 与历史一致，**未被篡改** |
| 4 | 资金与仓位（交易所权威口径） | ⚠️ 权益已漂移 | `totalEq=114.3049`、USDT availBal=85.9222、eqUsd=114.2829；`/account/positions` 活跃持仓 **0**；`/trade/orders-pending` **1 笔**（SOL 限价买）；`orders-algo-pending` conditional 0 / oco 0 |
| 5 | 交易活动 | ⚠️ 停栈后仍有 20 笔 | `/account/bills` 最近 20 条全部 `ts > 停栈时刻`，已实现 +11.8393 USDT；标的 UP / VVV / SOL / INIT；逐笔 `clOrdId` 均为空串 |
| 6 | 错误与告警 | ⏸ 无新增 | 无 2026-11-16 日志文件；`error_2026-11-15.log` 停在 14:26:01、`watchdog_2026-11-15.log` 停在 14:25:12、`trading_2026-11-15.log`（27.88MB）停在 14:27:04 |
| 7 | 配置一致性 | ✅ 无篡改迹象 | 停栈后无进程写入配置；`risk_status` 阈值与昨日一致；`config.yaml` 未被本次巡检改动（git 工作区除 8 个历史未跟踪探测脚本外干净） |
| 8 | 工程门禁 | ⏸ 本轮零生产代码改动 | 未跑全量回归（无被测面变化）；HEAD = `d73ba9e`；`git status` 仅 8 个 `scripts/ops/_diag*`、`_probe*` 未跟踪文件（历史遗留 P3） |
| 9 | 依赖与运行环境 | ✅ 正常 | 磁盘 E：已用 20.6GB / 空闲 **456.3GB（95.7%）**；C：已用 92.4GB / 空闲 **57.6GB（38.4%）**；`.venv` Python 可正常执行脚本并加载 `requests`/`dotenv` |
| 10 | append 型落盘大小 | ⚠️ 一处可清理 | `metrics_pipeline.jsonl.1` = **389.26MB**（#68 轮转保留的上一代，设计内但可清）；`metrics_pipeline.jsonl` 2.78MB；`events_2026-11-14.jsonl` 15.16MB、`events_2026-11-15.jsonl` 5.65MB（按日轮转正常）；`risk_events.jsonl` 5.2MB；`metric_snapshots/` **457 个小文件**仅 1.0MB（数量增长，非体积风险） |

### 行情链路（补充）

- **直连 OKX = 403**：`https://www.okx.com/api/v5/public/time` 无代理直连返回 `HTTP 403 / error code: 1010`（Cloudflare 侧拦截），与 11-13 的 403 现象一致。
- **经配置代理正常**：`http://127.0.0.1:7897` 可达，公共时间接口返回 `code=0`，账户/持仓/挂单接口全部正常鉴权通过 → **代理是本系统唯一可用出口，且为单点依赖**。
- **时间戳偏移**：服务器 vs 本地 **+4424 ms**（约 4.4s）。OKX 容差 30s 内，暂不触发 50102，但需纳入监控（停栈期间 NTP 可能漂移）。

### 交易通道（补充）

- API Key `b0034061-…` 鉴权通过，账户查询 / 持仓 / 挂单 / 账单全部返回 `code=0`，**无限流（无 429）、无 50102 时间戳错误**；`.env` 内另有 7 组备用密钥未做逐一验证（停栈态无必要）。

---

## 三、异常清单（按风险等级）

| 等级 | 异常 | 证据 | 影响 | 处置/状态 |
|---|---|---|---|---|
| **P0** | （无） | 交易所活跃持仓 0、条件单 0，不存在裸敞口或无法平仓情形 | — | — |
| **P1-A** | **「停止交易」未覆盖账户：停栈后仍有外部渠道成交 20 笔** | 11-15 14:45 → 11-16 01:05 共 20 条 bill，`clOrdId` 全空；标的 UP(+1.08)、VVV(约 −8.75)、SOL(+14.99/−0.11/资金费+0.027)、INIT(+4.40/−0.056)；已实现合计 **+11.8393** | 权益 100.4421→114.3049；本地账本（100.1882）与交易所（114.3049）**分叉 14.12 USDT**，直接拿旧基线恢复会让风控把「外部盈利」误当自身收益、回撤/峰值口径全部失真 | **本轮不干预**（属用户手动交易，遵循 11-15 台账「手动单不撤不碰」口径与 #71 待定口径）；已推送 P1 告警并落 outbox |
| **P1-B** | **1 笔未托管在途挂单**：`SOL-USDT-SWAP buy 1.31 张 @ 65`，state=live，tdMode=cross，lever=3，`clOrdId` 空，ordId 4102496163394719744，cTime 2026-11-16 01:11:53 | `/trade/orders-pending` | ① 若成交 ≈ 85 USDT 名义 / ≈28 USDT 保证金（约账户 25%），且**无任何止损保护**；② 恢复交易时启动同步会把它纳入 `orders.db` → 可能触发 `dirty_orders` 关闸；成交后的持仓会被 `_handle_orphan_positions` 判框架外并**市价平掉**（与 #71 同一类风险） | **本轮不撤销**（用户手动单，引擎已停不会误碰）；已列为恢复前**硬门槛**，写入 #72 清单 |
| **P2-A** | 直连 OKX 403，仅能走 `127.0.0.1:7897` 代理 | 无代理 403 / 带代理全绿 | 代理进程一旦退出 → 全栈行情+交易同时失效；当前**无代理存活探测** | 待办：在外部看门狗增加代理端口探测（`127.0.0.1:7897`） |
| **P2-B** | 时钟偏移 4424ms | `/api/v5/public/time` vs 本地 | 30s 容差内安全，但无监控，漂移放大将触发 50102 全链路鉴权失败 | 待办：ting 巡检加偏移量阈值告警（>10s 告警） |
| **P2-C** | 本地账本与交易所权益分叉 14.12 USDT（P1-A 的直接后果） | local 100.1882 vs exchange 114.3049 | 恢复后 `effective_peak`/`initial_capital` 仍锚在 100.48，会把 +14 的外部收益当成「无来源增益」，对账残差进一步扩大 | 恢复前必须重锚权益基线（#72 清单项） |
| **P2-D** | `metric_snapshots/` 457 个小文件 | 目录计数 | 单文件小、总量 1.0MB，但 inode/遍历成本随天数线性增长；无轮转策略 | 待办：按 7 天滚动清理 |
| **P3-A** | `metrics_pipeline.jsonl.1` 389MB 历史代 | 文件大小 | 磁盘充足（E 余 456GB），纯冗余 | 择机删除 |
| **P3-B** | 8 个未跟踪探测脚本 `scripts/ops/_diag*`、`_probe*` | `git status` | 工作区噪声，易误提交 | 择机归档到 `scripts/archive/` 或删除 |

---

## 四、当日变更与验证结果

**本轮零生产代码改动、零配置改动、零重启、无需回滚。**

| 动作 | 内容 | 验证 |
|---|---|---|
| 只读探测 | 用 `.venv\Scripts\python.exe` + `requests` + 代理，查询 `/account/balance`、`/account/positions`、`/trade/orders-pending`、`/trade/orders-algo-pending`、`/account/bills`、`/public/time` | 全部 `code=0`；数据见第二、三节 |
| 临时脚本 | 为取数新建 8 个 `_probe_*.py` / `_analyze_*.py` / `_db_check.py` | **已全部删除**（回收站），工作区恢复干净 |
| P1 告警 | `scripts/ops/alert_push.py P1 …` | 已执行，返回 `delivered=false, channel=outbox, error=no_channel_configured` → 已落 `data/alerts_outbox.jsonl`（**外部推送通道仍无凭据，这是长期缺口**） |
| 未执行 | 未执行重启 / 未撤单 / 未平仓 / 未改 config / 未改风控阈值 | 依据见下 |

**为何本轮不重启（决策留痕）**：

1. 2026-11-15 14:27 的停栈是**用户明确指令**，且本准则/台账 #72 已记录「恢复须用户下令，不自主执行」；
2. 当前账户存在 P1-B 的未托管 live 挂单与 P2-C 的 14.12 USDT 权益分叉，直接 `start.py` 会跑启动同步 → `dirty_orders` 关闸 + `_handle_orphan_positions` 自动市价平仓，**会平掉用户的手动单**，属「以保护之名破坏用户交易」；
3. 准则第 2 节优先级：实盘资金安全 > 系统稳定性 > 策略收益 > 功能迭代。在口径未定前恢复，风险收益比为负。

---

## 五、待办与优先级

1. **P1（需用户决策）**：#71 口径 —— 框架外持仓/挂单是否仍按「检测到即市价平仓」处理？还是加「非本系统下单标志 + 短延时人工确认」？本轮 20 笔外部成交 + 1 笔 live 单使该口径从「理论风险」变为「恢复前硬门槛」。
2. **P1（恢复前必做）**：处置 SOL `buy 1.31 @ 65` 挂单 —— 二选一：由用户自行撤单；或登记进 `data/manual_override_positions.json`（登记制可避免被 orphan 逻辑平掉）。
3. **P1（恢复前必做）**：重锚权益基线 —— `initial_capital` / `effective_peak` 由 100.4831 改为停栈后实际 `totalEq`（≈114.30），并记录「+13.86 来自外部手动交易、不计入策略业绩」。
4. **P2**：外部看门狗增加**代理端口 7897 存活探测**（当前单点依赖，无监控）。
5. **P2**：巡检增加**时钟偏移量**采集与阈值告警（当前 4.4s，阈值建议 10s）。
6. **P2**：`metric_snapshots/` 增加 7 天滚动清理。
7. **P3**：清理 389MB `metrics_pipeline.jsonl.1`；归档 8 个未跟踪探测脚本。

---

## 六、风险提示

- **最大风险不是系统故障，而是「停止交易」的语义边界**：停栈只停了本地进程，账户与 API Key 仍然可用。本次停栈期间账户净增 +13.86 USDT（其中 SOL 一笔 +14.99 为主要来源，VVV 系列合计约 −8.75），属于**用户外部手动交易**，与本系统业绩无关；若不加区分地写回本地账本，会污染策略归因与风控基线。
- **P1-B 的裸敞口风险是真实的**：SOL 限价买 1.31 张 @65，若跌破 65 成交，将形成一个 3x、约 28 USDT 保证金、**无止损**的多头持仓，而系统处于停止态、无人监控。建议用户明确该单意图（是提前埋伏还是遗留）。
- 当前**无 P0**，无密钥类变更，无实盘环境切换，故除上述 P1 外无需额外单独告警。
- 告警通道仍为 outbox（`no_channel_configured`）：P1「立即告警」实际无法触达手机，这是本轮最需要用户补齐的一步。

---

## 七、提示词与准则迭代建议

1. **（建议新增）巡检项 0「运行态基线声明」**：巡检开始前先判定 `expected_state = running | stopped`。当前准则第 3 节默认系统在运行，导致「进程 0 / 8080 无监听 / 心跳文件不存在」会被机械判成 P1 事故，而实际是用户下令停栈后的正确状态。建议在 `docs/ops/` 下放一个 `expected_state.json`（或复用 `kill_switch_state.json`），巡检先读它再定级。
2. **（建议新增）巡检项「停栈期交易所侧变动检测」**：本轮最大的信息盲区是——本地零日志、零 DB 写入，若只查本地会得出「一切正常」的错误结论。建议固化为：**只要本地为停机态，必须拉一次 `/account/bills` + `/trade/orders-pending` 与停栈时刻做差**，否则停栈期间的资金漂移完全不可见。
3. **（建议增强）#72 恢复清单**：增加「停栈期间账单增量核对 + 权益基线重锚」两步，并把「是否存在 clOrdId 为空的外部挂单」列为恢复前硬门槛。
4. **（建议增强）告警可达性自检**：`alert_push.py` 返回 `no_channel_configured` 时，应把该状态本身作为 P1 项在日报中固定输出（本轮已手工做到），避免「以为告警了其实只落了本地文件」。
5. **不改动**：第 2 节优先级、第 5 节权限边界保持不变；本轮所有建议均为增强约束与可执行性，未放宽任何限制。

---

## 八、明日计划

- **等待用户对 #71 口径与 SOL 挂单的处置决定**；在此之前维持停栈，不重启、不交易、不撤单。
- 若用户下令恢复，按闭环执行：`备份 data/ + orders.db` → 处置挂单（撤单或登记 override）→ 重锚权益基线 → `compileall` 自检 → `stop.py`（确认已停）→ 独立会话/计划任务拉起 `start.py` → 轮询 `startup_status.json` → `/api/health` 200 → 观察期（就绪/心跳/权益/回撤/dirty_orders/orphan 是否误平/首笔开平仓）→ 异常即回滚。
- 恢复后首轮重点验证：`dirty_orders` 是否关闸、`_handle_orphan_positions` 是否误平手动单、本地权益是否与交易所 114.30 收敛。
- P2 三项（代理探测、时钟偏移、metric_snapshots 清理）在下次有代码改动窗口时一并闭环。

---

# 第二轮复核与处置（2026-11-16 10:00–10:25）

> 第一轮（09:55）为只读+零干预。第二轮做三件事：① 用独立取证复核第一轮的关键数字；② 把只靠人工敲命令才能得到的判据固化成可复现工具；③ 修掉复核中新发现的、不需要任何口径决策的缺陷。
> 工具：`scripts/ops/exchange_drift_check.py`（只读漂移探测）、`scripts/ops/backup_state.py`（WAL 一致 + 自校验状态快照）。二者只读 `data/` 与交易所，不下单、不改配置。

## 九、对第一轮结论的修正（四处，均有独立取证）

| 编号 | 第一轮结论 | 复核结果 | 依据 |
|---|---|---|---|
| 修正-1 | 停栈后外部成交 **20 笔**、已实现 **+11.8393** | **30 笔**；毛已实现 **+15.2823**、费用 **−1.1000**；**净已实现 +14.1823**（含费用与资金费，交易所持仓历史口径） | `/account/bills?limit=100` 自基线 14:26:58 起返回 30 条（UP 12 / VVV 7 / INIT 8 / SOL 3），第一轮漏掉 14:31–14:48 的 UP 批次与两笔 VVV 开仓；`/account/positions-history` 逐标的净已实现：UP +4.4231、VVV −9.0054、SOL +14.6375、INIT +2.6095 与 +1.5176 → 合计 **+14.1823**，其中 SOL 笔 `14.9886 −0.3784(费) +0.0273(资金费) = 14.6375` 与账单逐项自洽 |
| 修正-2 | SOL 挂单风险为「**若**成交则占用 ≈28U 保证金」 | 保证金**已经实时冻结**：`ordFrozen = imr = 28.3833 USDT`（占总权益 **24.8%**），可用 USDT 仅剩 85.9222；同时距成交 **−9.6%**（挂单 65 vs 基准价 71.91），短期不会成交 | `/trade/orders-pending` 返回 `lever=3 tdMode=cross ccy=USDT`、`/instruments` 得 `ctVal=1` → 成交名义 85.15U、保证金 28.38U；`/account/balance` 的 `ordFrozen`/`imr` 实测已扣。风险性质从「紧迫」改为「结构性资金占用」 |
| 修正-3 | 「直接恢复会触发启动同步 → `dirty_orders` 关闸」 | **撤回该论据**：交易所存在、本地不存在的**非终态**单会被启动同步补录进 `orders.db`，但它不进 `dirty` 集合，巡检时能在 `exchange_by_ord` 命中 → 不产生 mismatch、不关闸。恢复的硬门槛只有一条，即 #71（该单若成交，框架外持仓会被市价平掉） | `execution/order_persistence.py:797-813`（3b 补录分支只对 `is_terminal_status` 跳过，`result["inserted"]` 与 `result["dirty"]` 分离）、`:1048-1060`（有 `exchange_order_id` 的单走比对，命中即干净） |
| 修正-4 | `metric_snapshots/` 457 小文件「无轮转策略，待办按 7 天清理」 | **误判，撤销待办**：清理函数已存在且每次快照后都会调用，保留期 7 天；457 个 ÷ 约 288 个/天 ≈ 1.6 天，远未触顶，属正常区间 | `core/metrics_pipeline.py:768`（`cleanup_old_snapshots(max_age_days=7)`）、`:1170-1172`（`_snapshot_loop` 内 `take_snapshot()` 后紧跟 `self._snapshot.cleanup_old_snapshots()`） |

## 十、本轮新增发现

### P1-C：停栈备份不可恢复（WAL 帧丢失，已修复）

- **现象**：`backup/pre_stop_20261115/orders.db` 只有 **12,306** 行、最后更新 **11-15 12:06:51**；实盘 `data/orders.db` 为 **12,382** 行、最后更新 **11-15 14:21:11**。停栈留痕少 **76 行 ≈ 2.2 小时**订单轨迹，且是**静默**少——`integrity_check` 对备份本身返回 ok，肉眼与常规校验都发现不了。
- **根因**：两库均为 `journal_mode=wal`。直接复制 `.db` 主文件时，尚未 checkpoint 的帧只存在于 `-wal` 边车里，而备份目录里没有边车（该目录仅 `orders.db`，`-wal/-shm` 是我今日只读探针留下的，已清除）。11-14 那次 `pre_restart` 备份同样只拷了 `.db`。
- **修复**：新增 `scripts/ops/backup_state.py`——用 SQLite 在线备份接口（读侧穿透 WAL）产出自洽单文件库，落盘后**逐表比对行数 + `integrity_check` + JSON 可解析**，校验不过直接非零退出，不留「看起来备份好了」的目录；>8MB 的 append 型文件跳过（不拖慢快照，`metrics_pipeline.jsonl.1` 那类轮转代不进备份）。
- **验证**：`backup_state.py --label drift_verify --dest backup/_verify_20261116` → `orders: 12382`（与实盘一致）、`trading.db` 29 表行数全等、`integrity=ok`、43 个 JSON 全通过、`VERIFY OK` 退出码 0；临时目录已删除，未改动任何生产数据。

### P1-D：告警通道仍无凭据（无法自助补齐，需用户）

`.env` 中 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`、`ALERT_WEBHOOK` **三项均存在但值为空**（长度 0）。因此第一轮与本轮所有 P1 告警的实际送达都是 `delivered=false, error=no_channel_configured`，只落 `data/alerts_outbox.jsonl`。**「P0/P1 立即告警」目前在物理上不可达**——这是运维闭环中唯一我无法自行补齐的缺口。

### P2-E：出网链路今日状态劣化

代理 `127.0.0.1:7897` 端口存活、HTTP 往返 434ms、签名接口全部 `code=0`；**无代理直连 okx.com 今日为 ConnectTimeout**（第一轮 09:55 记为 HTTP 403/Cloudflare 1010）。即直连从「被拦」变为「不通」，代理作为唯一出口的单点属性更强，且其可用性由外部程序决定，本系统无法自愈。

### P3-E：`OKX_DailyCheck` 每日必然报错（预期噪声，勿当故障）

09:00:00 触发，`LastTaskResult=1`，产出 `data/reports/daily_check_2026-11-16.md`，结论「⚠ 异常区块：引擎健康」，原因是 `/api/health` 不可达——停机态下这是**正确**结果。报告内另两处仍是 11-15 的尾部数据（24h 错误 106 条、最新权益 100.1882），说明它只看本地日志与本地库，**看不到交易所侧**，与第一轮准则建议 2 同源，现已由 `exchange_drift_check.py` 补上。

### 巡检其余项（复核通过，无新增异常）

| 项 | 结果 |
|---|---|
| 进程/端口/自愈 | python 与 pythonw 进程 0、8080 无监听、`OKXQT_ExternalWatchdog` 已禁用（下次运行 N/A）——与 11-15 14:27 指令一致 |
| 日志 | `logs/` 下**无任何 2026-11-16 文件**；`trading_2026-11-15.log` 停在 14:27:04、`watchdog_*` 停在 14:25、`error_*` 停在 14:26:01 |
| 本地数据库 | `trading.db` 81.68MB `integrity_check=ok`（trade_records 890 / position_history 141160 / equity_curve 60454）；`orders.db` 9.85MB ok，状态分布 filled 1623 / cancelled 520 / rejected 10239，**非终态 0** |
| 今日被写的文件 | 仅 `trading.db`(09:00:04)、`reports/daily_check_*.md`(09:00:05)、`orders.db`(09:12:05)、`alerts_outbox.jsonl`(09:53:52)。前两者为 09:00 计划任务；09:12 的 `orders.db` 变化是上一轮探针以只读 URI 打开 WAL 库、连接关闭时触发 checkpoint 所致，**内容零改动**（行数与非终态计数与备份差已用 P1-C 单独解释）。引擎侧零写入 |
| 配置完整性 | `config.yaml` 与 HEAD 无差异，最后一次改动仍是 `7ecbaa9`（11-14 15:10，#60 关停参数优化）；`data/strategy_state/*.json` 全部停在 11-15 12:17–14:27 |
| 风控阈值 | `risk_status.json`：max_drawdown 12% / daily 3% / hourly 1% / weekly 8%、三档 tier 10/15/20%、`is_paused=false`、三档熔断 cooldown 全 0、`consecutive_losses=0`，与 11-15 一致，**未被篡改**；`initial_capital=100.4831`、`effective_peak=100.4831`（这是 P2-C 要重锚的两个值） |
| 账本持久性 | `agi_pending_actions.json.history.json` 1135 行 JSONL，**0 坏行**、结尾有换行，与备份逐字节同大小 → 停栈期无写入、#65 迁移后格式稳定 |
| 权益桥 | 基线 100.4421 + 净已实现 14.1823 = 114.6244，现值 114.288 → **残差 −0.336**，与 14:26:01 那笔框架外平仓 −0.2957 同量级（基线读数与平仓发生的先后顺序无法从现有留痕断定，故残差不强行归零，留作对账样本） |

## 十一、本轮执行的变更与验证

| 变更 | 内容 | 验证 |
|---|---|---|
| 新增 `scripts/ops/exchange_drift_check.py` | 把「停栈期交易所侧变动检测」固化：本地基线（`risk_status.json` + 两库最大时间戳，兼容 epoch 秒/毫秒/ISO 文本三种写法）↔ 交易所权益/持仓/挂单/账单/持仓历史；输出外部成交笔数与净已实现、权益桥残差、外部挂单的冻结保证金与距成交百分比、时钟偏移、代理端口存活与直连状态；退出码 0/1/2；`--alert` 走 `alert_push`；`--json` 供门禁/计划任务消费 | 对真实账户连跑 4 次，数字与人工独立取证一致；过程中修掉工具自身两个测量缺陷：① `trade_records.create_time` 是 TEXT 导致基线异常；② 直连 10s 超时被计入时钟偏移（4472ms→14504ms），改为往返中点并前置到直连探测之前，现测 **4267ms / RTT 434ms** |
| 新增 `scripts/ops/backup_state.py` | 见 P1-C | 实跑校验通过（12382 行一致、integrity ok、43 JSON 可解析、退出码 0），临时产物已删除 |
| 卫生清理 | 删除上一轮探针在 `backup/pre_stop_20261115/` 内留下的 `orders.db-wal/-shm` 边车（wal 为 0 字节，无数据风险），备份目录恢复为 44 个文件、仅含 `orders.db` | 目录复查通过 |
| **未执行** | 未重启、未撤单、未平仓、未改 `config.yaml`、未改风控阈值、未写 `manual_override_positions.json`、未跑全量回归 | 理由见下 |

**为何不跑全量回归（与既往闭环不同，须留痕）**：本轮改动全部位于 `scripts/ops/`，生产模块零改动，三门禁均 PASS 且基线未动（复杂度 427 文件/225606 LOC、架构 19 包/0 环、阻塞 REST 8/38）。更重要的是：**此刻跑测试反而有害**——`tests/conftest.py` 的状态守护只在实盘栈存活时禁止测试写 `data/`；现在是停机态，全量回归会把 `risk_status.json` 等状态文件写成测试值，正好破坏第九节 P2-C 要重锚的 `initial_capital/effective_peak` 基线。两个新工具本身是只读的，其正确性已用真实数据实测，不依赖单元测试背书。

**为何不改 `orphan_position_auto_close`（#71 的关键约束）**：`config.yaml:67` 把它显式设为 `true`，而代码默认值是 `False`（`configs/settings.py:599`、`_reconciliation.py:228`）。它存在的理由写在同一函数 docstring 里——**2026-08-22 一笔 TRUMP-USDT-SWAP 手动空单（strategy=unknown）绕过 RiskGate 被强平，亏 832 USDT**（约为当前账户权益 7 倍）。把开关改成 false 能让手动单活下来，但会把整个账户重新暴露在那次事故的失败模式下，属于放宽安全约束，不该由我在无人确认时替用户决定。正确的中位手段是代码本来就提供的那条：`_reconciliation.py:225` 先查 `_manual_override_positions`，命中即跳过平仓，且 `get_manual_override_symbols()` 会让 L3 风控按 symbol 豁免自动减仓——**登记，而不是关闸**。

## 十二、更新后的待办与优先级

1. **P1（需用户决策，恢复前）** #71：对 `SOL-USDT-SWAP buy 1.31@65` 三选一 —— ① 用户自行撤单；② 登记 `manual_override_positions.json` 的键 `SOL-USDT-SWAP:long`（登记后不平仓且 L3 豁免；注意现存 30 条历史登记里有 `SOL-USDT-SWAP:short`，键不同，不能复用）；③ 什么都不做，接受「成交后成交头寸会被市价平掉」。当前距成交 −9.6%，尚有缓冲。
2. **P1（需用户提供凭据）** 补齐 `TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID` 或 `ALERT_WEBHOOK`，否则 P0/P1 立即告警只能落本地 outbox（P1-D）。
3. **P1（恢复前必做）** 重锚 `initial_capital` 与 `effective_peak`：现值 100.4831，交易所实测 114.29，差 **13.81**，须注明 +14.18 来自外部手动交易、不计入策略业绩（P2-C）。
4. **P2（恢复前先做）** 用 `backup_state.py --label pre_resume` 生成**经校验**的状态快照，替代既往的整拷 `.db`（P1-C 教训）。
5. **P2** 巡检标准动作加入 `exchange_drift_check.py`：停机态必跑（`--baseline-equity` 取停栈时读数），运行态可作为 09:00 计划任务的交易所侧补充；时钟偏移阈值告警（现 4.3s，>10s 报）与代理端口存活探测已内建（P2-A/P2-B 关闭）。
6. **P3** `metrics_pipeline.jsonl.1`（389MB，#68 保留的上一代）择机删除；`scripts/ops/_diag*`、`_probe*` 未跟踪探针脚本归档；`OKX_DailyCheck` 停机期退出码 1 不作为故障计数。
7. **已撤销**：`metric_snapshots/` 7 天滚动清理（修正-4，函数早已接线）。

## 十三、明日计划

- 维持停栈。若用户下令恢复：`backup_state.py --label pre_resume` → 按第 1 项决定 SOL 单处置 → 重锚权益基线 → `compileall` 自检 → 确认 `OKXQT_ExternalWatchdog` 仍禁用 → 独立会话拉起 `start.py` → 轮询 `startup_status.json` → `/api/health` 200 → 观察期重点看 `dirty_orders`/`orphan_position` 是否误平手动单、本地权益是否收敛到 114.29 → 异常即回滚。恢复后再单独确认是否重启自愈计划任务。
- 若用户仍不下令恢复：明日巡检以 `exchange_drift_check.py --json --alert` 为主入口，重点看 SOL 挂单是否仍在/是否已成交（成交即触发第 1 项的紧迫性）、外部账单是否继续增长、权益桥残差是否仍收敛在 ±0.35 内。

---

## 十四、13:45–14:20 第三轮：用户下令「重启验证」，恢复交易并逐项取证

用户下令重启（覆盖 11-15 14:27 的停止指令）。本轮改动（`f73bdff` 断连撤单作用域 + 本轮 #83/#84）全部经停栈→起栈激活。**恢复动作本身按 #72 清单执行**：`backup_state.py --label pre_resume` 经校验快照 → 预登记 `SOL-USDT-SWAP:net` → 三门禁 → 全量回归 → 独立会话拉起 → 就绪轮询 → 健康端点 → 观察期。

### 14.1 启动与就绪（全部实测）

| 项 | 结果 |
|---|---|
| 拉起方式 | `Invoke-CimMethod Win32_Process Create` 独立会话执行 `start.py`（ReturnValue 0，PID 40500），**未重定向 stdin**、不由交互工具会话直拉 |
| 就绪 | `startup_status.json` = `phase=running`、`main_ready=true`、`dashboard_ready=true`、`startup_elapsed_seconds=10` |
| 进程树 | 8 个 python.exe（40500→34444→44544→47516→32376→17804；34444→36924→17132），main 心跳 pid 17804 |
| 健康 | `/api/health` 200：`status=ok`、`trading_engine=healthy`、`watchdog_phase=running`、`restart_count=0`、`heartbeat_age_seconds≤5` |
| 栈外自愈 | 13:5x `Enable-ScheduledTask OKXQT_ExternalWatchdog` → `State=Ready`，13:59:59 已实际执行一轮（这是 11-15 关闭自愈后首次恢复） |
| ERROR | 全日仅 2 类：`SYSTEM_HIGH_CPU 86.5%`（回归期间，见 17.3）与 `[AGI] diagnosis stage failed`（新缺陷，第十六节） |

### 14.2 第 1–2 轮关于"恢复后果"的预测全部被实测证实

- 启动同步：`[order_persistence] startup sync: local=0 exchange=1 aligned=0 inserted=1 dirty=0 ok=True` —— 交易所那笔外部单走 **补录**（`inserted`）而非 `dirty`，**`dirty_orders` 未关闸**（第二轮"撤回论据"的判断正确）。
- **框架外自动平仓未触发**：`orphan_position` / `auto_close` / 白名单命中日志 0 条，`_handle_orphan_positions` 全程安静。原因不是白名单生效（见第十五节），而是那笔单在触发平仓前**先被另一个组件撤掉了**。
- 权益基线**自动重锚**（#72 第 3 项无需手改文件）：`risk_status.json` → `initial_capital=effective_peak=current_equity=114.3699`、`peak_equity=543.5154`（`account_history` 历史 MAX）、`current_drawdown≈-6e-8`、`is_paused=false`、tier 1/2/3 全 false。启动时 78.98% 的名义回撤被 `global_risk.py:145-186` 的死亡螺旋保护重置为以实时权益为峰，**不需要**（也不应）手工编辑该文件。

### 14.3 交易所侧复核（`exchange_drift_check.py --baseline-equity 100.4421`，14:04:02）

`totalEq=114.2601`、持仓 0、**在途挂单 0**、`ordFrozen=0`；13:45 之后 `/account/bills` **0 条**（无任何成交/费用/资金费）；时钟偏移 4432ms、代理 RTT 560ms、直连仍 ConnectTimeout（代理 7897 单点未变）。权益桥残差 13.818，与第二轮取证的外部净已实现 +14.1823 相差 −0.364，落在既往 ±0.35 的费用/资金费口径带内 → **外部漂移口径继续自洽，无新增资金损失**。

> 注意 **"在途挂单 0"不是预测中的"挂单仍在"**：那笔手动单已被系统撤掉，详见下一节。这是本轮最重要、也是唯一直接触及用户交易的发现。

---

## 十五、P0：系统撤掉了用户的手动挂单（本轮最重要、唯一直接触及用户交易的发现）

**告警**：14:18:27 已按契约单独推送（`data/alerts_outbox.jsonl`，级别 P0；`no_channel_configured` —— 外部通道凭据仍空，见 #63）。

**事实链**（全部取自实盘日志与交易所侧只读取证）：

| 时刻 | 事件 |
|---|---|
| 13:49:21 | 全栈重启（本轮「重启验证」动作） |
| 13:49:43.280 | `execution.stale_order_manager:_cancel_stale_order:502 - Order 4102496163394719744 cancelled successfully` |
| 13:49:43.280 | `:472 - Stale order abandoned: SOL-USDT-SWAP buy @65.0, direction paused for 30min` |
| 13:49:43–14:19:43 | `_direction_paused["SOL-USDT-SWAP:buy:net"]` 生效 30 分钟，该路由期间禁止再开 SOL 买单（已自然到期） |

- **受害者是用户的手动单**：`SOL-USDT-SWAP buy 1.31@65`，`clOrdId` 为**空串**（本系统单恒带 `okxqt` 前缀，交易所侧已验证 14/14），01:11:53 创建，3x cross，`ordFrozen=imr=28.3833 USDT` ≈ 当时权益的 **24.8%**，距成交 −9.6%。
- **为什么必撤**：`StaleOrderManager` 每 30s 扫描，档位 300/900/1800/3600s。该单已挂 12h37m → CRITICAL；`_decide_action` 在 CRITICAL 只对「价格偏离 < 3%」改判 `REPRICE_CLOSER`，本单偏离 |65−100.1|/100.1 ≈ 35% → 走 `CANCEL_ABANDON`，并附带暂停方向。**推论（比本轮事故更重要）：任何手动单只要挂过 1 小时，起栈后必被撤掉或改价，与本轮是否重启无关——本轮只是恰好第一个撞上。**
- **资金侧结论：零损失，但用户交易意愿被破坏。** 交易所侧 `accFillSz=0`、`state=canceled`；13:45 之后 `/account/bills` **0 条** → 无成交、无费用、无已实现盈亏；28.38U 保证金原路释放（现可用 107.46）。
- **为什么 #76 的预检漏了它**：上轮穷举的是 `okx_client` 断连撤单与启动同步两条路径；而 `execution/stale_order_manager.py` 是**独立组件**（不在 `order_executor` 包内，由引擎单独拉起、自带 30s 循环），既无 `enabled` 开关也无任何归属判定。教训固化为：**穷举「会动单的入口」必须按 REST 出口（`cancel_order`/`place_order` 的每个调用方）反查，不能按包名正查。**

**修复（已提交待重启激活，#84）**——把归属判定从「每个调用点各自记得过滤」改成「取单漏斗唯一入口过滤」：

- 新增 `kernel/order_ownership.ForeignOrderScope`（自 `core/order_ownership.py` 迁入 kernel 层以解开 `core <-> execution` 环）：`own_only()` 只放行 `clOrdId` 以配置前缀开头的单；非本系统单计数 `foreign_orders_skipped`，并在「首次出现」与「全部离场」时各打一条 INFO（带 instId/ordId/clOrdId 样本），使这类事件在日志里可被搜到而不是静默。
- 接线点选在 `_fetch_pending_orders`：它同时是 `_scan_pending_orders` 与 `_verify_replaced_order` 的唯一取数口，一处生效覆盖两条路径。改价动作本身走 `order_executor.handle_signal`，本系统单仍带前缀，改价后回验不受影响。
- 6 条新测试（`tests/unit/test_stale_order_manager_scope.py`，改前必红）：手动单绝不撤、OKX 自动生成 `O{ordId}` 标记单绝不撤、本系统过期单仍正常撤（保护未退化）、混合场景只处理自己的单、前缀取自配置不硬编码、缺 `cTime` 时 fail-closed。

## 十六、P1：AGI 诊断阶段自起栈起每个周期整体失败

- **现象**：13:54:57 起 `logs/error_2026-11-16.log` 每 5 分钟一条 `[AGI] diagnosis stage failed`（至 14:25:04 共 7 条），异常 `UnboundLocalError: cannot access local variable 'name' where it is not associated with a value`；`_orchestrator.py:run_cycle:352` 捕获后**丢弃整个 diagnose 输出**，`cycle=682…688` 连续 7 周期 `status=degraded`，本周期应产出的告警与收敛动作全部为空。
- **根因**：`_diagnostic_plugins.py: diagnose_strategy_resonance_guards` 里 `if host._resonance_enabled:` 块写在 `for name, c in ...items():` **循环之外**，却引用只有循环体才绑定的 `name`。
- **更深一层**：即使不崩，循环外的判断也只看最后一个策略——共振升级对其余策略永远不生效。这是同一个错误位置上的第二个缺陷。
- **为什么重启前没暴露**：`for name in _coerce_dict(contrib.get("strategies"))` 在 `strategies` 为空时循环体不执行、`if` 也在循环外不触发；起栈后 contribution 才有 4 个策略条目并进入有告警的分支。
- **修复**：把共振块移入每策略循环（顺带消掉 5 个未使用变量，净 −4 行），语义从「只看最后一个」变为「每个策略独立判定」。2 条新测试：① 空 contribution + 非空 alerts 必须不再崩；② 多策略场景必须每个策略都被扫描（`resonated == {"grid","trend"}`）。第 ① 条的第一版写法用集合推导式做 repro，因空 `alerts` 短路而**误判为绿**，改为直调插件才拿到真实的红。
- **状态**：18 条共振相关测试 + 5606 回归全绿；**同样待重启激活（#83）**。

## 十七、门禁、回归与副作用留痕

- **三门禁（本轮修复后实测）**：复杂度 PASS（428 文件 / 225677 LOC；`kernel/order_ownership.py` 作为新文件放行，基线经批准的 `--update` 从 225606 上调到 225677，理由=新增独立归属模块 + 2 个新测试文件）；架构 PASS（19 包 / 0 环；曾 FAIL 出 `core <-> execution` 双向环，解法是把共享模块下沉到 `kernel`）；阻塞 REST PASS（存量 8 / 敏感 38，基线未动）。
- **全量回归**（BelowNormal 优先级 `scripts/ops/run_regression_lowprio.ps1`）：**5612 passed / 0 failed / 330.65s**（= 上一轮 5606 + 本轮 6 条归属测试）。
- **观察期实况（13:49–14:26）**：心跳 pid 17804 连续无中断（uptime 2152s @14:25）；`/api/health` 200、`restart_count=0`；启动同步 `inserted=1 dirty=0 ok=True`、下单闸门开放；**首笔引擎订单** 14:08:21 `ETH-USDT-SWAP sell limit 0.19@1810.23733`（`clOrdId=okxqtematETHSWA…`）→ 14:08:35 全部成交 @1810.24，TP 1735.99 / SL 1828.35 条件单落位并验证 active；14:12:39–14:13:11 三次网络断连，恢复后 `[DISCONNECT-CANCEL] 撤销普通挂单 0 单` ×3 —— 须诚实标注：**`f73bdff` 的作用域收紧这三次未被真实考验**（当时在途挂单为 0），不能记作「已实盘验证」；日志格式与跳过 algo 条件单（保护持仓 TP/SL）符合预期；`_direction_paused` 已到期；当前交易所 `totalEq=114.3215`、活跃持仓 1、在途挂单 0、`unexplained_residual` 13.88 vs 外部净已实现 +14.18 → 差 −0.30，仍在既往 ±0.35 费用/资金费带内。
- **状态守护副作用**：跑测试期间 3 个 `data/*.json`（`global_state`/`monitor_status`/`risk_status`）与快照不一致，守护按「宁可留脏也不倒退实盘状态」拒绝回写并报 `polluted_not_restored`。复核结论：文件内容仍是引擎实盘值（`current_equity=114.4069`、`initial_capital=114.3699`、`is_paused=false`），**未被测试污染**；1s 采样把引擎自身写入误归因给测试进程，属可观测性瑕疵（记 P3），fail-safe 方向本身正确。
- **自检修正（留痕）**：`alert_push.py --help` 曾被当作参数写入一条 `level="--help"` 的垃圾告警，已从 `data/alerts_outbox.jsonl` 精确删除该行（只删自己刚写的那一条，其余未动）。

## 十八、更新后的待办与优先级（第三轮）

1. **P0（须用户下令重启才能生效）#84 + #83**：归属过滤与 AGI 修复已在代码树、门禁与回归全绿，但**尚未在运行进程中生效**。重启前，本账户任何手动挂单满 1 小时仍会被 `StaleOrderManager` 撤掉或改价 → **在激活之前请不要在该账户下手动手动单**。
2. **P1 #76（重开）**：重启前预检清单不完整（本轮实证漏掉 `stale_order_manager`），须按 REST 动单出口反查重建穷举口径。
3. **P1 #81**：`manual_override_positions` 键含 `:long/:short`，`net_mode` 下 30 条历史登记全部失配——白名单实际上是空的。
4. **P1 #63**：外部告警通道凭据仍空，P0/P1 告警只能落本地 outbox（本轮 2 条均是）。
5. **P2 #82**：`orders.db` 不落 `cl_ord_id`，本地无法复核归属，取证只能打交易所接口。
6. **P2 #79**：观察期续到 14:49（起栈 +1h），重点：断连撤单是否命中真实挂单、激活后 `foreign_orders_skipped` 计数是否 >0 且不动用户单、ETH 空单 TP/SL 是否被 stale 路径改动。
7. **P3**：状态守护归因瑕疵、`scripts/ops/_probe_*` 探针归档、`metrics_pipeline.jsonl.1`（389MB）清理。

## 十九、观察期补充（14:26–14:33）与提交清单

- **栈仍健康**：心跳 pid 17804 连续（uptime 2592s @14:32:38）、`/api/health` 200、`restart_count` 保持 0，无新增框架外撤单/自动平仓，13:49 之后交易所侧仍无外部成交。
- **P1 仍在流血**：`cycle=689 status=degraded` —— 崩溃已累计 8 个周期。诊断阶段每周期被丢弃的是收敛动作与告警，重启前无法止血（本文件第十七节的 5612 回归只证明「改对了」，不证明「生效了」）。
- **新观测 A（网络单点劣化）**：14:28 起 7 条 `SYSTEM_API_LATENCY_WARNING`（均值 3315/3351ms > 3000ms 阈值），`exchange_drift_check` 14:26 实测代理 RTT **1509ms**（14:04 为 560ms）、时钟偏移 3991ms、直连仍 ConnectTimeout。含义：14:12:39–14:13:11 那三次「连续 5 次网络断连」就发生在这条正在劣化的链路上，而断连恢复路径会触发撤单 → 代理单点既是可用性问题也是资金动作风险，仍归 #63/P2 网络口径，本轮只留痕不处置。
- **新观测 B（企业同步缺口计数）**：`kernel.enterprise_sync:_check_cycle:860 - 100/101 entities stale for >=3 cycles`（列出的是 ordId 形态 id），13:54 起共 15 条 ≈ 每分钟 1 条，重启后未消退 → 与 #70 同源（计数只增不清零），记 P3 观察项，非资金问题。
- **提交清单**：`8ee8739`（#83 AGI 共振）、`616a5fa`（#84 挂单归属边界，含 `core/order_ownership.py`→`kernel/` 迁移与基线 225606→225677 留痕）、`ce39c90`（本日报 + 台账）。工作树仅剩按约定不提交的未跟踪探针脚本。
- **待用户下令**：**再一次重启**才能激活 #83/#84。在此之前，本账户上任何手动挂单满 1 小时仍会被系统撤掉或改价 —— 请暂缓在该账户手动下单，或明确指示我停掉 `StaleOrderManager` 扫描。

## 二十、14:37–14:55 第四轮：用户下令「执行」→ 激活重启与生效取证

- **重启前置**：`backup_state.py --dest backup/pre_activate_20261116 --label pre_activate_20261116`（14:37:32，在线 SQLite 备份 + 逐表行数 + integrity + JSON 自检；`trading.db` 78.3MB→78.4MB，`trade_records=875`、`position_history=131389`、`active_orders=0`、`orders.db` 同批落盘）→ 关闭 `OKXQT_ExternalWatchdog` → `stop.py`（复核 0 个 python 进程、8080 释放、`heartbeat.json`/`app.lock`/`startup_status.json` 均已清除）→ 用 `Invoke-CimMethod Win32_Process Create` 脱离会话启动（不从交互会话起、不重定向 stdin）。
- **启动结果**：`startup_status.json` 10s 内 READY；`/api/health` 200、`restart_count=0`；心跳 pid 16608、8 个进程；启动同步 `local=0 exchange=0 inserted=0 dirty=0 ok=True` → 下单闸门开放；boot 后 0 条 ERROR、0 次关闸；watchdog 复核 Ready（14:45:45 正常巡检一轮）后重新启用；`initial_capital`/`effective_peak` 自动重锚到 ≈114.36。
- **#84 生效证据（无调试器的代码活性证明）**：起栈日志的行号指纹换成修复后的位置 —— `execution.stale_order_manager:__init__:183`、`_scan_loop:592`（同一 logger 在 13:49 那次起栈打的是 `__init__:179`/`_scan_loop:588`，即 `f73bdff` 的旧文件），进程 `CreationDate`（14:39）晚于 `616a5fa`/`8ee8739` 提交时间。
- **#83 生效证据**：14:45:11 `cycle=690 status=ok`，是 13:54 以来**第一个非 degraded 周期**（此前 682–689 连坏 8 个周期）。诊断阶段恢复真实产出：`[AGI-Diagnose] 5 alerts`、账户级 critical 1 条（`critical_alerts=1`）、`[AGI-Act] reconciliation: kept=16`；此后 691/692/693/694 持续 `status=ok`。周期计数跨重启连续（689→690），不是新进程从 0 起。
- **激活没有带来新的资金动作（本轮最重要的安全复核）**：14:39 起栈至今 `place_order request body` 0 次、`Order executed:` 0 次、撤单 0 次；ETH 空单 0.19 与 4 条 algo TP/SL 全部原样保留。AGI 恢复的是「告警 + 指令」，动作分发自身就打着 `no direct order execution` 标记，且 `spot hold reallocation` 仍被「策略不在活动分配计划」拦下 —— 资金侧零影响。
- **观察期（14:45–15:20）**：心跳连续（pid 16608，uptime 2212s@15:16）、`/api/health` 200、`restart_count=0`、`watchdog_phase=running`；期间 3 次 `patrol_api_failed` 关闸（15:01:43/15:07:06/15:11:49，各 11–14s 自愈），见第二十一节的副作用归因。
- **boot 后 ERROR 普查（修正第三轮「0 ERROR」口径）**：那句结论当时只覆盖起栈后约 1 分钟，14:39:30 之后完整窗口实测 45 条 ERROR，分类为——`SYSTEM_HIGH_CPU` 4 条（80–100%，正好落在我跑全量回归的分钟里，属自造负载）、`SYSTEM_API_LATENCY_WARNING` 3 条（均值 3629–3699ms，代理单点长尾）、`order_api_patrol_failed` 相关 9 条（=3 次关闸）、`core.position_manager:_sync_positions:582 - Failed to sync positions:` 3 条（**空异常消息**，即 #63 记录的那类不可归因日志）、`SYSTEM_SELF_HEAL_RISK: price_spike auto recovery blocked` 3 条（按既定「负期望不自动恢复」设计，属正常拦截）、`[AGI-Reflect] state persist failed (fail-closed): [WinError 5] 拒绝访问 agi_orchestrator_state.json.tmp -> .json` 1 条（全天仅 1 次，发生在 15:15:18，与回归收尾的并发读窗口重合；现文件完好、`cycle=696`，代价是丢一次反思快照，另留 `.tmp` 残留与一个 9 月的 `.testbak` 测试残件）→ 新开 **#89**。资金侧复核仍然干净：以上任一条都未产生下单/撤单/平仓动作。

## 二十一、#87：我自己的 #84 修复被实证证伪了一半，以及修正后的归属判据

- **反证取证**：把交易所近 1200 笔 SWAP 订单与本地下单登记做关联，得到 **34 笔 `clOrdId` 前缀为空但确属本系统**的订单（其中 33 笔 `strategy=grid`，多为 post_only 挂单）。也就是说第十七节写的「按前缀过滤不会漏撤本系统自己的单」这个断言是错的，本轮撤回。
- **现网影响 = 0，但缺陷真实**：`/trade/orders-pending` 此刻为空（`PENDING_SWAP=[]`），且 `orders-history` 只返回终态单，所以这些单当天没有在途样本可被误放养；缺陷会在网格挂单上线路时发作（该单失去时效管理，不再被改价/放弃），方向上是「少处置」而非「误撤用户单」，风险等级 P1 而非 P0。
- **判据修正为并集**：`自有 = clOrdId 前缀命中 ∪ ordId ∈ OrderExecutor._active_orders`。登记源的选型做过一次实测排除：`orders.db` 的未完结状态（INIT/PENDING/PARTIAL_FILLED）**全库 0 行**（12386 行只有 rejected/filled/cancelled），拿 `get_open_orders()` 当自有集合等于永远拿空集；而 `_active_orders` 只在下单成功时写入、终态即删除，`execution.persist_active_orders: true`（config.yaml:89）使其经 `active_orders` 表跨重启恢复，启动同步补录的外部单只进 `orders.db` 的 `strategy=exchange_orphan`，天然不会污染它；再核对策略层——`strategies/grid_strategy`、`scalping`、`trend` 里 `place_order` 直连调用 0 处，全部经执行器，故该登记完备。
- **实现**：`ForeignOrderScope(config, own_ids_provider=…)` 在构造期注入读取回调，`_own_ids()` 任何异常都只退化为「纯前缀判定」并留痕一次，不外抛；`execution/stale_order_manager.py` 因此保持 **852 行不变**（复杂度门禁规则 B「存量文件不得变长」），全部新逻辑落在 `kernel/order_ownership.py`。
- **测试**：新增 6 条（空前缀但在登记必须撤 / 空前缀且不在登记仍不撤 / provider 抛错退化 / 执行器无登记退化 / 重挂闭环能确认空前缀新单 / 登记读取来源）。改前对 HEAD 实测 **4 failed / 8 passed**（证明这些测试真的在测修复本身），改后 **12 passed**；关联选择（`-k "stale or ownership or disconnect or order_scope or active_order"`）**129 passed**。
- **门禁**：复杂度基线 `225677 → 225701`（+24，全部是 `kernel/order_ownership.py` 的并集判据与取证注释；按工具提示以 `--update` 显式刷新并在此留痕，规则 B 未受影响）；架构 PASS（19 包 / 0 环）；阻塞 REST PASS（存量 8 / 敏感 38）。
- **全量回归**（BelowNormal 优先级 `scripts/ops/run_regression_lowprio.ps1`）：**5618 passed / 0 failed / 374.42s**（= 上一轮 5612 + 本轮 6 条归属并集测试）。
- **副作用与自我约束**：本轮 3 次关闸落在我的 pytest/探针窗口内，但 14:40–15:00 空载窗口同样有 6–11 条/分钟慢巡检、全天 78 次 ≥5s，故主因仍是代理单点长尾（#62/#75），本地负载是否放大不能排除 → 新开 **#88** 做「有/无本地负载」两组的 ≥10s 超时率对照，暂不处置。
- **#86 一并留痕**：引擎自下单成交后持仓 `strategy_name` 为空，策略维度持仓上限看不见它；启动同步的 orphan 分支只 `logger.info` 不自动平仓（这解释了 ETH 空单为何能跨重启存活），列为 P2。
- **提交清单（第四轮）**：`e2d5f0f`（#87 归属并集：`kernel/order_ownership.py` 构造期注入 `own_ids_provider` + `execution/stale_order_manager.py` 接线 + 6 条测试 + 复杂度基线 225677→225701）、随后一条 docs（本日报第二十–二十二节 + 台账第四轮行）。工作树仅剩按约定不提交的未跟踪探针脚本。**#87 已提交但未生效**——须下次重启一并激活；因当日在途挂单为 0，建议与下一次必要重启合并，不再单独消耗重启预算。

## 二十二、更新后的待办与优先级（第四轮）

1. **P1 #87（已提交，待激活）**：归属判据「前缀 ∪ `_active_orders`」。**建议与下一次必要重启合并激活**（现网零影响，不值得单独烧重启预算）；若要求立即生效请下令重启。
2. **P2 #88（新开）**：本地测试/探针负载与 `patrol_api_failed` 关闸的因果对照未做——须量化「有/无本地负载」两组的 ≥10s 超时率，据此决定是否把回归与交易所探针固定到停止交易时段执行。
3. **P2 #89（新开）**：`atomic_write_json` 在并发读者存在时改名报 `[WinError 5] 拒绝访问`（全天 1 次，AGI 反思快照丢失 + `.tmp` 残留）。修法：改名加有界重试（如 3 次 × 50ms），失败才降级为直接覆盖并留痕。
4. **P1 #76（仍重开）**：重启前预检须按 REST 动单出口反查；本轮 #84/#87 两次都栽在「以为按包名穷举完了」。
5. **P1 #81**：`manual_override_positions` 白名单键含 `:long/:short`，`net_mode` 下 30 条历史登记全部失配。
6. **P1 #63**：外部告警通道仍无凭据（今日 2 条 P0/P1 只落本地 outbox），且异常日志空消息问题在 `_sync_positions` 上仍在复发（boot 后 3 条）。
7. **P2 #86**：引擎自单成交后持仓 `strategy_name` 为空 → 策略维度持仓上限看不见它。
8. **P2 #82**：`orders.db` 不落 `cl_ord_id`（2142/2144 行为空），本地无法复核归属，取证只能打交易所接口——这正是本轮判据只能改用 `_active_orders` 的原因。
9. **P3**：`metrics_pipeline.jsonl.1`（389MB）、`data/agi_orchestrator_state.json.testbak`（9 月测试残件）与 `.tmp` 残留、状态守护 1s 采样把引擎写入误归因给测试、`_probe_*` 探针归档。
10. **观察期结论（#79/#85 收口）**：本轮重启后 40+ 分钟内 AGI 周期 690→696 全 `status=ok`、零动单、持仓与 4 条 algo TP/SL 未变、`foreign_orders_skipped` 无外部单可跳（在途 0 笔）→ #84 的「不误撤」与 #83 的「不再丢告警」均已在实盘证实；#87 只待激活。

## 二十四、观察期收口数据（15:20–15:27，#79/#85 完结）

- **AGI**：`cycle=690…698 status=ok` 连续 9 个周期无 degraded（13:54 起累计 8 个降级周期的记录就此止住）；`cycle=698` 于 15:25:22 上报 `critical_alerts=1`，说明告警通道在诊断阶段恢复后确实在产出内容。
- **零资金动作复核（15:26 再次独立确认）**：`stale_order_manager` boot 后仅 3 条日志（`__init__:183`、`start:782`、`_scan_loop:592`，行号即新代码指纹），全天 `place/cancel/abandoned/DISCONNECT-CANCEL` 关键词在 boot 后 **0 条**；交易所侧 15:26:17 实测在途挂单 0 笔、活跃持仓 1、`totalEq=114.1622`、基线后成交 0 笔（外部 0）、净已实现 0。权益桥 `unexplained_residual=-0.1547`，在既往 ±0.35 费用/资金费带内。
- **`foreign_orders_skipped` 仍为 0 的诚实说明**：不是过滤逻辑没跑，而是在途 0 笔没有可跳对象——30s 扫描每轮都空转。**该分支的真实考验要等下一次有外部挂单在场，届时须复核日志出现 `[order-scope] 非本系统挂单不处置`。**
- **#88 关闸数据（本日累计）**：全天 `trading gate CLOSED` 17 次 / `OPENED` 16 次（1 次尚未闭合），其中 boot（14:39:39）后 5 次；错误面 boot 后 58 行，主要为巡检 10s 超时三连（`patrol pull timed out` ×5、`patrol I/O timed out` ×5、`order_api_patrol_failed` 告警 ×5）、`Failed to sync positions:` ×4、`SYSTEM_HIGH_CPU 100%` ×2、`Account risk check error: TimeoutError:` ×2。代理 RTT 本次 445ms、时钟偏移 4561ms，直连仍 ConnectTimeout——单点劣化未消。
- **#89 复现一次并改判归因**：15:15:18 `[AGI-Reflect] state persist failed (fail-closed): [WinError 5] …agi_orchestrator_state.json.tmp -> .json`。该时刻落在我本轮全量回归结束的窗口内（回归任务输出 mtime 15:15），故 #89 的成因应改写为**「测试进程与引擎争同一 JSON」的跨进程写冲突**，而非纯引擎内并发读者；修法不变（改名有界重试），但优先级论证更强：**回归时段本身就是风险时段**，与 #88 同源。
- **收口判定**：本轮激活重启达成目标（#83/#84 实盘生效，两项均有独立证据），未引入资金动作；#87 已提交未激活、现网零影响，建议与下一次必要重启合并。观察期结束，监控任务 `b0s01qjz8` 撤除。

## 二十五、第五轮：按待办优先级执行（16:00–18:30，未重启）

- **本轮范围**：用户指令「按照代办优先级执行」→ 依次收 #76（重启前预检口径）、#81（posMode 键失配）、#63（账户风险空消息）、#89（原子写 WinError 5）、#82（cl_ord_id 不落库）、#86（strategy_name 空）、#88（本地负载与关闸因果）。执行中先撞出两起 **P0 越权**：#96（`global_risk` 把用户手动 AZTEC 多单逐档 reduceOnly 从 527 吃到 503）与 #98（黑名单强制平仓同族越权），以及 #95 的停摆根因（`start.py` 假存活挡住 6 次自愈）——按「资金安全 > 稳定性 > 收益」把它们插到队首。
- **本轮定位**：只读取证 + 代码修复 + 门禁 + 全量回归 + 提交。**未重启、未下任何单、未撤改任何单**。全部修复处于「已提交、未激活」状态，等用户下令重启才生效。

## 二十六、P0 #96/#98：自动持仓处置吃掉手动仓——泄漏归因、损伤量化、一处判据十条链路

- **损伤量化（交易所侧权威数）**：AZTEC-USDT-SWAP 多单 17:16:34 被 reduceOnly 平掉 **24 张**（527→503），该笔 `realizedPnl=-0.3634345` USDT（毛 pnl −0.246，含费用）。这是**系统替用户做的决定**，不是市场结果，故按 P0 单独告警而非压进日报。
- **根因不是「漏了一个分支」，是判据分散**：归属判据原先只存在于撤/改单侧（#84/#87/#90–#95 都是订单维度）。持仓处置侧的十条自动链路各自 `get_positions()` 遍历**全部**持仓、只按浮亏/杠杆/回撤阈值决策，从不问「这仓是谁开的」：
  1. `risk/global_risk.py` 亏损减仓 / 全平 / 爆仓价处置（30s）——**本次泄漏点**
  2. `risk/_adaptive_orphan_positions.py` 自适应孤儿保护单（60s）
  3. `orchestration/scheduler/_risk_gate_sync.py` 黑名单强制平仓（5s）——**#98**
  4. `core/position_manager.py` 回撤逐档减仓（15s）
  5. `core/account_manager.py` 账户杠杆减仓（30s）
  6. `execution/order_executor/_signal_handling.py` 孤儿止损/止盈（5s）
  7. `core/conditional_order_manager.py` 条件单心跳补挂（45s）
  8. `risk/correlation_risk.py` 相关性减仓（180s）
  9. `risk/black_swan_protection.py` 黑天鹅全平
  10. `orchestration/scheduler/_monitoring.py` 持仓风控循环内的算法单同步
- **修法选型**：不在十个分支各加一次 `get_manual_override_symbols()`（那是 10 份会漂移的口径，且 9 个独立定时器拿不到同一份快照），而是新建进程级共享豁免表 `kernel/manual_override_scope.py`：
  - `set_protected_symbols(symbols)` 全量替换（空集＝清空，类型异常拒绝）、`protected_symbols()` 返回副本、`is_protected_symbol(symbol, context)` 命中即跳过并打 CRITICAL 日志（**每 300s 每币种限流**，否则 5s 循环会把日志刷成噪声）。
  - 豁免粒度**刻意做成 symbol 级**而不是 symbol+side+qty：数量对不上（如 527→503）时键级豁免会静默失效，宁可多豁免一个币种、也不放过一次误平。
  - 同步点放在 `RiskGateSyncMixin._sync_manual_override_to_risk_gate()`（写进程表 + `getattr` 推给 risk_gate/global_risk 的旧 setter，保持向后兼容），并在 `_config_builder` 依赖装配阶段**预置一次**——否则 global_risk 的独立 `_monitor_loop` 在 position_risk_monitor 首轮（5s）之前仍可能对用户仓下单，17:16 那次就发生在启动窗口。
- **#98 特别说明**：黑名单链路危险度高于 global_risk。智能体周期性拉黑的正是「近期亏损的币种」，与用户手动持仓高度重叠，且循环周期只有 5s、动作为**市价全平**（`close_position=True`，不是 reduceOnly 分批）。没有归属判定等于「用户亏了就替他清仓」。
- **测试**：`tests/unit/test_manual_override_scope_wiring.py` 12 条（每条断言「该循环只动 OTHER，绝不产出对 SYMBOL 的订单」）+ `test_global_risk_manual_override_guard.py` 5 条 → **17 passed**。

## 二十七、反证：把守卫摘掉再跑一遍（防止写出永真断言）

- 沿用 #87 的教训（第一版 repro 因空集合推导式短路**误判为绿**）。本轮不改 git 工作树，而是用 `scripts/ops/_probe_guard_counterfactual.py` 把 `is_protected_symbol` 在 8 个消费方模块里 monkeypatch 成恒 `False`，再直接调用测试函数本体：
  - 结果 **red=12 / green=3 / total=15**——12 条断言在无守卫时确实变红，证明它们真的在拦一笔订单；3 条绿色是语义上本就与豁免无关的辅助断言（键语义、清空行为等），已逐条核对。
  - 首版曾出现「相关性减仓断言无守卫仍绿」的弱测试：`corr_matrix` 取键写成非排序元组导致永远查不中，减仓集合恒空。改为 `tuple(sorted([symA, symB]))` 并把断言收紧成 `symbols == [OTHER]` 后，探针才转红。这类「测试红了才是好测试」的判据必须靠摘守卫获得，不能靠阅读代码自信。

## 二十八、P0 #95：`start.py` 假存活挡住 6 次自愈（17:15 起 85 分钟停摆根因）

- **现象**：交易引擎 17:15 前后退出，栈外看门狗每 2 分钟尝试拉起 `start.py`，共 6 次全部**秒退**，无任何交易活动，账户权益只随行情波动。
- **根因**：`get_project_processes()` 按「命令行含项目路径」匹配 python 进程，于是把 pytest、`_probe_*` 探针、回填脚本全算成「系统已在运行」，进入交互分支 `input("请选择 [1/2/3/0]")`。watchdog 用 `stdout/stderr=DEVNULL` 起栈，`input()` 立刻 `EOFError` → `choice="0"` → `sys.exit(0)`。**只要我在这个会话里跑过任何一条脚本，自愈就被我自己挡住了。**
- **修法**：抽出纯函数 `live_stack_pids(running_pids, engine_pid, dashboard_alive)`——存活只认真栈信号（`main.py` 进程 ∪ 8080 端口），两者皆无时把 `running_pids` 判为测试/运维脚本并**继续正常启动**，不再进交互分支。配套 `tests/unit/test_start_liveness_gate.py` 4 条，含「pytest 进程在场 + 引擎与 Dashboard 均无」这条今日实际发生的组合。
- **纪律外化**：本轮起，会话内任何 pytest/探针窗口都视为「会污染自愈判据」的动作，跑之前须确认栈的状态；这条也正是 #88（本地负载与关闸因果）迟迟定不下口径的同一根源。

## 二十九、#81 / #89 / #82 / #90–#95 收口

- **#81（P1，posMode 键静默失配）**：`_is_net_mode()` 原实现在一次 `/account/config` 瞬时失败后把回退值 `long_short_mode` **永久钉进缓存**，净仓账户的 `posSide` 从此恒为 `"net"`，下游 `{symbol}:{side}` 归属键（手动白名单、ghost 判定、止损匹配）全量静默失配。改为：成功值 600s TTL（账户真切换 posMode 能在分钟内自适应并告警）、**失败不写缓存**、失败后 60s 限频重试（防逐单打爆 `/account/config`）。
- **#89（P2，原子写丢快照）**：`atomic_write_json` 的 `os.replace` 被瞬时占用打断成 `PermissionError [WinError 5]` 时原实现直接抛出，状态文件随机丢失（15:15:18 AGI 反思快照即为实例）。改为有界重试 + 短退避，耗尽后**保留原文件**并留痕，绝不留 `.tmp` 悬挂。
- **#82（P2，clOrdId 不落库）**：`orders.db` 2142/2144 行 `cl_ord_id` 为空，导致归属判据只能退回「前缀 ∪ 内存 `_active_orders`」（#87 的妥协就是这条造成的）。补齐下单持久化写入路径 + 新增 `scripts/ops/backfill_cl_ord_id.py`（**只回填能证明是本系统下的单**；默认 dry-run，须先看精确条数再 `--apply`）+ 2 条用例。
- **#90–#95（撤/改单侧）**：悬单清理链实参顺序颠倒 + 成败键 `sCode/sMsg` 读错致**从未生效**的假成功、条件单/算法单清理与全撤会动用户手动条件单（51261 路径）、按币种撤单干预会撤同 symbol 用户手动单、手动干预结果解析恒报失败、自愈 CANCEL 动作签名错误——全部接入 `kernel/order_ownership` / `algo_order_scope` 判据并补齐测试。
- **#63（账户风险空消息）**：`logger.error(f"...{e}")` 对 `TimeoutError()` 打出空串，改为带 `type(e).__name__`；连续超时另加告警计数（仍受外部通道无凭据限制，见 #63 未闭合项）。

## 三十、门禁、复杂度重锚与全量回归（含 #97 新缺陷）

- **五项门禁全 PASS**：复杂度冻结 `文件=431 LOC=226206 (基线 226206)`；架构指标（19 包 / 0 环）；阻塞 REST（存量 8 / 敏感 38，无新增）；INIT 残留；撤改单调用点审计（新增调用点均带归属判据）。
- **复杂度基线 `--update` 重锚 225701→226206（+505，文件 428→431，长函数 68 个）**——按规则须披露：增量全部来自本窗口新增的 `kernel/manual_override_scope.py`、`kernel/position_scope.py`、`kernel/algo_order_scope.py` 与十条链路的守卫分支，不是存量文件膨胀（规则 B「存量文件不得变长」未被违反）。重锚的直接触发是 `test_complexity_freeze.py::test_live_repo_matches_committed_baseline` 失败，属预期。
- **#97（新缺陷，未修）**：全量回归在 `.venv` 外的系统 python 下不认 `--timeout`（`pytest-timeout` 只装在 `.venv`）；更严重的是**会话被中途杀死时不打印 summary，也不执行 `tests/conftest.py::_guard_end`**，脏 `data/*.json` 就此留给下一次重启。今日 3% 处被截断的会话（rc=127）正是这种形态。本轮采取的运行方式（不是修复）：**分片跑，每片 <60s，逐片核对 rc 与 summary 行**。
- **全量回归结果（BelowNormal 优先级，分片累计）**：unit 780+1090+704+2555+235、stress 62、root 119、integration 133、parity 20、perf 16 → **5714 passed / 0 failed**。这是分片求和而非单会话计数，单会话因 #97 无法跑完，此点不粉饰。

## 三十一、17:50–18:12 `data/*.json` 污染与逐文件恢复

- **事故形态**：分片回归过程中，`data/agi_orchestrator_state.json` 被写成测试值（`cycle=706`、`equity=1000.0`，并丢掉 4 个真实键），另有 `conditional_orders.json`、`risk_budget_state.json`、`risk_status.json`、`trend_phase_cache.json` 与快照 DIFF。原因是 #97 描述的「会话被杀 → 守护不回写」窗口，以及部分用例直接实例化了默认写 `./data/*.json` 的生产组件。
- **处置**：从 `backup/pre_regression_20261116_1750`（41 个 json）逐文件比对后恢复，复检 **0 DIFF**；恢复前逐个核对内容确属测试值（不是实盘刚写入的），避免重演 11-14 的 heartbeat 倒退事故。
- **资金侧**：`data/trading.db` 全程未被写入污染——`PRAGMA integrity_check` = `ok`、`trade_records=876` 行、最新一条 17:13:12（即停栈时刻）。
- **纪律**：`heartbeat.json` 在任何模式下都不碰（`_NEVER_TOUCH`），本轮再次实证该规则必要。

## 三十二、实盘当前真相（18:26:22 只读取证，`exchange_drift_check.py --json`）

- **栈状态**：DOWN（`data/heartbeat.json` 不存在，无 `main.py`，8080 未监听）。自 17:15 起停摆，#95 已修但**未激活**。
- **账户**：`totalEq=111.8551`、USDT `availBal=86.7398`、`imr=25.2003`、`upl=0`（接口口径），持仓侧 `AZTEC unRealizedPnl=-3.521`。代理可达（RTT 501ms）、时钟偏移 4683ms、直连仍 ConnectTimeout——单点依赖未消。
- **持仓**：仅 AZTEC-USDT-SWAP 净多 **503 张**（net_mode，20x cross），数量与 17:16 被 nibble 后一致，**本轮零变动**。
- **挂单**：AZTEC sell 503 @ 0.01015（`clOrdId=""`、`own=false`、18:11:17 创建/改挂，距参考价 1.3%）。这是**用户自己的单**，本轮未被撤、未被改、未被碰；相对第四轮记录的 0.0102 已被用户自行改挂一次。
- **基线后成交（17:15:21 起）**：10 笔、外部 9 笔，SHELL 平仓 +1.7354（17:31:32，用户手动）+ AZTEC −0.3634（17:16:34，#96 泄漏），净已实现 **+1.372**。
- **权益桥**：`unexplained_residual=+1.2371`。归因：基线取 `risk_status.json`（17:15:15 本地缓存权益 109.2460）与交易所当时真实权益存在时差，叠加 SHELL UPL→已实现转化与 AZTEC UPL 从 −4.61 变到 −3.52 的行情项。**工具口径缺陷**（基线应取交易所侧对账时刻而非本地缓存时间戳），登记为后续项，不当作资金异常，但也不消音。

## 三十三、提交清单（第五轮 8 条）与不可提交项披露

| 提交 | 内容 |
|---|---|
| `a44a0cc` | `kernel/manual_override_scope.py` + `position_scope.py` + `algo_order_scope.py` + `order_ownership.py` + 撤改单审计门禁与基线 |
| `3843527` | #90–#95 撤/改单侧归属（executor 各 mixin、条件单、手动干预、Dashboard 路由、自愈、`_monitoring` 参数顺序与结果键）+ 5 组测试 |
| `265aa22` | #81 posMode TTL + 失败不写缓存（含算法单归属接入客户端） |
| `39c5d92` | #96/#98 十条自动持仓处置链路统一豁免 + 装配期预置白名单 + 12+5 条测试 + 复杂度基线重锚 |
| `1dc2b4e` | #95 `start.py` 真存活判定 + 4 条用例 |
| `fde38fc` | #89 原子写有界重试 + 用例 |
| `850631c` | #82 clOrdId 落库校验与回填工具 + 用例 |
| `68f4b99` | `config.yaml`：`orphan_position_auto_close` 暂置 `false` 并写明回收条件 |

- **不能提交、只能留痕的一项**：#96 暴露的白名单数量修正（AZTEC 527→503）落在 `data/manual_override_positions.json`，被 `.gitignore:19  data/*` 排除，**无法进版本库**。已做处置：文件留在实盘目录、快照进 `backup/orphan_guard_20261116/`、口径写进本节与台账。后果是换机/重装时该白名单不会随代码走，须靠 #55 那类「豁免跨重启持久化」的待办补齐。
- **按约定始终不提交**：`.env`（OKX 凭据）、`scripts/ops/_diag*` / `_probe*` / `_fix*` 一次性探针与修复脚本（本轮新增 `_probe_guard_counterfactual.py`、`_probe_regression_lowprio_diag.ps1` 等）、`data/*`。

## 三十四、披露：本轮刻意不做的事

1. **不恢复 `orphan_position_auto_close: true`**。#96/#98 的归属豁免已合入但未激活；而「框架外持仓到底允不允许自动处置」是 **#71 的口径问题，须用户定**（14:26 那次 −0.2957 与 17:16 那次 −0.3634 是同一问题的两次实例）。在口径未定前把它改回 true 等于用真金投票。
2. **不重启**。本轮所有修复处于已提交未激活状态；**在重启之前，现网仍运行旧代码**——即 5s 黑名单全平、global_risk 逐档减仓、`start.py` 假存活这三条在激活后才会被堵住。栈当前是 DOWN 的，所以实际暴露面为 0，但这也意味着**用户的手动 AZTEC 挂单在旧代码重启后仍可能被处置**，重启前须确认白名单已登记（已登记，503）。
3. **不把 #97 当成已解决**。分片跑法只是规避，正解是「会话被杀也要恢复快照」——需要一个与 `conftest` fixture 生命周期无关的恢复入口（如 `atexit` + 独立看门狗文件锁），尚未实现。
4. **不动用户手动单**：18:11:17 的 AZTEC sell 503@0.01015 全程只读观察。

## 三十五、更新后的待办与优先级（第五轮）

1. **P0 待用户下令**：重启激活本轮 8 条提交（`#81/#82/#89/#90–#98` + `#95`）。重启后立即跑观察期取证，重点看日志出现 `[order-scope] 非本系统挂单不处置` 与豁免表命中的 CRITICAL 限流日志。
2. **P1 #71**：框架外持仓与手动交易的口径（`orphan_position_auto_close` 与 reduceOnly 分档减仓的统一答案）。三轮下来已发生 3 次实例，须定一次永久规则。
3. **P1 #97**：回归会话被中途杀死时状态守护不恢复快照 → 独立恢复入口 + 单会话跑完的可行性。
4. **P2 #55**：手动开单豁免/底仓下限不跨重启，且白名单落在 `data/*` 无法进版本库。
5. **P2 #88**：本地测试/探针负载与 `patrol_api_failed` 关闸的因果对照仍未量化；本轮 #95 证明**探针还会挡住自愈**，权重应上调。
6. **P2 #86 / #63 剩余**：引擎自单成交后 `strategy_name` 为空；账户风险连续超时告警依赖外部通道凭据（仍为空）。
7. **P2 工具口径**：`exchange_drift_check.py` 权益桥基线应取交易所侧时刻（本项 +1.2371 残差的来源）。
8. **遗留**：#51、#54、#58、#59、#60、#62、#69、#70、#72、#75。

