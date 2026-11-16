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
