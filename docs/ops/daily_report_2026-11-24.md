# 运营日报 2026-11-24

## 九十、第 70 轮：市场分析 → 自适应策略**全链路七环只读体检** ＋ 词表接回缩量路径（#267 是唯一有实盘缩量效果的改动）（代码已提交 `ecde5f2`，**尚未激活**，待运营者下令重启）

### 1. 取向：接线而不是加严

本轮的用户指令是「市场分析自适应策略全链路深化」。**深化不等于调参**：第 54 轮已经证明自适应层写的
是一个「实例初始化时快照、重启即回滚」的配置字典，其「闭环」在 6 小时窗到期时以 0 新成交确认成功
（#248/#249），而唯一真正改变过下单量的是 idle-cash `position_boost=2.0`（#250，运营者已下令「选B 禁用放大」）。
所以在动任何阈值之前，先把七条环的**实际通路**算清：哪些信号算完就丢、哪些分支从未到达、哪些判据不可证伪。

| 候选 | 判断 |
|---|---|
| A. 七环只读体检 ＋ 只做「把已算出的信号接回执行路径」和保护性收口 | **采纳**——不可证伪的信号面无法验收任何后续改动 |
| B. 直接调 regime 阈值 / 权重 | 否决——`extreme_volatility` 已 3 天不可证伪（#254/#243），在饱和判据上调参等于蒙眼拧旋钮 |
| C. 把三处死环一次全接上 | 否决——#276/#277 接线会把 regime 引入移动止盈与池分配，属**行为改变**，须单独一轮并逐条签字 |

范围边界（越界项一律不做）：**零新增拦截、零阈值改动、零下发/下单语义改动** ⇒ 零资金动作；
放大路径按 #250 同口径默认关闭（`kelly_allow_regime_amplify=False`）。本轮唯一有实盘缩量效果的改动
是 #267（词表接回 Kelly 乘数），且它的方向是**默认不放大**——不是放宽。

### 2. 七环读数（探针 `scripts/ops/_r70_regime_chain_probe.py`，363 行，纯只读；改前 00:16:11 → `docs/ops/_r70_probe_preboot.txt`，改后 00:52:21 → `docs/ops/_r70_probe_postfix.txt`，两次独立读数闭合项逐项一致）

| 环 | 权威量 | 实测（窗＝r66 boot 2026-11-23 20:07:36 起） | 结论 | 归属 |
|---|---|---|---|---|
| ① 行情采集 | `config.yaml market_regime.watched_symbols` | 仅 **7** 个币；`trade_records` 近期成交含 ZHIPU/AKE/MMT/AZTEC/NES/SNDK/MERL/NIGHT/CHIP/IRYS/HUMA… 无覆盖 ⇒ 落到 `market_regime_engine.py:1293-1308` 的 BTC 全局态（`symbol_specific=False`），再被 `regime_arbiter.py:113-117` 判 `symbol_scope_error`；`is_symbol_data_fresh`（`:1245-1246`）对不在 `_data_collection_ok` 的币**直接 return True** | 未知币＝「新鲜」，使 `per_symbol_staleness_reject`（regime_gate 默认开）对这些币形同虚设；反向证据：**BTC-USDT-SWAP 在 `trade_records` 零行**，即定义全部门控的基准币当前不交易 | #275 |
| ② 六因子 | `market_regime_engine.py:921-946` ＋ config `:2052-2076` | config **没有 `factor_weights` 键**（trend .30 / 波动 .25 / 资金费 .15 / 流动 .15 / 动量 .10 / 情绪 .05 全不参与判定）；`:953` `volatility>0.6` 先 `return` ⇒ 其后 funding_crush / liquidity_crisis / reversal 分支在饱和期不可达；funding_rate 恒 0（`:522` 的 OKX `/public/funding-rate` 不返回 `fundingRate24hAvg` ⇒ `:773` blended=rate，0.6/0.4 平滑是死码）；sentiment≈0（`:864` `volume_24h_prev` **全仓零写主**，`:935-936` 引擎自己也把它当死因子滤掉）；liquidity 饱和 **+0.98** 且在 spread=0.0001 处不连续（`:803`）⇒ LIQUIDITY_CRISIS 需 <−0.5＝**不可达** | 加权合成分只序列化进 `breakdown`，`_resolve_regime` 全程用原始因子值分支 ⇒ 权重是装饰；实盘 **11-23 640/640 行 `extreme_volatility`**、vol_score 0.8545、stuck≈14,135 s ⇒ **单输入分类器** | #273 |
| ③ 两套 regime 引擎 | `services/market_regime_engine.py` ＋ `app/services/adaptive_learning/market_regime_detector.py` | 检测器特征面含 short 桶（`:540-552`），但引擎只喂 1H→medium、4H→long（`:547-557`）；`data/regime_detector/hmm_models.json` 实测**每币 short 的 pi=A=1/7、means 全 0** | 永久未训练的桶仍参与融合 ⇒ 「两套引擎」在 short 尺度上是一套半 | #278 |
| ④ 仲裁融合 | `data/regime_arbiter/conflicts.jsonl` ＋ 调用图普查 494 个生产 `.py` | **334.9 MB / 1,294,810 行**（首条 09-30 13:35:29、末条 11-24 00:53:11）、11-23 **65,526 行**、日均 23,542 行、259 B/行 ≈ 6.1 MB/日；同秒最多 **21 次**同步 append；`symbol=None` **541,328 行＝41.8%**；文件内 `conflict=False` **0 行** ⇒ 磁盘只有分子，**冲突率不可从证据面计算**，唯一分母是进程内 `deque(maxlen=200)`（重启清零）；窗内 **13,565 条冲突里 `resolved≠main` 仅 23 条＝0.2%**；`arbitrate` 跨出口 6、`get_regime` 31＋裸 5、`get_conflict_stats`／`get_arbiter_history` 三形态下均 **0** | 融合面 99.8% 的情况下不改写开仓门控依据——「检测器推翻主引擎」是稀有事件；而它的统计口径**没有任何生产读者** | #270 本轮修 / #272 未修 |
| ⑤ 门控与权重 | 看板只读 GET（带 `DASHBOARD_TOKEN`） | `/api/regime_gate/stats` **200**：`rejected=158`、`by_regime` **100% 落在 `extreme_volatility`**（by_strategy grid 11 / scalping 75 / spot_grid 72）；`/api/perception/stats` 200：extreme_volatility `total=329 passed=171 reject_gate=158`；`/api/learning/market_regime` **503**；`/api/top_level_agi/status` 200 但仲裁字段命中 **0**；`/api/adaptive_tuning/audit` **404** | 门控的 158 次拒绝全部来自同一个饱和维（#254/#243 同族度量）；404 与「r69 已提交未装载」互证 | #254 已闭／r69 待激活 |
| ⑥ 下单与缩量 | `utils/helpers.py` 词表 → `risk/dynamic_allocator.py` AdaptiveKelly → `risk/risk_budget_engine.py` | 引擎侧口径是 `trend_bullish/range_bound/extreme_volatility/…`，Kelly 侧只认 `bullish/bearish/ranging/high_volatility/…` ⇒ `_normalize_regime` 把引擎输入映射成 **`unknown`**，全部落在 unknown 基线；风险预算的全局高波动 −20% 分支**只认旧词 `high_volatility`**，而生产传引擎口径 ⇒ **该分支从未触发**；触发3 连续亏损 `adjustments[name]=max(已有, −0.50)`，只有本项触发时 `max(0,−0.50)=0` 却仍宣称「cut budget 50%」 | 三层缩量里**只有 `position_boost`（#250）真的动过下单量**；词表断裂使 regime→Kelly 成为静默死路，空承诺使账面口径与代码行为不符 | **#267/#268/#280 本轮修** |
| ⑦ 闭环反馈 | `plan.adjustments` 消费方普查 ＋ `data/risk_budget_state.json` 写主枚举 | `adjustments` 写入 `:960`，全仓只被 `to_dict()`（`:182`）与触发文案循环（`:1062`）读取；生产调用方仅 `_decision_loops.py:1187`（喂告警）与 `dashboard/risk_budget_routes.py:167`（回 JSON）；同一文件有**两个模式互斥的全量覆盖写主** | 动态预算块整体是**审计面而非缩量面**；双写主使连亏熔断锁可被静默抹掉 | #281/#282 新登记 |

> ⚠️ 读数须知（本轮自己踩到并已在探针里改掉的两个坑，#279）：
> ① 首版普查谓词只认 `obj.name(` 与 `getattr(obj,"name")`，不认**裸调用** ⇒ `apply_symbol_freshness`
> 被报成「0 消费者」，而它恰有 3 处真实裸调用（`regime_gate.py:159/169/177`）——这是 #245「假干净」的
> **反向形态（假缺席）**，已把裸调用单列一桶并输出命中文件。
> ② 首版窗文件名只按 `2026-11-23` 匹配，漏掉 `main_stderr_20261123.log` 这类**紧凑日期** ⇒ 少扫一整段
> （#238 同族）；修后新增 `D0b 候选/纳入/窗外未扫` 自证行（135 候选 / 10 纳入 / 125 窗外，**窗外≠不存在**）。
> ③ 窗内日志计数一度用 `grep -cE "Risk budget refresh failed|risk_budget_refresh"` = 13，命中的是
> **任务名字符串**而非错误谓词（真谓词 `RiskBudget refresh loop error` = **0**）——与 #279 同源，结论已改。

### 3. 交付形状（生产 `.py` 六文件，净增 **+206 行**；`scripts/`、`tests/`、`docs/` 不在冻结口径内）

| 文件 | 净增 | 内容 |
|---|---|---|
| `utils/helpers.py` | +40 | 单一映射点 `_REGIME_MAP` 补齐引擎口径→Kelly 口径 8 词（`trend_bullish/trend_bearish/range_bound/extreme_volatility/breakout/breakdown/funding_crush/liquidity_crisis`），对已是 Kelly 词的输入做**幂等自映射**；新增 `is_high_volatility_regime()` 双词表判据；`core/adaptive_position_sizer._normalize_regime` 改为委托此函数（**只留一个映射点**，避免又造出第二套词表） |
| `risk/dynamic_allocator.py` | +19 | regime 乘数默认**不得**把 Kelly 抬到 unknown 基线之上（`kelly_allow_regime_amplify=False`）；`get_kelly_summary()` 暴露 `regime_amplify_allowed`，使「放大是否开着」在看板侧可读 |
| `configs/settings.py` | +3 | 显式声明 `kelly_allow_regime_amplify: bool = False`，防未声明键被 `model_dump` 静默丢弃（#158/#197） |
| `risk/risk_budget_engine.py` | +8 | 全局高波动收缩改双词表判据（可达性，#268）；触发3 `max → min`（#280，附「为何是 min」的现场注释） |
| `services/regime_arbiter.py` | +126 | 冲突日志走**权威绝对路径**（不再依赖 cwd，#269）＋ 有界轮转（size/keep）＋ 分母 `arbitrations_total` 随行落盘（#270）＋ 同键重复折叠与边沿触发日志（#271）＋ `_log_safe` loguru 优先、stdlib 兜底 |
| `orchestration/scheduler/_config_builder.py` | +10 | 注入 `data_dir=resolve_data_dir(...)`，并在 boot 期打一行**权威路径指纹**日志（`#269 RegimeArbiter conflict log 权威路径=… rotate_keep=… max_bytes=… repeat_suppress_s=…`）⇒ 重启后可直接从日志证明本轮已装载，不必靠 commit 时刻推断 |

新例 **81** 个：`tests/unit/test_regime_vocabulary_r70.py`（61：词表映射正反例、Kelly 乘数默认不放大、
放大开关的摘要可见性、unknown 基线跟随配置而非硬编码、风险预算全局收缩与逐策略削减可叠加可达性）＋
`tests/unit/test_regime_arbiter_evidence_r70.py`（20：路径权威性、轮转边界、分母随行落盘与跨历史窗存活、
同键折叠、边沿触发、sink 归属、仲裁语义在开关前后逐字节相同）。

### 4. 验证链（改前必红 → 改后全绿 → 门禁 → 备份 → 提交 → 全量回归 → 变异反证）

- **改前红证**：HEAD worktree 上跑新 81 例 ⇒ **51 failed / 30 passed**（`docs/ops/_r70_red_prefix.txt`，3.91s）。
  红分布在词表（映射返回 `unknown`）、放大默认（1.1 > 0.8 基线）、分母（键不存在）、折叠（重复行照写）四类谓词上。
- **改后**：**81 passed**；`py_compile` 全绿、`import dashboard_api` smoke OK。
- **门禁**：complexity **PASS**（449 文件 / LOC **231,476**，基线随本轮重锚；相对上轮 231,270 的 **+206 与六文件净增逐文件对平**；
  **超长函数 70 个与 HEAD 完全同一集合**、零增删零加长，`docs/ops/_r70_cx.txt`）；architecture **PASS**（19 包 **0 环**，
  `risk→{configs,kernel,monitoring,utils}`、`services→{decision,execution,kernel,utils}` 未新增边，`docs/ops/_r70_arch.txt`）；
  `ledger_row_gate.py` **PASS**（全表 **96** 行）。
- **备份**：`backup/pre_regression_r70_20261124_005339` **VERIFY OK**（trading.db 91,996,160 B integrity=ok、
  trade_records 835 / position_history 111,973 / order_attempts 109,864 / **active_orders=0**；
  orders.db 13,392 行 integrity=ok；45 个 json）。
- **提交**：`ecde5f2`（00:55:49，commit-msg-guard PASS）⇒ 回归起点在其之后。
- **全量回归**（BelowNormal，起点 ≈00:56:12、汇总落盘 01:04:20）：
  **`6825 passed, 70 warnings in 487.97s (0:08:07)`** / **0 failed**——背书只取 pytest 汇总行（#137/#146），
  **双路逐字一致**：`docs/ops/_r70_regression.txt` 末行 ＝ 启动器 `docs/ops/_r70_reg_runner.txt` 的
  `SUMMARY:` 行（01:04:22）；`ps_exit=0` 只作过程记录、**不作判据**（#137）。
  上轮 6744 ＋ 本轮 **81** 新例 ＝ **6825，精确对平，无既有用例转红**。
- **#236 自证（带时刻）**：末次 `.py` 保存 **00:52:07** → 备份 **00:53:39** → 基线重锚 **00:54:55** →
  提交 **00:55:49** → 回归起点 **≈00:56:12**；运行窗内只写 `.md`/`.txt`。变异批 8 次跑在回归**结束之后**（01:11:43–01:12:08），
  当场还原，故背书构建未被脏手。
- **谓词非空洞化（变异反证，`docs/ops/_r70_predicate_falsification.txt`）**：每档「变异必须落地」由
  `git diff` 非空自证，跑完立即 `git checkout --` 并逐文件校验还原。

| 变异 | 打掉的谓词 | 结果 |
|---|---|---|
| M1 注释掉 `"trend_bullish": "trending_up"` | 词表映射本身 | **3 failed** / 78 passed |
| M2 `kelly_allow_regime_amplify` 默认 False→True | 「默认不放大」保护方向 | **6 failed** / 75 passed |
| M3 `min(adjustments…, reduction)`→`max(…)` | #280 空承诺 | **1 failed** / 80 passed |
| M4 `self._arbitrations_total += 1`→`+= 0` | 分母进程侧 | **3 failed** / 78 passed |
| M5 `entry["arbitrations_total"]=…`→`pass` | 分母落盘侧 | **1 failed** / 80 passed（`KeyError`＝缺键可测） |
| M6 `self._last_conflict_key = key`→`pass` | 同键折叠抑制面 | **3 failed** / 78 passed |
| M7 摘掉 loguru 分支 `logger.warning(msg)` | sink 归属 | **2 failed** / 79 passed |
| M8 权威 root 改回 `"."` | #269 绝对路径 | **1 failed** / 80 passed |

  八档共 **20 处红**、每档 ≥1，`restored identical: True` ×8，收尾 `git status` 对全部生产 `.py` 为空。
  **M4 与 M5 分开做**是有意的：一次证明计数器在涨、一次证明它落到了磁盘行上——合成一个变异会让
  「进程侧对、落盘侧丢」这种真实故障漏网（#245）。
- **一次误导性绿的教训（记录工具缺陷，不改结论）**：首版驱动把标签当路径传给 `apply "$@"` ⇒
  `FileNotFoundError`、**变异根本没落地**，而 pytest 仍打印 81 passed。第二版加了 `git diff --quiet` 守卫，
  变异未落地即打印 `MUTATION_NOT_APPLIED（判据空洞，读数无效）`。这是 #266「假缺席」的同族：
  **反证工具自己必须能宣布自己没生效**。
- **证据文件自身的编码缺陷（#223 家族）**：`docs/ops/_r70_state_writer_probe.txt` 是 **GBK**——首跑未设
  `PYTHONIOENCODING=utf-8`，采样器末行抛 `UnicodeEncodeError: 'gbk' codec can't encode character '\u21d2'`，
  导致结论行被截断（数据行完整）。读该文件须按 GBK 解码；后续取证一律 `-X utf8`。

### 5. ⚠️ 单独告警：#255 前提改判（资金面），以及**我没有代做的两件事**

交易账户已于 **2026-11-24 00:18:03** 注资至 equity **29.49 USDT**，**≥ 5.00 最小名义** ⇒ 此前多轮
「账户 < 5.00 故恒 0 单」的前提**失效**，队列里所有「零订单所以无法正证」的判据须重述。

但今日仍 **0 笔订单**，因为 `data/risk_status.json` 自 11-23 **20:50:26** 起 `is_paused=true`，
`pause_reason` 为 alert_engine 判 `drawdown_pct=0.9947 > 0.25`——**分母仍是转空前的陈旧 `peak_equity=156.9732`**，
而 `core/equity_monitor.py:315` 已算出的 `effective_peak` **未被该判据采用**。两件事均属运营者动作，本轮未执行：

1. **重锚权益/峰值基线**（否则注资后回撤指标恒钉在 99% 量级，任何保护性判定都建立在过期分母上）；
2. **解除自动暂停**（等价于恢复交易授权，明确不在只读深化范围内）。

其余状态面（窗内只读复核）：引擎 pid **64316** 全程未变、**未重启**；01:04:41 heartbeat age **2.9 s**；
栈 6 PID 全活；**KillSwitch 保持 `enabled=false`**（mtime 仍是 11-23 14:25:37，本轮未触碰、未上膛）；
state-guard 在定向跑时报 `risk_status.json` / `agi_decision_lineage.json` /
`agi_pending_actions.json.history.json` `polluted_not_restored`＝**#123 既有误报家族**，非测试污染。
本轮改动不产生资金动作，故**不声称实盘正证**，只报实测。

### 6. 新登记（只读实测，未改码）

- **#281 `plan.adjustments` 全仓无回写消费方 ⇒ 动态预算块整体是「审计面」不是缩量面**：
  写入点 `risk_budget_engine.py:960`，读取只有 `to_dict()`（`:182`）与触发文案循环（`:1062`）；
  生产调用方仅 `_decision_loops.py:1187`（喂告警文本）与 `dashboard/risk_budget_routes.py:167`（回 JSON）。
  后果：本轮 #268/#280 修的是**一段本来就无人执行的代码的正确性**——交付的是「口径不再撒谎、分支可达」，
  **实盘缩量效果为 0**；全链路七环里**只有 #267（词表接回 Kelly）有真实下单量影响面**，而它的默认方向是关闭放大。
  这条必须写清楚，否则「修了风险预算」会被下一轮误读成「风险预算在工作」。
  修法需设计（接线 = 行为改变，须单独一轮）：把 `plan.adjustments` 映射进 `_risk_budget` 权威设值口，
  并按 #251 口径逐条回执。
- **#282 同一文件 `data/risk_budget_state.json` 有两个模式互斥的全量覆盖写主**（本轮**实盘抓到覆盖现场**）：
  写主 A＝实盘现用的 `risk/_adaptive_risk_budget.py:347 _persist_risk_budget_state`（含 `streak_lock_active`，
  实测节拍约 60–70 s：`last_update` 01:01:42→01:02:50→01:03:55→01:04:59→01:06:02→01:07:05）；
  写主 B＝`risk/risk_budget_engine.py:1585 _save_state`（含 `snapshots/lever_age_caps/symbol_concentration/budget_drift`，
  由 `compute_risk_budget_plan:547` 每次触发，`_risk_budget_refresh_loop`（`_decision_loops.py:1099`，
  `_scheduler.py:291` **已注册**）以 **300 s** 节拍跑到）。
  10 s × 300 s 只读采样（`docs/ops/_r70_state_writer_probe.txt`，GBK）实测**归属翻转 2 次**：

  ```
  01:02:22–01:03:02  owner=ADAPTIVE  snapshots=0
  01:03:12–01:03:52  owner=ENGINE    snapshots=57      <== 引擎覆盖（≈44 s）
  01:04:02–…         owner=ADAPTIVE  snapshots=0       <== 自适应回盖
  ```

  即该文件约 **15%** 的时间**不属于它的真读者**。两条危害：
  ① **反向危害（资金相关）**：若重启落在引擎覆盖的 44 s 窗口内，`_restore_risk_budget_state` 的
  `state.get("streak_lock_active", False)`（`:371`）在**解析成功但字段缺失**下取 `False` ⇒
  未满足恢复条件的连亏熔断锁被**跨重启隐式解除**——与该函数 docstring 自己的承诺（「重启不能隐式解除」）相反；
  注意这**不走** `:400` 的 fail-closed 分支（那条只在解析异常时生效），是 #263「缺字段折叠成 0」的同一形状。
  ② **正向危害（静默失忆）**：28/28 次 boot 记 `Loaded 0 risk budget snapshots` ⇒ 引擎侧快照/VaR/漂移/
  杠杆帽**从未恢复**，其 `_load_state` 也只恢复 snapshots/lever caps 而**不恢复 budget_amount**。
  修法方向（须设计轮，不在本轮做）：两个写主分文件（`risk_budget_state.json` vs `adaptive_risk_state.json`）
  或改 merge-on-write，并把「字段缺失」从 `False` 改成显式 `unknown` ⇒ fail-closed 恢复。
- **#283 冲突双 sink 计数差 41%（原「两倍开销」判定已撤回）**：同口径下 11-23 当日 `conflicts.jsonl` **65,526 行** vs 窗内
  `[RegimeArbiter] conflict` WARNING **38,723 条**（扫 397,275 行，含轮转 zip）⇒ 探针首版「每次冲突付两倍开销」
  **未证实**，已降级为待归因项（四种候选解释逐一证伪，见任务描述）。**本轮结论以「差值未归因」为准**，
  不引用「两倍开销」。
- **#284 本轮新增的保护性开关自身没有可见出口**（自我发现，形状＝#258）：
  `kelly_allow_regime_amplify` 的读数只在 `AdaptiveKelly.get_kelly_summary()["regime_amplify_allowed"]`
  （`risk/dynamic_allocator.py:2108`），其唯一生产调用方是 `core/adaptive_position_sizer.py:534` 的
  `get_config_summary()`，而该函数经普查**生产零消费者**（全仓 3 处命中＝1 def ＋ 2 test）。
  即：**本轮把放大关对了，但「关着」这件事运营者在任何面板上都读不到**，只能靠日志/进程内/单测证明——
  这正是第 69 轮 #258 的同一个病。修法＝给 `get_config_summary()` 或该单键挂一个只读看板出口（一行路由 ＋ 一例），
  与 #272（仲裁统计零消费者）同批做最省重启。

### 7. 刻意不做（全部登记，回归已按 `ecde5f2` 起跑，改 `.py` 会让这份背书作废 ⇒ #236）

#272（给仲裁统计接消费方）、**#284（给本轮新增的放大开关接出口）**、#273（六因子权重装饰化 + `volatility>0.6` 短路）、#275（未知币 fail-open——
改 fail-closed 会**直接挡住现有成交币的开仓**，须运营者签字）、#276/#277/#278（三处死环接线＝行为改变）、
#262/#263/#264（工具与门禁一行级修正，与 #222 同批最省重启）、**#281/#282/#283 的写侧协调设计**、
权益基线重锚与解除暂停（运营者动作）。

### 8. 激活与证伪口径（重启后必做，须运营者下令）

`ecde5f2`（r70）晚于 `a273eea`（r69）晚于 `b9e87b6`（r68）晚于 `21d10fe`（r67），四者都晚于进程装载的
`bcea91e`（11-23 20:07:36 boot）⇒ **r67/r68/r69/r70 全部已提交、未装载、未生效**；**一次重启同时激活四轮**。
重启后一次性跑（`PYTHONIOENCODING=utf-8` / `-X utf8`）：

```
./.venv/Scripts/python.exe -X utf8 scripts/ops/_r70_regime_chain_probe.py
./.venv/Scripts/python.exe -X utf8 scripts/ops/_r67_tuning_ledger_probe.py --cut=<新 boot 时刻>
./.venv/Scripts/python.exe -X utf8 scripts/ops/_r68_dispatch_probe.py  --cut=<新 boot 时刻>
curl -H "Authorization: Bearer $DASH_TOKEN" http://127.0.0.1:8080/api/adaptive_tuning/audit
```

本轮 7 条判据（任一不成立即视为未生效或仍有缺口）：

1. boot 日志出现 `#269 RegimeArbiter conflict log 权威路径=` 且为**绝对量**、`repeat_suppress_s>0`；
   从非仓库根 cwd 启动时**不再另建**一份 `./data/regime_arbiter/conflicts.jsonl`（#242/#264 同族的正证）；
   首次写入即触发有界轮转（默认 `max_bytes=20 MB`、`keep=3`）⇒ 出现 `conflicts.jsonl.1`。
   ⚠️ **取证口径必须提前改**：现有 **334.9 MB / 1,294,810 行**历史会被整体 `os.replace` 成 `.1`，
   新 `conflicts.jsonl` 从近零开始——**这不是「日志消失」**，而是本轮交付的轮转生效；
   `_r70_regime_chain_probe.py` 的 A 组只读 `conflicts.jsonl`，重启后 A1 必然变小，须按 `.1..3` 并扫再报日均。
2. 新冲突行带 `arbitrations_total` **与** `conflicts_total` 两个键 ⇒ 磁盘上第一次出现分母，
   「冲突率」＝两者之比可直接算。**注意落盘形状未变**：非冲突仲裁**只进分母、不写行**
   （文件内 `conflict=False` 行数重启后仍应为 **0**）——若下一轮把它当「未修复」即误判。
3. `symbol=None` 占比从 **41.8%** 显著下降（本轮已把 symbol 归属写进证据行；不降＝#269 之外的路径仍在写）；
4. 窗内 `[RegimeArbiter] conflict` WARNING 条数从 **3.8 万量级跌到边沿数量级**（每键每窗一条），
   而 `conflicts.jsonl` 行数不因折叠而丢失计数——`suppressed_repeats` 须把差额显式带下去（#232/#226 同口径）；
5. **重启时刻的 `risk_budget_state.json` 归属**须落在 ADAPTIVE 侧（`streak_lock_active` 在场），
   否则 #282 的隐式解除已实际发生：若发生，`data/risk_budget_state.json` 与 boot 前备份 diff 即为证据；
6. Kelly 侧：重启后须**进程内**读 `AdaptivePositionSizer.get_config_summary()["kelly"]`
   （或按用例指纹），确认 `regime_amplify_allowed=false` 且 `trend_bullish` 不再映射成 `unknown`——
   ⚠️ **本字段当前没有 HTTP 出口**：`get_kelly_summary()` 的生产调用方只有
   `core/adaptive_position_sizer.py:534` 一处，而 `get_config_summary()` 本身经普查**生产零消费者**
   （1 个 def ＋ 2 处 test 命中）⇒ 本轮把放大默认关掉，但「是否关掉」运营者在看板上读不到，
   形状与 #258 完全相同，已登记 **#284**。#267 的实盘效果在此体现为「不放大」，不是「更小」。
7. `GET /api/adaptive_tuning/audit` **离开 404**（→ 200，无 token 401、POST 405），
   且 `ledger.written_at` 非 null、`threshold_adaptation.status` 离开 `writer_not_loaded`——同时把 r67/r68 的
   旧判据（#251 闭合率、#252 runtime 覆盖率）一并跑完，避免为每轮各要一次重启。

### 9. 下一轮

工具与门禁批 **#222/#223/#236/#146 ＋ #262/#263/#264**（同一族：门禁视野与自证能力，改完后续每一轮的
验收成本都下降），随后 **#272 ＋ #284 可见性批**（同一族：算了没人读，一次重启把仲裁统计与本轮开关状态
一起接出口），再是 **#257/#259 写点审计**与 **#282 双写主协调设计**（本轮已给出实盘覆盖现场，
是最便宜的一次输入），以及 #283 双 sink 归因。
**运营者待决项**（累积，未消化）：① **重启授权**（一次激活 r67–r70 四轮，注资后账户已具备下单条件）；
② **权益/峰值基线重锚与解除自动暂停**；③ #275 未知币 fail-closed 签字；④ 告警送达凭据（#148/#241）；
⑤ 回执账本瘦身（#139）；⑥ 决策 ③⑤⑦（历史遗留）；⑦ 队列收益验证前提按注资后口径重述（#255 改判）。


---

## 九十一、第 70 轮·激活批：运营者下令重启，r67/r68/r69/r70 **四轮同批装载**＋§九十·8 七条判据逐条实测（4 条正证 / 1 条承诺未兑现 #287 / 2 条判据结构上不可达 #289·#290，另新登 #288 引擎身份空转）

### 1. 执行链（每步 rc=0；资金面动作＝0）

| 步 | 时刻 | 结果 |
|---|---|---|
| 动单前只读前提复核 | 08:03–08:08 | 交易所 0 持仓、0 挂单/算法单、本地 `active_orders=0` ⇒ 停栈不会留下悬单；`kill_switch_state.json` 保持 `enabled=false`（mtime 11-23 14:25:37，**未触碰**） |
| `scripts/ops/backup_state.py --label pre_restart_r70` | 08:08:41 | **VERIFY OK**（trading.db integrity=ok、orders.db integrity=ok、45 json） |
| 停栈前重取 `kernel.process_scope.stack_pids_to_kill(os.getpid(), cwd)` | 08:10:4x | 只杀本栈 PID，不含探针与桩外进程（#102/#203 口径） |
| `stop.py` | 08:10:44 | 停栈成功（`</dev/null` 喂掉收尾 `input()`，#216） |
| `scripts/ops/rotate_contaminated_ledgers.py` | 08:10:44 | `data/archive/ledger_pre_rotate_20261124_081044`，**rotated=2**（`risk_events.jsonl`、`notification_log.jsonl`＝#147/#148 测试伪造存量） |
| `start.py` | 08:10:55–08:10:59 | `Git 提交: 2d68263`（**装载指纹**）、`启动完成! 总耗时: 14秒` |

boot 后 12 分钟实测：引擎 pid **65972**、heartbeat age **8.8 s**、uptime 691 s、threads **23**、`status=running`；`GET /api/health` **200** 且 `restart_count=0`；本仓 python 进程 4 个存活（含 venv 桩 PID 对，#184）。
启动关键行：`startup sync: local=0 exchange=0 aligned=0 inserted=0 dirty=0 ok=True`、`trading gate OPENED`、`OrderPatrolService started`、`豁免表已加载: 7 条生效`、`Startup drawdown 80.87% >= tier2 15.00% (peak=156.97, current=30.03). Effective peak reset to current equity`、`Loaded 0 risk budget snapshots`（**第 29 次**＝#282 正向危害照旧）。

### 2. 七条判据逐条结果（窗＝boot 08:10:55 → 08:22:39，705 s；取证一律 `-X utf8`）

| # | 判据（§九十·8 原文口径） | 实测 | 结论 |
|---|---|---|---|
| 1 | boot 日志出现 `#269 … 权威路径=` 且为绝对量、`repeat_suppress_s>0`；非根 cwd 不再另建；首写触发轮转 ⇒ 出现 `.1` | `_config_builder:1118` 打行 **`权威路径=E:\新建文件夹\okx_quant_trading\data\regime_arbiter\conflicts.jsonl rotate_keep=3 max_bytes=20971520 repeat_suppress_s=60.0`**；窗内 **286/286** 行 `conflict_log` 字段为同一绝对量；`.1` 存在＝**335,098,554 B**（11-23 全量历史）、现文件 6.8 MB | **成立**（但 `.1` 的成因须按 #285 读：那次轮转是 01:03 的 **pytest 进程**做的，不是本次 boot） |
| 2 | 新行同时带 `arbitrations_total` 与 `conflicts_total`；`conflict=False` 仍应为 0 | **286/286 行两键齐备**；末行 `arbitrations_total=1005`、`conflicts_total=711` ⇒ 磁盘上第一次能算冲突率 **0.707**；且 `emitted(286) + suppressed(425) = 711 = conflicts_total` **逐字对平**（分母与折叠计数互相校验）；`conflict=False` 行数 **0**（落盘形状刻意未变，不是未修） | **成立** |
| 3 | `symbol=None` 占比从 41.8% 显著下降 | 窗内 **65/286＝22.7%**（全文件口径 11,412/25,582＝44.6% 仍被 01:03–08:10 的 r66 存量抬高） | **成立**（用窗口径，别用全历史口径） |
| 4 | 窗内 `[RegimeArbiter] conflict` WARNING 从 3.8 万量级跌到**边沿数量级**（每键每窗一条），且 `suppressed_repeats` 把差额显式带下去 | **未兑现**：`trading_2026-11-24.log` 窗内 **286 条＝35,072/日**（pre-r70 65,526/日的 52%），与 emitted 行数 **1:1**；机理＝`services/regime_arbiter.py:411-424` 的 `_last_conflict_key` 是**单槽**，而一轮仲裁同时产生 4 个冲突键（`BTC\|extreme_volatility→reversal`、`SUI\|reversal→ranging`、`ARB\|range_bound→trending_down`、`None\|…`），每个键与上一槽都不等 ⇒ 60 s 窗几乎不命中，实测每 **~10.5 s** 一轮照写 4 行。折叠只折「同槽连续重复」，但 `suppressed=425` 已显式落盘（差额不丢） | **不成立 ⇒ 新登 #287**（每键独立窗 `Dict[key, ts]`，并补多键轮询反证用例） |
| 5 | 重启时刻 `risk_budget_state.json` 归属须落在 ADAPTIVE（`streak_lock_active` 在场） | boot 前最后一次归属采样 08:09:05＝ADAPTIVE；boot 后现值 `owner=ADAPTIVE`、`streak_lock_active=False`、`snapshots=<ABSENT>`、`last_update 08:22:01` ⇒ **本次没有触发隐式解除**（连亏锁本就 False，无实害）。但 57 次采样仍有 **9 次 ENGINE**（≈15% 时间该文件不属于它的真读者） | **本 boot 无恙；#282 暴露面原样存在** |
| 6 | 进程内确认 `regime_amplify_allowed=false` 且 `trend_bullish` 不再映射成 `unknown` | 装载双证＝boot 指纹（2d68263 含 ecde5f2）＋ `config.yaml` **无 `kelly_allow_regime_amplify` 键** ⇒ `dynamic_allocator.py:1841` 的 `config.get(..., False)` 取 **False**；词表正例由 `tests/unit/test_regime_vocabulary_r70.py`（61 例，随 6825 背书跑绿）锁住。**运营者侧读不到**：`get_kelly_summary()` 唯一生产调用方是 `adaptive_position_sizer.py:534`，而 `get_config_summary()` 生产零消费者，看板无 HTTP 出口 | **代码面成立、可见性不成立 ⇒ #284 原样保留** |
| 7 | `GET /api/adaptive_tuning/audit` 离开 404、`ledger.written_at` 非 null、`threshold_adaptation.status` 离开 `writer_not_loaded`；并同批跑完 r67/r68 旧判据 | 无 token **401** / 带 token **200** / POST **405**（r69 装载正证）；`threshold_adaptation.status=evaluated`（离开 `writer_not_loaded`＝r68 装载正证）；**`written_at=null`**；`evidence_paths` 仍是相对量 `data\adaptive_tuning_ledger.json`（**#264 未闭**） | **部分成立**，缺口见第 3 节 |

### 3. 判据 7 缺口的性质：`written_at=null` 不是「没装载」，而是**判据不可达**

账本只在阈值**写入**时落行。boot 后 705 s 内阈值评估 **69/69 全被放松拒绝门挡掉**（`signal_threshold_adaptation_stats = {evaluated:69, allowed:0, blocked:69, by_reason:{non_relaxable_rejections_dominant:69}, pid:65972, first_evaluated_at:08:11:09}`），`data/adaptive_tuning_ledger.json` mtime **08:07:42（早于 boot）**、末行 ts 04:44:32、文件内**根本没有** `written_at` / `retention` / `dropped_rows` 键（r67 探针 A2 印「旧格式无」）、r68 探针 D1「账本 50 行带 runtime 回执 **0 行**」。⇒ 只要拦得死，新 writer 的落盘指纹就永远不出现：**门越正确，装载越证不了**。已登记 **#290**（改 boot 期权威指纹行，或让端点把 null 拆成 `writer_not_loaded` 与 `loaded_but_no_writes`）。

反过来，r68 那条最难的正证本轮**首次成立**：`capital_utilization_state.json.signal_threshold_adaptation` **len=6 非空且带 pid=65972**——此前 28/28 次 boot 恒空是结构性缺陷（30 s 字典重建早于决策点），本轮不再是空字典。r67 侧仍只有存量证据（`_r67_tuning_ledger_probe.py` B1 闭合率 **66.0%**、47 处可判连接 16 处断裂，全部来自改前存量行）。

### 4. 取证口径的两处新坑（不改结论，只改读法；登记 **#289**）

1. **sink 迁移**：r70 把 arbiter 日志改成 loguru 优先后，`logs/main_stderr_20261124.log` 窗内命中 **0** 条（旧文件 36.1 MB 属 r66），窗内 286 条全在 `logs/trading_2026-11-24.log`。**只 grep stderr 会读成「冲突告警彻底消失」**＝#245/#266 假缺席同族；判据 4 的测量对象必须换成 app log。顺带给 #283 提供新读法：改前 jsonl 65,526 行 vs stderr 38,723 条＝0.59 条/行（stderr 侧确实丢事件），改后 app log 与 emitted **严格 1:1**，剩余差值全部由 `suppressed_repeats` 解释得干净（286+425=711）。
2. **探针自己的窗与判读已过期**：`_r70_regime_chain_probe.py` B2 仍断言「仲裁总次数在磁盘上不存在 ⇒ 冲突率不可算」，与实测 286/286 行带双分母**直接相反**；D 组按**日期**选文件、不按 boot 时刻切，`arbiter_conflict_warning=65,184` 横跨 r66/r70 两个装载体；`_r67_tuning_ledger_probe.py` C 组窗只含 11-22/11-23 ⇒「改前=53 改后=0」是**窗不覆盖**，不是无事件（C6 自己也标了「不可证伪」）。切窗请用环境变量 `R70_BOOT_AT=2026-11-24 08:10:55`（不是 `--cut`，且标题文案仍印「r66 boot」易误读）。

### 5. 新登记（#287–#290）与既有项状态变更

- **#287 同键折叠单槽** ⇒ #271 承诺未兑现（数据见判据 4）。修法一行级：`_last_conflict_at` 改 `Dict[key, float]`；危害面＝写放大与取证噪声，**不动资金**。
- **#288 引擎进程身份从未认领**：boot 后 `logs/error_2026-11-24.log` 窗内 **11/11 行**仍是 `unknown | pid=0`（`kernel.manual_override_liveness`、`orchestration.scheduler._override_liveness`、`monitoring.alert_manager`、`execution.order_synchronizer` 四个模块）。#256 只加了入口判据，挡住 `dashboard_api.py:91` 的 import 期白送（旧病：引擎 2,933 行被标 `dashboard`），而 `main.py` 里 grep 不到 `claim_process_identity` / `configure_process_identity` ⇒ 落 `unified_layer.py:94-95` 的 `unknown/0` 缺省。后果＝#210 的取证面在主进程仍为空，**#283 与 #282 的按写主归因被这条路挡住**。
- **#289 探针窗与判读过期**（见第 4 节三条）。
- **#290 `written_at` 指纹结构不可达**（见第 3 节）。
- 状态变更：**#267 / #268 / #269 / #270 / #280 由「已修待激活」改为「已激活」**（#271 例外＝已激活但效果不足，转 #287）；**#285** 新增证据＝`.1` 的 mtime 01:03:07 与 10 行 r70 schema 突发，测试隔离批须一并处理；**#286** 由「待办」转「实测」：drawdown 自动暂停**不跨重启保持**，本 boot 把它顺带解除了。

### 6. 资金面（只读复核，本轮我未执行任何资金动作）

注资后账户 equity ≈ 30.03 USDT；`risk_status.json` **`is_paused=false`**、`current_drawdown ≈ -1.3e-06`（`effective_peak` 已按 tier2 规则重置为当前权益，历史峰值 `peak_equity=156.9732` 保留供审计）⇒ **运营者待决项②（重锚基线＋解除暂停）随本次重启自动落地**，但它是重启的副作用而非我的处置动作；**#286** 记下其语义（不跨重启保持，且重置后回撤维不再能触发暂停＝判据可见性变弱）。
`active_orders=0`、今日成交 **0 笔**、交易所 0 持仓；**KillSwitch 保持 `enabled=false`、mtime 11-23 14:25:37，我未触碰、未上膛**；未注资、未做任何安全削弱类改动。
今日仍 0 单的口径已按注资后重述（#255 改判）：不再是「小于 5.00 名义」，而是门控与信号侧尚未产出可下单候选——窗内 `/api/regime_gate/stats` `rejected=0`、`/api/perception/stats` `total=3 passed=3 reject_gate=0`（boot 后计数器从零起，只有 5–12 分钟量级），即**门控尚未拒单**，与 r66 的 `rejected=158` 不可直接比。
其余窗内事件：08:13:10 `#129 正解A` 依交易所确认连续 2 次无持仓，**放开 7 个豁免 symbol 的自动风险处置保护**（登记未删，重新出现持仓即恢复）＝豁免时效按持仓身份判定首次实盘运行；08:16:27 `Alert [agi_alert_action] 动作起效率偏低 0%（0/300）` ＋ `[alert-delivery] CRITICAL 告警无投递通道（provider 未配置）`＝#148 诚实回执在位，**告警凭据仍待运营者**；08:17:38 `#169 Reconciliation: failed to fetch exchange positions: TimeoutError`（异常带完整类型消息，#63/#157 家族该站点已收口）；`error_2026-11-24.log` 窗内 11 行、无新增异常族。

### 7. 下一轮（按用户下令的顺序，不另起岔）

工具与门禁批 **#222/#223/#236/#146 ＋ #262/#263/#264**，本轮实证使同批新增三项：**#288**（引擎身份认领，一行 `claim_process_identity` 加在 `main.py` 入口 ＋ 窗内 `unknown` 占比反证用例）、**#289**（三探针窗与判读修正）、**#285**（回归与测试不得触碰实盘 `conflicts.jsonl` 的隔离）；随后 **#272 ＋ #284 可见性批**（＋ **#290** 的 boot 指纹出口同批做）；再 **#257/#259 写点审计 ＋ #282 双写主协调设计**；**#283 归因**判据已具备（见第 4 节 sink 侧新读法）。**#287** 属仲裁器一行级修复，建议与可见性批同文件同批做，最省重启。
**运营者待决项**：①~~重启授权~~（已执行）、②~~权益/峰值重锚与解除暂停~~（随 boot 落地，语义问题转 #286）；仍开放＝③ #275 未知币 fail-closed 签字；④ 告警送达凭据（#148/#241）；⑤ 回执账本瘦身（#139）；⑥ 历史决策 ③⑤⑦；⑦ 队列收益验证按注资后口径重述（#255 改判，本轮已给出「0 单不等于门控拒绝」的新读法）。

## 九十二、第 70 轮·观察窗收口批（boot 08:10:55 → 08:52:17，窗 ≈42 min）：七条判据复测全部收敛，并**更正本轮自己两处读数**（#283 缺口不存在、#282 假干净），另发现生产侧 verdict 正在把「已装载」读成「未装载」

只读，零资金动作，零 `.py` 生产改动 ⇒ `ecde5f2` 的 6825 份背书仍有效（仅新增两个未跟踪 ops 探针）。
证据＝`docs/ops/_r70_observation_close.txt`（pass1）、`_r70_observation_close_pass2.txt`（pass2）、
`_r70_observation_close_addendum.txt`（端点复核与更正口径）。

### 1. 栈与观察窗基础读数（全部通过）

心跳 pid=**65972** age 9.7 s uptime 1,962.9 s threads 23 status=running；`/api/health` `restart_count=0`；
watchdog 窗内 6 行全是 08:10:56 的计划内拉起 ⇒ **无计划外重启**。进程树 6 个 PID 全部 boot 后创建，
成对关系＝watchdog 桩 38624→64632、引擎桩 70016→真引擎 **65972**、看板桩 53704→真看板 66632
（即 #184 既有词汇「桩 PID vs 真 PID」，不是双引擎；审计端点里 `pid=66632` 与 `ta.stats.pid=65972` 的差就是这一对）。

### 2. **#283 更正**：所谓「41% 计数缺口」不存在，原判「每次冲突付两次开销」恢复为**成立**

pass1 里我把 11-23 的 stderr arbiter 行数记为 38,723（→ 与 jsonl 65,526 差 41%），并据此**撤回**了 r70 前的双开销判定。
本轮用四个谓词并排同文件复测（`main_stderr_20261123.log`，175,153 行 / 34.4 MB）：
V1 任意 `RegimeArbiter`=**64,887**、V2 `[RegimeArbiter] conflict`=**64,873**、V3「`| WARNING |` loguru 格式」=**0**、
V4「行首日期 + V2」=**0**。命中行原文是裸 print、**行首根本没有时间戳**：

```
[RegimeArbiter] conflict symbol=None main=unknown detector=reversal strategy=detector_reversal_override resolved=reversal
```

⇒ 两件事同时成立：① **同口径比值 = 65,526 / 64,873 = 1.010**，即 pre-r70 每次冲突确实付两趟写盘
（jsonl 行 + stderr 行），≈131,052 行/日；② 该 sink 无时间戳 ⇒ 按日/按 boot 切窗在 stderr 上**结构性不可计算**，
38,723 是对仍在增长的整文件做的一次部分读取，属 #245/#279 家族的错误谓词而不是真实缺口。
§九十·6 与 §九十一·4 的「缺口/撤回」措辞以此节为准更正。
r70 后的真实收益＝stderr 归零、app log 与 emitted 严格 1:1（窗内 829=829）⇒ 写盘量 73,166 行/日（−44%）；
**#287**（每键独立窗）修好后按 emitted ≈5.8k 行/日计，可再降约 6×。

### 3. **#282 复测**：暴露面 13.4% 不变，且 fail-open 形态第一次拿到逐样本证据

pass1 的 20×3 s=60 s 采样给出 0/20 ENGINE，我据此差点写下「暴露面似已下降」——那是**假干净**：
引擎的 `risk_budget_state.json` 全量覆盖周期是 300 s，短窗必然漏采。pass2 改采 336 s：
**112 样本 = ADAPTIVE 97 / ENGINE 15 ⇒ 13.4%**（pre-r70 9/57 ≈15%，不变），mtime 变更 7 次。
逐样本字段：`{'ADAPTIVE:False': 97, 'ENGINE:<ABSENT>': 15}` ⇒ **15/15 的 ENGINE 快照都不带 `streak_lock_active` 键**，
即「重启/读取落在 ENGINE 快照上 ⇒ `state.get('streak_lock_active', False)` 读到默认 False ⇒ 连亏熔断锁被静默解除」
这条危害路径不是推断，而是当前磁盘形状的直接结果。#282 反向危害仍未闭合（`Loaded 0 risk budget snapshots` 第 29 次）。

### 4. **生产侧假缺席**：审计端点的 verdict 现在会把「已装载」判成「没生效」⇒ #290 实证升级

`GET /api/adaptive_tuning/audit`（带 token 200）窗内原文：

- `threshold_adaptation.stats = {evaluated:459, allowed:0, blocked:459,
  by_reason:{non_relaxable_rejections_dominant:459}, pid:65972,
  first_evaluated_at:08:11:09.778, last_evaluated_at:08:53:41.865}`、`status=evaluated`、`snapshot_nonempty=True`
  ＝ r68 writer 装载的**正证**（42 min 内 459 次评估，boot 后 14 s 即开跑）；
- `ledger = {rows:50, clean:50, chain_gap_rows:0, mtime:08:07:42（**早于 boot**）, age:2,782 s,
  written_at:None, runtime:{coverage_pct:0.0, with_receipt:0, without_receipt:50}}`；
- `verdict.gaps`（生产原文两条）：「账本缺少 written_at 字段 ⇒ 落盘方早于 #251（**改的码还没生效**）」、
  「#252 runtime 回执覆盖率 0.0%（0/50 行）⇒ **#252 未激活**」。

两条 gap 的因果在此处是反的：r67/r68 都已装载，账本之所以没有 `written_at`、回执覆盖率之所以是 0，
是因为 **boot 后 459 次评估全被「放松拒绝」门挡住、一次阈值写都没发生**（mtime 停在 08:07:42 就是证据）。
⇒ 运营者只读 verdict 会得出与 §九十一·2 判据 7 相反的装载结论。#290 因此从「判据不可达」升级为
「**出口会输出反向结论**」：可见性批必须把「无写事件」与「writer 未装载」拆成两个可读值（boot 指纹 + 写事件计数），
并把 `evidence_paths=None`（#264）同批改述。`in_process.available=false`（看板进程无 scheduler）说明这条出口天然只能靠磁盘，
不能靠进程内计数器兜底。

### 5. 判据 4/6 复测（#271/#287、#284/#267）与门控读数改述

- **#271/#287**：窗内 emitted **829**（0.42/s ⇒ 36,583/日，pre-r70 65,526 的 56%）、suppressed **1,550**；
  `829+1,550=2,379` vs `Δconflicts_total=2,378` ＝ ±1 边界闭合（首行自身已计入其基线）；
  冲突率首次可在窗口径上算＝2,378/3,240=**0.734**（累计口径 0.733）；`symbol=None` **24.7%**（pre-r70 41.8%）；
  **230/337 个覆盖秒出现同秒多行** ⇒ 单槽折叠在多键轮询下持续复现＝#287 判定不变，只是现在有逐秒直方图作证据。
  事件量本身在涨（conflicts 1.20/s vs pre-r70 0.758/s，+59%）而写入在降（−44%），所以「行数下降」不能当「冲突缓解」读。
- **#267/#284**：`/api/regime_gate/stats` 窗内 `rejected=49 errors=0`，`by_regime={extreme_volatility:49}`
  ＝**仍是 100% 单一词表**（与 r66 的 rejected=158 同形）⇒ #273/#254 未受 r70 影响，r70 也没打算改它；
  §九十一 在 T+12 min 读到的 `rejected=0` 是计数器从零起，本轮据 42 min 窗改述为「门在拒，且只认 extreme_volatility」。
  `by_strategy={scalping:47, spot_grid:1, trend:1}`、`/api/perception/stats total=131 passed=82 reject_gate=49
  reject_quality=0 degraded=0 quality_distribution={fair:131}` ⇒ 质量分恒落同一桶，属 #272 可见性批要读的形状。
  Kelly 放大开关依旧**没有任何可读出口**（看板无该字段，`get_config_summary` 零消费者）＝#284 原样保留。
- **#288**：窗内 `error_2026-11-24.log` 28/28 行仍 `unknown | pid=0`（pass1 11/11，窗拉长后比例不变）。
  窗内告警族：`agi_alert_action 动作起效率偏低 0%（0/300 改善，阈值 30%）`×6 ＋ 配套「CRITICAL 告警无投递通道」×6
  （≈5 min 一条，零成交日仍按 300 分母判起效率＝#132/#148 家族噪声，本轮只记录）；`#129 正解A` 豁免放开 ×8
  （AZTEC/DGAI/HUMA/MMT/PIEVERSE/UP/ZHIPU ＋ 摘除摘要）；`#169 Reconciliation TimeoutError` ×2（消息完整）；
  `Failed to sync positions: TimeoutError` ×1。无新增异常族。

### 6. 资金面（只读复核，我未执行任何资金动作）

`active_orders=0`；`trade_records` 今日 **0 笔**（分片 202607/08/09 同 0）；`order_attempts_today=5,077`；
`risk_status` `is_paused=false`、`current_equity=30.0290`、`effective_peak=30.0284`、`peak_equity=156.9732`、
`current_drawdown=-0.00010071`、`tier_triggered` 全 false；`kill_switch_state.json` `enabled=false`、
mtime **11-23 14:25:37 未动**。未注资、未上膛、未做任何安全削弱类改动。
（两处探针待办如实记下：`risk_events` 无 `ts` 列、`orders.db.orders` 无 `created_at` 列 ⇒ 我的一次性谓词写法不对，
读数记为「不可得」而非 0。）

### 7. 状态变更与下一轮

登记/更正：**#283 改判**（缺口不存在，原判恢复为成立；证据＝V1–V4 对照 + 无时间戳原文）；
**#282 危害确认加强**（15/15 ENGINE 缺 `streak_lock_active`，暴露 13.4% 不变）；
**#290 升级为「出口反向结论」**；**#289 扩充三项**（psutil `create_time` 单位、采样窗短于 300 s 周期即假干净、
无时间戳 sink 不可切窗）；#271/#287、#288、#284/#264、#273 判定不变；资金面运营者待决项②仍为「随 boot 落地」，
语义问题留在 #286。
下一轮顺序不变：**工具与门禁批 #222/#223/#236/#146 ＋ #262/#263/#264 ＋ #288/#289/#285** →
**#272＋#284 可见性批（＋#290 boot 指纹出口，且必须把 verdict 两条 gap 的因果改对）** →
**#257/#259 写点审计 ＋ #282 双写主协调设计** → #283 已闭合无需再动写侧。
**#287**（`Dict[key, ts]` 每键窗，一行级）建议与任何 `services/regime_arbiter.py` 批次同做，最省重启。
