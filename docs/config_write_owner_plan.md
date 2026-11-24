# 配置/账本写主收敛设计（#282 · 第 73 轮）

> 本文只做**设计与判据**，不含代码改动。第 73 轮是只读普查轮：零生产代码改动、零写盘（`data/` 内）、
> 零阈值/判定/下单语义改动。取向延续「接线而不是加严」——先量清谁是写主，再谈收口。
> 取证原件：`docs/ops/_r73_writer_census.txt`（探针 `scripts/ops/_r73_writer_census_probe.py`，14:09:09 跑）。

## 0. 一句话结论

同一个「运行时参数」概念在本仓有 **4 个互不认账的权威面**：磁盘 `config.yaml`（5 个写主、跨 2 个进程）、
进程内 live config（至少 32 个活对象写点，仅 3 条走 `hot_reload_config` 正门）、
调参账本 `adaptive_tuning_ledger.json` 与网关账本 `parameter_write_audit.jsonl`（两份、字段集不同、互不引用）、
生命周期审计 `data/strategy_manager/audit.jsonl`（路径不可注入、哈希链只证连续性不证写主）。
**「参数写入单一入口」这句话在代码里存在（`core/parameter_write_gateway.py`），但生产侧只有 1 个调用点，
且它的同函数兄弟分支绕过它**——所以 #282 不是"再找一个写主"，而是"把已声明的正门接上，并让每个 artifact 只有一个真读者能反驳的写主"。

## 1. 分母与谓词（先自证再读数）

| 项 | 值 | 说明 |
|---|---|---|
| 生产文件 | 493 | 口径＝`complexity_freeze.collect_production_files()`（#262 同一分母） |
| 生产 LOC | 250,263 | 同上 |
| AST 节点 | 1,467,158 | `parse_errors=0` |
| 带 BOM 的生产文件 | 1 | `strategies/grid_strategy/_grid_strategy.py`；任何按 `utf-8` 读的生产门禁会整份漏掉它（#306） |
| 命中 | 166 条 / 11 类 | 见下 |
| 日志扫描 | 313,142 行 / 4 个实存 sink | 正例对照 `AUDIT [prelaunch_allow` 命中 18 ⇒ 扫描有效（#245/#297） |
| 历史窗 | 7,800,600 行 / 27 文件 / 覆盖 20261025→20261124 | 「历史 0 正例」只能读作「保留窗内未见」 |
| 审计账本 | 7,738 行 / 今日 16 行 | `rows_unparsed=0` |

谓词共 5 条，每条都有正例 + 反例 + 分母自证（P1/P1′/P2/P3/P4/P5 区块）；
「一条静默返回空的谓词与一条正确的谓词长得一样」，故 P1′（config.yaml 合取谓词）用三类目标
（形参默认值 / 局部赋值 / `with open() as f` 句柄别名）做三向自证：
正例函数 6 个全中、反例误判 0、CWD 相对标记 5 / 绝对标记 1、嵌套内层只归外层。

## 2. 四个权威面的写主清单

### 2.1 磁盘 `config.yaml` —— 5 个独立写主、2 个进程、全部非原子、全部 CWD 相对

| # | 站点 | 落盘调用 | 进程 | 生产可达性 | 今日实盘回执行 |
|---|---|---|---|---|---|
| W1 | `analysis/strategy_optimizer.py:946 persist_config` | `open(config_path,'w')`+`yaml.dump` @1019-1020 | engine | **3 处**：`core/auto_optimization_loop.py:251`、`orchestration/scheduler/_analysis.py:235`、`services/analysis_service.py:54` | 0（字面量历史 0 正例 ⇒ 不可证伪，见 §5.3） |
| W2 | `analysis/strategy_optimizer.py:1053 rollback_config` | `shutil.copy2(src, config_path)` @1088 | engine | 1 处：`dashboard/param_opt_routes.py:327`（`rule_opt = scheduler.optimizer`） | 0（同上） |
| W3 | `core/strategy_manager.py:1339 persist_config_yaml` | `open(path,'w')`+`yaml.dump` @1359-1360 | engine | **0 处**（def 之外仅探针与 tests 引用）⇒ 正门已存在但无人走 | 0（同上） |
| W4 | `dashboard/ops_data_routes.py:330 toggle_strategy` | `open(config_path,'w')`+`yaml.dump` @352-353 | **dashboard** | HTTP 出口（看板策略开关） | 0（同上） |
| W5 | `dashboard/system_routes.py:180 update_config` | `open(config_path,'w')`+`yaml.dump` @230 | **dashboard** | HTTP 出口，仓内零消费者 | 0，但 `Config updated: ` 字面量历史 1,074 条**含歧义**（`core/portfolio_optimizer.py:1633/1640` 同一句）⇒ 只作可达性佐证 |

物理证据通道（不依赖日志 sink，规避 #288/#210 身份缺口）：

- `config.yaml` mtime = **2026-11-22 14:49:19**，git 末次提交 `ca441e4 2026-11-22 14:58:29`（人工/编辑改后提交）
  ⇒ 今天（11-24）**没有任何一次 W1–W5 落盘**。
- `config_versions/` 最新备份 = **2026-10-20 19:19:34**，共 94 个文件 ⇒ W1/W2（备份型写主）自 10-20 起未跑过；
  顺带：30 天清理只在 `persist_config` 内部执行，所以它不跑，备份目录就只增不减。

**危害不是"今天谁写了"，而是形状**：五个写主里

1. W1 把**整棵 `strategies` 子树**（grid/spot_grid/spot_tartingale/trend/scalping/arbitrage）＋`trading.*`
   ＋`currencies.tier{1,2,3}_settings` 用**它 init 时的 `self.config` 快照**全量覆盖（`_round_floats`
   → `_normalize_trading_allocations` → `_validate_tier_constraints` → dump）。
   scheduler 可达 ⇒ 任何在快照之后由 W4/W5/AGI 写入的磁盘值，下一次优化循环落盘即被**静默回退**。
   这与 #251/#252 定性的"自适应层写的是快照字典"是同一病根，只是这次落在**磁盘**。
2. W3 与 W1 写同一个文件、同一棵树，但 W3 是 read-modify-write（只换 `raw["strategies"]`），W1 是全量覆盖 —— 二者语义不同却同名可达。
3. W4/W5 在**另一个进程**里 `open(...,"w")` 直写，不看 engine 是否正在读、不带锁、不 `os.replace`。
4. W5 自带一套与网关**不同**的白名单（`allowed_prefixes = trading.max_drawdown/risk_per_trade/trading_capital_ratio` +
   前缀 `strategies.` / `currencies.` / `dashboard.`），并且**同时**写磁盘 `raw` 与内存 `api.config`——
   内存那一份是看板的 config，不是引擎的 config（#172 同族风险）。

### 2.2 进程内 live config —— 32 个活对象写点，正门只收到 3 条

| 类别 | 命中 | 活对象 | sanctioned（走 `hot_reload_config`） | bypass |
|---|---|---|---|---|
| `strategies_direct_write` | 20 | 10 | 2（`core/strategy_manager.py:1196/1198`） | 8 |
| `strategies_update_call` | 2 | 2 | 1（`:1199`） | 1（`risk/adaptive_controller.py:1108`） |
| `dynamic_allocations_write` | 20 | 20 | **0（无权威所有者）** | 20 |
| `setattr_on_instance` | 37 | 37 | 无门 | 全部 |

排除项都带原因（`unresolved_receiver` 5 / `local_accumulator` 4 / `live_instance_attr` 1），
不是丢弃。`dynamic_allocations` 20 处全在 `risk/_adaptive_*.py` + `analysis/contribution_analyzer.py:202`
+ `risk/adaptive_controller.py` 7 处——这就是 #257「`_dynamic_allocations` 写点仍未入帐」的分子，
本轮把它从"跟进项"变成"有行号的清单"。

`hot_reload_config` 调用点 5 处，其中 **2 处依赖 `trigger_validation` 的默认值 True**
（`analysis/strategy_optimizer.py:910`、`orchestration/scheduler/_decision_loops.py:332`）：
默认值即策略，读代码的人看不到这两次热重载会触发参数验证守卫。另有 2 处显式 `trigger_validation=False`
（`core/strategy_manager.py:1270` 的 `rollback_config`、网关 `rollback()`）——**回滚一律不过守卫**。

**同名不同义**（#282 最难读的一条）：`rollback_config` 有两个实现
- `StrategyManager.rollback_config`（`core/strategy_manager.py:1257`）：只走 `hot_reload_config` ⇒ **改内存、不改磁盘**；
- `StrategyOptimizer.rollback_config`（`analysis/strategy_optimizer.py:1053`）：只 `copy2` 覆盖磁盘 ⇒ **改磁盘、不改内存**，
  且自己打印「Running strategy instances need restart to apply rolled-back config」。

看板的两个回滚出口分别调的是这两个（`dashboard/strategy_manager_routes.py:276` → 内存版；
`dashboard/param_opt_routes.py:327` → 磁盘版）。操作员点同一个词，得到相反的持久性语义。

### 2.3 两份调参账本 —— 互不记账，且都不能证明写主活着

| 账本 | 路径 | 行数 | 关键字段 | 冻结/最新 |
|---|---|---|---|---|
| 调参账本 | `data/adaptive_tuning_ledger.json` | 容器键仅 `['cooldown','ledger']`，50 行 | `written_at`/`retention`/`dropped_rows` = **KEY_ABSENT**；`pid` 全 None；末行 04:44:32 | mtime **08:07:42（早于 boot 08:10:55）** |
| 网关账本 | `data/parameter_write_audit.jsonl` | 1,928 行 | `result`: applied 794 / rejected_cooldown 1031 / failed 103；`param` **100% leverage**；`source` **100% agi_param_adaptation**；`request_id` 全 null | mtime **11-21 19:40:54（冻结 3 天）** |

网关生产写点**恰好 1 个**：`orchestration/scheduler/_agi_orchestrator.py:412 mgr.param_gateway.write(...)`。
但同一函数 `:405` 的 symbol 维度分支 `return self._deploy_symbol_param_adjust(...)` 直接
`self.config.setdefault("currencies",{}).setdefault("symbol_overrides",{})[base][param] = value`
（`:434-438`）——**无白名单、无幂等、无冷却、无审计行**，而 grid 策略按注释是读同一份 live config 即时生效。
即"逐币种调参"这条更常用的路完全在门外。
网关白名单 `DEFAULT_PARAM_WHITELIST` 18 键里**没有 `min_signal_quality`**（正是自适应层最常写的键）
⇒ 即使把调用点接上，该键也会被 `rejected_whitelist` 挡掉。**这是 #259/#307 的机制解释**：
账本冻结不是"没发生写"，而是"门内没有自适应层的键，门外的人不进门"。

`state.json` 心跳 age **14.9 s** < 2×60 s ⇒ 引擎写者活着（P2 判据），而账本 `written_at` 依旧缺失——
说明**事件门控 ≠ 存活信号**（#305）：一个只在写事件时更新的时间戳，其"陈旧"与"写者已死"在磁盘上不可区分；
这与 #265（state-guard 会以字节相同的方式重写 `data/*.json`，故 mtime 不是存活信号）互为反面，两条都要保留。

### 2.4 生命周期审计 —— 链连续 ≠ 只有一个写主

`kernel/strategy_audit.py:37 def __init__(self, log_path: str = "data/strategy_manager/audit.jsonl")`：
路径是 CWD 相对默认参数、**不可注入**（#304 的根因：测试会话与实盘进程写同一文件）。
`load_from_file()`（:132-161）让每个新进程从磁盘末条续上 `_prev_hash` 并把 `_entry_counter = len(entries)`
⇒ `verify()` 返回 `valid=True` **只证连续性，不证写主唯一**。
`get_strategy_audit_logger()`（:167-172）零参单例，生产侧 10 个取用点（`core/_agent_strategy_lifecycle.py` 5 +
`core/strategy_manager.py` 3 + `dashboard/capital_routes.py:402` + `kernel/mini_backtester.py:329`），
行字段集**没有 `pid`**（`['cumulative_pnl','datetime','event_id','event_type','hash_current','hash_prev','hours','reason','recovery_count','strategy','timestamp']`）。

实盘归因（P3，两路同时成立才敢下结论）：今日 16 行里 **10 行命中 fixture 签名**
（00:58/10:01/10:19/12:09/12:38 成对出现），且这 10 行在 6 个实盘 sink（308,713 行）里**配对日志行 = 0 条**
（`log()` 写完必打 `AUDIT [...]` INFO 行，:84-87），而未签名 6 行**逐条有配对**（08:11:11×3、08:12:25、08:12:46×2）
⇒ 结论：**测试会话写入**。历史侧 `duplicate_event_id=148` 行、`哈希链断裂=57` 处（并发追加才会断链）
进一步支持"多写主"而非"单写主重启续链"。

## 3. 危害排序（不是按 LOC，而是按"能否静默改变下一笔下单的输入"）

1. **W1 `persist_config` 全树覆盖**（engine，scheduler 可达）——能把 W4/W5/人工编辑的磁盘值回退掉，且用 init 快照。
2. **`dynamic_allocations` 20 个无主写点**（engine）——直接进仓位分配，无账本、无正门（#257）。
3. **AGI symbol 旁路**（engine）——绕过网关写 live config，逐币种即时生效且零留痕。
4. **W4/W5 跨进程非原子写**（dashboard）——半写风险（Windows 上 `open(...,'w')` 截断后崩 ⇒ 配置文件清空）。
5. **同名 `rollback_config` 二义**（两进程各一个）——运维动作持久性语义相反。
6. **`audit.jsonl` 被测试写**（取证面）——不碰资金，但让"谁暂停了策略"这个问题不可答。

## 4. 目标设计：一个 artifact 只有一个真读者能反驳的写主

### 4.1 原则

- **P-1 权威面唯一**：每个 artifact 指定唯一 writer 类；其余站点改为**申请**（返回受理结果），不再自己 `open()`。
- **P-2 路径注入**：所有 writer 的 `log_path/config_path` 必须可注入且默认值为**权威绝对路径**
  （由 `configs/settings.py::data_dir` 派生），杜绝 CWD 相对量。测试会话注入 tmp 后若仍解析进仓库 `data/` ⇒ `RuntimeError`（沿用 #285 的 `_resolves_into` 口径）。
- **P-3 落盘必过原子门**：`utils/atomic_writer.py::atomic_write_json`（含 WinError 5 有界重试，#89）为唯一出口；
  YAML 侧需要一个等价的 `atomic_write_yaml`，禁止裸 `open(...,'w')` 与 `shutil.copy2` 覆盖在写主内部使用。
- **P-4 写主自证身份**：每条写必须落 `(writer_role, pid, config_fingerprint, git_sha)`，缺任一 ⇒ 该行不得进入判据。
- **P-5 事件门控与存活门控分开落盘**：账本同时写 `last_event_at`（事件驱动）与 `writer_heartbeat_at`（节拍驱动），
  读者据二者差判"没人写"还是"没人活着"（#305/#265 两条一起闭合）。
- **P-6 收口不改变判据结果**：本轮之后的实施批属于写侧行为改动，须与"任何触碰 `services/regime_arbiter.py` 行为的一批同批带上 #287"
  以及 **#288 引擎身份认领已装载**作为前置（未装载则新写主同样无法归因）。

### 4.2 权威面矩阵（目标态）

| artifact | 唯一 writer（目标） | 现写主收编方式 | 真读者 |
|---|---|---|---|
| `config.yaml`（磁盘） | `StrategyManager.persist_config_yaml`（**补接线**：它现在零生产调用者） | W1/W4/W5 改为向它提交**带来源的 diff 申请**；W2（磁盘回滚）改为"恢复快照 → 走同一 writer" | `start.py` 启动装载、`configs/settings.py` |
| live `config` dict（engine 内存） | `StrategyManager.hot_reload_config` | `dynamic_allocations` 20 点收敛到 `risk/dynamic_allocator` 的 setter；AGI symbol 旁路改走网关；`ABTestingFramework._merge_variant_config`、`dashboard` 侧不得再写 engine 内存 | 策略实例、下单路径 |
| live `config` dict（dashboard 内存） | 明确**不拥有**运行时参数权威：W5 只写磁盘 + 发事件，不再写 `api.config` 的 `strategies.` 子树 | 需与 #172 一并处理 | 仅看板渲染 |
| `adaptive_tuning_ledger.json` | 与网关账本合并为**一本**（或强制互相引用 `request_id`） | 补 `written_at`（#251 已交付未装载）＋ `retention`/`dropped_rows`（#263 口径）＋ `pid`（#288） | `/api/adaptive_tuning/audit` |
| `parameter_write_audit.jsonl` | 同上合并；`request_id` 从恒 null 变为必填 | 白名单扩到自适应键（含 `min_signal_quality`）或明确"自适应键不走网关"并另立 writer | 同上 |
| `strategy_manager/audit.jsonl` | `StrategyAuditLogger` 单例 + 可注入路径 | 行内加 `pid`/`writer`；`load_from_file` 续链改为**新 session 段**（保留链连续但不伪装单写主） | `/api/strategy/audit`、`dashboard/capital_routes.py:402` |
| `risk_budget_state.json` | 见 #282 原始条目（双写主 13.4% 暴露） | 本设计的第 2 批 | `risk/global_risk.py` |

### 4.3 分阶段（每阶段独立可回滚，且必须不同批混装）

- **B0 可见性（零行为改动，下一批可做）**：普查探针的 11 类判据固化为 `scripts/ops/` 常驻门禁 +
  每条写主加"落盘即留痕"的 INFO 行（使 P5 的字面量变成可证伪指纹）；给 `config.yaml` 与 `config_versions/`
  的 mtime 做一个只读端点字段。**不改变任何写侧行为。**
  ✅ 门禁部分第 74 轮交付；mtime 只读出口第 75 轮并入 B1 批交付（`GET /api/config/file_status`）。
- **B1 路径与原子性（仍零判定改动）**：五个写主的 CWD 相对默认参数改权威绝对 + 可注入；
  裸 `open(...,'w')`/`copy2` 改原子门。**这一批不收敛写主数量**，只保证不会写出半份配置。
  ✅ **第 75 轮已实施**，见 §9。
- **B2 写主收敛**：W1/W4/W5 改申请制，`dynamic_allocations` 与 AGI symbol 旁路进门。
  ⚠ 本批含真实行为改动（W1 不再全树覆盖 ⇒ 优化结果不再自动落盘），**须运营者签字**，且与 #287/#288 装载批同批评估。
- **B3 账本合一**：两份账本合并/互认，`request_id` 必填，双时间戳（P-5）。

## 5. 判据（每条带分母 + 正例，缺一即视为坏门禁）

### 5.1 谓词类

- 写主普查必须报**分母**（files/lines/ast_nodes/parse_errors）与**排除原因桶**；0 命中必须配 1 条同形正例（#297）。
- 合取谓词必须证**同一目标**，不能只证同一函数体（P1′ 抓到 `start.py::main`：
  字面量在预检 dict、写的是 `data/startup_status.json`）。
- 归因必须用 own-body 遍历（`ast.walk(func)` 会下钻嵌套 def ⇒ `register_routes` 重复计数）。
- 调用点普查必须认 `shutil.copy2` 这类**带包前缀的 callee**（只取末段属性名 ⇒ 谓词静默返回空）。

### 5.2 装载类（B1/B2 实施批用）

| 判据 | 正证 | 反证 |
|---|---|---|
| 路径权威化 | 写主日志行的路径是绝对量且带仓库根 | 仍见 `"config.yaml"` 裸字面量（AST 门禁，含形参默认值） |
| 原子性 | 崩溃注入用例后 `config.yaml` 与改前逐字节相同 | 出现 0 字节或截断文件 |
| 写主收敛 | 同一笔优化的磁盘变更只有 1 个来源标签 | `config_versions/` 新增但账本无对应行 |
| 身份 | 新行带 `pid` 且等于当次 `writer_identity()`（只写当场一致断言，不写环境态断言，#302） | `pid=None`/`unknown` |

### 5.3 今日读数的可证伪性声明（必须随结论一起交付）

- P4/P5 七个 hot_reload/闭环指纹今日 `all_day=0 since_boot=0`，其中 `hot_reload_failed` 与
  五个 `cfgw_*` 字面量**历史 0 正例** ⇒ 它们的"0"**不得读作"未发生"**，须先给该字面量补可证伪正例（B0）。
- 反例对照有效项：`auto_tune_skip` 82（全日）/15（boot 后）、正例对照 `AUDIT [prelaunch_allow` 18/6
  ⇒ 扫描本身有效，问题在字面量而非窗口。
- 看板进程 `dashboard_api.py` 在跑但代码里**没有 `logger.add`** ⇒ W4/W5 的行落哪个 sink 未证，
  其"0"同样只读作"本窗未见"。

## 6. 明确不做

1. 不在本轮动任何写侧代码（含"顺手加个锁"）：B0–B3 分批，每批独立门禁。
2. 不解除暂停、不重锚 `effective_peak`、不注资（#255）、不动 KillSwitch——**均为运营者动作**。
3. 不把"网关白名单扩到 `min_signal_quality`"当免费修复：那是把 #248/#249 判定的不可证伪环路接上电，
   须先有 #251/#252 装载后的逐条回执实证。
4. 不为 W3（零调用者的 `persist_config_yaml`）"补个调用点"了事——它是唯一 read-modify-write 形状，
   适合当权威 writer，但补接线属 B2 行为改动。

## 7. 本轮探针自捕的 8 个 bug（并入 #289 家族，已写进探针 docstring）

1. `ast.walk` 是 BFS ⇒ 外层函数归因需显式 DFS 栈。
2. 接收者未解析即丢弃会低估活对象写点 ⇒ 单列 `unresolved_receiver` 桶并报数。
3. 被调函数默认参数（`trigger_validation=True`）不可当"调用方未指定即不触发"。
4. 嵌套下标去重（`self.config["strategies"]["x"]` 与 `self.config["strategies"]` 是同一目标）。
5. ANSI 前缀使字面量匹配失明 ⇒ `_strip_ansi`。
6. `_call_name` 只返回末段属性名 ⇒ `shutil.copy2` 永不命中，谓词静默空返回。
7. 以 `register_routes` 为祖先重复计数（外层 + 嵌套 handler 各记一次）。
8. 「同函数体」合取 ≠ 「同目标」⇒ `start.py::main` 假写主（**探针给的假写主比漏掉的写主更危险**）。

## 8. 与在册缺陷的对应

| 编号 | 本轮闭合的部分 | 仍未闭合（须后续批） |
|---|---|---|
| #257 | 20 个 `dynamic_allocations` 写点带行号清单、零 sanctioned 所有者 | 任何记账/收敛动作 |
| #259 | 网关生产写点＝1、symbol 旁路绕过网关、白名单无 `min_signal_quality` | 第二写门是否该进门（B2 + 签字） |
| #282 | 四权威面矩阵 + 双时间戳/身份/原子门设计 | B1–B3 全部实施；`risk_budget_state.json` 双写主 |
| #304 | 今日 10/16 行归因为测试会话（内容签名 + 实盘日志无配对，两路成立） | 路径可注入 + 行内身份字段 |
| #305 | `written_at` 是事件门控、与心跳存活不可混读 | 双时间戳落盘 |
| #306 | 1 个 BOM 生产文件被复杂度门禁按 utf-8 读漏（70→74 的成因候选） | 门禁统一 `utf-8-sig` |
| #307 | 网关账本冻结 11-21 19:40:54、100% leverage、`request_id` 恒 null | 账本合一（B3） |
| #308 | 5 个非原子 config.yaml 写主跨 2 进程、全 CWD 相对、W1 全树覆盖 | B1 原子门 + B2 申请制 |

**next（按序）**：B0 可见性批（零行为改动）可即刻做，且能与 r71＋r72 的激活批解耦；
B1 须在激活批之后（#288 身份装载后才能验证新写主归因）；B2/B3 待运营者签字后分批。

## 9. B1 交付记录（第 75 轮）

**范围与 B1 定义逐字一致**：只做「路径权威化 + 原子门」，**写主数量仍是 5 个独立站点**，
未收敛（收敛＝B2，须签字）。判据取自 §5.2「装载类」两条，另加一条本轮普查新抓到的可达性缺陷。

### 9.1 改了哪些文件（生产 8 个 ＋ 门禁 2 个 ＋ 探针 1 个）

| 站点 | 改动 | 净 LOC |
|---|---|---|
| `configs/settings.py` | 新增权威定位 `config_yaml_path()` / `config_versions_dir()`（与 `load_config()` 同一把尺） | +26 |
| `utils/atomic_writer.py` | 新增 `atomic_write_yaml()` / `atomic_copy()`（mkstemp 同目录 → flush+fsync → 有界重试 `os.replace` → finally unlink） | +84 |
| W1 `analysis/strategy_optimizer.py::persist_config` | 默认参数改权威；备份与落盘都走原子门；**备份失败即放弃写** | +47（含 W2） |
| W2 同文件 `rollback_config` | 同上 ＋ 版本名约束在版本目录内（§9.3） |  |
| W3 `core/strategy_manager.py::persist_config_yaml` | 默认参数改权威 + 可注入，裸 `open(w)` 改原子门 | +10 |
| W4 `dashboard/ops_data_routes.py::toggle_strategy` | 同 W3；原子门失败回 500 且明说「内存已改、磁盘未改」 | +6 |
| W5 `dashboard/system_routes.py::update_config` | 同 W3；新增 `GET /api/config/file_status`（B0 第三条款并入本批） | +25 |
| `backtest/backtest_engine.py::run_backtest_cli` | CWD 相对探测失败 ⇒ 静默以空配置跑回测，改权威定位 | +3 |
| `core/config_file_audit.py`（新） | 只读 `config_file_status()`：四态 `ok/missing/empty_versions/stat_error` | +97（口径＝`complexity_baseline.json` 的每文件 LOC，非 `wc -l`） |

门禁：`tests/unit/test_r75_config_writer_b1.py`（15 条，三条轴 + mtime 出口）；
`tests/unit/test_r74_census_predicate_gate_309.py`（37 条，config 项按 §9.4 摘牌）。

### 9.2 改后读数（原件 `docs/ops/_r75_b1_census_after_fix.txt`，rc=0，`.err` 0 字节）

- `[P1:config_yaml_writer] 0`（r73 为 5）⇒ 「config.yaml 字面量 + 裸落盘」同现的函数体已无。
- 路径量普查：`files_scanned=494` 与重锚后的复杂度基线同源；`path_sites=2`（两处都落在登记理由里）、
  `authority_sites=3`、`prose_sites=3`、`offenders=0`。
- 原子门写主闭合集 = 5，逐条为 W1/W2/W3/W4/W5；谓词自证 `夹具 3 / 正例 2/2 / 反例误报 0 / 散文当路径量 []`。
- 崩溃注入正证（4 个落盘站点 × 注入 `yaml.dump` 抛错）：权威 `config.yaml` 与 CWD 陷阱件均逐字节不变、
  无 0 字节文件；反向风险守卫（模块级 autouse 比对仓库真 `config.yaml` 的 sha256+mtime_ns）证明
  本轮 15 条用例一条都没碰实盘配置。

### 9.3 §3 之外新抓到的一条：回滚出口可越目录（本轮编号 #318）

`dashboard/param_opt_routes.py:327` 把 HTTP 请求体里的 `version` 原样交给
`rollback_config`，而后者做 `os.path.join("./config_versions", version_filename)`——
`os.path.join` 遇绝对路径第二参数直接返回它，`..` 同理越目录 ⇒ **「回滚一个配置版本」可以把任意可读文件
覆盖到 `config.yaml`**，下一次重启装载的就是那份文件（整栈起不来）。现由
`_version_inside()`（`name == basename(name)` ＋ realpath 的父目录必须等于版本目录）拦下，
正反例都在门禁里（合法版本可回滚；`../evil.yaml`、绝对路径、反斜杠三种输入被拒且 config 逐字节不变）。

### 9.4 门禁的正式摘牌与重锚（都带理由，不是白名单）

- r74 的 B0 棘轮：`config_yaml_writer` 登记册按探针自己写的预告从「恰好 5」改为「恰好 0」
  （`test_308_config_yaml_writers_deregistered_after_b1`），CWD 相对项改为期望空集
  （`..._no_longer_cwd_relative`）；后继闭合集只在 r75 门禁判一次，两处不重复实现判据（#309）。
- 复杂度基线重锚：493/249,844 → **494/250,142**，超长函数 **101 不变**（新增函数无一越过 150 行线）。
  门禁报的 `[B] 7 个存量文件膨胀` 与 `[C] dashboard/system_routes.py::register_routes 224→249`、
  `dashboard/ops_data_routes.py::register_routes 372→378` 已登记为**拆分债务**（新增编号 #321），
  不因重锚而消失：加长的是路由函数本身，正解是拆 `register_routes`，属另一批零行为改动重构。
- 架构基线重锚：新增两条包边 `analysis→configs`（fan-out 5→6）、`dashboard→utils`（14→15），
  **环数仍为 1**（既有 `core↔dashboard`）。理由是 B1 的定义本身：权威面住在 `configs`、
  原子门住在 `utils`，任何写主所在的包都必须够到这两处；这与 #293 同族，是否合并成单一
  writer 模块由 B2 判（那才是「收敛写主」，须签字）。

### 9.5 行为变化声明（不silent）

1. W1/W2：**备份失败即不写**（原形状是先覆盖再备份，备份只是尽力而为）＝「没有回滚点就不写」。
2. W4/W5：原子门失败 ⇒ HTTP 500，响应体带 `applied_in_memory` 与「磁盘未改、内存已改 ⇒ 需重试或重启」；
   内存改动不回滚（回滚会把并发读到的值再翻一次），改为把分歧如实报出来。
3. 回滚路由：越目录的版本名从「照做」改为「拒绝」。
4. 优先级依据：实盘资金安全 > 稳定性 > 收益 > 功能——本批全部是「不让半份配置进入下一次装载」，
   未动任何判定阈值、未动 KillSwitch、未注资。

### 9.6 仍未闭合（须后续批）

- **写主仍是 5 个、跨 2 进程，无锁、无跨进程串行化**（B2）；本轮只保证每个站点自己写不坏。
- 装载后的写主归因验证仍等运营者下令重启（#288 身份认领尚未装载）。
- 本轮自捕两处：`config_path_census()` 的无参入口首版传空清单 ⇒ 与「已收口」同形（#303 家族，
  已在 `test_b1_census_default_entry_is_not_hollow` 里把「入口形状」钉成判据，并附反证前提）；
  首版路径量谓词把字典键/JSON 键也算成路径量 ⇒ 谓词移进探针按位置分桶，散文单独报数（#309）。
