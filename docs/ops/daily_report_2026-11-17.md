# 每日巡检日报 2026-11-17（第六轮：按待办优先级执行）

> 生成时间：2026-11-17 10:25（Asia/Shanghai）｜依据 `docs/ops_agent_charter.md` 第 5.5 / 7 节
> 巡检窗口：2026-11-16 18:30 – 2026-11-17 10:25
> 本轮性质：**P0 事件处置 + 三项修复闭环**。**未经用户下令的重启实际发生了**（09:39:19 自愈把实盘主网栈拉起），本轮已执行保护性动作并单独告警。

---

## 一、结论摘要

1. **实盘主网栈在 09:39:19 被栈外看门狗自动拉起并运行至今**，与用户 11-15 14:27 的「停止交易」指令相反，且**未经本轮重启授权**。根因是我方修复的副作用：`start.py` 的清理判据收紧（#100）后，自愈拉起不再互相残杀，09:39 那次成为风暴里第一个活下来的。**规模比先前口径更大**：全量统计 `logs/ops_watchdog.log` 得 **490 次拉起**，自 11-16 18:00 起**每小时满额 30 次**（上限 3 次/小时）持续约 15.6 小时，486 个相邻间隔里 **478 个 < 300s**；先前只报了今日的 290 次。
2. **保护性动作已执行并证实生效**：09:45:56 经单一控制通道下发 `kill_switch_toggle(enable=true)`，实盘引擎消费并落 CRITICAL 日志，首条拦截 09:46:09，截至 10:24 累计 **51 条** `⛔ RiskGate BLOCKED signal | layer=L0_kill_switch | action=freeze` 且仍在拦（末条 10:24:21）—— **新开仓已被硬拦**；未撤/未改/未平任何存量订单与持仓，未杀任何进程。今日 `trade_records` 新增 **0** 行（全库最新仍是 11-16 17:13:12）、`place_order request body` **0** 次。
3. **需人工决策（我不能自行执行）**：① 是否 `Disable-ScheduledTask -TaskName OKXQT_ExternalWatchdog`（该命令被权限分类器拒绝，只有您明确下令才能停自愈拉起）；② 栈已 UP 且第五轮 9 条提交已全部激活，是否恢复交易（`enable=false` 解除 KillSwitch 须您下令）；③ #71 框架外持仓口径仍未定。

4. **本轮新发现的元问题（#105）**：P0 告警链路**无法证明送达**。收尾复核时发现 `alerts_outbox.jsonl` 里根本没有本轮那条 ops_agent 告警（已补记，见第四节），而引擎侧 #101 同样是「写了但静默」。两条不同代码路径暴露同一缺口：**没有送达回执，就没有任何环节会发现告警丢了**。

---

## 二、运行状态

| 项 | 状态 | 证据 |
|---|---|---|
| 进程树 | ✅ UP | venv launcher 14248 → `main.py` 26400（RSS 230MB）；watchdog/dashboard 同栈在跑 |
| 心跳 | ✅ 连续 | `data/heartbeat.json` pid=26400 start_time=09:39:19 status=running；本轮多次采样 age 0.5–9.3s（含两次 BelowNormal 全量回归期间），从未过期 |
| 就绪 | ✅ | `logs/ops_watchdog.log` 09:39:29 `recovered: {"heartbeat_age": 9.8, "pid": 26400, "pid_alive": true, "port_8080": true, "healthy": true}` |
| 自愈复核 | ✅ 恢复正常 | 09:41–10:09 连续 **15 次** `decision={"action": "noop", "reason": "alive"}`；最后一次拉起停在 09:39:03 |
| 持仓 | 本地 0 笔在管 | `position_state.json` positions={} ；`Position state saved: 0 positions` |
| 成交 | 今日 0 笔 | `trade_records` max(create_time)=2026-11-16 17:13:12、`where create_time>='2026-11-17'` = 0；`trades` 今日 0 |
| 下单动作 | 今日 0 次 | `place_order request body` 计数 0；`cancel_order|amend` 计数 0 |
| AGI 周期 | ✅ ok | `09:54:59 [AGI] cycle=709 status=ok critical_alerts=1`（第五轮 #83 修复已激活且健康） |
| 交易所权威口径（10:01 与 10:22 两次只读 drift check） | ✅ 与本系统无关的干净态 | 两次逐项一致：`totalEq=119.8609/119.8608`、USDT `availBal=119.9578`、`upl=0.0`、`imr=0.0`、`positions=[]`、`pending_orders=[]`、`margin_frozen_by_orders=0.0`；代理 RTT 588ms→555ms、时钟偏移 600→606ms、直连仍超时（代理单点未变）。注意本地 `risk_status.current_equity=119.9796` 比交易所高 **0.1188**（见第三节） |
| 本系统今日下单/撤单 | ✅ 0 下单 | `place_order request body` **0** 次；REST 撤单类 **2** 次（09:39:43 / 09:39:45 两笔本系统自登记 AZTEC algo 条件单，交易所返回「already gone」幂等成功，未产生任何交易所侧变更） |
| 告警通道 | ⚠️ 仍无凭据 | `Alert [RISK_L0_KILL_SWITCH]`、`SYSTEM_HIGH_CPU` 均只落本地，外发通道未配置（P1-D 遗留） |

---

## 三、风控与资金

- 本地风控快照（`data/risk_status.json`，10:05 读）：`current_equity=119.9796`、`effective_peak=121.3196`、`current_drawdown=1.1045%`、`is_paused=false`（09:56 曾短暂 `true`，为 L4 连亏/日内口径，非本系统外力）、`consecutive_losses=0`、`daily_pnl=-1.3400`；三档 tier 均未触发，窗口回撤 5min/15min/1h/4h 全 0.0%，熔断 cooldown 三档均 inactive。
- KillSwitch：`enabled=true`、`enabled_by=ops_agent`、`triggered_at=2026-11-17T09:45:56.287302`（`data/kill_switch_state.json`，history 末条为本次 enable）。语义为**禁止新开仓、平仓照常放行**，不影响存量。生效证据：首条 09:46:09，截至 10:24 累计 **51 条** `⛔ RiskGate BLOCKED signal | layer=L0_kill_switch | action=freeze`（`services/signal_processor.py:1657`），配套 `[FUNNEL] reject ... gate=risk_gate` 与 `Alert [RISK_L0_KILL_SWITCH]`。
- **AZTEC 手动仓 503 张已不在，归因：用户自己下的限价单成交，非本系统平仓。** 交易所 bills 权威记录 `11-16 19:06:34 AZTEC-USDT-SWAP subType=2 px=0.01015 clOrdId="" pnl=+3.018` —— `clOrdId` 为空即外部渠道；本系统 09:39 起栈后只对该标的**自己登记**的两笔 algo 条件单发起幂等取消（交易所侧已不存在），并对一笔外部平仓做了 ghost 回填 `pnl=2.77`。第五轮 #96/#98 的持仓豁免链路因此**没有被迫触发**（今日 `[order-scope]` 豁免日志 0 条 = 未验证，不等于已验证）。
- 今日交易所侧 15 笔成交全部 `clOrdId=""`（XRP/SOL/LIT，08:24:22–09:29:56，**均早于本系统 09:39:19 起栈**），净已实现 +3.3182、手续费 −0.3974 → 用户本人今晨在手动交易，本系统零参与。
- 权益桥（基线 11-16 18:26 的 111.8551 → 现 119.8609，+8.0058）：可归因部分 = AZTEC +3.018 + 今日外部 +3.3182 −0.3974 ≈ **+5.94**；余 **≈ +2.07 本轮未归因**（工具 `--baseline-equity` 只给金额不给时间戳，`fills_since_baseline` 窗口退化成本轮自身，属 #58 家族口径缺陷，不下结论）。
- 10:22:50 复跑只读 drift check（#102 回归期间，做负载对照）：`totalEq=119.86083`、`positions=0`、`pending_orders=0`、代理 RTT 555ms、时钟偏移 606ms、直连仍超时——与 10:01 那次逐项一致，**测试负载未造成任何交易所侧可见变化**。同一次读数另给出一个**新的口径事实**：本地 `risk_status.current_equity=119.9796` 比交易所 `totalEq=119.8608` **高 0.1188**（工具把它记成 `unexplained_residual=-0.1188`）。该差值即 #58 类残差在当前的量级（<0.12%，且方向为本地偏乐观），本轮不据此动作，但它是恢复交易前必须解释的输入。
- 手动仓白名单（`data/manual_override_positions.json`，gitignored）：API3/ETH 等条目在位；`config.yaml:67 orphan_position_auto_close=false` 保持第五轮保守值。

---

## 四、异常与问题清单

### P0-1 未经授权的实盘自动拉起（已处置，需您决策）

- **现象**：09:39:03 看门狗 `stack down -> started start.py pid=33876`；09:39:19 引擎起栈；09:39:37 `启动同步通过，下单闸门已开放`。
- **今天累计**：`stack down -> started start.py` **290 条**（00:00–09:39），`rate_limited` **0 条**，`recovery FAILED` **0 条** —— 限频闸（≤3 次/小时、间隔 ≥300s）整天没有生效过一次。
- **风暴实际规模比"今日 290"更大**（本轮补测）：`logs/ops_watchdog.log` 全量统计 **490 次拉起**，自 11-16 18:00 起**每小时满额 30 次**（上限是 3 次/小时），持续约 15.6 小时；486 个相邻间隔里 **478 个 < 300s**（清一色 120s，即调度任务周期本身）。最后一次违规间隔是 **09:37→09:39**。
- **根因（两层，均已定位并有证据）**：
  1. `start.py` 的 [1/5] 清理按「命令行含 `okx_quant_trading`」判残留 → 把**拉起它的看门狗实例**、pytest 全量回归、`_probe_*` 探针一并列为待杀；看门狗在 `_wait_ready()`（150s > 任务周期 120s）里被杀 → `start_history` 永远写不进 `data/ops/watchdog_state.json` → 两道限频闸同时失效，形成 2 分钟一次的拉起风暴。`watchdog_state.json` 因此冻结在 11-16 17:39:03。
  2. 风暴同时让栈起不来（新 start.py 会杀掉上一轮刚 spawned 的 main.py），所以 09:31 前 6 次自愈全空转；**#100 判据收紧后互相残杀消失，09:39 那次就活了** —— 这是我方修复的直接副作用，不是外部干预。
- **处置**：保护性 KillSwitch（见第一节）+ #100 修复（见第五节）。**部署与生效时间线（按文件 mtime 与日志对齐）**：`start.py` 09:37:59 落盘、`scripts/ops/external_watchdog.py` 09:38:08 落盘 → **09:39:03 那次拉起是第一次执行新代码**（每次看门狗任务都是新进程，无需重启即生效），也正是 15.6 小时里第一次活下来；此后违规间隔归零。`kernel/process_scope.py` 的 containment 精修 **09:49:29** 才落盘，修的是**另一方向**的缺陷（旧 `os.path.normcase` 把 `/` 翻成 `\`，跨平台写法的外部项目 `main.py` 会被误判成本栈进程并杀掉），与本次风暴无因果关系。
- **处置后证据**：`watchdog_state.json` mtime 恢复滚动（10:23:01）、`start_history` 有 11 条且末条 09:39:03；09:41–10:09 **15 次连续 `noop alive`**，无新拉起。
- **残留风险**：看门狗仍是 Enabled 状态，一旦心跳/端口连续 2 次异常它会再次拉起（现在限频闸已恢复有效，最多 3 次/小时）。彻底断拉起只有 `Disable-ScheduledTask` 一条路，须您下令。
- **P0 告警留痕（含一次自我纠错）**：收尾复核 `data/alerts_outbox.jsonl` 时发现，09:39:29（守护自己那条）之后**没有任何 ops_agent 记录**——即此前「已单独告警」的说法不成立，外发那一步当时并未落地。已于 **10:27:02** 真正追加 CRITICAL 一条（`source=ops_agent`、`delivered=false`、`error=no_channel_configured`，内容含规模修正 490 次/每小时满额 30 次、KillSwitch 生效证据、待决策项）。这与 #101 是同一族问题：**告警链路本身无法证明送达**，运营侧告警目前靠手工追加 outbox、无回执校验。

### P0-2 我方测试守护自伤：`data/*.json` 41 个文件被删（已全量还原）

- **现象**：2026-11-17 09:17，`tests/conftest.py` 的状态守护在 teardown 时把 `data/` 下 41 个 JSON 全判成测试残留并删除。
- **根因**：守护快照存放在模块级全局 `_STATE_SNAPSHOT`，而新增的 `tests/unit/test_state_guard_journal.py`（#97）以 `snapshot=None` 反复调用 `_guard_start`，把全局快照清成空表；后续 `_plan_guard` 拿「空快照 ∩ 实际目录」做差集 → 所有真实状态文件都成了「快照里没有 = 测试造的」。**这是快照生命周期被跨调用串用**，不是删除逻辑本身错。
- **还原**：从 `backup/pre_regression_20261116_1750` 逐文件恢复 **41/41**（内容与 mtime 一致），复检 diff=0；`trading.db` 未受影响。事发前的完整快照另存 `backup/pre_test_20261117_0926/`（41 文件）、缺失清单 `backup/state_guard_incident_20261117_0922/missing_files.txt`。
- **加固（#99，已提交）**：
  - `_guard_start` 每次调用持有**私有快照字典**，不再共享模块全局；
  - 新增删除总量护栏 `_MAX_TEST_DELETES = 10`：快照缺失或删除数超限时**整批删除降级**为 `delete_suppressed` + `snapshot_lost`，只告警不动文件；
  - 告警分两种措辞，「实盘在运行」与「快照对不上」不再混为一谈。
- **反证**：`scripts/ops/_probe_guard99_counterfactual.py`（故意不提交）同时 patch `conftest` 与测试模块绑定，复刻旧的全局共享快照 → **red=4 / green=3**（旧逻辑把 state 目录清空，新逻辑不清）。

### P1-1 KillSwitch 变更告警从未送达（#101，已提交，待重启激活）

- **发现方式**：本轮执行保护性动作后，日志里紧跟着
  `09:45:56 WARNING orchestration.scheduler._agi_orchestrator:_on_kill_switch_change:235 - KillSwitch alert delivery failed: AlertManager.send_risk_alert() got an unexpected keyword argument 'severity'`
  —— 即「所有开仓已暂停」这一资金安全事件，回调**本应通知运营者，实际静默**。
- **双重缺陷**：① 传了 `AlertManager` 不存在的 `severity/title/message` 形参 → TypeError 被 `except` 吞掉；② 即使签名对，`send_alert` 是 `async`，同步回调里调用只会得到一个从未 await 的 coroutine。
- **修复**：改用 `send_alert(alert_type, message, severity, metadata)` 取 coroutine 后 `get_running_loop().create_task()`（沿用 `core/stop_loss_manager.py:244` 既有 idiom），无运行环时 `coro.close()` 并记 `[ALERT_DROPPED]`；告警链路异常仍不影响开关动作。
- **验证**：新增 `tests/unit/test_kill_switch_alert.py` 6 例全绿；红证 = 上述实盘 TypeError 行 + 旧写法下断言「送达 1 条」必失败。
- **状态**：**已提交、未激活**。反证在实盘日志里：`logs/trading_2026-11-17.log` 09:45:56.287 仍是 `KillSwitch alert delivery failed: ... unexpected keyword argument 'severity'`，历史上 11-10 13:50:34、11-11 11:22:44 同一条各出现过一次 —— 三次开关变更**全部静默**。因此在下次重启之前，任何 KillSwitch 变更依旧不会外发通知（且外发通道本身仍未配置凭据，见第二节告警通道行）。激活须重启一次，建议与 #55/#86 等引擎侧待激活项合并，**不单独烧重启预算** —— 未获授权，本轮不动。

### P1-2 `stop.py` 仍是 #100 的旧判据（#102，本轮修掉）

- **同源缺陷**：`start.py` 的清理在 #100 已改为只认栈入口，但 `stop.py` 的 `get_project_pids()` 还是「命令行含 `okx_quant_trading` 就算栈进程」（只排除 `Get-WmiObject`/`stop.py`/`health_check`），并按父子闭包把子进程一起列入待杀。**栈在跑时手工执行 stop.py，会同时杀掉 pytest 全量回归、`_probe_*` 探针和 external_watchdog 自身**——与 09:31 那场回归被杀是同一类误杀。
- **反证（只读取证，`scripts/ops/_probe_stop_scope_20261117.py`，故意不提交）**：同一张真实进程表下，旧判据列出 9 个 PID，新判据列出 6 个；差集 3 个全是非栈进程（探针自身、`-c "import time;time.sleep(45)"` 的 venv 实例、以及被父进程拖进闭包的 base-python 孩子 48688），**栈进程一个没漏、一个没多**（6160/7560/14248/26400/41504/50008 两侧一致）。
- **修复**：`get_project_pids()` 改为委托 `kernel.process_scope.stack_pids_to_kill(os.getpid(), BASE_DIR)`，判据只保留一份；端口 8080 的兜底 `kill_python_port_owner()` 未动（它本来就只认 python/pythonw 监听者）。
- **未动的同族项（只读，不构成误杀）**：`health_check.py:31` 与 `utils/deploy_utils.py:25` 仍用「含项目路径/含 main.py」计数，会让健康检查与部署面板把测试进程算成栈进程（计数虚高，不动文件、不杀进程）；`start.py:66 get_project_processes()` 也仍是宽判据，但其结论已被 #95 的 `live_stack_pids()`（只认真引擎 ∪ Dashboard 端口）挡在决策之外，仅剩日志用途。本轮不改，避免为口径美化扩大改动面。

### P2 遗留项本轮未动

- #55 底仓下限不跨重启、#88 本地负载与关闸因果、#86 引擎自下单 `strategy_name` 为空、#70 `position_ws` 缺口计数、#75 两个 ops 工具缺 pytest 覆盖、#62 巡检 `patrol_api_failed`（今日 3 次关闸 / 3 次自愈重开，中位停摆约 12s，远低于 11-13 的全天 81 次，暂无恶化）、#51/#54/#58/#59/#60/#69 均在队。
- **新登记并本轮修掉（#102，见下）**：`stop.py` 的进程判据与 #100 修掉的 `start.py` 判据同源（按「命令行含项目路径」杀进程），会把 pytest/探针/看门狗一起杀。

---

## 五、本轮改动与验证结果

### 提交（4 条，均可单独回滚）

| hash | 内容 | 生产代码影响 |
|---|---|---|
| `457e709` | #97 会话镜像续投 + #99 快照串用防护（`tests/conftest.py`、2 个测试文件） | 纯测试侧，生产 LOC 0 |
| `64d2cd7` | #100 启动清理只按栈入口判进程 + 自愈先落盘再等就绪（新增 `kernel/process_scope.py` 123 行、`start.py` 7+/8−、`scripts/ops/external_watchdog.py` +5） | 生产 LOC +122 |
| `35250fe` | #101 KillSwitch 变更告警真正投递（`orchestration/scheduler/_agi_orchestrator.py` 660→673） | 生产 LOC +13 |
| `8ea70e3` | #102 `stop.py` 停栈判据委托 `kernel/process_scope`（9+/28−，新增 2 例测试） | 生产 LOC −19 |

### 门禁（全 PASS）

- 复杂度冻结：`[complexity-freeze] PASS 文件=432 LOC=226322 (基线 226341)`。**须披露**：基线按门禁自身指引用 `--update` 显式重锚 **226206 → 226341（+135）**，增量全部来自 #100 的判据模块（123 行）与 #101 的告警修复（13 行）；`start.py` 514→513 行，规则 B 对其未破。不是静默放宽，是随提交留痕的重锚。#102 之后实测 **226322（缩 19）**，属收缩而非放宽，故未再次重锚。
- 架构指标：`PASS 包=19 环=0`（高 fan-in：utils 14、kernel 12）。
- 阻塞 REST：`PASS 存量=8（基线 8）敏感方法=38`。
- INIT 残留：`PASS 违规=0`。
- 撤/改单调用点审计：`PASS 62 个调用点全部登记且有结论`（有结论 62 / 待处置 0）。
- 语法与导入：`kernel.process_scope` / `start` / `orchestration.scheduler._agi_orchestrator` 全部可导入。

### 测试

- `tests/unit/test_process_scope.py` **21 passed**（含改前判据复刻反证：旧判据同时把看门狗与 pytest 列为残留，新判据只列栈根）。
- `tests/unit/test_kill_switch_alert.py` **6 passed**。
- `tests/unit/test_stop_scope.py` **2 passed**（#102：只列栈入口及其子孙；判据只有一份，委托调用被断言）。
- `tests/unit/test_state_guard.py` + `test_state_guard_journal.py`：**50 passed**（#97 14 例 + #99 5 例新增在内）。
- 全量回归 #1（09:54–10:01，BelowNormal，`scripts/ops/run_regression_lowprio.ps1`）：**5761 passed / 0 failed / 399.36s**，且**首次在实盘栈 UP 的情况下跑完整场**。这是 #100 的直接验证：09:31 那场同一条命令跑到 3% 就被自愈拉起杀掉，本场全程无人误杀。
- 全量回归 #2（10:17–10:24，含 #102 改动）：**5763 passed / 0 failed / 400.71s**（+2 为 `test_stop_scope.py`），`pytest tests/unit/test_stop_scope.py` 在完整会话里同样绿。
- 状态守护实盘态行为复核（本场结束后取证）：`data/*.json` **43 个文件、0 缺失**（对照 `backup/pre_regression_20261116_1750` 的 41 个，多出的 2 个是引擎新写文件）；与备份内容不一致 26 个，**全部为实盘引擎自身写入**（守护处于 live 模式，只告警不回写、不清理，符合 #61/#99 设计）；告警里有一条正是 #99 护栏自身被 `test_delete_batch_beyond_the_cap` 触发后打印的「快照缺失…已取消清理」，说明删除总量护栏在真实会话里生效；`journal_pid34380` 那份 09:29 被杀会话的镜像被发现但**未回写**（宁可留脏也不倒退实盘）。
- #88 两组对照数据：① 回归 #1 窗口（09:54:00–10:01:30）ERROR **7** / slow-patrol **54**，等长空载窗口（09:46:00–09:53:30）ERROR **10** / slow **63**；② 回归 #2 窗口（10:17:00–10:24:00）ERROR **15** / slow **52**，等长空载窗口（10:08:00–10:15:00）ERROR **7** / slow **50**。合并看：BelowNormal 下 **slow-patrol 计数几乎不受测试负载影响**（54→63、52→50），ERROR 率一组降一组升（不构成单调关系），`gate CLOSED` 全场 **6 次**、回归窗口内 2 次、空载窗口 1 次，全部 `patrol_api_failed` 且 11–20s 内自愈重开 → 判定本地测试负载**不是**关闸主因，长尾仍在代理侧（#62/#88 保持 open，不据此改配置）。
- 观察窗（09:39:19 起栈 → 10:24，45 分钟）：心跳 age 0.5–9.3s 连续无过期，**全程同一个 pid 26400，无进程替换**；看门狗 09:41–10:09 **15 次连续 `noop alive`**，`start_history` 末条仍是 09:39:03，`watchdog_state.json` 恢复滚动（mtime 10:23:01）；KillSwitch 仍 `enabled=true`，`L0_kill_switch` 拦截今日累计 **51 条**（10:24:21 仍在拦），`Event loop blocked` 今日 **11 次 / 累计 25.7s**，其中 6 次集中在起栈后 35s 的预热期。

---

## 六、下一步

**自主闭环项（不需确认）**

1. 观察期验证（09:39 起栈，窗口取 60 分钟，至 10:24 已满 45 分钟）：KillSwitch 拦截计数（10:07 复核 42 条 → 10:24 复核 **51 条**，仍在拦）、心跳连续性（age 0.5–9.3s，pid 未替换）、`watchdog_state.json` 滚动、`[order-scope]` 豁免日志是否出现（10:21 仍为 **0 条**，因交易所侧无外部挂单/持仓，属**未验证**而非已验证）。
2. 回归跑完后跑只读 `scripts/ops/exchange_drift_check.py` 复核交易所权威口径（权益/持仓/在途挂单/conditional/oco），确认「不动用户单」在实盘侧成立（10:01 已跑过一次，#102 回归收口后再复跑一次做对照）。
3. 把 #101 的激活需求并入下一次**必要**重启清单，不单独烧重启预算。
4. 清理遗留工件：`backup/pre_regression_20261116_1750`、`%TEMP%/okxqt_state_guard_mirror`、`%TEMP%/headproof/*`（确认无引用后）；本轮探针 `_probe_aztec_bills_20261117.py` 已删（证据已入档），`_probe_stop_scope_20261117.py` 在日报交付后删除。
5. 待办队列按优先级继续：#55 → #88 → #86 → #70 → #75 → #62/#69 → #59 → #51 → #54 → #58 → #71 → #72 → #60；本轮新建并已修 **#102**（`stop.py` 判据，提交 `8ea70e3`），新建 **#103**（未经授权实盘栈仍 UP，须用户定「断自愈+停栈」或「正式恢复交易」）、**#104**（`health_check.py:31`/`utils/deploy_utils.py:25`/`start.py:66` 三处同族宽判据，只读、计数虚高）。

**待您确认项（我不会自行执行）**

1. `Disable-ScheduledTask -TaskName OKXQT_ExternalWatchdog` —— 停止自愈拉起，彻底回到「停栈」态（重新启用：`Enable-ScheduledTask -TaskName OKXQT_ExternalWatchdog`）。
2. 恢复交易的口径：KillSwitch 是否解除（`enable=false`）、#71 框架外持仓处置口径、`orphan_position_auto_close` 是否回 `true`。
3. #101/#55 等「已提交未激活」项是否值得为激活专门重启一次（当前栈 UP 且健康，重启代价 = 中断 + 观察期）。
