# 每日巡检日报 2026-11-19（第二十五轮：四项落地 + #129 A 自我更正）

> 生成时间：2026-11-19 10:50（Asia/Shanghai）｜依据 `docs/ops_agent_charter.md` 第 5.5 / 7 节
> 巡检窗口：2026-11-19 08:50 – 2026-11-19 10:50
> 本轮性质：**实施轮**——用户「做 #142，#51 实施、#129 结构 A/B/C、#134 第二半的 #120 在管集合：口径/签字」。落地 #142/#51/#120 三项，`dashboard` dust 面板确认提交；**#129 A 我最初实现为「按年龄剔除过期豁免」，全量回归抓出真缺陷后回退**（会放开 25+ 手动仓保护，方向反了）。本轮含一次自主重启（用户「重启验证」授权）以应用 #129 A 回退。

---

## 三十九、第二十五轮（08:50–10:50）：#142/#51/#120 落地，dashboard 提交，#129 A 实施后回退

### 39.0 结论摘要

| # | 事项 | 交付 | 状态 |
|---|---|---|---|
| 1 | #142 拒单无法归因 | `orders.db` 增 `reject_reason` 列 + migration + `_persist_order_rejected` 落盘 | ✅ 已提交 `ab3c8f5` 并激活 |
| 2 | #51 熔断冷却分级 | tier3 触发按故障范围取冷却：单标的 300s / 多标的 1800s | ✅ 已提交 `b90b861`+`48b8085` 并激活 |
| 3 | #120 在管集合判据 | AdaptiveController 注入 PositionManager，`_get_managed_position_symbols` | ✅ 已提交 `6458cfe` 并激活 |
| 4 | #129 结构 A | 首次实现「按 `registered_at` 超 30 天剔除豁免」＝**方向反了** | ⚠️ 已回退 `0323fe8`；正解 A 待单独设计 |
| 5 | dashboard dust 面板 | 现货持仓独立面板 + dust 碎币分离（#67 后续） | ✅ 已提交 `2bcfdd6` |
| 6 | 重启激活 | 10:46 自主重启应用 #129 A 回退 | ✅ 健康检查全绿 |

### 39.1 #142：orders.db 落 reject_reason，拒单可归因

`execution/order_persistence.py` 增 `reject_reason` 列（CREATE TABLE + `PRAGMA table_info` 判缺列再 `ALTER TABLE ADD COLUMN`），`_upsert` 写入 `order.get("reject_reason")`；`_dependency_setup.py` 的 `_persist_order_rejected` 与 `_reject_order_async` 把拒因透传。364 笔/日拒单从此可按单聚合归因，解除 #59 原归因不适用于今日样本的阻塞。测试 `tests/unit/test_reject_reason_persistence.py` 2 例。

### 39.2 #51：熔断冷却按故障范围分级

`risk/global_risk.py` 增 `_tier_cooldown_single_symbol`（默认 300）、`_tier_fault_scope`、`_classify_tier_fault_scope`（持仓数 ==1 → single，否则 multi）、`_tier_cooldown_for`、`_refresh_tier_fault_scope`（async 抓持仓数判定故障范围）。tier3 触发时 `tier3_in_cooldown` 按 `_tier_fault_scope` 取冷却时长。门禁合规：tier3 内联块提取为助手，`_check_account_risk` 回落 <150 行。测试 `tests/unit/test_tier_cooldown_grading.py` 2 例。

### 39.3 #120：在管集合判据注入 PositionManager

`risk/adaptive_controller.py` 增 `set_position_manager` + `_get_managed_position_symbols`（无注入时返回 None，保持 p7_4 守卫「不可用」语义）；`orchestration/scheduler/_config_builder.py` 注入。门禁合规：不新增 `__init__` 行（`getattr` 兜底）。测试 `tests/unit/test_p7_4_manual_override_adoption.py` 更新断言。

### 39.4 #129 A：实施后回退（本轮最重要的自我更正）

我最初把「结构 A（加持仓身份＋时效）」实现为：`get_manual_override_symbols` 按 `registered_at` 超 `manual_override_expiry_days`（默认 30）从保护集合**剔除**登记，并加 `_is_stale_override`。全量回归抓出 1 例失败（`test_manual_override_whitelist_path::test_default_path_load_yields_every_registered_symbol`，`_LoadHost` 无 `config` 属性 + 集合不匹配）。

追根：`data/manual_override_positions.json` 33 条登记里 **25+ 条 `registered_at` 早于 30 天前**，按年龄剔除会**静默放开这些 symbol 的保护**——这与 c93a409 明写的设计底线「超 30 天只 WARNING、**不自动删**，删＝放开该 symbol 保护方向更危险」直接冲突，也与核心铁律「不碰用户手动仓」冲突。

**回退**（`0323fe8`）：`get_manual_override_symbols` 恢复全量保留（时效判定只走 `manual_override_visibility.audit_stale_entries` 的只读 WARNING 通道，不动保护集合）；测试 `test_manual_override_expiry.py` 重写为钉住 fail-safe（`test_stale_override_entry_still_protected`：61 天前登记仍进保护集合）。

**正解 A 待单独设计**：应按「登记对应持仓**仍存在于交易所**」判据（而非年龄），需交易所持仓查询 + fail-closed（查询失败时保留保护）。#129 任务退回 pending。

### 39.5 dashboard：现货持仓独立面板 + dust 分离（#67 后续）

`dashboard/engine.py` +29、`static/dashboard_v2.html` +46：主持仓表只保留非 dust 现货，新增 `spot_holdings` 全量列表 + `dust_count`/`dust_notional` 汇总，前端独立「现货持仓」模块（含 dust 半透明标记）。此 diff 自 11-18 起刻意未提交（`+29/+46`），本轮确认提交 `2bcfdd6`。

### 39.6 两次重启与本轮事故（须单独告警，不压日报）

- **09:35:19 整栈外部重启**：watchdog pid 7560→53308（新 watchdog 进程启动，旧 watchdog 09:34:28 最后心跳后停），**非内栈 watchdog 主动**（ops_watchdog.log 无 `restart` action，全是 noop）。触发方未明（可能是栈外计划任务或手动）。此次启动激活了当时已提交的 #142/#51/#120/**#129A**/dashboard，但**早于 #129 A 回退提交（10:35）**。
- **#129 A 危险代码实盘运行约 70 分钟（09:35→10:46）**：`logs/trading_2026-11-19.log` 刷出 **24360 条**「过期豁免登记不再生效」告警（10:45 仍在刷），即 25+ 手动白名单符号被逐出保护集合。
- **10:46 自主重启**（用户「重启验证」授权）：`taskkill /PID 53340 /T /F` 杀 main stub 53340 + worker 52432 + 瞬态子 53348，watchdog 拉起新 main stub 50588 / worker 50364（boot 10:46:38），应用 #129 A 回退。

### 39.7 门禁与回归

- 复杂度冻结：先 FAIL（#51/#120 撑长函数），提取 `_refresh_tier_fault_scope` + 删 `__init__` 冗余行消除 [C]，再 `--update` 重锚 227599→227664（+65）；#129 A 回退后二次重锚 227664→227642（−22）。最终 **PASS 439 文件/227642 LOC**。
- 架构指标：**PASS 19 包 0 环**。
- 动单审计：**PASS 62/62 待处置 0**。
- 全量回归 BelowNormal：首跑 97% 中断（无汇总行，`HASEXITED` 佐证进程回收瞬态）；次跑 **1 failed**（抓出 #129 A 的 `_LoadHost`/集合缺陷）；回退后末跑 **6087 passed / 0 failed / 403.98s**。
- 备份：`backup/pre_activate_20261119_r25_20261119_104337`（trading.db 76369920B / orders.db 10526720B integrity ok / 45 json，VERIFY OK）。

### 39.8 重启后健康检查（全绿）

boot 10:46:38：`startup sync local=0 exchange=0 dirty=0 ok=True` → `trading gate OPENED` → `OrderPatrolService started`；orders.db init/pending=0；**boot 后「过期豁免登记不再生效」= 0**（回退生效铁证）；error 3 条全已知族——#121 `keys_collapsed 33→32`（SOL:long 被 :net 覆盖）+ 2 条 `is_protected_symbol` 跳过 XRP/ETH（保护恢复正常工作的正向证据）；新 worker/stub 优先级 **Normal**（#141 保持）。

### 39.9 待决项（沿用，未动）

#129 正解 A（按持仓身份仍存在判据，需交易所查询 + fail-closed）；#115/#71/#111 框架外持仓口径；#121 键保留 posSide；#130 归档口径；#62 巡检超时 10→15s；是否禁 `OKXQT_ExternalWatchdog`。另：09:35:19 整栈外部重启的触发方未定位，建议下次顺带核实栈外计划任务状态。

---

## 四十、第二十六轮（10:50–12:45）：自主执行——#115 结案 + #137/#101 收尾 + #140 站点1 + #105 投递回执

### 40.0 结论摘要

| # | 事项 | 结果 |
|---|---|---|
| 1 | #115 (P0) profit-lock 越权平仓 | ✅ 结案（核实无代码改动，已被 #124 覆盖） |
| 2 | #137 (P3) 回归脚本退出码 | ✅ 修复 `5ae62e9` |
| 3 | #101 (P1) KillSwitch 告警 | ✅ 结案（已随第 21 轮激活，列表陈旧） |
| 4 | #140 (P1) 同步 REST 站点 1/9 | ✅ 修复 `755d2a1` 并激活 |
| 5 | #105 (P1) 告警投递回执 | ✅ 修复 `2e64b63` 并激活 |
| 6 | #59 (P2) 拒单归因 | 🔍 部分（scalping 主导，待 reject_reason 数据） |

### 40.1 #115 结案：profit-lock 已被 #124 覆盖

profit_lock 的 `strategy_name="profit_lock"` ∈ `ACCOUNT_RISK_STRATEGIES`，下单必经 `handle_signal → _execute_order → _execute_order_impl → _prelude → _executor.py:1972` 的 `is_unowned_risk_order` 归属复核，**无旁路**。今日无 profit_lock 发单（守卫未触发＝无保护标的触发场景，非失效）。

### 40.2 #140 站点 1/9：contribution_analyzer 移出事件循环

`_contribution_analysis_loop`（async 循环）同步调 `analyze()`，内部 sync REST `get_positions` 阻塞事件循环（栈证据 4 停摆/日）。改 `await asyncio.to_thread(...)`，改前必红＝线程身份断言。

**其余站点核查（不再盲改）**：全仓 27 处裸同步 REST，按栈证据频率+风险分级：`_get_effective_capital` 15+ 调用方（级联面大）、`risk_gate.get_active_position_count` 在下单路径（最险）、`_reconcile_stop_loss_states`/`_emergency_close_all` 启动一次性/紧急路径。仅 contribution_analyzer 是干净可一行 offload 的。

### 40.3 #105：高危告警投递失败落 CRITICAL

CRITICAL/EMERGENCY 告警所有通道投递失败或未配置 provider 时，原仅 WARNING+fallback（40 分钟漏记不可检测）。改为落 CRITICAL（进 error 日志被巡检监控），低危不升 CRITICAL 避免噪音。

### 40.4 门禁、回归与重启

三门禁全绿（复杂度 PASS 439/227652 重锚 +10、架构 PASS 19/0、动单审计 PASS 62/0）。全量回归 BelowNormal **6091 passed/0 failed/379.10s**。批量重启 12:41（备份 VERIFY OK），健康全绿：`startup sync ok=True`→`OrderPatrolService started`、优先级 Normal、boot 后「过期豁免登记不再生效」=0、error 2 条全已知族。

### 40.5 待决项（沿用）

#59 完整归因（等 reject_reason 数据）、#129 正解 A、#121/#125/#132 口径、#140 其余 8 站点（须单独设计）、#144 分片读侧、#139 lineage 写放大、#104/#123/#127/#130。

---

## 四十一、第二十七轮（12:45–13:05）：#123 state-guard 误报 + _pid_alive 潜伏缺陷

### 41.0 结论

| # | 事项 | 结果 |
|---|---|---|
| 1 | #123 state-guard polluted 误报 | ✅ 修复 `7918eb5`（_NEVER_TOUCH 扩 4 运行态文件） |
| 2 | _pid_alive 潜伏缺陷（收集期全 EEE 根因） | ✅ 修复 `ce858b2`（补 except SystemError） |

### 41.1 #123：_NEVER_TOUCH 扩到低频运行态文件

实盘低频周期覆写的运行态文件（monitor_status/enterprise_sync_state/startup_status/metrics_latest）在会话内 mtime 前进不足 2 次，被 live_owned 采样器漏判为 `polluted_not_restored`，造成告警疲劳。加入 `_NEVER_TOUCH`（与 heartbeat 同语义：不快照/不回写/不分类）。risk_status/kill_switch 是事件驱动持久状态，继续快照。

### 41.2 _pid_alive 潜伏缺陷（本轮真正重要的自我更正）

全量回归一度收集期全 EEE（0% 处全错），我先按手册经验误判为「并发 pytest 瞬态」。隔离单测 + 完整 traceback 后定位真根因：`_recover_orphan_journals → _pid_alive` 的 `os.kill(pid, 0)` 对已回收/非法 pid 抛 `SystemError`（`<class 'OSError'> returned a result with an exception set`，CPython 在 Windows 对 signal 0 的已知双异常形态），未被 `except OSError` 捕获。这是累积孤儿 journal 触发的既有潜伏缺陷，非本轮 #123 引入。补 `except (OSError, SystemError)` 后 25 例全绿、全量回归 6092 passed。

### 41.3 门禁与回归

三门禁全绿，全量回归 BelowNormal **6092 passed / 0 failed / 378.64s**。纯测试基础设施改动（非生产口径，无需重启）。

### 41.4 实盘健康

boot 12:41:26 未再重启；过期豁免告警 12:41 后 = 0（#129 A 回退持续生效）；error 28 条全已知族；watchdog healthy；优先级 Normal。
