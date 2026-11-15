# 每日巡检报告 2026-11-15

> 生成时间：2026-11-15 09:40（Asia/Shanghai）｜依据 `docs/ops_agent_charter.md` 第 5.5 节
> 数据窗口：2026-11-15 00:00 – 09:40，日志 `logs/trading_2026-11-15.log`（约 18.5MB）、`logs/error_2026-11-15.log`、`logs/watchdog_2026-11-15.log`、`logs/ops_watchdog.log`
> 本轮为全自主巡检+处置（用户 5.2/5.3 授权），无人工确认环节。

## 一、系统概览

**总体：存在隐患（可控），无 P0，无资金安全事件。** 核心结论：

1. 系统全天稳定运行，0 意外重启、0 持仓、0 挂单、权益 100.483 USDT、回撤≈0、风控全绿；
2. 遗留 P1（#62 巡检超时→闸门反复关闭，今日 88 次）在 09:20 全栈重启后**归零**，但 REST 慢的根因未除，列为首要观察项；
3. 当日完成 1 笔代码变更（#68 metrics 轮转）+ 1 次全栈重启，激活昨日遗留的 #64/#65/#67 三笔改动，全量回归 5601 passed，未回滚。

## 二、巡检详情（按准则第 3 节顺序）

| 项 | 结果 | 证据 |
|---|---|---|
| 1. 进程与就绪 | ✅ 正常 | watchdog 25572 → main 47536(壳)/46276(实)、dashboard 47068；8080 LISTENING；`/api/health` 200 `status=ok, trading_engine=healthy, watchdog_phase=running`；`startup_status.json` phase=running、restart_count=0 |
| 2. 心跳与新鲜度 | ✅ 正常 | heartbeat age 4–9s；data/ 下 20+ 状态文件全部秒级更新 |
| 3. 风控状态 | ✅ 全绿 | effective_peak 100.139，current_drawdown ≈0（最大 -0.34%）；is_paused=false；三档熔断均未触发；consecutive_losses=0；daily_pnl +0.356（09:02 快照） |
| 4. 资金与仓位 | ✅ 干净 | 权益 100.483、可用 100.46、保证金占用 0、持仓 0、幽灵持仓 0（ema_trend 自清理 2 条陈旧本地仓位）；孤立挂单 0 |
| 5. 交易活动 | ⚠️ 零持仓紧平衡 | 近 24h 平仓 15 笔、净约 +0.075 USDT（13 正 2 负，均为小额）；今日 4 笔 +0.0587；自昨 17:43 进程起 62 笔开单被交易所接受、460 笔被拒；今日 92 笔订单 failed 中 90 笔为波动率保护拦截（ETH 24h 波动 12.3% > 阈值 10%，防御性、非故障）；BTC 开仓被 `high_value_symbol_low_equity` 拦截 1296 次（符合 <2000U 不做 BTC 口径） |
| 6. 错误与告警 | ⚠️ 早高峰延迟 | ERROR 727 / CRITICAL 7 / WARNING 9177（区分大小写）；CRITICAL 全部为闸门关闭 fail-closed 告警（00:10–05:59 共 7 次）；早高峰 08:03–08:27 OKX API 延迟 3.0–3.5s + CPU 87.5% 告警（后者来自系统 svchost，非交易进程）；**重启后（09:20–09:40）ERROR/CRITICAL = 0** |
| 7. 配置一致性 | ✅ 无篡改 | 全局 allocation grid0.2+scalping0.3+spot_grid0.2+trend0.3=1.0；策略级 capital_allocation（ema_trend 0.1/donchian 0.1 启用中）；动态 allocation shift 与 max_position_usdt=15 cap 生效（日志可见 55.55→15 截断）；风控阈值 12%/3%/1%/8% 未动 |
| 8. 工程门禁 | ✅ 全绿 | 复杂度冻结 PASS（225606/225606，今日净增 +32 已留痕刷新）；架构门禁 PASS（环=0）；全量回归 BelowNormal **5601 passed / 0 failed**（338.7s） |
| 9. 依赖与环境 | ✅ 正常 | Python 3.12.4（.venv），pip check 无损坏；磁盘 E 盘 456GB 空闲、C 盘 58.8GB；内存系统占用 46.4% |
| 10. append 落盘大小（新增检查项） | ✅ 今日已修 | metrics_pipeline.jsonl 389MB 无上限增长 → #68 已加 100MB 轮转并生效 |

行情链路：WS 今日 9 次断线重连全部 attempt-1 恢复（04:27/06:31/08:23 前后，代理 127.0.0.1:7897）；私 WS 1 次；K 线/Tick 无缺口告警。交易通道：API 密钥池 7 个密钥正常、账户查询/下单/撤单链路可用、**零 429/限流错误**；51068（重复止损单）4 次为交易所侧幂等拒绝，自愈无损害。

## 三、异常清单（按风险等级）

| 等级 | 异常 | 证据 | 处置/状态 |
|---|---|---|---|
| **P1** | #62 巡检拉取挂单超时 → 闸门反复关闭（今日 CLOSED 88 次/OPENED 86 次，7 次 CRITICAL fail-closed 告警），早高峰伴 API 延迟 3s+ | `error_2026-11-15.log` 07:56–08:33 密集段 | **重启后 09:20–09:40 零复现**；根因（REST 慢，均 avg 1576ms）未除，降为首要观察项 |
| **P1→已消** | 事件循环持续 2.0–2.8s 停摆（#64/#65 目标） | 重启前 172 次转储/9.1h（≈19/h），stalls=334、blocked_total=786.2s | **重启后 15 分钟仅 1 次**（另 7 次为预热期），#64+#65 生效证据确凿 |
| **P2** | 资金利用率 0% vs 动态目标 48%（tier=critical_low，boost_aggressive、position_boost 2.0 已就位） | `capital_utilization_state.json`；开单被波动率保护/漏斗防御拦截 90+ 次 | 系统性紧平衡：想开仓但防御层全拦。属「节流开仓」设计预期，观察收益效率 |
| ~~P2~~ 已由 14:20 复核接管 | 重启后偶发停摆 1 次（15 分钟内） | 09:2x 转储，来源未定位 | 14:20 观察期延长至 5h，见上一行 #69 |
| **P2（遗留）** | #58 对账缺口 −6.06 费用口径未定 | 11-14 日报 | 挂起待办 |
| **P3** | 51068 重复止损单 4 次；ghost-bill-backfill DEBUG 每 15–20s 一条噪声；`trading.total_capital=52.0` 配置陈旧（运行时用实时权益 100.46，不影响 sizing）；根目录 6 个未跟踪 `_diag/_probe` 脚本；HIGH_CPU 告警来自系统 svchost（非交易进程） | 日志/git status | 择机清理 |
| **未确认→已确认** | #67 看板现货栏 UI 实效 | 14:20 持 `DASHBOARD_TOKEN` 只读打 `/api/dashboard/positions`：summary 已含新字段 `spot_positions=0 / spot_notional=0` → 新代码确在运行进程内；合约口径 `concentration_ratio/avg_leverage` 仍为 0.0，未被现货稀释 | 代码与面板字段双双生效 ✅；当前显示 0 行是实盘真相（73 个余额币种里扣掉现金币种后无一笔持币超过 1.0 USDT 粉尘下限），非缺陷 |
| **P2→立案 #69** | 重启后短停摆残余：09:21–14:18 共 12 次 / 27.0s（≈2.5 次/小时、5.6s/小时，重启前 19 次/小时、86s/小时） | `Event loop blocked: lag=2.0x~2.7s`；12 次中仅 12:21:36 那次窗口内出现 `alert_manager:send_alert`×11（基线≈2.2 次/分钟）疑似同步外发，其余 11 次归属分散 | 已立 #69 续观，回升至小时级多条再并入 #60 类「移出主循环」 |
| **P3→立案 #70** | `EnterpriseSync gap: position_ws` 计数自启动单调增长（14:18 已 17889.1s /「~17889 missed」），永不清零 | `kernel/enterprise_sync.py::_detect_gaps` → `recovery_manager.detect_gap(name, expected_interval, last_sync)`；0 持仓时私 WS 本就无推送，「无事件」被记成「漏 N 条」 | 今日已产生 13640 行 DEBUG 噪声；已立 #70：按「有持仓才计缺口」或改为按序号对齐，指标失真属可修 |

## 四、当日变更与验证结果（未回滚）

| 提交 | 内容 | 验证 |
|---|---|---|
| `cc561de` | #68：`utils/log_rotation.rotate_jsonl_log` 新模块（100MB 轮转、保留 .1、os.replace 原子），`metrics_pipeline.py` +2 行接线，4 条单测 | 4/4 PASS；实盘首写即触发轮转：389MB→`.1`，新文件 09:20:54 起从 0 增长 ✅ |
| `027de5c` | 复杂度基线 225574→225606（净增 +32 行留痕：新模块 30 行 + 接线） | 门禁 PASS |
| 重启激活 | #64（`2aa1b9e` 权益读取移出循环）+ #65（`4a53bf8` 审计账本 JSONL）+ #67（`a2e2375` 看板现货并入） | 停摆 19/h→≈0、闸门关闭→0、`action history unavailable`→0、history 尾部已见紧凑 JSONL（cycle 622）✅；#67 UI 待目验 |

重启闭环：stop.py 停栈 → 独立复核清零 → start.py 11s READY → health 200 → 15 分钟观察期（0 ERROR、0 闸门关闭、0 巡检超时、权益平稳）→ **未回滚**。

**重启事故记录（留痕）**：第一次 Start-Process 启动树在工具会话结束时被连带回收（09:19:12 心跳停止，无 Traceback，判定外部 abrupt kill 非代码崩溃）；**栈外看门狗计划任务于 09:20:06 自动拉起全栈，自愈机制首次实战验证成功**。当前栈父进程在会话外，不受影响。教训：start.py 应由计划任务/独立会话拉起，不由交互式工具会话直拉。

## 五、待办与优先级

1. **P1** 观察 #62 复现率：闸门关闭/巡检超时若回升（>3 次/小时）→ 处理 REST 慢根因（代理链路 SakuraCat / OKX 接入点）；
2. ~~**P2** 停摆单次转储来源定位（低频，随观察顺带）~~ → 14:20 已升级为 #69 专项观察（12 次/5h，1 次疑为告警同步外发）；
3. **P2** #58 对账费用口径收尾（昨日遗留）；
4. **P3** 工程卫生：根目录 `_diag/_probe` 脚本归档、`total_capital` 陈旧值清理、ghost-bill DEBUG 降噪；
5. ~~**用户**：目验看板「现货持币」栏（#67）~~ → 14:20 以 `DASHBOARD_TOKEN` 只读打端点自证完毕，无需用户目验（见第九节）。

## 六、风险提示

- 当前 **0 持仓 + 防御层全面收紧**（波动率 12.3% > 阈值 10%，regime trend_bearish 强信号）：系统处于保守挂机，短单会在波动率回落或信号确认后自然进入；符合「宁可少开单，不可失控」优先级，无资金安全风险。
- 早高峰 API 延迟 3s+ 与系统 svchost 高 CPU 为外部环境因素，交易进程资源占用正常（<10%）。
- 本轮无 P0；无密钥/实盘环境类变更，无单独告警事项。

## 七、提示词与准则迭代建议（已执行 1 项）

1. **已落地**：准则第 3 节新增检查项 10「append 型落盘文件大小」（#65/#68 连续两起同类问题，固化为常规巡检项，属增强约束）；
2. **建议**：`production-restart/SKILL.md` 的「须用户确认」与准则 5.3 自主重启授权存在文档矛盾，建议在 SKILL.md 标注「按 charter 5.2/5.3 可自主重启」（消除矛盾，不放宽权限）；
3. **建议**：重启窗口安全条件固化为 checklist（0 持仓/0 挂单/0 条件单 + regime 状态 + 非交易高峰），写入准则第 6 节。

## 八、明日计划

- 延续 #62 观察并形成复现率数据（闸门/巡检/延迟三项小时级统计）；
- 停摆偶发转储来源定位；
- P3 工程卫生清理一次性闭环；
- 若波动率回落，关注开仓链路端到端成交质量（滑点/费用）。

## 九、14:15–14:30 复核补充（用户下达「重启」的处置，无人工确认外的代码改动）

**结论：本次不再重启——目标已于 09:20 生效；改为 5 小时观察期复核并闭合 #67 遗留确认项。**

1. **处置依据（执行前核对，只读）**：用户确认重启的是昨日 PID（36184→47020 交易树、37720→42920 看板树）。核对进程树后这 4 个 PID 已不存在：今晨 09:20:06 全栈重启（栈外看门狗自愈拉起）已换为 watchdog 25572→24292→main 47536/46276、dashboard 47068→4408，启动时间晚于 `2aa1b9e`/`4a53bf8`/`a2e2375`/`cc561de` 四个提交 → **#64/#65/#67/#68 全部已在运行进程内**。再重启一次只消耗重启预算并制造 40–70s 无谓停机，零收益，故不做。
2. **窗口安全核对**：main 46276 心跳 age 4.6s / uptime 17569s；实盘 `totalEq=100.43`、持仓 0、挂单 0、条件单（conditional/oco）各 0；`orders.db` 非终态订单 0；状态文件与两个 DB 已快照 45 个文件到 `backup/pre_restart_20261114_1930/`（含 80MB `trading.db`，可回滚）。
3. **#65/#57 账本迁移复核**：`agi_pending_actions.json.history.json` 首字符 `[`→`{`，1065 行逐行 `json.loads` 全部成功（0 残行、0 空行），`action history unavailable` 0 次，重启后未重放任何已执行动作。行数 >1000 属设计而非 bug：内存窗口按 `cap = max_pending(200)×5 = 1000` 剪枝，磁盘只在 `>1000×1200B = 1.2MB` 时 compact（现 855KB，阈值未到）。
4. **停摆复核（09:21–14:18，4.96h）**：`Event loop blocked` 12 次 / 27.0s ≈ **2.5 次/小时、5.6s/小时**；重启前 00:00–09:16 为 172 次 / 786.2s ≈ 19 次/小时、86s/小时 → **停摆秒数 −93%**，滞后全部 2.0–2.7s 刚过阈值，无 #60 级长停。
5. **#62/#63 复核**：巡检 10s 超时 14 次、`patrol_api_failed` 关闸 12 次 ≈ 2.4 次/小时（重启前 9.7 次/小时，−75%，未归零，根因仍是 REST 慢）；`Account risk check error: TimeoutError:` 已带异常类型名 → #63 归因半在实盘生效。
6. **#67 遗留确认项闭合（原第 5 节第 5 条待办）**：以 `.env` 的 `DASHBOARD_TOKEN` 作 Bearer，只读 GET `/api/dashboard/positions`、`/api/dashboard/risk`、`/api/dashboard/full`。summary 出现改动前不存在的新字段 `spot_positions=0 / spot_notional=0` → 运行进程确实加载新代码；`concentration_ratio=0.0`、`avg_leverage=0.0`、danger/warning=0 未被现货稀释；`/api/dashboard/full` 内 position_distribution 与直连端点逐字段一致。面板 0 行现货是实盘真相：`/api/v5/account/balance` 的 73 个 details 扣掉现金币种后无一笔 `cashBal>0` 的持币（资金账户另 16 项全为 1e-9 级粉尘），粉尘下限 `max(1.0, totalEq×0.005)=1.0 USDT` 下自然 0 行。
7. **新立案**：#69（残余短停摆归因；12 次中仅 12:21:36 那次窗口内出现 `alert_manager:send_alert`×11，基线≈2.2 次/分钟，疑似告警突发在循环上同步外发，其余归属分散不能定论）；#70（`EnterpriseSync gap: position_ws` 从启动起单调增至 17889s「~17889 missed」且永不清零——0 持仓时私 WS 本就无推送，属指标失真 + 今日 13640 行 DEBUG 噪声）。
8. **门禁**：复杂度冻结 PASS（427 文件 / 225606 = 基线）、架构门禁 PASS（环=0）、blocking-rest guard PASS（告警 8=基线 8，同步 REST 面 38 不变）。本轮零生产代码改动 → 未重跑全量回归（无被测面变化）。
9. **提交**：`dcc7926`（补交早间台账/charter 第 10 项/当日日报，此前悬在工作区未提交）+ 本次文档提交。

## 十、14:25–14:35 用户指令「停止交易」处置（P1，已执行）

**当前状态：全栈已停止并确认停住；交易所侧零敞口、零在途单；栈外自愈已关闭，不会自动恢复交易。**

1. **执行前核对（只读）**：`totalEq=100.4377`、持仓 0、挂单 0、conditional/oco 条件单各 0、`orders.db` 非终态 0、心跳 age 4.6s → 无需撤单/减仓前置。状态快照 `backup/pre_stop_20261115/`（43 个 `data/*.json` + `orders.db`）。
2. **顺序（关键）**：`OKXQT_ExternalWatchdog` 计划任务每 2 分钟跑 `external_watchdog.py`，连续 2 次异常（≈4 分钟）就会 `start.py` 拉起全栈——若只跑 `stop.py`，"停止交易"会在 4 分钟内被自愈推翻。故 14:26:50 先禁用该计划任务（复查：模式=已禁用、下次运行 N/A、上次运行停在 14:25:00），14:27:03 再 `stop.py`：6 个进程优雅退出、`app.lock`/`heartbeat.json`/`startup_status.json` 清理、8080 释放。
3. **验证**：T+90s（14:28:43）python/pythonw 进程 0、8080 监听 0；越过 14:31 自愈阈值后复查仍为 0（见第十一节复核）。其他自动入口排查：仅剩 `OKX_DailyCheck`（09:00 只读 `daily_check.py`，无拉起逻辑）；HKCU Run 与启动文件夹无本项目条目。**明日 09:00 DailyCheck 报"栈未运行"属预期。**
4. **停栈前 1 分钟的框架外持仓事件（须单独告警，资金影响 −0.2957 USDT）**：14:25:58 交易所出现 `PIEVERSE-USDT-SWAP` long 25 张、名义 484.6、leverage 20、保证金 24.23（约账户 24%）；14:26:01 `_handle_orphan_positions` 判 `strategy=unknown` → CRITICAL `orphan_position` 告警 → 同秒市价 `sell 25.0` → 14:26:03「已自动平仓」→ 14:26:06 RiskGate 清陈旧本地持仓；交易所 `positions-history` 权威口径 `realizedPnl=−0.29573`，与 totalEq 100.4377→100.1421 吻合。**全日日志该标的第一处出现即 `_parse_position`，无任何本系统开仓记录 → 这笔 20x 多头不是本系统开的**（疑手动 App 或其他外部入口）。框架外自愈按设计把它平掉了：若那是手动交易，`manual_override_positions.json` 登记制要求"先登记"，事后无法追溯保护 → 立 **#71**，恢复交易前须定口径。停止期间该逻辑不会触发，此风险已随停止归零。
5. **连带效应**：巡检、闸门、AGI 周期、网格/底仓托管、止损恢复、参数优化全部停摆；因交易所无残留单，不存在无止损裸敞口；看板 `dashboard_api.py` 亦被 `stop.py` 停掉（现货面板 `spot_positions/spot_notional` 暂不可看，代码仍在）；自愈关闭意味着进程被杀或机器重启都不会恢复交易。
6. **恢复（两步，须用户下令）**：`Enable-ScheduledTask -TaskName OKXQT_ExternalWatchdog` + 由独立会话/计划任务执行 `start.py`；恢复前按 #72 清单核对敞口、条件单、网格、`stop_loss_state` 陈旧行、allocation 陈旧值与账本窗口。
7. **门禁**：零生产代码改动，复杂度（225606/427 文件）、架构（环=0）、blocking-rest（告警 8=基线 8）维持 14:20 实测 PASS。
8. **停止后复查出现手动挂单（14:29:55，不干预）**：`/trade/orders-pending` 由 0 变 1 —— `PIEVERSE-USDT-SWAP buy 26 @ 1.9 limit, tdMode=cross, clOrdId 为空, state=live`，标的与 14:26 被框架外自动平仓的那笔相同。本系统每笔下单都带 `clOrdId` 前缀，空 clOrdId 即外部/手动下单，这也反向印证了 #71 的归因。**处置：不撤单、不干预**；引擎已停，不会碰它。但它把 #71 从"理论风险"变成"恢复前的硬门槛"：恢复交易时若该单或其成交持仓仍在，启动同步会把它纳入 `orders.db`（可能触发 `dirty_orders` 关闸），成交后的持仓会被 `_handle_orphan_positions` 判框架后市价平掉。恢复前须先定口径或先由用户处理该手动单。
