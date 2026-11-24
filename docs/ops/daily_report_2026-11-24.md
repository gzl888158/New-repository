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

## 九十三、第 71 轮·工具与门禁批：**门禁必须自证**——每条门禁配合成红证，结果本轮**两批**红证都是**门禁自己**（#291 回归入口不可解析、#292/#294 门禁联动与可执行性），并收口 r70 遗留的 #285/#287/#288/#289（`2e9d66d`＋`96f7edb`＋`8e547fa`，**待重启激活**）

主题＝接线而不是加严：零新增拦截、零阈值改动、零下单语义改动。本轮改的是**判据的可信度**，
不是判据的松紧。核心不变量：`门禁没跑过 ≠ 门禁通过`、`读不到判词 ≠ 判词是绿的`、
`文件缺失 ≠ 计数 0`、`键缺失 ≠ 值为 0`、`证据路径必须绝对`。

### 1. #262 复杂度门禁的视野漏洞（不是"总量没涨"，是"代码搬出了口径"）

`PRODUCTION_DIRS` 原漏 `dashboard`（38 文件 / 16,086 LOC）与 `visualize`（4 文件）
⇒ 第 70 轮 `dashboard_api.py` 拆成 34 个模块后，冻结门禁看到的"没涨"有一半是错觉。
修向不是补两个目录名，而是加**规则 D**（`scope_audit()`）：顶层含 `.py` 的目录必须显式归类为
生产/非生产，登记表指向不存在的目录也算违规——`NON_PRODUCTION_DIRS = [alembic, examples, scripts, tests, tools]`。

基线重锚（`--update` 09:54:39，先于回归启动 09:59:17 ⇒ #236 口径干净）：

| 指标 | HEAD 基线（`1206753`） | 本轮基线 | 归因 |
|---|---|---|---|
| 文件数 | 449 | **491** | ＋42 全部来自新回收的 dashboard/visualize（非新增文件） |
| 总 LOC | 231,476 | **248,579** | ＋17,103 ＝ **16,969 口径回收**（42 个仅存在于新基线的文件实测合计） ＋ **134 本轮新码** |
| 超长函数 | 70 | **101** | ＋31 **全部**落在新回收两包内（包外新增 **0**）；消失 **0**、既有函数长度变化 **0** |

> 本表初稿写的是「68→99」，复核两份基线的 `functions` 键集后更正为「70→101」：差值 +31 一致，
> 但绝对量以 `git show 1206753:scripts/complexity_baseline.json` 实测为准（HEAD 是 70 个，与 r70 日报同口径）。
> 核对方式：老新基线的函数名集做差 ⇒ added=31（`dashboard/*`+`visualize/*` 之外 0 个）、removed=0、交集键长度改动 0。

134 行新码分布（规则 B 逐条）：`services/regime_arbiter.py` +55（#285 门禁＋#287 每键窗）、
`core/adaptive_audit.py` +48（#263/#264）、`kernel/unified_layer.py` +15（#288 认领守卫）、
`main.py` +11（#288 入口认领）、`risk/notebook_fallback.py` +4、`utils/deploy_utils.py` +1。
新增的 `scripts/ops/probe_window_kit.py`（#289，240 行）与 4 份 r71 测试**不在**口径内——
`scripts`/`tests` 是显式登记的非生产目录，不是遗漏。

### 2. #222 / #223 / #236：三处"坏门禁伪装成有结论"

- **#222 收集面**：写在回归不收集目录的测试＝写了但从未执行（第 49 轮实证）。现在由
  `_uncollectable_tests()` 穷举 `testpaths` 之外的 `test_*.py` 并让门禁变红，谓词本身用合成仓库反证。
- **#223 子进程判词编码**：`-X utf-8`（多一个连字符）被解释器**静默忽略**⇒ 中文判词按 cp936
  解码抛错 ⇒ `subprocess` 把该流置 `None` ⇒ 坏门禁读出"没有判词"却退 0。
  现在 `_text_mode_subprocess_sites_without_contract()` 穷举 `text=True` 站点，未声明编码即红；
  守卫自身在非 UTF-8 模式下**拒绝下结论**。
- **#236 背书完整性**：第 52 轮 23:39:13 启动回归、23:39:23 又保存 `risk/global_risk.py`
  ⇒ 那份 `2 failed` 背书测的不是它声称的代码。`scripts/ops/py_mutation_guard.py` 现在挂在
  `run_regression_lowprio.ps1` 两端：`stamp` 前置于 `Start-Process`、`check` 后于汇总行，
  启动后任何 `.py`/基线保存 ⇒ `ENDORSEMENT-VOID` 退 4（汇总行通过也不算数）。
  本轮实测 STAMP 生效：`[py-mutation-guard] STAMP 2026-11-24T09:59:17 files=1005 commit=96f7edb`。

### 3. #291：**本轮第一份红证来自我要用的工具**——回归入口自身不可解析，回归从未启动

按 §2 的 #236 改动写完就启动全量回归，结果 pytest 一个用例都没跑：

```
run_regression_lowprio.ps1:60 字符: 96  字符串缺少终止符: "
run_regression_lowprio.ps1:23 字符: 26  语句块或类型定义中缺少右 "}"
```

根因是编码不是逻辑：`.ps1` 存成 **UTF-8 无 BOM**，而 Windows PowerShell 5.1 无 BOM 时按
ANSI(cp936) 解码；UTF-8 中文是三字节，被按双字节切分后奇偶错位，行尾的 `"` 被并入前一个假想字符。
**关键定性**：把 `git show HEAD~1` 的同名文件（同样无 BOM、18 行含中文）单独喂给
`[Parser]::ParseFile` ⇒ 0 错误。也就是说**这个入口从有中文那天起就是抛硬币**，任何一次文案改动
都可能让它静默失效——潜伏脆弱面，不是本轮新坑。与 #223 同族但不同层：#223 是"输出流编码未声明"，
#291 是"脚本源文件自身编码未被识别"。

修法＝两个 `.ps1` 补 BOM（仅前插 3 字节，正文零改动）＋三条通用门禁：
含非 ASCII 的 `.ps1` 必须带 BOM、合成反证证明谓词会红、再对**每个**含中文的 `.ps1` 真跑
`Parser::ParseFile` 断言 0 错误（在间接判据之上叠真判据）。取证＝`docs/ops/_r71_291_ps1_parse_red.txt`。
顺带记下运维陷阱：本次后台任务被判 `exit code 0` 是 `powershell … | tail` 吞掉真实退码的假象
（#137 家族），复跑改用无管道后台执行。

### 4. #285：第 70 轮 335 MB 轮转的写主归因——是**我的测试进程**干的

r70 §九十 前提 (a) 说"重启后首次写会把 334.9 MB 历史整体轮转成 `.1`"。实测**不成立**：
轮转发生在 **01:03:07**（回归窗口内），而不是 boot 之后；`conflicts.jsonl.1` ＝ 335,098,554 B / 1,295,579 行，
新 `conflicts.jsonl` 首行 `arbitrations_total=1`、1.1 s 内 10 行、随后到 08:09:59 的 25,436 行是旧 schema
（0.99/s，属于 pre-r70 实盘进程，日志标 pid=64316）。⇒ **01:03:07 那次轮转由一个刚构造的测试会话仲裁器完成**，
且那批行不能当作 r70 判据证据。取证＝`docs/ops/_r71_conflicts_writer_attribution.txt`。

修向＝让"测试会话"变成一个**进程可自证的属性**，而不是靠约定：
`OKQUANT_TEST_SESSION=1`（conftest 已认证）时，`_resolve_conflict_log()` 的默认基目录改指
`OKQUANT_REGIME_CONFLICT_DIR`（conftest 现指向 `%TEMP%/okq_test_conflicts_<pid>`）；
并且最后一道硬闸——若最终解析出的路径仍落在仓库 `data/` 内，**直接 `RuntimeError` fail-loud**
（消息含 `#285 测试会话不得把冲突证据写进仓库 data/` 与改法提示），不是静默改路。
`_resolves_into()` 用 normpath/abspath/大小写折叠做包含判定，防止 `..\` 绕过。

**本轮复采仍未拿到正证，登记 #297 并刻意推迟**：第二次全量回归窗内现场采样
`%TEMP%/okq_test_conflicts_53952`、`okq_test_conflicts_63364` 各有 1 个 sink 文件、**0 行**，
同期仓库 `conflicts.jsonl` 28,028 行 / mtime 1.4 s（引擎 pid 65972 在写）、无新增轮转。
原因不是隔离失效，而是**判据只有反证没有正证**：#285 的用例全停在「路径解析＋fail-loud」
（`test_arbitration_writes_never_target_repo_data` 明确把 `_write_conflict_log` 换成记录器），
#287 的用例写 pytest `tmp_path` 而不走被认证的环境变量路径 ⇒ 权威回归里没有任何一条用例
在 `OKQUANT_TEST_SESSION=1` 下让真实写盘函数跑完一次，于是"0 行"既可能是"隔离生效没写"
也可能是"根本没走到写"，两种读法不可区分（与 #290 同形）。
补法＝一条正证用例（认证会话＋默认环境触发真冲突，断言解析出的 %TEMP% sink 行数 ≥1
且仓库账本行数/大小写前写后不变）。**不在本轮做**：它只改测试面，却要触发第三次 8 分钟全量回归，
而 #236 已禁止在本份背书之后再保存 `.py`；实盘连续两个 CPU 争用窗的风险不值一条测试面缺口，
故并入下一批（#272/#284 可见性批同批重启）。

### 5. #287：#271 承诺的"每键每窗一条"从未兑现——单槽折叠在多键轮询下等于没折叠

r70 观察窗实测 430 s 内发射 169 行（33,937/日，仍是改前 65,526 的 52%）＋210 行被抑制，
且窗内 337 秒里有 **230 秒出现 >1 行**。原因在 `services/regime_arbiter.py:411-424`：
`_last_conflict_key` 是**单个槽位**，而一轮仲裁（≈10.5 s）平均有 ~4 个键冲突 ⇒ 每个键都被
"上一个别的键"挤掉，抑制窗几乎不命中。修＝`self._fold_window: Dict[Tuple, float]`（每键独立时间戳，
上限 256 键、逐出最旧一半），`fold_keys` 随行与 `get_conflict_stats()` 双双可见——
**没有**改折叠时长、**没有**改任何仲裁结果（`TestArbitrationSemanticsUnchanged` 正证：带不带折叠，
`arbitrate()` 返回结果逐字段相同）。红证 9 条（HEAD 上 12 行 vs 修后 4 行的轮询对照、A B A 交错 3→2 等），
绿证 19 条，取证＝`docs/ops/_r71_285_287_pre_fix.txt`。
红跑本身是**字节安全**的：把 `RegimeArbiter._write_conflict_log` 换成路径记录器（真实写盘一次都不发生），
HEAD 版本用 `cp`→`mv`→跑→`mv` 回→`cmp` 校验 `RESTORED_IDENTICAL=True` 的非破坏式换入。

### 6. #288：引擎进程身份不是"没认领"，是"认领完被初始化抹掉"

r70 窗内 28/28 行 `proc_role=unknown/pid=0`。原判"`main.py` 没有 `claim_process_identity`"只对了一半：
`StructuredLogger.__init__` 无条件执行 `logger.configure(extra={"proc_role": "unknown", "pid": 0})`，
**任何一次实例化都会抹掉入口已经认领的身份**（引擎里 `StructuredLogger("trading_system")` 早就在跑）。
修＝加类级 `_identity_claimed` 守卫（认领过就不再重置，改记 DEBUG），并在 `main.py::setup_logging()`
的引擎 `logger.configure` 之后紧接 `StructuredLogger.claim_process_identity("engine", "main.py")`，
失败只 WARNING 不挡启动。测试 6 条（4 红 / 13 绿）含两条对照：未认领时初始化仍回 `unknown/0`、
被拒绝的认领（`argv=["dashboard_api.py"]`）不改标志也不给身份；取证＝`docs/ops/_r71_288_pre_fix.txt`。
这条是 #282/#283 按写主归因的**前置**——身份不落下，双写主的每一行仍只能记成"无主"。

### 7. #289：`scripts/ops/probe_window_kit.py`——把本轮 6 项探针自缺陷做成代码

5 份探针各自重新发明"按时间取行"，所以同类错误反复重演。工具箱收口 6 条硬规则：
`parse_ts()` 认全 ISO/空格/毫秒/epoch 秒与毫秒/字符串 epoch，解不出＝`None`（绝不猜 now）；
`window_lines()` 把解不出时间戳的行单列 `untimestamped` 桶并令 `conclusion_valid=False`
（**空扫描与无时间戳 sink 都不许据 0 命中宣布干净**）；`count_where()` 传文本锚点直接 `TypeError`；
`bucket_by()` 区分"键不存在"（`count=None`）与"值为 0"；`group_by_boot()` 按 boot 边界分段
（无锚点即 `ValueError`）；`sample_window_is_adequate(60, 300)` 判"窗短于写周期 ⇒ 0 命中只是没赶上"；
`age_seconds()` 按 1e11 分界自适应 `create_time` 的秒/毫秒；`file_evidence()` 恒回显绝对路径，
文件缺失时 `size/mtime/age` 全 `null`。41 条用例含一条"工具箱跑完后 `data/` 目录清单不变"的只读自证。
红证＝能力缺失即红（HEAD 无该模块 ⇒ `ModuleNotFoundError`），非断言写反；
首轮实跑 `1 failed, 40 passed`，那 1 条失败是**我测试自己的期望值写错**（把 naive 时间做
`astimezone(utc).astimezone()` 往返），按 #146 口径不算缺陷复现，已改正并在取证里如实记下。

### 8. #292 / #294 / #295 / #296：**第二批红证仍然来自我自己**——门禁联动、可执行性、交付物入库

第一次全量回归（`96f7edb`）出 `2 failed / 6910 passed / 460.14s`，两条红**都是 #262 的下游**，
不是生产代码坏了。取证＝`docs/ops/_r71_gates_red_pre_fix.txt`（从 GBK 落盘的 runner 输出按 cp936 解回）。

- **#292 口径扩面未联动重锚**：`architecture_metrics.py` 刻意复用 `complexity_freeze.PRODUCTION_DIRS`
  （单一口径，本意是防止两处漂移），所以 #262 扩面时架构门禁的**节点集被动跟着扩面**，而旧基线只有 19 包
  ⇒ `core <-> dashboard` 这条**改前就存在**的环（`core/dashboard_engine.py:8` 再导出垫片，早于 `1206753`）
  被打印成「新增包级双向依赖环」。**读数形状没错，结论归属错了**——与 #290 同族。
  修＝`evaluate()` 先算 `new_pkgs = 现扫描包 − 基线包`，非空即出一条 `[S] 口径扩面`，并把环的归属分叉：
  任一侧首次可见 ⇒ 「既有耦合，须单独一轮改单向」；两侧都在基线 ⇒ 仍然「新增」。**两类都保持红**（反向用例锁死）。
  另加 `scope_delta()` + `previous_baseline()`：`--update` 必须**先读旧基线再覆盖**，回执打印口径变更量，
  否则读者无法区分「冻结既有现实」与「批准新增耦合」。
  重锚回执：`包数=21 环数=1 / [S] 口径变更 新纳入=dashboard, visualize 移出=无 / 既有环（本次仅冻结现状，不等于批准）: core <-> dashboard`。
- **#293（登记不修）**：`core <-> dashboard`、`visualize -> utils` 是真实既有耦合。本轮只把它冻结成可比基线，
  改单向（共享逻辑下沉 `kernel/` 或按接口注入）需要单独一轮，本轮按「零行为改动」原则不动。
- **#294 `update()` 拒绝条件过宽**：迷你树里 25 个登记目录不存在＝`phantom`，而 phantom 里本来就没有 `.py`、
  藏不了任何 LOC；原代码把它与 `unclassified`（存在但未登记，才真能量代码）并列当作"洞"，
  于是 `cf.update()` 必然抛「拒绝重锚」⇒ **任何部分树（单测夹具、子集检出）都永远建不了基线，元门禁自己失去可执行性**。
  修＝拒锚只留 `unclassified`，`phantom` 降为提示；顺带把 `[S]` 行里的 `"[A]/[B]"` 字样去掉
  （**一行只挂一个标签**，否则按标签取判词的谓词会误命中——这条是另外两条红单测逼出来的，见 #289 第 7 项）。
- **#295 交付物从未入库**：`git show --stat 2e9d66d` 的 28 个文件里**没有** `scripts/ops/py_mutation_guard.py`，
  而 `run_regression_lowprio.ps1:33` 与 r71 单测都按路径引用它。也就是说 #236 的载体只活在我这台机器的磁盘上：
  新克隆会在收集期 `FileNotFoundError`，或 runner 拿不到守卫而使 `stamp/check` 两端静默失效
  ＝「门禁没跑过 ≠ 门禁通过」的仓库版。本批 `git add` 入库（`8e547fa`），并做全仓泛化核查：
  未跟踪的非下划线 `.py` **0 个**（`scripts|configs|alembic|tools` 全扩展名亦 0），被 ignore 的 8,465 个 `.py` 全在 `.venv`。
- **#296 CI 声明的门禁从未执行**：`ci.yml` 里确实依次跑了 compileall / complexity_freeze / blocking_rest_guard /
  dependency_guard / **architecture_metrics** / pytest+cov 六道门，所以架构门禁**有**已声明消费者；
  但 `master` 领先 `origin/master` **392 个提交**，`origin/master` 末次提交是 `eece3d9 2026-10-09`
  ⇒ 这些改动从未推送，CI 从未跑过。#292 之所以要等 8 分钟全量回归才现形，根因是**消费者不运行**，
  不是我以为的"零消费者"。是否推送或把手工门禁束固化成脚本，属运营者决策（推送是共享状态动作，本轮不做）。

### 9. 资金面：零动作

boot 08:10:55 起的实盘栈（pid **65972**）全程未被触碰：回归前心跳 age **2.6 s**、uptime 6,349 s、
threads 24；`risk_status.json` `is_paused=false`、`effective_peak=30.0284`（历史 `peak_equity=156.97316` 保留）。
本轮零下单、零撤改单、零 KillSwitch 变更、零注资；KillSwitch 状态文件 mtime 未变。
`conftest` 状态守卫报的 `polluted_not_restored` 名单每轮都在换（本轮见
`risk_budget_state.json`/`capital_utilization_state.json`/`position_state.json` 等 4–5 项），
属 #123/#265 已知家族（实盘周期写被当成测试污染，守卫宁可留脏也不倒退实盘状态），不是新故障。

### 10. 激活状态与下一轮

代码已提交 **`2e9d66d`**（#222/#223/#236/#262/#263/#264/#285/#287/#288/#289）＋ **`96f7edb`**（#291），
实盘装载的仍是 boot 08:10:55 的 `2d68263` 指纹 ⇒ **r71 全部改动未激活**，需要一次重启；
**是否重启、何时重启由运营者下令**（本轮已按队列备好，不与 r70 判据复测冲突）。
激活后预期可见的变化（都不是回归）：
① `conflicts.jsonl` 行数量级从"每冲突一条"降到"每键每窗一条"（#287）；
② 权威日志行带上 `proc_role=engine`/真 PID，`unknown/0` 只在认领失败时出现（#288）；
③ 回归期间的测试进程**不再**能在 `data/regime_arbiter/` 里造行或触发轮转（#285，本轮回归即第一次实盘自检）；
④ 审计端点 `evidence_paths` 全绝对、`dropped_rows` 缺键显示为 `null` 而非 0（#263/#264）。
下一轮顺序不变：**#272＋#284 可见性批**（含 **#290**——把"无写事件"与"写侧未装载"拆成两个可读量：
boot 指纹＋写事件计数）→ **#257/#259 写点审计 ＋ #282 双写主协调设计**；
已签字待排的 **#275 未知币 fail-closed**、**#139 receipt-ledger 瘦身**、**#286 暂停语义**、
**#148/#241 告警投递**（凭据值仍归运营者提供）按其依赖插入。

### 11. 背书（本轮最终跑，取 pytest 汇总行，#137/#146）

**`6919 passed, 73 warnings in 470.59s (0:07:50)` / 0 failed**（后台任务 exit 0）。

- 双路读取一致（#146 判据）：`SUMMARY:` 行与直接从 `r71_pytest_out2.txt` 逐行扫描出的
  `N passed` 行**字节相同**；`ENDORSEMENT-VOID` / `NO-SUMMARY` / `REGRESSION-FAILED` 全部缺席。
- #236 守卫两端都在链上：STAMP `10:16:50`（`commit=8e547fa`、`file_count=1006`）→ 收尾
  `10:24:43`，`[py-mutation-guard] CLEAN 启动后零 .py/基线保存` ⇒ 本份背书测的就是它声称的那份码。
- 计数自证：修前那次全量跑是 `2 failed / 6910 passed`＝收集 **6,912**；本轮修后新增 **7** 条用例
  （`test_292_*` 4 ＋ `test_294_*` 2 ＋ `test_rule_s_tag_line_carries_only_its_own_tag` 1）
  ⇒ 6,912＋7＝**6,919 精确对上**。那 2 条红不是"消失了"，而是被 7 条新用例覆盖住；
  `2 failed / 6910 passed` 是在案**红证**（#292/#294 的修前读数），不能当修后读法引用。
- 优先级仍是 `BelowNormal`（#52/#141 已知：与实盘平级竞争，不是「让路」），窗内零停摆、
  零非计划重启；`$pi.ExitCode` 在 RedirectStandardOutput 下仍为空（#137 原样，未据此背书）。
- **本轮第三份自造缺陷（#289 第 8 项，登记）**：我把 `ledger_row_gate.py --check-file` 用在了
  **整本台账**上，而该谓词的口径是「候选行文件＝所有 `|` 行都必须 5 竖线」；台账里还有第二张
  表（分隔符不同），于是报出 5 条"畸形行"——它们全是**别表的合法行**。默认模式（`--check`，
  作用域限「摘要索引」表）实测 **99 条结构行全部规范**＝真读数。形状没错、作用域错了＝
  与 #289 ①②③「窗/谓词作用域」同族，已在本节留痕，避免下次复用那条假红。

### 12. ⚠️ 资金面读数更正：**回撤维度仍在暂停实盘开仓**，我先前那句话作废（#298 登记）

观察窗后的实盘事件（10:24:29，比回归收尾早 14 秒）：

```
2026-11-24 10:24:29.192 | WARNING | risk.global_risk:_check_alert_intervention:389 -
[告警闭环] 已消费干预信号 global_pause，暂停开新仓:
[干预·alert_engine] [自动告警] 最大回撤超过 25%，触发紧急熔断 (metric=drawdown_pct, value=0.7007, threshold=0.25)
```

`data/risk_status.json` 因此回到 `is_paused=true`、`pause_time=10:24:29`、`last_resume_time=null`。

- **更正**：第 70 轮我写过「boot 把 `effective_peak` 重置成 30.0284 后，回撤维度不再能暂停任何东西」。
  这句话把暂停链的代码路径认错人了——暂停判据取的是 `eval/alert_evaluator.py:250` 的进程内存量
  `rm["current_drawdown"]`，不是磁盘快照；`risk_status.json` 里的 `current_drawdown=0.0015`
  与它只是同名，不是同源。**实盘证据否证了我的推论，以实盘为准。**
- **同名指标两个值**：判据 **0.7007** vs 落盘 **0.0015**（≈450 倍），而
  `equity_monitor_state.json` 的 `peak_equity=30.0373`（07:56:43）与两者都不吻合
  ⇒ 至少存在**第三个**峰值口径。#270 是冲突率的双分母，这里是回撤率的三分母，同族。
- **归因不闭合就不签字**：能精确产出 0.7007 的只有两对——候选 A 分母 ≈100.17（磁盘上不存在这个数）、
  候选 B 分子 ≈46.98（当前权益是 29.98）。区分二者需要进程内读数，而这正是 #284/#290 已经证明
  「看板上读不到」的那类数 ⇒ 登记 **#298**（暂停判据的值连同分子/分母都没有可读出口），
  并入下一批可见性改造，与 #290 同一处出口。
- **方向是保护性的**：10:24 之后 1,516 行权威日志里动单关键字命中 **0**（下单/撤单/平仓/
  place_order/cancel_order/close_position/kill_switch 全 0），KillSwitch 仍 `enabled=false`
  且 mtime 11-23 14:25:37 未变，心跳 pid 65972 uptime 8,341.7 s、无计划外重启，
  `intervention_signal.json` 被消费后删除；`intervention_history.json` 同签名历史 6 条
  （11-23 五条 value=0.9947 ＋ 今天这条 0.7007）⇒ 既不是本轮新造路径，也不是测试伪造
  （#147/#209 口径已排除）。
- **本轮零资金动作**：没有解除暂停、没有改 `is_paused`、没有写干预信号、没有动 KillSwitch。
  暂停＝停开新仓，与「限流开仓是当前策略姿态」一致，不构成紧急处置；
  **是否人工解除暂停，属运营者决策，我不代做。**

### 13. 取证面不闭合：**台账引用的证据文件有 5 个从未入库、3 个磁盘上不存在**（#299 登记）

落地第 71 轮摘要行时顺手核了一遍「取证」列，结论是**这一列本身不可复核**：

| 形态 | 实例 | 后果 |
|---|---|---|
| 存在但从未 `git add` | `_r52_window_validate.txt`、`_r53_red_prefix.txt`、`_r55_regression_v2.txt`、`_r70_regression.txt`（本轮已随 `126cbde` 补提） | 换一棵克隆树，引用的背书文件读不到 |
| 磁盘上根本不存在 | `_r52_clean.txt`、`_r52_final.txt`、`_r53_148.txt` | 台账写下时就是空头引用，无从复核 |

- 第三种形态，**命中本轮自己的背书**：`6919 passed` 的原始 stdout 只存在于
  `%TEMP%
71_pytest_out2.txt`（回归入口 `$Out` 默认落 `%TEMP%`），**仓库里一份都没有**——
  也就是说 §11 那三项自证，换一棵树根本复核不到。已把原件（49,603 B stdout ＋ 130 B marker）
  复制为 `docs/ops/_r71_regression.txt` / `.mutation-marker` 随本次提交入库；对入库副本重跑
  `check --marker` 现读 `[py-mutation-guard] CLEAN 起点 2026-11-24T10:16:50 commit=8e547fa`
  ⇒ 修法再加一条：回归入口把 `$Out` 默认改到 `docs/ops/`（或收尾自动复制原件），让**背书原件与台账同行**。
- 这与 **#295**（#236 的交付物 `py_mutation_guard.py` 漏提）是同一个病：**"我做了" 与 "仓库里有" 是两件事**，
  而台账只承诺了前者。#295 已在代码侧加"引用文件必须 tracked"断言，**台账侧的对应谓词缺位**。
- 修法（下一批，与 `.py` 改动同 commit，避免 #236 作废背书）：在 `scripts/ledger_row_gate.py` 增加
  「本行引用的每个 `docs/ops/*` 路径存在 **且** 已被 git 跟踪」谓词，**作用域严格限于本行自己的引用**
  （#289 第 8 项的教训：把 `--check-file` 指整份台账会把他表合法行报成畸形＝假红）；
  3 个缺失件要么补写证据、要么更正台账引用，**不留空头引用**。
- 本轮只登记与补提，**不改 `ledger_row_gate.py`**——那是 tracked `.py` 保存，会让刚拿到的 6919 背书作废（#236）。

### 14. 收口状态（10:4x 只读复述）

心跳 pid **65972**、`last_update` 10:39:52、`uptime_seconds` **8,932.6**、`thread_count` 24、`status=running`
⇒ boot 08:10:59 以来**无计划外重启**；`risk_status.json` mtime 10:39:36（引擎仍在正常写），`is_paused=true`（10:24:29 那次告警闭环所致，见 §12），
KillSwitch 仍 `enabled=false` mtime 11-23 14:25:37；本轮**零资金动作**。
一处探针自我修正：我按 `timestamp`/`restart_count` 读 `heartbeat.json` 得到 `None`（真实键名是 `last_update`/`uptime_seconds`，
`restart_count` 属 `/api/health` 与 `watchdog.py:23` 的内存量）——**键名假设错时必须打印 `None` 而不是 `or 0`**，
否则就是 #263 的"键缺失折叠成 0"在我自己探针上重演。

---

## 九十四、第 72 轮·可见性批（#272＋#284＋#298，含 #290/#297/#299/#301/#302/#303）：**把「读不出来」与「答案是否」拆开**——四个原本零消费方的证据聚合器接上只读出口，第一次全量回归 5 红**全部来自我自己的码**（`d8678db`＋`bbe7d7f`＋`5618e59`＋`19ab938`，**按运营者决定不重启，待下次同批激活**）

取向仍是**接线而不是加严**：零新增拦截、零阈值改动、零判定分支改动、零下单语义改动。
本轮加的全是**读侧**：把已经落盘但没人读的证据聚合出来，把只能读代码证明的开关搬到磁盘上。
核心不变量（承接 r71，本轮逐条实现）：
`键缺失 ≠ 值为 False`、`读不到 ≠ 没有`、`无写事件 ≠ 未装载`、`在 index ≠ 在 HEAD`、
`审计口一旦写盘就成了新的写主`、**`门禁的绿色措辞本身也是一条判据，说多了就是说假了`**。

### 1. #301（资金面，单独 commit `d8678db`，先于可见性批）：单测把 fixture 权益写进实盘 `risk_status.json`

观察窗内 `risk_status.json` 出现与实盘量级不符的 `current_drawdown` 读数，逐层归因到
`tests/unit/test_weekly_loss_circuit_breaker.py`：它用 **CWD 相对路径**调
`GlobalRiskControl._export_risk_status()`（`./data/risk_status.json`），并直接写
`./data/risk_control.json = {"action": "reset_pause"}`——权威回归里这就是实盘目录。
于是实盘状态文件在 ~0.26 s 的窗内被改成测试形状（`effective_peak=100.0`、
`current_equity=96.5`、`is_paused=False`），再由 `eval/alert_evaluator.py` 的回撤判据按
「分母＝磁盘 `effective_peak`、分子＝看板自己的账户快照」读回来：
`(100.0 − 29.93) / 100.0 = 0.7007 ≥ 0.25` ⇒ 10:24:29 自动下发 `global_pause`。

取证＝`docs/ops/_r72_301_red.txt`（改前红：20 ms 窗内采样 96 个样本里 **11 个**命中 fixture 形状）＋
`docs/ops/_r72_301_red2.txt`（第二次采样把暴露窗量成 **0.26 s** ⇒ 「跑完再看一眼文件」必然假干净，
只有窗内连续采样算证据）＋`docs/ops/_r72_probe_contamination.txt`（探针口径；同名 `.err` 为 0 字节属
**常态**＝该命令 stderr 无输出，不是证据缺失）。
交付＝`tests/unit/test_r72_live_state_writer_isolation_301.py`（165 行，四判据：窗内采样正证＋
采样覆盖自证＋结构门禁＋`_NEVER_TOUCH` 反向风险守卫）＋真凶模块的 autouse
`monkeypatch.chdir(tmp_path)` 沙箱夹具。改前红 2 条，改后 22 passed（真凶模块 18 项仍绿）。
`reset_pause` 是否真被引擎消费过也单独查了：实盘 `data/risk_control.json` **不存在**、
今日权威日志 `Manual reset|Manual peak reset` 命中 **0** ⇒ 这条写盘路径今天没有产生资金动作。

> 定性：这是 #147/#209/#211/#285 家族的第 N 次复发，也是**本轮唯一有资金面外溢的路径**——
> 它不改判据，但它把假分母喂给真判据。#286「暂停不跨重启保持」的运营决策仍待您签字，
> 本轮不擅自解除暂停（见 §11）。

### 2. #272：融合面第一个生产消费方＝`GET /api/regime_gate/arbiter`（全只读）

第 70 轮的实测：`services/regime_arbiter.py::get_conflict_stats`（docstring 里写着「供 dashboard 调用」）
与 `get_arbiter_history` 在生产里 **0 个消费方**，于是「六因子融合 vs 主流引擎谁赢了」
「#271/#287 承诺的每键每窗一条有没有兑现」只能靠手扫 335 MB `conflicts.jsonl` 考古，
且进程内计数重启即清零。改前红证＝`docs/ops/_r72_272_red.txt`：新用例在 HEAD 上**收集期即红**
（`ModuleNotFoundError: core.arbiter_audit`），说明读侧代码在 HEAD 上是结构性缺席，不是"没接线"。

- 新增 `core/arbiter_audit.py`：读**磁盘尾字节**（默认 4 MB，上限 16 MB）＋自启动分母＋折叠可证伪性，
  19 个顶层定义，最长函数 142 行（< 软上限 150）。
- 新增 `dashboard/regime_arbiter_routes.py`：`register_routes(app)` 约定，与 #258 同一族；
  异常**一律退 200 并把「读不到」写进 `verdict.gaps`**，不得变成裸 500（#63/#157/#169 同一课）。
- 只读契约做成**代码级判据**而不是注释：`test_272_source_contains_no_write_call` 扫源文件正文里的
  `atomic_write_json` / `open(..., "w")` / `os.replace` / `send_command`，并用正则单独盯「以写模式 open」；
  `test_272_audit_touches_nothing` 断言审计前后目录列表与每个证据文件的 `st_mtime_ns` **逐字节不变**。
- `test_272_real_dashboard_app_registers_the_endpoint` 直接查生产 `app.url_map`：端点未注册＝整轮交付
  在实盘上不可读（#258 的病根复用）；同时断言只接受 GET，POST/PUT/DELETE 一律不在 methods 里。

### 3. #284：Kelly 放大开关从内存搬到磁盘，且把「读不到」拆成三种不折叠的形状

#267 那句「默认禁用 regime 放大」此前只能读代码证明——`core/adaptive_position_sizer.py::get_config_summary()`
生产 0 消费方（与 #258 完全同形）。现在 `risk/_adaptive_capital_utilization.py::_sizing_config_summary()`
把生效值随利用率快照落盘，形状是**四态**而非一个假 `False`：
`sizer_not_wired`（装配顺序没调 `set_adaptive_position_sizer`）/ `summary_error`（取值抛错）/
`summary_not_dict`（契约变了）/ `ok`（真读到 `regime_amplify_allowed`）。每态带 `collected_at` 与 `writer`。

> 关键取舍：`ok` 之外一律 `regime_amplify_allowed=None`。**绝不把读不到折叠成 False**——
> 折叠之后，「放大关着」与「我根本不知道」在磁盘上长得一样，正是 #263/#265 的病根。

### 4. #298：暂停判据的三个分母随值一起落盘

同一个 `current_drawdown` 键名在两条链上分母不同（引擎 `effective_peak`、看板 `total_equity`、
历史 `peak_equity`），实盘 0.7007 vs 磁盘 0.0015 的差此前只能靠读码解释。交付：

- `kernel/unified_layer.py::writer_identity()/process_identity()` 给出统一形状（取不到身份＝`unknown`/pid 0，
  **不替实盘猜测**，接 #288）；
- `risk/global_risk.py` 写 `risk_status.json` 时带 `writer` ＋
  `drawdown_basis{engine_denominator, engine_numerator, denominators{effective_peak, peak_equity, initial_capital}, cross_process_note}`；
- `eval/alert_evaluator.py` 的回撤判据把分子/分母/来源/新鲜度/写主随 `global_pause` 下发一起留痕
  （`_drawdown_criterion`：`numerator_source`/`denominator_source`/`denominator_shape`/`denominator_writer`
  ＋ `denominators_not_used` ＋ 用磁盘分母重算的 `recomputed`）。

字段名从初稿的 `cross_process_note` 改成了 ASCII 的 `dashboard_consumer`，理由不是风格——见 §10 第 4 条（#303）。

改前红证＝`docs/ops/_r72_298_red.txt`：14 条用例 12 红 2 绿，红因逐条是
「落盘快照没有 writer 块」与「`_drawdown_criterion` 在 HEAD 上不存在」。

### 5. #290：审计出口正在打印反向结论——「已装载」被写成「改的码还没生效」

第 70 轮观察窗收口时升级的判据：`GET /api/adaptive_tuning/audit` 的 `verdict.gaps` 会说
「账本缺少 `written_at` ⇒ 落盘方早于 #251」，而同页 `threshold_adaptation.stats` 已经
`evaluated=459/pid=65972/status=evaluated`——**装载证据在 stats，写入证据才在 written_at，两者不能互推**。
根因是结构性缺席：`written_at` 只在阈值**真的被写**时刷新，而 459 次评估**全部**被不可放松门拦住（`allowed=0`）。
现在 `_ledger_gaps()` 读同一页的 `threshold` 快照再分流三句：`allowed>0`（确有写入却没落痕，才是 #251 未生效）、
`evaluated>0 且 allowed=0`（一次写入都没发生，不能据此判未装载）、两者都读不到（写入面与装载面双无证据）。
顺带同一课的 `_read_json_any()`：`intervention_history.json` 顶层是 list，旧 `_read_json_file` 会把它
判成 `parse_error`——把「格式不同」读成「读不到」＝#245 假缺席。

### 6. #297：#285 的隔离只有反证，本轮补正证，并把读写两侧钉成同一批字段

第 71 轮证明了「测试会话没动实盘 `data/`」（反证），但从没证明「注入 tmp 目录后，真实冲突写**真的会跑**」。
只补反证的后果是读侧判据与写侧脱钩：将来只改一边、测试仍然自洽＝假绿。
`test_297_real_conflict_write_lands_in_injected_sink` 让 arbiter 在 pytest 里真写一行，
断言路径是绝对量、落在注入目录，且**落盘字段就是 `core/arbiter_audit.py` 读的那批**。
`test_297_second_conflict_is_suppressed_and_folded_per_key` 是 #287（r71 把单槽改每键窗）的正证：
四问两键 ⇒ 2 行、`fold_keys==2`（单槽时代只会是 1），并锁住这条恒等式——

```
conflicts_logged + Σ(行内 suppressed_repeats) + suppressed_repeats == conflicts_total
```

`suppressed_repeats` **不是累计值**：`_record` 每次发射后清零（`services/regime_arbiter.py:460`），
它只表示「上次落盘以来折叠掉的重复数」，内存里那份是**尚未结转的待落盘部分**。
把它当累计值去加，就会凭空造出一条不存在的丢数结论（与 #283 的核对式同一课）。
#287 本轮**未动执行逻辑**：`services/regime_arbiter.py` 的 6 行改动全在 `get_conflict_stats` 的 docstring 里
（把这条核对式与"不是累计值"写进去）。之所以不顺手改发射量，是它属于判定面行为改动，与本轮"只接线"契约冲突。

### 7. #299：取证面闭合做成机器谓词，作用域必须分两侧

`scripts/ledger_row_gate.py` 新增 `--evidence`：台账里每个反引号限定的证据引用必须
**存在 ∧ 已被 git 跟踪 ∧ 可逐条核对**（花括号/glob 简写直接判红——简写让读者无法打开，
而 r71 的教训正是「3 个空头引用是我自己写的」）。普查＝`docs/ops/_r72_299_evidence_census.txt`，
扩面普查＝`docs/ops/_r72_outside_citation_census.txt`，改前红证＝`docs/ops/_r72_299_red.txt`
（9 条 #299 用例在 HEAD 全红：`--evidence` 参数不存在 / `audit_evidence` 未定义；
唯一在 HEAD 也绿的 `test_299_existing_qualified_citation_passes` 是正向用例，天然无法证红，
**它绿不构成功能证明**，证明由那 9 条红承担）。

作用域分侧是**量出来的，不是判出来的**。全仓 249 条反引号限定引用里 224 条在 `docs/ops` 之外，
其中 20 条磁盘根本不存在——**14 条是反例散文**（句子引用一个路径正是为了说它不存在，
判红＝把真话判红，是 #245/#266 假缺席的镜像），6 条真过期。于是边界这样定、并在每次 `--evidence`
运行里由机器复述（只报不判）：

| 侧 | 判据 | 对象 |
|---|---|---|
| 整本台账棘轮 | 只判 `docs/ops/` 前缀引用 | 史实行含反例散文与生成态文件（`data/*.json`、`logs/*.log`、`backup/**` 刻意 gitignore） |
| 新增行侧（`--check-file`，`row_scope=True`） | 追加判 `scripts/ops/…` 全限定引用 | 本轮新写的行必须自带可打开的证据 |

正则两处自造缺陷已修并留在用例里：后缀交替必须**长串在前**（`jsonl` 先于 `json`）＋右边界
`(?![A-Za-z0-9_.])`，否则 `.jsonl` 被当 `.json` 吃掉，一个不存在的文件名就被判「缺失」。

### 8. `index ≠ HEAD`：本轮把我的绿色措辞纠正了一次

`referenced_evidence()` 返回**互斥四桶** `missing` / `untracked` / `staged_only` / `unresolvable`（＋`git_error`）。
`git ls-files` 问的是 index，`git ls-tree -r HEAD` 问的是提交——**两个不同的问题，两个答案**。
`staged_only` 单列一桶**故意不判红**：判红会造出「必须先提交才能测」的循环门禁，
而循环门禁的下场永远是被绕过（#222/#132 家族）。它只在绿色那句里报出剩余条数。

第二处纠正更早：我在 r71 台账行与 §九十三里写过「66 个证据文件**已提交**」，实测措辞应是
「已在 index」——`bbe7d7f` 才把 6 个**真被引用**的 `scripts/ops` 探针连同其它 88 个文件一并入库。
> 谓词更正：引用文件是否入库以 `git ls-tree -r HEAD` 为准，不以 `git status` 的暂存标记为准。

### 9. 两道门禁红→绿，红因都是本轮新写的码

- **架构门禁**：`[B] dashboard→services 新增边`（包级扇出 14→15），站点是
  `dashboard/regime_arbiter_routes.py` 里为了拿权威冲突账本路径直接 import 了解析器。
  修法不是加白名单，而是**把一行解析下放到 `core/arbiter_audit.py::authoritative_conflict_log(cfg)`**——
  包级口径里 `core→services` 是既有边，`dashboard→services` 不是；为一条路径解析给看板新开
  一条依赖方向＝把 #293 登记过的耦合再扩一次。`services` 侧仍走惰性导入避免循环。门禁现 PASS，**基线未动**。
- **复杂度冻结**：`[A]` 报 +1,246 LOC。这是 #262 口径扩面后的**真实增长**（本轮新生产码
  `core/arbiter_audit.py`＋`dashboard/regime_arbiter_routes.py`），不是口径漏洞。
  重锚前按 #292/#294 的教训先做**基线差分**证明没藏东西：
  文件 491→493、LOC 248,579→249,844、超长函数 **101→101**（新增 0 / 消失 0 / 既有函数长度变化 0），
  随后 `--update` 重锚，取证＝`docs/ops/_r72_complexity_after_anchor.txt`
  （`[complexity-freeze] PASS 文件=493 LOC=249844 (基线 249844)`）。

### 10. 本轮我自己的八处缺陷（都进用例，不只是改完就算）：第 1–6 条来自第一次全量回归的 5 红，第 7–8 条在写码阶段就自己发现

**这是本系列第一次「回归先红、且五条红没有一条是生产代码坏」**：
`5 failed, 6984 passed, 49 warnings in 525.41s`（STAMP 12:07:18，`files=1018 commit=5618e59`）。
五条红分别是 `test_223_every_text_mode_subprocess_declares_its_encoding`（r71 门禁抓到 r72 新写的 301 用例）、
`test_298_risk_status_export_carries_writer_and_denominators`、
`test_298_dashboard_criterion_reproduces_the_live_arithmetic`、
`test_284_sizer_summary_default_is_amplify_off_and_readable`、
`test_weekly_pnl_exported_in_status`——**单跑全绿、整份跑红**，所以红因不可能在它们自己身上，
只能在这些用例共同依赖的**环境态**与**编码**上。逐条登记并修（`19ab938`）：

1. **#302 进程身份是类级可变全局，用例改完不还原 ⇒ 跨用例串用。**
   `StructuredLogger._identity_role/_identity_pid/_identity_claimed` 是**类属性**，
   `test_210_log_process_identity.py::test_process_identity_configuration` 直接
   `configure_process_identity("test_role", 99999)`、`test_251` 走到
   `claim_process_identity(...) is True` 那一支，两处都只靠 `monkeypatch` 还原 `sys.argv`，
   **没有任何一处还原这三元组**。于是我本轮的判据「单测进程从未认领 ⇒ `claimed is False`」
   在同一会话里读到 `True`（5 红里的 3 个）。这就是 #210/#227 那一族的又一次复发：
   **判据随执行顺序变红变绿**。修法按「谓词而不是约定」：`tests/conftest.py` 加 autouse
   夹具在每个用例前后成对快照/还原三元组；同时把消费身份的判据一律改写成
   「与当场 `writer_identity()` 返回值相等」，**不写环境态断言**。
   loguru 的 `logger.configure(extra=...)` 同样是整进程全局，但它没有可读回的公开快照，
   硬还原要碰私有 `_core`，属安全削弱类改动 ⇒ 只登记为 #302 附带项，不在此轮动。
   取证＝`docs/ops/_r72_302_red.txt`（HEAD 分离 worktree 里 `3 failed, 38 passed`）＋
   `docs/ops/_r72_302_green.txt`（修后同范围 `98 passed`）。
2. **#303 状态文件的编码契约此前只是约定。** `risk_status.json` 按 UTF-8 + `ensure_ascii=False`
   写盘，而全仓 JSON 读点普遍不声明 `encoding`；**实盘那份文件本来就不是 ASCII**
   （`pause_reason` 是中文），我初稿里那句「新字段保持 ASCII 所以磁盘是干净的」属于过度断言，
   已改成「磁盘只留标识符与数值，说明留在注释；真正的保证是门禁」。回归实测的崩法是
   不带 `encoding` 的读点在 cp936 平台上对整份文件 `UnicodeDecodeError`（第 5 条红
   `test_weekly_pnl_exported_in_status` 就是这个）。交付＝AST 门禁
   `_json_io_sites_without_encoding()`：全仓 JSON 文本 I/O 站点必须显式 `encoding`，
   实测 **scanned=62 / offenders=0**（`docs/ops/_r72_303_encoding_gate.txt`）。
3. **上面那条门禁第一版是判据空洞**：`scanned` 只在**违规**时自增（合规站点先 `continue` 掉了），
   真仓跑出来 `(0, [])`——「一条都没扫」与「扫了都没问题」在门禁上长得一样，
   这是 #132/#294「绿色措辞不能比谓词走得更远」的镜像。修法＝把 `scanned` 改成**分母**
   （所有 JSON 文本站点都计数），再按 `encoding` 分流，并补两条自证用例：
   合成树必须恰好 `scanned==2` 且命中行号精确、真仓必须 `scanned>20` 才允许判绿。
4. **回归入口带 `-X utf8`，所以「用 `json.load(open(p))` 读中文文件会抛」这条正证在权威路径下不成立。**
   第一次写完它当场就红（不抛），我差点把它当成"缺陷已消失"。真相是**解释器参数**决定了
   `open()` 的默认编码，不是文件形状。改成与解释器参数无关的确定性判据：
   `pytest.raises(UnicodeDecodeError): raw.decode("cp936")`，并留
   `test_303_live_risk_status_really_is_non_ascii` 断言实盘磁盘那份**确实**非 ASCII
   （`pause_reason` 以「[干预」开头）。
5. **#223 在我自己的隔离正证上复发**：`test_..._301` 的 `subprocess.run(..., text=True)`
   没写 `encoding` ⇒ 子进程判词按控制台 cp936 解码，中文断言行崩在**读取侧**而不是断言侧，
   坏门禁伪装成"有结论"。r71 刚立的门禁当天就把我本轮的新代码判红了——这条门禁是有效的。
6. **复杂度冻结三次判红我自己**：`[A]` 先报 +5 LOC（`global_risk.py 1719→1724`），压缩
   `consumer_denominators` 退到 +2，删注释一行退到 +1，最后把注释并成三行才回到
   **PASS（文件=493 LOC=249844 = 基线）**。本轮**可见性批的新码已在 §9 重锚过**，
   这 5→1 行是红修复时新加的散文——它照样被冻住，说明冻结口径对我自己这两行也不打折。
7. **重复定义 → 一次 Edit 插入两遍，下一次 Edit 把两遍全删了。** `Edit` 报"成功"不等于"改对了"：
   删除用的 `old_string` 与插入内容相同，命中两处。发现它靠的不是 AST 查重，
   是 `grep -c authoritative_conflict_log` **返回 0**。补测：顶层定义重复集必须为空；
   关键函数出现次数必须恰为 1。
8. **绿色措辞过度断言**（§8 第一条）：`--evidence` 在 3 条引用只在 index 时打印「全部存在、**已入库**」。
   判据没错、话说过＝台账里的假承诺，与 #295/#299 同源。现在措辞与谓词逐字对齐
   （「已被 git 跟踪（index 口径）」＋剩余 `staged_only` 条数）。


### 11. 实盘与资金面：按运营者两项决定，零动作

- 重启：`不重启，先做可见性批` ⇒ r71（`2e9d66d`/`96f7edb`/`8e547fa`）与 r72（`d8678db`/`bbe7d7f`/`5618e59`/`19ab938`）
  **全部已提交、未装载**，等运营者下令同批激活；装载证明按既有口径看 `start.py` 回显的 `Git 提交` 指纹。
- 暂停：`保持暂停` ⇒ 未动 `is_paused`、未重锚 `effective_peak`、未注资（#255）、未动 KillSwitch、无安全削弱类改动。
- 回归期间两次只读复述：窗内 12:39:06 心跳 `last_update=12:39:00` uptime **16,081.2 s**、
  窗后 12:45:37 uptime **16,471.6 s**、引擎 pid **65972**、boot 08:10:59 未变 ⇒ **无计划外重启**；
  `risk_status.json` 仍在被引擎写（mtime 12:45:31，`current_drawdown=0.002424`，不是 fixture 形状），
  KillSwitch `enabled=false` mtime **11-23 14:25:37 未动**、今日 0 笔订单（备份回执 `active_orders=0`）。
- 磁盘侧一致性证据：`data/capital_utilization_state.json` 尚无 `sizing_config`/`writer` 键
  ⇒ 与「r72 未装载」完全一致，**不是** #284 没生效（判据缺席与值为否，本轮起已可区分）。
- 清理：本轮用于改前红证的 detached worktree（`_r72_wt`、`_r72_wt2`）已确认空目录后移除；
  `git worktree list` 只剩主目录与 `okx_quant_trading_refactor`。

### 12. 门禁与背书

- 四道结构门禁（STAMP 前，基线一律未动）：`complexity_freeze` **PASS 文件=493 LOC=249844（=基线）**、
  `blocking_rest_guard` **PASS 存量=8 敏感方法=40**、`dependency_guard` **PASS 反向边=0**、
  `architecture_metrics` **PASS 包=21 环=1**。原文＝`docs/ops/_r72_gates_after_redfix.txt`。
- **背书**：**`6994 passed / 0 failed / 49 warnings in 522.12s (0:08:42)`**——
  STAMP 12:35:51（marker `commit=19ab938`、`file_count=1018`）→ 收尾 12:44:3x，
  `priority=BelowNormal`、`hasexited=True`，`[py-mutation-guard] CLEAN 启动后零 .py/基线保存`，
  `REGRESSION-FAILED` / `NO-SUMMARY` / `ENDORSEMENT-VOID` 三标记全缺，
  汇总行**候选集合大小＝1**（逐行扫描与 `Select-String` 取到同一行＝双路一致，#146）。
  计数自证：首跑收集 **6989**（5 failed + 6984 passed）＋ 修复批新增 **5** 条、删除 **0** 条
  ⇒ **6994 精确对上**；r71 背书 6919 → 首跑 6989 ＝ 可见性批新增 **70** 条。
  原件（默认入库，#299）＝`docs/ops/_regression_20261124_123551.txt`＋`.err`＋`.mutation-marker`，
  汇总与判据自证＝`docs/ops/_r72_reg_endorsement.txt`。
- `exit=` 仍为空（#137 在案：`$pi.ExitCode` 在 `RedirectStandardOutput` 下不可用），
  所以本轮依旧**只用汇总行背书**，没有拿退码当判据。

### 13. next

1. **激活批**：r71＋r72 同批重启（运营者下令），随后按本节判据逐条实测——
   `GET /api/regime_gate/arbiter` 的 `fold.verdict`、`sizing_config.shape`、
   `risk_status.drawdown_basis.denominators`、audit 的三句分流是否不再打印反向结论。
2. **#257/#259 写点审计 ＋ #282 双写主设计**（`risk_budget_state.json` 两个互相覆盖的写主，
   15/15 ENGINE 快照缺 `streak_lock_active` ⇒ fail-open 抬锁）；**#288 引擎身份认领**是它的前置。
3. 运营者待签字：③ #275 未知币 fail-closed、④ 告警投递凭据（#148/#241）、⑤ receipt-ledger 瘦身（#139）、
   ⑥ 遗留 ③⑤⑦、⑦ #286 暂停语义。

---

## 九十五、第 73 轮·写点普查（只读）＋ #282 双写主收敛设计：**「参数写入单一入口」这句话在代码里存在，但门只有一个人上过**

代码 `677f35b`（探针＋取证＋设计文档，零生产 `.py` 改动）。**未重启**（运营者决定：r71＋r72 同批待令）。
取向仍是**接线而不是加严**：本轮一个写侧字节都没改，只把「谁在写、写到哪本账、谁能反驳」量清楚。

### 1. 结论（一句一条）

1. 同一个「运行时参数」概念在本仓有 **4 个互不认账的权威面**：磁盘 `config.yaml`（**5 个写主、跨 2 进程、全部非原子、全部 CWD 相对**）、
   进程内 live config（**32 个活对象写点，只有 3 条走 `hot_reload_config` 正门**）、两份互不引用的账本、
   以及被测试会话写过的 `audit.jsonl`。
2. `ParameterWriteGateway` 自称「参数写入单一入口」，生产写点**恰好 1 个**，而它**同函数的兄弟分支绕过它**
   （逐币种调参直写 `currencies.symbol_overrides`，无白名单/幂等/冷却/审计）；网关白名单 18 键里
   **没有自适应层最常写的 `min_signal_quality`** ⇒ 这就是 #259「账本冻结」的机制解释：**门内没有它的键，门外的人不进门**。
3. **#282 的分子第一次可测**：五个写主带行号、带落盘调用形态、带可达性；且有**不依赖日志的物理证据**
   （`config.yaml` mtime 与 `config_versions/` 最新备份）证明今日五把钥匙都没开过这扇门。
4. 我上一段会话把网关写成「零生产写点」是错的（按 `def` 行 grep 的错读），**正确数是 1**——已在 #307 记录更正。
   同类错读若流向结论会把「死门」误判成「无人用」，两者修法完全不同。

### 2. 分母与谓词自证（先证工具再读数）

探针 `scripts/ops/_r73_writer_census_probe.py`，取证 `docs/ops/_r73_writer_census.txt`（14:1x 跑）。
五个谓词各带正例＋反例＋分母：P1 十类命中自证（正例类别 **12/12**、反例误报 **0**、接收者四档全有正例）、
P1′ config.yaml 合取谓词（正例函数 6 个全中、**反例误判 0**、CWD 相对标记 5／绝对标记 1、嵌套只归外层）、
P2 写入者存活、P3 审计写主两路归因、P4/P5 实盘事件计数。

- 分母：**493 文件 / 249,844 行 / 1,467,158 AST 节点 / `parse_errors=0`**，与 `complexity_freeze` 同一口径
  且**逐字节相等**（首跑我报 250,263，差 419＝`count("\n")+1` 给每个换行结尾文件凭空 +1 ⇒ 已改同源，记为探针自捕第 9 项）。
- 命中 166 条／11 类：`state_persist_call` 49、`setattr_on_instance` 37、`strategies_direct_write` 20、
  `dynamic_allocations_write` 20、`tuning_ledger_booking_call` 10、`lifecycle_audit_singleton` 10、
  `hot_reload_config_call` 5、`config_yaml_writer` 5、`file_write_in_data` 5、`rollback_config_call` 3、
  `strategies_update_call` 2。排除项一律带原因桶（`unresolved_receiver` 5／`local_accumulator` 4／`live_instance_attr` 1），不丢弃。
- 带 BOM 的生产文件 **1 个**：`strategies/grid_strategy/_grid_strategy.py`（1,208 行）。它在 `files`/`total_loc` 分母内，
  但 `complexity_freeze.py:138` 用 `read_text(encoding="utf-8")` 读 ⇒ `ast.parse` 抛 `SyntaxError` ⇒
  `:115-118 except SyntaxError: return {}` **静默跳过**；实测该文件在 utf-8-sig 下有 `__init__`=308 行、`_build_grid`=178 行
  两条 ≥150 软上限函数，而基线 `functions` 101 条里该文件 **0 条** ⇒ **它至今对函数冻结门禁隐形**（#306）。
  这个 `except` 无计数、无报告，未来任何真·语法坏的生产文件同样隐身。

### 3. 磁盘 `config.yaml`：五个写主（#308）

| | 站点 | 落盘 | 进程 | 可达性 |
|---|---|---|---|---|
| W1 | `analysis/strategy_optimizer.py:946 persist_config` | `open@1020`+`yaml.dump` | engine | **3 处**（`core/auto_optimization_loop.py:251`、`orchestration/scheduler/_analysis.py:235`、`services/analysis_service.py:54`） |
| W2 | `analysis/strategy_optimizer.py:1053 rollback_config` | `shutil.copy2@1088` | engine | 1 处（`dashboard/param_opt_routes.py:327`，`rule_opt = scheduler.optimizer`） |
| W3 | `core/strategy_manager.py:1339 persist_config_yaml` | `open@1359`+`yaml.dump` | engine | **0 处**（def 之外仅探针/tests 引用）⇒ 唯一 read-modify-write 形状的正门，无人走 |
| W4 | `dashboard/ops_data_routes.py:330 toggle_strategy` | `open@352`+`yaml.dump` | **dashboard** | HTTP（看板策略开关） |
| W5 | `dashboard/system_routes.py:180 update_config` | `open@230`+`yaml.dump` | **dashboard** | HTTP，仓内零消费者；自带与网关**不同**的白名单（`strategies.`/`currencies.`/`dashboard.` 前缀） |

物理证据（绕开 #288 身份缺口，不依赖任何日志 sink）：`config.yaml` mtime **2026-11-22 14:49:19**，
git 末次提交 `ca441e4 2026-11-22 14:58:29`；`config_versions/` 最新备份 **10-20 19:19:34**（94 个文件）
⇒ 今日无一次 W1–W5 落盘，且 W1/W2 自 10-20 未跑过（顺带：30 天备份清理只在 `persist_config` 内部执行，它不跑目录就只增不减）。

危害按「能否静默改变下一笔下单的输入」排序：① **W1 用 init 快照把整棵 `strategies` 子树＋`trading.*`＋
`currencies.tier{1,2,3}_settings` 全量覆盖**，scheduler 可达 ⇒ 快照之后由 W4/W5/人工编辑的磁盘值会在下次优化落盘时被**静默回退**
（与 #251/#252 定性的「自适应层写的是快照字典」同病根，这次落在磁盘）；② `dynamic_allocations` 20 个无主写点直进仓位分配；
③ AGI symbol 旁路绕过网关写 live config 且即时生效；④ W4/W5 跨进程 `open(...,'w')` 截断式写（半写即清空配置文件）；
⑤ **同名 `rollback_config` 语义相反**——`StrategyManager.rollback_config`（`:1257`）只走 `hot_reload_config`
⇒ **改内存不改磁盘**，`StrategyOptimizer.rollback_config` 只 `copy2` ⇒ **改磁盘不改内存**（自己打印「需重启才生效」），
而看板两个回滚出口各调一个；⑥ `audit.jsonl` 被测试写 ⇒ 不碰钱，但「谁暂停了策略」不可答。

### 4. 进程内 live config（#257 有了分子）

`strategies_direct_write` 20 命中 ⇒ 活对象 **10**（sanctioned 2，全在 `core/strategy_manager.py:1196/1198`；
bypass 8：`analysis/ab_testing.py:221`、`analysis/strategy_optimizer.py:882`、`dashboard/ops_data_routes.py:340/342/343`、
三个策略 mixin 的 `apply_param_update`）；`strategies_update_call` 2 ⇒ sanctioned 1 ＋ bypass 1
（`risk/adaptive_controller.py:1108`）；`dynamic_allocations_write` **20 条全部 bypass、零 sanctioned 所有者**
（`risk/_adaptive_sizing.py` 7、`risk/_adaptive_signal_relaxation.py` 3、`risk/adaptive_controller.py` 7、
`analysis/contribution_analyzer.py:202`、`risk/_adaptive_capital_utilization.py:625`、`risk/_adaptive_orphan_positions.py:561`）。
`hot_reload_config` 调用点 5 处，**2 处依赖 `trigger_validation` 默认值 True**
（`analysis/strategy_optimizer.py:910`、`orchestration/scheduler/_decision_loops.py:332`）——默认值即策略，读码人看不出这两次会触发校验；
另 2 处显式 `trigger_validation=False`（`core/strategy_manager.py:1270` 回滚、网关 `rollback()`）⇒ **回滚一律不过守卫**。

### 5. 两份账本与网关（#305/#307）

| 账本 | 状态 |
|---|---|
| `data/adaptive_tuning_ledger.json` | 容器键仅 `['cooldown','ledger']`；50 行；`written_at`/`retention`/`dropped_rows` **KEY_ABSENT**；`pid` 全 None；末行 04:44:32；mtime **08:07:42＝早于 boot 08:10:55**；来源 `execution_quality` 28／`auto_tune` 22 |
| `data/parameter_write_audit.jsonl` | 1,928 行；mtime **11-21 19:40:54（冻结 3 天）**；`param` **100% leverage**；`source` **100% agi_param_adaptation**；`result` applied 794／rejected_cooldown 1031／failed 103；`request_id` 恒 null |

同一时刻 `data/strategy_manager/state.json` 心跳 age **14.9 s**（< 2×60 s）⇒ `engine_writer_alive=True`。
所以「账本没新行」＝**没有写事件**，不是「写者死了」；反之 `written_at` 缺失也不等于坏。
**事件门控的时间戳不能当存活信号**（#305），它与 #265（mtime 会被 state-guard 字节相同重写，故也不是存活信号）
是一枚硬币的两面 ⇒ 账本要同时落 `last_event_at` 与 `writer_heartbeat_at`，读者比二者差。

### 6. 生命周期审计写主归因（#304，两路同时成立才敢下结论）

`kernel/strategy_audit.py:37` 的 `log_path` 是 CWD 相对默认参数、**不可注入**；`load_from_file()`（:132-161）
让每个新进程从磁盘末条续上 `_prev_hash` ⇒ **`verify()` 的 `valid=True` 只证链连续，不证只有一个写主**。
今日 16 行（5 pause＋5 exit＋6 prelaunch_allow）里 **10 行命中 fixture 签名**（00:58/10:01/10:19/12:09/12:38 成对），
而这 10 行在 6 个实盘 sink（308,713 行）内**配对 `AUDIT [...]` INFO 行 = 0 条**；未签名 6 行**逐条有配对**
（08:11:11×3、08:12:25、08:12:46×2）⇒ 结论＝**测试会话写入**（内容签名＋日志配对，#289/#297 口径）。
历史侧 `duplicate_event_id` 148 行、`哈希链断裂` 57 处（并发追加才断，顺序重启无缝续链）互证多写主。
行字段集**没有 `pid`**，故本轮所有归因都靠内容签名而非身份字段（#288 未装载）。

### 7. 实盘事件计数（#259 第二写门今日确未开）

boot 起点取自今日首条「P12: State loaded」＝**08:11:02**；4 个实存 sink 共 **313,142 行**，
正例对照 `AUDIT [prelaunch_allow` 命中 **18**（boot 后 6）⇒ 扫描有效。
七个 hot_reload/闭环指纹全部 `all_day=0 since_boot=0`，历史正例 4081/317/148/189/53/16 说明字面量本身可命中；
`auto_tune_skip` 82（全日）/15（boot 后）。**但 `hot_reload_failed` 与五个 `cfgw_*` 字面量历史 0 正例**
⇒ 它们的「0」不得读作「未发生」，须先补可证伪正例（列入 B0）。
看板进程在跑但 `dashboard_api.py` 里没有 `logger.add` ⇒ W4/W5 的行落哪个 sink 未证，其「0」只读作「本窗未见」。
历史窗分母：7,800,600 行 / 27 文件 / 覆盖 20261025→20261124（含轮转 zip）。

### 8. 设计（`docs/config_write_owner_plan.md`，只给判据不给码）

权威面矩阵：`config.yaml`→唯一 writer＝补接线后的 `persist_config_yaml`，W1/W4/W5 改**带来源的 diff 申请制**；
engine live config→唯一入口 `hot_reload_config`，`dynamic_allocations` 20 点收敛到 `risk/dynamic_allocator` setter、
AGI symbol 旁路进门；dashboard 侧**明确不拥有**运行时参数权威（W5 只写盘＋发事件）；两份账本合一或强制互认 `request_id`；
`audit.jsonl` 路径可注入＋行内 `pid`/`writer`＋新 session 段（保留链连续但不伪装单写主）。
分 **B0 可见性 → B1 路径与原子性 → B2 写主收敛 → B3 账本合一**，
每批独立可回滚；**B1 须在 r71＋r72 激活批之后**（#288 身份装载后才能验证新写主归因），
**B2 含真实行为改动（W1 不再全树覆盖＝优化结果不再自动落盘）须运营者签字**，且任何触碰
`services/regime_arbiter.py` 行为的一批必须同批带上 #287。

### 9. 本轮登记与更正

新登记 **#304**（审计路径不可注入⇒测试写实盘）、**#305**（`written_at` 事件门控≠存活）、
**#306**（复杂度门禁 BOM 失明，1,208 行文件在函数分母里隐身）、**#307**（网关死门＋symbol 旁路＋
白名单无自适应键＋账本冻结）、**#308**（五个非原子 config.yaml 写主跨 2 进程＋同名 rollback 二义）、
**#309**（探针自捕 9 项：ast.walk BFS、接收者未解析即丢、callee 默认参数、嵌套下标、ANSI 前缀失明、
`_call_name` 只取末段致谓词静默空返回、行数口径与门禁不同源、两处 JSON 键名靠猜、
**「同函数体」合取≠「同目标」**）。
**核心教训两条**：探针给的**假写主**比漏掉的写主更危险（它会让人去修一条不存在的旁路）——
`start.py::main` 就是这样一条假阳性（`"config.yaml"` 在预检 dict，真正写的是 `data/startup_status.json`）；
静默返回空的谓词与正确的谓词**输出完全一样**，所以合取谓词的正例必须同时验「命中」与「不多命中」。

### 10. 资金面（只读，零动作）

14:20 复核：心跳 pid **65972**、age **0.4 s**、uptime **22,148.5 s** ⇒ boot 08:10:59 以来**无计划外重启**；
`risk_status.json` 14:19:23 由引擎按节拍写、`is_paused=true` **保持**（运营者决定②）、
`current_drawdown=0.004320`、`effective_peak=30.028376772379342`、`writer=None`
（r72 未装载，与「键缺失≠值为否」判据一致）；`kill_switch_state.json` **mtime 11-23 14:25:37 未变、`enabled=false`**；
`active_orders=0`、今日成交 **0 笔**（分片同 0）、`order_attempts` 今日 **8,398**
⇒ 「限流开仓」姿态未变，不是无资金（11-24 00:18:03 注资后 equity≈29.5 ≥ 5.00 最小名义）；
`backup_state.py --label pre_regression_r73` 14:19:03 **VERIFY OK**（trading.db 93,405,184 B integrity=ok、
orders.db 10,756,096 B integrity=ok、45 json）。**未注资（#255）、未解除暂停、未重锚峰值、未动 KillSwitch、无安全削弱类改动。**

### 11. 收口期第一次回归红：背书作废 → #311/#312（本轮自己的码，不是被测系统）

**读数顺序即结论**（#290/#299 同课：先红后绿，反读就变成「本轮绿了」）：

1. 14:19:14 STAMP（`commit=677f35b`，`files=1019`）→ 14:24:38 汇总行
   **`1 failed, 6993 passed, 49 warnings in 324.09s`**（`docs/ops/_r73_regression_1st_red.txt`，原件已改名留证）
   ⇒ **该份背书作废**，不能用它闭环。r72 的 6,994 与本轮的 6,993+1 总数相同＝同一批用例，
   不是有人删了测试。
2. 唯一红：`tests/unit/test_r72_arbiter_visibility_272.py::test_272_route_returns_the_audit`
   `assert body["window"]["rows"] == 1` → **0**。隔离复跑同一红（4.51 s，非顺序串用）。
3. **机制是时间，不是代码**：`dashboard/regime_arbiter_routes.py:121` 调
   `collect_arbiter_audit` **不传 `now=`**，于是 `core/arbiter_audit.py:138 moment = now or datetime.now()`
   把窗对齐到墙钟；而用例把夹具 ts 写死成 `datetime(2026, 11, 24, 12, 0, 0)` ⇒ **只在 12:00–13:00 之间为绿**。
   r72 12:1x 绿、本轮 14:19 红，中间没有任何 .py 改动（工作树只有 .md）——这是 **#227 的复发**，
   而且复发在写下「#227 教训」那一轮的代码里。生产行为（按真实时刻算窗）是对的，**错的是用例**。
4. 新判据先证它能红：`test_272_route_cases_never_hardcode_a_calendar_now` 改前实测红，
   并且**一次点出全部 3 个同形用例**（不只是红的那一个）：
   `test_272_route_returns_the_audit:524`、`test_272_route_clamps_window_and_tail:548`、
   `test_272_route_writes_nothing:568`。改后整文件 **38 passed**（37＋1 新判据）。
   修 d1956a8 **只动 `tests/`**：三处换 `_route_now()`（墙钟相对，`now-30 s`），零生产代码改动。
5. **同形潜伏（登记未红）**：`tests/unit/test_258_adaptive_audit.py:41 NOW = datetime(2026, 11, 23, 21, 30, 0)`
   喂的也是不传 `now=` 的路由（`dashboard/adaptive_audit_routes.py:121`）；本轮没红的原因是它只断言
   `ledger.rows`（tail 计数）与 `status ∈ {…}`，而 `moment` 在那条路径上只做读盘参数不做窗过滤
   （`core/adaptive_audit.py:777-796` 逐条核过）⇒ **潜伏而非现行**。`tests/unit/test_r71_probe_window_kit_289.py`
   用 `datetime.now() - timedelta(...)`（正确形），`test_global_risk_231_*` 的日期是显式实参——都排除。
6. **#312（新登记，资金面无关但影响归因）**：同一次隔离跑里 state-guard 报
   `risk_status.json<-polluted_not_restored`，而读它时 mtime 是 **3 秒前**（14:26:14），值从
   0.004320 漂到 0.005487、`is_paused` 仍 true ⇒ 写主是引擎，不是测试。机制＝
   `tests/conftest.py:_LiveWriteSampler` 要「会话内 mtime 改过 **≥2 次**」才判 `live_owned`，
   而 `risk_status.json` 节拍 30–60 s ⇒ **4.5 秒的会话结构上永远采不到 2 次**，阈值分母里没有
   「会话时长 / 写主节拍」两项（#123 只把 monitor/enterprise_sync/startup/metrics 移进 `_NEVER_TOUCH`，
   `risk_status`/`kill_switch` 按资金面要求必须继续快照，不能同样豁免）。取向＝**只加披露不改分类**；
   属安全相邻，留给单独批并先请运营者确认。

### 12. 二跑背书（首跑作废之后，14:29:56 → 14:38:2x）

1. STAMP `2026-11-24T14:29:56 commit=d1956a8 files=1019` ⇒ 汇总行（`docs/ops/_r73_regression.txt`
   与包装器 `SUMMARY:` **逐字节相同**）**`6995 passed, 48 warnings in 509.28s (0:08:29)`**，`.err` 0 字节。
   背书只取汇总行：包装器那行 `exit=` 仍是空（**#137 未修**，`$pi.ExitCode` 不可信），
   `priority=BelowNormal` 已核（#52/#141 的争用前提照旧成立）。
2. **计数自证**：r72 总体 6,994 ＝ 首跑 6,993 passed＋1 failed ⇒ 同一批用例；二跑 6,995 ＝ 6,994＋1
   （#311 那条 AST 判据）。零 failed，无跳过口径变化。
3. **脏手检查两路**：包装器自带 `[py-mutation-guard] CLEAN …（起点 14:29:56 commit=d1956a8）`，
   我又按 §九十五·11 首跑那次输出块被截的教训手查一遍
   `scripts/ops/py_mutation_guard.py check --marker` ⇒ **CLEAN rc=0**；另用 mtime 反查
   「14:29:56 之后被保存过的 .py」= **空集**。首跑的 STAMP 位点（`.err`、`.mutation-marker`、
   原始汇总行）与二跑原件一并入库。
4. **告警数 49 → 48 不作解读**：state-guard 的告警条数在 #312 口径下不是稳定计数（同一文件在两次
   会话里可被判成不同归属），差额未归因 ⇒ 记「未归因」而不是「改善」。
5. 回归后资金面只读复核（14:39:0x）：`main.py` 只有 2 个进程——真引擎 pid **65972** 与 venv 桩 **70016**，
   均起于 **08:10:56** ⇒ 全程无重启；`is_paused=true` 与 `pause_reason`（drawdown 0.7007）原样保持，
   KillSwitch `enabled=false` mtime **11-23 14:25:37** 未动；`profit_lock_state.json`、`test_created.json`
   在 `data/` 不存在。
6. **本轮收口期又自捕一处探针缺陷（#309/#184 同族）**：第一次进程普查把内联码里的 `main.py` 字面量
   直接喂给 `psutil` 的 cmdline 匹配，于是**匹配到探针自己**，读数 4 个进程（含我这条命令的 bash 包装）；
   改成运行时拼接 `'main'+'.py'` 后同一判据读出 2 个。这正是台账里「双引擎误判」（#184）的机制，
   本轮在自己的收口脚本里再现，判据＝**进程谓词必须排除自己（`os.getpid()`）且不得含可自匹配的字面量**。

### 13. next

1. **B0 可见性批**（零行为改动，可与激活批解耦先做）：把 P1′/P5 谓词固化成常驻门禁，给六个历史 0 正例的
   字面量补可证伪正例，并给 `config.yaml`/`config_versions/` 的 mtime 加只读出口。
2. r71＋r72 同批激活（**重启由运营者下令**）→ 激活后才能做 B1（路径与原子性），因 #288 身份认领在装载侧才有写主归因。
3. B2/B3 待签字；已签字项 ③#275 ④告警凭据（#148/#241）⑤#139 ⑥遗留 ⑦#286 按依赖插入。
4. #296（本地领先 origin）仍开放：六道 CI 门禁当前是手工单点。

---

## 九十六、第 74 轮·判据常驻化（#311 全域 ＋ B0 谓词门禁）：**一次性普查的结论是带日期的读数——它会不会自己烂掉，取决于它有没有分母**

### 1. 结论（一句一条）

1. **本轮零生产码改动**（`git diff --name-status 79f2871..HEAD` 实测 20 个文件＝`docs/` 14 ＋ `scripts/` 3 ＋
   `tests/` 3，生产目录 **0**），资金面零动作，未重启。取向仍是**接线而不是加严**：本轮没加任何拦截、没动阈值、
   没动判定分支，做的只有一件事——**上一轮得出的判据，明年还成立吗**。
2. 一次性普查的结论会以三种方式无声烂掉：**分母缩了**（某类文件不再被扫，命中数照旧、结论照旧）；
   **分子漂了**（新增写主没进注册表，闭集在事实上变成开放集）；**判据空了**（谓词静默返回空集，与「确实没有」
   在磁盘上长得一模一样，#309/#303/#245 家族）。所以常驻化＝**三条轴各做一个门禁**，不是把 r73 的输出复制一遍。
3. **#311 常驻化（`44c75bf`）**：判据从「r72 那一个文件」扩到全 `tests/unit`，分母 **files=380 / parse_fail=0 /
   route-drivers=9**，「写死日历时间 ∧ 驱动路由」命中 **0**；`[SCOPE]` 把「本轮从 3 个站点收窄到 0」本身做成读数。
   生产侧 2 个省略 `now=` 的接线点（`dashboard/regime_arbiter_routes.py:121`、`dashboard/adaptive_audit_routes.py:121`）
   进了 `coupled_routes()` 注册表 ⇒ 第三个接线点出现即判红。
4. **B0 常驻化（`759b468`）**：`tests/unit/test_r74_census_predicate_gate_309.py` 37 条把 r73 普查的三条轴钉成代码
   ——分母＝冻结基线（493 / 249,844，**读基线 JSON 而非写死数字**）、分子＝三张闭集注册表（5 个 `config.yaml` 写主 ＋
   5 个 `hot_reload_config` 调用点 ＋ 20 个 `_dynamic_allocations` 活写点）、可证伪性＝14 个实盘计数字面量各有合成正例、
   互不碰撞、且必须仍住在它申报的那个生产源文件里。
5. **本轮唯一的真发现是 #316**：`hot_reload_success` 与 `auto_tune_skip` 两个键的字面量各住在 **≥2 个生产文件**，
   ⇒ 它们的计数**不能归给单一路径**；更糟的是 `auto_tune_skip` **名不符实**——`Auto-tune ` 前缀同样匹配真实调参行，
   所以那个数一直是「Auto-tune 活动总数」而不是「跳过次数」，也**不得**与 #248 的「闭环零样本确认」互证（两个分母）。
6. 背书 **`7040 passed / 0 failed / 48 warnings in 601.80s`**；计数自证 6,995（r73）＋ 45（本轮两条门禁
   `--collect-only` 实测 45 collected）＝ **7,040 精确对上**。

### 2. #311：把只抓到一个站点的判据扩到全域，并让「作用域收窄」可见

1. 权威谓词在 `scripts/ops/_r74_calendar_coupling_census_probe.py`：同一文件内「出现 `datetime(年,月,日…)` 字面量」
   ∧「驱动某个路由」才叫耦合。取证 `docs/ops/_r74_calendar_coupling_census.txt`：
   `files=380 parse_fail=0 route-drivers=9 hits=0`，另有 `[PRODUCTION] 36 个路由文件 / 2 个接线点`。
2. **为什么必须写 `[SCOPE] 3→0`**：命中 0 有两种成因——真的没有，或判据不再看得见它们。r73 修的那 3 个同形站点
   （`d1956a8` 的 AST 判据点出的 3 处）如今是**绿色但不在判据视野内**的历史，若不逐名登记，下一次同名回归会读成
   「全新缺陷」而不是「老病灶复发」。取证里那条 `[SCOPE]` 就是这个登记。
3. **正证**（`scripts/ops/_r74_route_clock_proof_probe.py` → `docs/ops/_r74_route_clock_proof.txt`）：路由不接 `now=` 时，
   同一个夹具的 mtime 锚点让 `stale` 判据从 age **5.0 s** 翻成 **65,062.6 s**（阈值 180）⇒ 这不是理论风险，
   r73 的 `test_272_route_returns_the_audit` 就是它的第一份实盘红证。
4. **改前红证 `docs/ops/_r74_gate_pre_fix_red.txt` = 2 failed / 3 passed，两条红都是我的探针自己**：
   ① 普查判据把探针文件本身算成站点（#313 自匹配同族；修＝先包含后排除 `if name in pinned: bad.add(name)`）；
   ② `[SCOPE]` 收窄未登记。⇒ 常驻门禁 `tests/unit/test_r74_calendar_coupling_gate_311.py`（8 条）。
5. **孪生潜伏点已核**：`tests/unit/test_258_adaptive_audit.py:41` 的 `NOW` 也喂给一个不接 `now=` 的路由，但它今天
   不红，原因逐行查过（`core/adaptive_audit.py:777-796` 的 `moment` 在那条路径上不做窗过滤）。**「今天不红」≠「无害」**，
   已列入 §8 next，与本批解耦。

### 3. B0：三条轴各自成为门禁（`tests/unit/test_r74_census_predicate_gate_309.py`，37 条）

1. **轴一 · 分母同源**。门禁不许另起一次 glob，`_texts()` 直接复用探针的文件清单，并断言普查面等于
   `scripts/complexity_baseline.json` 的 `file_count`/`total_loc`（实测 493 / 249,844），`parse_errors`/`read_errors`
   必须 `[]`；`test_306_bom_files_are_still_parsed_not_skipped` 再逐个证 BOM 文件真被解析（#306 病根）。
   成本纪律：`classify()` 单跑 **15.7 s**，`pyproject.toml` 的 `timeout = 60` 会杀掉它 ⇒ 结果缓存到模块级
   `_CACHE`，触发普查的用例标 `@pytest.mark.timeout(300)`。
2. **轴二 · 分子闭集，且棘轮是双向的**。`config.yaml` 写主 5 名逐名钉住；另加一条「含 CWD 相对量的文件数恰为 5」，
   于是**新增写主判红、把某个写主修好也判红**——修好必须显式摘牌，这正是 #309 说的「闭集不登记就等于开放集」。
   `hot_reload_config` 调用点 5 处（#259）、`_dynamic_allocations` 活写点 20 且 `note` 集合恰 `{bypass}`、
   `excluded:` 前缀 0 条（#257）。
3. **轴三 · 每个「0 命中」都必须能被证伪**。14 个 `LIVE_FINGERPRINTS` 字面量，每个由一条合成日志行**恰命中 `{key}`**；
   再加互斥性（无重复、无子串对、无关行必空集）与来源活性（字面量仍住在申报的生产文件里，查找范围只限
   `collect_production_files()` 以免 #313 自匹配）。合成行的时间戳取**挂钟**——本轮 #311 刚立的规则，
   立刻被 B0 自己的门禁用上。
4. **多源歧义判据两侧都判**：某字面量若 ≥2 源却未声明 ⇒ 红；已声明但实际不再多源 ⇒ 也红。只判一侧的话，
   声明本身就成了下一条会过期的注释。

### 4. 首跑红只红出一条真缺陷，而且它改的是读法不是代码

1. `docs/ops/_r74_b0_gate_pre_fix_red.txt` = **1 failed, 36 passed in 19.56s**，红的用例是
   `test_309_multi_source_literals_are_declared_ambiguous`，报出 `['auto_tune_skip', 'hot_reload_success']`。
2. 这不是假阳性，两处都是真的：`core/strategy_loader.py:1455` 也打 `… config hot-reloaded`（不带 `reason=`），
   而 `core/strategy_manager.py:1217` 那条带 ⇒ 「`hot_reload_success` 计数」含加载器自己触发的重载，
   **不等于** `hot_reload_config()` 走了一次；`risk/adaptive_controller.py:1063/1077/1088/1097/1103` 的
   `min_signal_quality … -> …` 也命中 `Auto-tune ` 前缀 ⇒ 该键一直是活动总数。
3. **修法只在探针**：`AMBIGUOUS_LITERALS` 补两条声明，普查输出加行内 `⚠ 歧义（该计数不可归给单一路径）`，
   取证 `docs/ops/_r74_b0_census_rerun.txt`（rc=0，自证 `valid=True`，`files=493 lines=249,844 ast_nodes=1,467,158
   parse_errors=0`）。生产零改动，r73 关于 #259「今日 0」的方向结论不变，变的是**它允许被读成什么**。
4. 绿证 `docs/ops/_r74_b0_gate_green_proof.txt` = **45 passed in 31.98s**（gate 309 的 37 ＋ gate 311 的 8）。

### 5. 本轮我自己的四处缺陷（前两处写码阶段就抓到，不算红证，但登记）

1. **一条恒真断言**：`assert den["bom_files"] == probe.classify()[1]["bom_files"] or True`——`or True` 使判词永远成立，
   而它旁边那次调用还顺手把 15.7 s 的普查**又跑了一遍**（一个坏门禁外加一笔无谓成本）。删。
2. **参数化用例把模块常量当默认参**：`def test_...(key, sources=FINGERPRINT_SOURCES)` 让默认值可变且与判据脱钩。
   改成用例体内读模块常量。
3. **我按 `recv_class == "live_config"` 断言 20 个分配写点，实际是 `live_instance_attr`** ⇒ 重写为**用探针自己的
   活体谓词**（`note` 不以 `excluded:` 开头）＋ `note` 集合恰 `{bypass}`。规则：**判据只能有一份实现**，
   门禁复制一遍谓词＝制造漂移（#309/#283 同族）。这条红发生在写码阶段，因此**不在**已入库的红证文件里
   （那份红证是修好之后的首跑），此处如实说明。
4. **回归包装器的 `CHECK` 块这次仍未落进 `.txt`**（只有 marker 文件），于是 r73 立的「手查守卫」从可选变例程——
   本轮照矩跑了 `check --marker`（CLEAN rc=0）＋ mtime 反证。**结论：包装器 stdout 截断是重复现象，不是偶发**，
   #146 的根因仍未定位。

### 6. 门禁与背书

1. 四道门禁 STAMP 前后全 PASS 且**基线未动**：`complexity_freeze PASS 文件=493 LOC=249844`、
   `architecture_metrics PASS 包=21 环=1`、`dependency_guard PASS 反向边=0`、
   `blocking_rest_guard PASS 存量=8 敏感方法=40`。
2. **超长函数本次不重测**，理由说清楚：生产文件变更数＝0（§1.1 的 `git diff` 实测）＋ 冻结口径同值 ⇒
   被计数的那批函数所在源文件逐字节未变，r73 的 101 仍是 101。**「不必测」是推论，推论的前提写在上面**，
   否则就又成了一条无分母的 0 命中。
3. 背书：**`7040 passed / 0 failed / 48 warnings in 601.80s (0:10:01)`**，原件 `docs/ops/_regression_20261124_160537.txt`
   （`.err` **0 字节**）；STAMP `2026-11-24T16:05:37`（marker `commit=759b468`、`file_count=1023`）；
   汇总行**候选集合大小＝1**，逐行扫描与 `Select-String` 同一行（双路一致，#146）；
   `REGRESSION-FAILED`／`NO-SUMMARY`／`ENDORSEMENT-VOID` 三标记 grep 计数 **0**；`exit=` 仍为空，故未拿退码当判据（#137）；
   `priority=BelowNormal` 前提照旧（#52/#141）。
4. 脏手两路：`scripts/ops/py_mutation_guard.py check --marker` ⇒ **CLEAN rc=0**；mtime 反证
   「1023 个被跟踪的 `.py`／基线文件里 STAMP 之后保存过的」＝ **0 个**（#236）。
5. 告警数 48（r73 二跑同为 48）不作改善解读：#312 口径下 state-guard 的告警名单不是稳定计数。

### 7. 资金面（只读，零动作）

1. 引擎身份：`main.py` 进程 2 个——真引擎 pid **65972** 与 venv 桩 **70016**，均起于 **08:10:56** ⇒ **r73＋r74
   两个回归窗合计约 8 小时无计划外重启**。普查按 cmdline 参数末段判 `main.py` 并排除 `os.getpid()`，
   避开 #313 的自匹配。
2. `is_paused=true` 保持（您 11-24「保持暂停」）；`risk_status.json` 由引擎按节拍写（age **8.3 s**，
   `current_drawdown=0.003562`、`effective_peak=30.0284`、`writer=None`）——`writer=None` 与「r72/r73 未装载」一致，
   **不是未修的缺陷**。
3. KillSwitch `enabled=false`、mtime **11-23 14:25:37** 未动；本轮 0 笔订单；备份
   `backup/pre_regression_r74_20261124_160431` VERIFY OK 且 `active_orders=0`；未注资（#255）、未解除暂停、
   无安全削弱类改动。
4. **B0 第三条（`config.yaml`/`config_versions/` 的 mtime 只读出口）刻意未做**：那是新的读侧出口，
   与写主收敛（B1）的权威路径改造是同一件事的两半，拆开做会留下「路径还是相对的」的半截口径 ⇒ 并入 B1 批。

### 8. next

1. **r71＋r72＋r73 同批激活（重启由运营者下令）**；激活后按 §八十九第 8 节 7 条判据复测
   （`GET /api/regime_gate/arbiter` 的 `fold.verdict`、`sizing_config.shape`、`drawdown_basis.denominators`、
   audit `verdict.gaps` 三句分流是否不再打反向结论）。
2. 装载后做 **B1：#257/#259/#282 实施**（单写主＋原子写＋权威路径；**前置 #288 引擎身份认领**——
   r73 已证明没有 writer 字段就无法归因）；B0 第三条随批带上。
3. #311 后续：修 `test_258_adaptive_audit.py:41` 的潜伏 `NOW`；把 #313「进程谓词必须排除自己且不得含可自匹配字面量」
   做成常驻判据（本轮已在两处实证）。
4. **#312 仍按承诺只披露、不重分类**（改判会动资金面保护阈值 ⇒ 待签字批）。
5. 已签字项按依赖插入：③ #275 ④ 告警凭据（#148/#241）⑤ #139 ⑥ 遗留 ③⑤⑦ ⑦ #286；#296 仍开放（CI 六道门＝手工单点）。

## 九十七、第 75 轮·B1 实施（路径权威化 ＋ 原子门）＋ B0 第三条款 ＋ #309 棘轮正式摘牌：**「不会写出半份配置」是可以证明的，「只有一个写主」不是本轮该证的**

### 1. 结论（一句一条）

1. **本轮是真改生产码**（8 个文件），取向仍是**接线而不是加严**：不收敛写主数量（那是 B2，须签字）、不动任何判定
   阈值/下单语义/KillSwitch，只把 #282 设计里 B1 的定义逐字落地——**路径权威化**（写主写的必须是装载器读的那份文件）
   ＋ **原子落盘**（读者永远看不到半份 YAML）。已提交未装载：r71＋r72＋r73＋r74＋r75 **五轮同批待重启**。
2. **`config.yaml` 写主正解从 5 变 0**：`[P1:config_yaml_writer]` 这条 CWD 相对裸落盘判据，r73 普查读出 5，本轮修完
   读出 **0**（`docs/ops/_r75_b1_census_after_fix.txt`，rc=0、`.err` 0 字节）。这是 r74 立的**双向棘轮预告过的红**——
   修好并正式摘牌，而不是绕过；r73 的 5 名名单留在门禁里当反向棘轮（任一写主退回裸落盘即红），后继闭合集「原子门写主
   恰好 5」只在 r75 门禁判一次（#309：判据不许有两份实现）。
3. **#318 是本轮新抓的安全缺陷，且它是门禁之前的读法漏掉的**：`dashboard/param_opt_routes.py:327` 把请求体 `version`
   原样交给 `rollback_config`，而后者做的是 `os.path.join("./config_versions", version_filename)`——`os.path.join` 遇到
   绝对路径**直接返回它**、`..` 同理越目录 ⇒ 「回滚一个配置版本」这个动作可以把任意可读文件覆盖到 `config.yaml`，
   下次重启就装载那份 ⇒ 整栈起不来。现由 `_version_inside()`（`name == basename(name)` ∧ realpath 父目录必须等于版本
   目录）拦下，正反例都在门禁里。
4. **B0 第三条款随 B1 一并交付**（r74 刻意不单独造读侧）：`core/config_file_audit.py`（97 LOC，口径＝
   `complexity_baseline.json` 的每文件 LOC）只读四态 `ok / missing / empty_versions / stat_error`，经
   `GET /api/config/file_status` 出口；异常一律退 200 并把「读不到」写进 `state`，不变裸 500（#272/#263 契约）。
5. **我自己的两处洞都在取证面**：`config_path_census()` 首版把空清单传进去 ⇒ `files_scanned=0/offenders=[]`，与
   「全部已收口」在磁盘上**同形**（#303 空谓词家族）；首版路径量谓词把字典键/JSON 键也算成路径量 ⇒ 谓词移进探针、
   按位置分桶、散文单独报数。
6. 背书 **`7055 passed / 0 failed / 48 warnings in 725.36s (0:12:05)`**；计数自证 7,040（r74）＋ 15（本轮新门禁文件
   `test_r75_config_writer_b1.py` 15 条）＝ **7,055 精确对上**。

### 2. 交付：五个写主、一把尺、一个原子门

1. **权威路径**：`configs/settings.py` 新增 `config_yaml_path()` / `config_versions_dir()`，**与 `load_config()` 用同一个
   resolver**（同一把尺），不是另算一遍——否则「写到装载器读的那份」这句话仍要靠人肉约定维持。
2. **原子门**：`utils/atomic_writer.py` 新增 `atomic_write_yaml()` / `atomic_copy()`：mkstemp 同目录 → flush＋fsync →
   有界重试 `os.replace`（沿用 #89 的 WinError 5 教训）→ finally unlink。
3. **五站接线**：W1/W2 `analysis/strategy_optimizer.py`（persist/rollback）、W3 `core/strategy_manager.py`
   （persist_config_yaml）、W4 `dashboard/ops_data_routes.py`（toggle_strategy）、W5 `dashboard/system_routes.py`
   （update_config）；另修 `backtest/backtest_engine.py`——它的 CWD 相对探测失败会**静默以空配置跑回测**，那是把
   「路径不对」读成「配置就是这样」的第二个入口。
4. **崩溃注入正证**（不是「看起来没问题」）：对 4 个落盘站点各注入 `yaml.dump` 抛错，权威 `config.yaml` 与 CWD 陷阱件
   均**逐字节不变**、无 0 字节残件；模块级 autouse `sha256`＋`mtime_ns` 守卫证明这 15 条用例**一条都没碰实盘配置**
   （#301 的窗采样口径在写侧的同族用法）。

### 3. 改前红证（#236 家族）与摘牌的具体形状

1. `docs/ops/_r75_b1_pre_fix_red.txt`：修之前 **13 failed**，每条都在修之前跑红；改后两文件 **52 passed**
   （r75 的 15 ＋ r74 B0 门禁用新正解重跑的 37）。
2. 摘牌不是删注册表：`test_r74_census_predicate_gate_309.py` 里 `CONFIG_YAML_WRITERS_R73` 保留为**反向**判据
   （名单里那 5 个站点若再出现裸落盘即红），正向判据换成「恰为 0」＋「原子门写主恰为 5」。

### 4. 本轮我自己的两处缺陷（都是取证面，不进背书数字）

1. **空谓词**：普查入口 `config_path_census()` 收到空清单时返回一个「看起来全绿」的结构。修＝入口形状本身做成判据
   `test_b1_census_default_entry_is_not_hollow`，并带反证前提：若空清单竟产生非零分母，则本轮判词作废。
2. **谓词过宽**：首版把 `{"./data": ...}` 这类字典键、JSON 键也计成路径量。修＝谓词下沉进探针
   `scripts/ops/_r73_writer_census_probe.py`，按位置分桶并报**独立分母**：`files_scanned=494 path_sites=2
   authority_sites=3 prose_sites=3 offenders=0`——散文（如「该路径是相对的」这类叙述）单独报数不判红，
   因为引用一个路径正是为了说它不该那样写（r72 计数的 14 条反例散文同族）。

### 5. 门禁重锚：每次都带理由，不拿白名单当结论

1. 复杂度冻结 493 / 249,844 → **494 / 250,142**（＋1 文件＝`core/config_file_audit.py`，97 LOC 与基线口径同尺）；
   超长函数 **101 不变**（新增函数无一越过 150 行线）。
2. 架构门禁新增两条包边 `analysis→configs`、`dashboard→utils`，**环数仍为 1**。这两条边是 B1 定义本身要求的
   （权威面住在 `configs`、原子门住在 `utils`）；是否合并成单一 writer 模块＝B2 的问题（那才是收敛写主，须签字）。
3. 门禁报的 `[C] register_routes 224→249 / 372→378` 登记为**拆分债务 #321**——重锚不使它消失，只是不再挡住本轮。

### 6. 不 silent 的行为变化四条（本轮改动的全部可见副作用）

1. W1/W2 **备份失败即放弃写**（原形状是先覆盖再尽力备份）：宁可这次不持久化，也不要写出「改了但无从回滚」的状态。
2. W4/W5 原子门失败回 500，响应体带 `applied_in_memory` 明说「磁盘未改、内存已改」；内存改动**不回滚**
   （回滚会把并发读者已经拿到的值再翻一次），改为把分歧如实报出。
3. 回滚路由越目录从「照做」改「拒绝」（#318）。
4. 本轮 0 笔订单、未解除暂停。

### 7. 背书与取证面

1. **`7055 passed / 0 failed / 48 warnings in 725.36s (0:12:05)`**，原件 `docs/ops/_regression_20261124_173624.txt`
   （`.err` **0 字节** ＋ `.mutation-marker`：STAMP 17:36:24、`commit=9d5a984`、`file_count=1025`）。
2. 汇总行候选集合＝**1**，逐行扫描与 `Select-String` 同一行（双路一致，#146/#137）；
   `REGRESSION-FAILED`／`NO-SUMMARY`／`ENDORSEMENT-VOID` grep 计数全 0；`exit=` 仍为空 ⇒ 从不拿退码当判据。
3. **本轮 runner 的 `CHECK`/`SUMMARY` 块罕见地完整落进 `.txt`**（r73、r74 连续两轮被截断）⇒ #146 的根因仍未定位，
   所以手工 `py_mutation_guard.py check --marker`（**CLEAN rc=0**）＋ mtime 反查（**1025 个跟踪 `.py`/基线里
   STAMP 之后保存过的＝0**）**仍是常规而不是兜底**。
4. 台账行 103 条、列结构全规范（未转义竖线恒为 5）；证据引用在**提交之后**用 `--evidence` 量（#299 读序教训）。

### 8. 资金面（只读，零动作）

1. `is_paused=true` 保持（您 11-24「保持暂停」），KillSwitch `enabled=false` mtime **11-23 14:25:37 未动**。
2. `risk_status.json` 由引擎按节拍写（17:49:01，age **5.9 s**，`current_drawdown=0.010205`、`effective_peak=30.0284`），
   `writer=None` 且 `drawdown_basis.denominators=None`——**与「r72 未装载」完全一致，勿读成缺陷未修**。
3. `data/risk_control.json` 与 `data/intervention_signal.json` 均不存在；备份
   `backup/pre_regression_r75_20261124_173605` VERIFY OK 且 `active_orders=0`。
4. 回归窗内 engine pid **65972** 与 venv 桩 **70016** 仍是 08:10:56 那对 ⇒ 全程**无计划外重启**。

### 9. next（运营者已下令「重启验证，按序执行」）

1. **重启激活批**：`backup_state.py --label pre_restart_r76` → 杀进程前**立即重读**
   `kernel.process_scope.stack_pids_to_kill()` → `stop.py` → `rotate_contaminated_ledgers.py` → `start.py`；
   装载指纹必须是 `9d5a984` 那一行。
2. **#286 会在重启这一刻咬人，已源证**：`risk/global_risk.py:75` 在 `__init__` 设 `_is_paused = False`，而**没有任何
   启动路径回读 `risk_status.json`**；`risk_control.json` 只支持解除类动作，磁盘上又无持久暂停件 ⇒ **重启本身就等于
   悄悄恢复开新仓**。处置＝boot 后立刻 `POST /api/intervention/global_pause` 重新下达暂停，用新窗日志
   `[告警闭环] 已消费干预信号 global_pause` 做正证，并按 #301 窗采样口径测「裸奔窗」时长与该窗内订单数（预期 0，逐样本证）。
3. **装载后判据**（本轮 5 轮待装载批的读数）：`GET /api/regime_gate/arbiter` 的 `fold.verdict`、
   `sizing_config.shape`、`risk_status.drawdown_basis.denominators`、审计 `verdict.gaps` 是否仍印反向结论、
   #288 的 `writer` 是否不再为 `None`；另加 B1 自己的 `GET /api/config/file_status` 四态与写主归因。
4. 之后按序：③ #311 后续（`test_258_adaptive_audit.py:41` 潜伏 `NOW`）④ #313 常驻化 ⑤ #312（须签字）
   ⑥ 已签字待办 #275／#148／#241／#139／遗留 ③⑤⑦／#286 收口 ⑦ #296 是否推 origin。


## 九十八、第 76 轮·r71–r75 同批激活重启 ＋ 装载后验证：**「装载了没有」第一次可以逐条指认，而指认出来的第一条反向结论正是它自己印的**

### 1. 结论（一句一条）

1. **本轮零生产 `.py` 改动**（21 个文件：取证 15 ＋ `scripts/ops/` 探针 6，`git diff --name-only 2cff46a..HEAD` 里没有任何
   `tests/` 与生产目录文件），取向＝按运营者下令「重启验证，按序执行」做完激活与验证本身，把读出来的六个新缺陷
   **#322–#327 ＋ 本轮自捕的 #330 全部登记、留下一批修**。
2. **实盘现在跑的是 r67–r75 全栈**：boot **17:57:03.876**，引擎 pid **66360**，`/api/health restart_count=0`，
   观察窗内 `main.py` 进程只有真引擎 ＋ venv 桩那一对（created 相差 47 ms）⇒ **重启前后都没有计划外重启**。
3. **「装载了没有」这句话此前一直靠 `start.py` 打印的一行指纹**，本轮实测它**不落盘**（#330）：
   `start.py:49-51 log()=print(flush=True)`，三个历史 stdout 件 mtime 全早于本次 boot ⇒ 只能换成
   **「注册该端点的路由文件由哪个提交引入 ∧ 该端点在实盘进程里应答 ok」** 双证，本轮 2/2 齐全。
4. **装载后读出来的最重要一条是反向结论自己复发**：`GET /api/adaptive_tuning/audit` 的 `verdict.gaps` 与
   `pause_criterion.gaps` 都印「没有 criterion 块 ⇒ **#298 未装载**」，而**同一份响应里**
   `risk_status.writer_field_present=true`、`denominators=dict[3]`、`writer.pid=66360`——#298 明明装载了。
   这是 #263/#265/#290 那一味药的第 N 次发作，登记 **#322**（`core/adaptive_audit.py:735-738`）。

### 2. 重启链（运营者下令，按既有验证链执行）

1. `backup_state.py --label pre_restart_r76` ⇒ `backup/pre_restart_r76_20261124_175604`，VERIFY OK、`active_orders=0`。
2. 杀进程前**立即重读** `kernel.process_scope.stack_pids_to_kill()`（#203/#102 口径：不缓存旧清单）→ `stop.py`
   → `rotate_contaminated_ledgers.py` → `start.py`。
3. boot 后清单正证（`docs/ops/_r76_restart_forensics.txt`）：`startup sync: local=0 exchange=0 aligned=0 ok=True`
   窗内命中 **1**、`OrderPatrolService started` **1**、`[告警闭环] 已消费干预信号 global_pause` **1**。
4. **裸奔窗三个读数**：`boot→消费=41.682 s`、`可开新仓(巡检启动 17:57:23.528)→消费=22.03 s`、
   `路由注册(17:57:39.802)→消费=5.756 s`——第三个是两份证据相减得到的派生量，写在这里是为了不把三个数当同源。
   该窗内订单数 **0**（交易所侧 `fills_since_baseline.total=0` 与本地 `active_orders=0` 双向一致）。

### 3. 装载证明：三类证据，只有 C 类可复核

1. **A 类（启动打印的 Git 指纹）＝已失效**：`docs/ops/_r76_load_proof.txt` 里
   `get_git_commit()=cbdee8d` 与 `git rev-parse --short HEAD=cbdee8d` 比的是**此刻工作树**，
   不是 17:57:03 装载进内存的那份；boot 时刻读到的 `Git 提交: 2cff46a` 只存在于当时的控制台。
   `logs/start_run.log` 11-12 16:29:16、`data/start_stdout.log` 10-23 17:24:25、`data/_startout.txt` 10-28 21:18:43
   ⇒ 候选 3 件、不来自本次 boot **3**。
2. **B 类（响应里的新字段）＝6/6 命中**：`fold.verdict`、`file_status.state="ok"`、`writer.claimed=true`、
   `denominators=dict[3]`、`regime_amplify_allowed=false`、`/api/regime_gate/arbiter` 端点存在。
   反证锚点这次**没有**拿旧取证文件充当：`docs/ops/_r70_probe_postboot.txt` 是另一探针的紧凑渲染，
   6 个字面量命中 0 只反映渲染格式不同 ⇒ 命中 0 **不可**当反证（#327 同族：字面量判据必须先量过渲染格式；
   本轮这条判据第一次红，就是我自己把 JSON 形态的字面量写进了一个用等号空格渲染的文件）。
3. **C 类（路由存在性双证）＝2/2**：`/api/regime_gate/arbiter` 由 `dashboard/regime_arbiter_routes.py` 注册、
   引入提交 `bbe7d7f`（r72）；`/api/config/file_status` 的路由体 import `core/config_file_audit.py`、
   引入提交 `2342f87`（r75 B1）。两者都是 HEAD 祖先 **且** 实盘应答 ok ⇒ 代码存在≠代码装载，两个条件缺一不可。

### 4. 装载后判据读数（六个只读端点，探针自证 `路径总数=6 ok=6 非ok=0`）

| 端点 | 本轮读数 | 对应批 |
|---|---|---|
| `/api/regime_gate/arbiter` | `fold.verdict="repeat_inside_suppress_window"`、`reported_fold_keys=5`；`verdict.gaps` 3 条＝窗只读尾 4,000,000 B/11,478,238 B（#238）、窗内 29.6% 冲突行 `symbol=None`（#269 归因面）、同折叠键 60 s 窗内落盘 10 次（#271/#287 承诺未兑现）——**没有一条是「未装载」判词** | #272（r72） |
| `/api/config/file_status` | `state="ok"`、`gaps=[]`、`config_yaml`/`versions` 均为绝对路径、`versions.count=94`、`writable_evidence="read-only…"` | #318/B1（r75） |
| `/api/adaptive_tuning/audit` | `sizing_config.status="ok"`、四态走 `ok`、`amplify_readable=true`、`regime_amplify_allowed=false`；但 `verdict.gaps` 印 #322 反向结论 | #284（r72）＋#322（新） |
| `risk_status`（审计内嵌） | `writer` 为 role=engine/pid=66360/claimed=true/entry=main.py、`drawdown_basis.denominators` 三值齐备、`[RECOMPUTE]` 差=0.00e+00 | #288/#298 |
| `/api/intervention/status` | `global_paused=true`、`risk_paused=true` | #298 消费面 |
| `/api/health` | `trading_engine healthy`、`restart_count=0` | 装载前提 |

1. **连续 8 轮的 `writer=None` 到此结束**：#288 的认领真的写进了引擎自己的导出，`claimed=true` ∧ `pid=66360`（活着的引擎）。
2. **#284 的四态按承诺生效**：读得到才给布尔，`regime_amplify_allowed=false` 现在是**测量值**而不是「读不到折叠成的否」。
3. **#298 的分母可读并且算得回来**：`effective_peak=29.65605802231273`、`peak_equity=156.97316417947096`、
   `initial_capital=29.654723533112616`；`(peak-equity)/peak` 与磁盘 `current_drawdown` 差 **0.00e+00**。
4. **#270 的冲突率分母第一次在磁盘上可测**：`denominators.coverage_pct=100.0`、`rows_total=8512`、`rows_with=8512`
   （每行都带 `arbitrations_total`），headline 窗 3600 s 内 **797 行冲突**、自启动冲突率（磁盘）**0.5989**；
   `fold` 面 `worst_repeat_key` 直接把 #287 的失效键印出来 ⇒ 融合面现在可证伪，剩下的是行为批而不是可见性批。

### 5. #286 的第三条实测（暂停语义，仍待签字）

1. 机制（前两轮已源证）：boot **不**回读 `is_paused`，且启动回撤 ≥ tier2 时把 `effective_peak` 重锚到当前权益。
   本轮日志正证：`Startup drawdown 81.11% >= tier2 15.00% (peak=156.97, current=29.66)` ⇒ **本轮就发生了重锚**。
2. 运营者 17:57:35.054 经 dashboard_web 重新下达 `global_pause`，引擎 17:57:45.558 消费（`[告警闭环]` 正证）。
3. **新事实**：T+21 复测 `risk_status.json` age **3.9 s**（引擎按节拍在写）而 `is_paused` 仍是 `true`、
   `pause_reason` 与 `pause_time=17:57:45.558171` 未变 ⇒ **引擎自己的写保住了操作者暂停**，
   #286 的风险面比「重启即恢复开仓」窄，但「暂停不可跨重启自动恢复」仍然成立。
4. 干预账本：总行数 100，boot 之后新增 **1**（就是那条 `global_pause`），无引擎自暂停、无自动解除。

### 6. 观察窗（T+21，`docs/ops/_r76_observation_window.txt`）

1. 日志窗自证：总行 **183211**、无时间戳行 **6571**、窗内行 **4833**；级别 INFO 2032 / DEBUG 2197 / WARNING 401 /
   CRITICAL 14 / ERROR 13，**Traceback 头=0**。
2. ERROR/CRITICAL 家族首位是 `kernel.manual_override_liveness::observe` 与 `monitoring.alert_manager::send_alert`
   各 7 —— 都是既有家族（#117/#129 豁免面、#149 告警面），本轮未新增家族。
3. **事件循环停摆 7 次，全部落在 17:57:11–17:57:45 启动爬坡段**，lag 依次 2.03/2.14/2.06/2.31/2.02/2.64/2.88 s，
   其后约 21 分钟 **0 次** ⇒ 复现 #128 的因子改判（进程启动/收集突发，不是负载）。
4. 交易闸门 5 条事件成对判读：boot 后 `OPENED` 17:57:23.523，随后两次 `CLOSED: patrol_api_failed`
   （18:16:11.451→18:16:27.567＝**16.116 s**、18:17:43.996→18:17:58.763＝**14.767 s**）均自愈——与 #62 既有频率一致，
   且这两次都发生在回归启动之前。
5. 进程普查（#313 口径：cmdline 匹配 ASCII 子串 `main.py` ∧ 排除 `os.getpid()`）：python 进程 8，含 `main.py` 2
   （真引擎 66360 ＋ venv 桩 63544），探针自身 41388 已排除；cmd 文本因 PowerShell 按 cp936 输出而显示乱码，
   **判据不依赖该文本**（#223 族，已在证据里披露）。

### 7. 新登记（只登记不修，全部带 file:line 与分母）

1. **#323（P1）启动期「发布早于路由注册」吞信号**：`services/signal_processor.py:296-350` 的
   `setup_signal_routing()` 在策略首次 `publish_signal` 之后才跑，`data/redis_cache.py:85-104` 在无回调时
   `return False`。实测窗：注册前发布 **3** / 当日发布总数 **1456** = **0.2060%**，且 `reason` 字面量
   `redis_unavailable_no_callback` **只在 flow stats 里，日志无痕** ⇒ 吞掉的信号在权威日志里不可见。
2. **#324（P1）发布失败仍写幻影持仓**：`strategies/_trend_base.py:339-390` 丢弃 `publish_signal()` 的
   fail-closed 布尔，之后无条件写 `_position_state[symbol]` 的 `status:"open"` ＋ `entry_time` 并记「开仓信号」
   ⇒ 内存里出现从未到达交易所的仓；修复方向＝消费那个布尔，不改判定阈值。
3. **#322（P2）反向结论复发**：`core/adaptive_audit.py:735-738` 用「`criterion` 块缺失」推「#298 未装载」，
   但 `criterion` 只由 `eval/alert_evaluator.py:257/342/415/435/456` 在**引擎自暂停**时生产；
   操作者暂停走 `global_pause` 只带 value（`intervention_history.json` 历史行天然只有 action/reason/timestamp）
   ⇒ 该判据把「这条暂停不是引擎下的」误说成「代码没装载」。修复＝改为「来源」判词而非「装载」判词。
4. **#325（P2）口径自相矛盾**：`kernel/signal_funnel.py:87` 的 `_load()` 在 `__init__` 里把（`scope` 字面量在 `:162`）
   `data/signal_flow_stats.json` 的旧计数回放进 `self._totals`，而快照恒印 `"scope":"current_process"`
   ⇒ 跨重启累计被标成进程内计数；读 `publish_total=1456` 这类数时必须知道它是哪一个。
5. **#326（P3）时钟前提**：`scripts/ops/exchange_drift_check.py:168-170` 实测 `clock_skew_ms=10340`，
   比 OKX **快 10.34 s**，flag `CLOCK_SKEW`（阈值 abs>10000 ms）⇒ 任何「本地时间窗 ∧ 交易所时间戳」的跨源判据
   都有 10 s 系统偏差，本轮 `equity_bridge.unexplained_residual=-0.0188`（≈0.06%）与之同量级，不作资金异常解读。
6. **#330（P2）装载指纹不落盘**：见 §3-A。

### 8. 更正：本轮第一条读数被我自己判错，必须留在日报里

1. 已入库的 `docs/ops/_r76_restart_forensics.txt` 第 51-53 行印「`orders.db`（mode=ro）窗内订单
   `create_time>=boot` 行数=0」——**这条判词作废**：`orders.create_time` 是 epoch REAL，SQLite 里「数字 < 文本」
   使字符串比较**恒假**（#327(1)），而 `order_attempts.created_at` 是 ISO 带 `T` 的文本，`T` 的字节值大于空格，
   会把整天 10524 行算进「boot 之后」（该首版读数记在 `scripts/ops/_r76_db_window_probe.py:9`）——两种错指向同一件事：
   **先量列格式，再选谓词**。
2. 替代品是 `docs/ops/_r76_db_window_probe.txt`：7 个待判列先测 `fmt`（epoch / iso_text / text_space），
   6 列可判、`active_orders.created_at` 记 `COL_ABSENT` 不折叠成 0；窗内 `order_attempts` 200 行全为
   `REGIME_SWITCH 121` ＋ `signal_rejected 79`（reason 首位 `regime=extreme_volatility confidence=0.70` 105、
   `strategy_priority_blocked` 59、`high_value_symbol_low_equity` 15）。
3. **「窗内 0 笔下单」的正证不靠那条 SQL**，靠 NON-HOLLOW 全表分母：`order_placed=1380`、`order_filled=903`、
   `order_rejected=2468`、`order_cancelled=300`，窗内四项均 **0**——分母在，0 才有意义。
4. 同族第二处：`[JUDGE] boot 后停摆 lag 列表=[]` 与同文件 `停摆=7 次` 并存，起因是先截断到 120 字符再正则取
   `lag=`（#327(3)）⇒ **派生判词必须与它的计数同源同长**。同族第三处：相对 URI `file:data/orders.db?mode=ro`
   静默返回空块（#327(2)）⇒ 空块与「没有订单」同形。

### 9. 背书与门禁

**背书（权威那份）**：`7055 passed / 0 failed / 48 warnings in 647.12s (0:10:47)`，STAMP 18:41:17，
marker `commit=0e15102` / `file_count=1032`；原件 `docs/ops/_regression_20261124_184117.txt`（49,499 B）
＋ `.err`（**0 B**）＋ `.txt.mutation-marker` 全部入库。

1. **双路汇总行（#137/#146 口径）**：bash `grep -n -E "^=+ [0-9]+ passed"` 与 PowerShell `Select-String` 同一模式
   各自独立读数 ⇒ 两路都给出**候选集大小 = 1**，同一行 `613: ================ 7055 passed, 48 warnings in 647.12s ================`；
   作废 grep `REGRESSION-FAILED=0`、`NO-SUMMARY=0`、`ENDORSEMENT-VOID=0`、`failed=0`。
2. **计数前提（不是巧合）**：7055 = r75 的 7055（= r74 的 7040 ＋ `tests/unit/test_r75_config_writer_b1.py` 的 15 条）。
   本轮新增的**唯一** `.py` 是 `scripts/ops/_r76_load_proof_probe.py`，不在 pytest 收集范围（`tests/` 新增文件数 = 0），
   所以期望值就是 7055，实测相符——「相等」在这里是预测被命中，不是事后对齐。
3. **作废披露（#236 本轮第一次由我自己触发）**：18:21:01 那份同样写着 `7055 passed … in 688.42s`，但它的 marker 是
   `commit=cbdee8d` / `file_count=1031`，而我在它 STAMP 之后（18:40）保存并提交了探针 `.py` ⇒ 被测树 ≠ 提交树，
   **该份作废**，只作为归档原件与作废理由入库，不作背书。作废的代价是重跑一遍（约 11 分钟），不是把旧数字接过来用。
4. **判据常驻化（#236 的机器执行）**：`py_mutation_guard.py --marker docs/ops/_regression_20261124_184117.txt.mutation-marker check`
   ⇒ `[py-mutation-guard] CLEAN 启动后零 .py/基线保存（起点 2026-11-24T18:41:17 commit=0e15102）` rc=0。
   独立反查同向：`git ls-files` 派生的 tracked `.py` **扫描分母 = 1031**，mtime 晚于起点者 **0 个**；
   `scripts/complexity_baseline.json` mtime = 17:22:48，早于起点 ⇒ 基线也没在窗内被改。
   marker 的 `file_count=1032` 与 tracked `.py` 的 1031 之差 = 基线标尺本身（`scripts/ops/py_mutation_guard.py:70-72`
   把 `scripts/complexity_baseline.json` 一并列入监视）⇒ 遇到 1031/1032 不一致先读这行，别以为是漏算。
5. **我自己的第二条判错，方向同 #137**：我先说「后台回归 b74k593uv 已结束（exit 0）」，实际那时 pytest（pid 63716/60216，
   父 65972）仍在跑，`.txt` 只写到 78% 且停在一行中间，汇总行还不存在。#137 说的是「`exit=` 不能背书通过」，本轮把它推进一步：
   **后台任务的完成通知也不能背书「已经跑完」**——判据只能是「汇总行出现在 `.txt` 里」这一条正证，别的都是旁证。
6. **门禁全绿，基线未重锚**（`docs/ops/_r76_gates.txt`）：`architecture_metrics` PASS 包=21 环=1；`dependency_guard` PASS 反向边=0；
   `blocking_rest_guard` PASS 存量=8 敏感方法=40；`complexity_freeze` 生产文件数 **494** / 生产总 LOC **250,142** / 超长函数 **101**
   ——与 17:22:48 的基线快照 `{file_count:494, total_loc:250142}` 逐值相同 ⇒ 不重锚。**「不必重测」的前提照例写明**：
   `git diff --name-only 2cff46a..HEAD` 实测本轮 footprint = 21 个文件（`docs/ops/` 14 ＋ `scripts/ops/` 7），
   生产目录 `.py` **0 个**，分子分母同一把尺，故计数集合逐字节未变。
7. **#146 的根因仍未闭**：`.txt` 里 runner 自己的 `CHECK`/`SUMMARY` 块依旧缺失（`CHECK=0`、`SUMMARY=0`、`GATE=0`、`py-mutation-guard=0`），
   这是 r73–r76 **连续第 4 轮**同样形态 ⇒ 手工 `py_mutation_guard.py --marker … check` ＋ mtime 反查**是常规动作，不是兜底**；
   在 #146 修好之前，任何「只读 `.txt` 尾部就下结论」的做法都不成立。

### 10. next（按序，运营者已下令「重启验证，按序执行」）

1. **② 批首条 = #322 修反向结论**（先红后绿）：审计出口在同一条 `verdict.gaps` 里印「#298 未装载」，
   而同一份响应已经带 `writer_field_present = true`、`denominators = dict[3]`、`writer.pid = 66360`。
   改前红证 = `docs/ops/_r76_post_load_http.txt:165`（gap 原文）与同文件 `:192`（同一响应内的字段存在性）；
   生产点 = `core/adaptive_audit.py:735-738`。判据改法沿用 #290——反向结论只能由「字段缺失」支撑，
   「这条暂停不是引擎下的」是**来源**判词，不是**装载**判词。
2. **③ 启动期两处资金邻近缺陷**（同批，都带正证）：**#323** 发布早于路由注册的窗口静默吞掉开仓信号
   （`docs/ops/_r76_registration_window_census.txt:3,9` ⇒ 注册前 3 / 当日 1456 = 0.2060%，`reason` 只进 flow stats 不进日志）；
   **#324** 发布失败仍写幻影持仓——`strategies/_trend_base.py:357` 丢弃 `publish_signal()` 的 fail-closed 布尔，
   `:375` 紧随其后无条件写 `_position_state[symbol]` 的 `status:"open"` ＋ `entry_time` 并记「开仓信号」。
   这两条的正证是**代码级**的（本轮日志里找不到对应字面量，登记时不得用日志措辞充当证据）。
3. **④ #325/#326/#330 归入工具批**：`signal_flow_stats.json` 的 `scope:"current_process"` 与 `_load()` 跨重启回放自相矛盾
   （`kernel/signal_funnel.py:87` 的 `_load()` 回放旧计数、`:162` 却恒印 `scope:"current_process"`；736 行自洽 ≠ 自启动 1438）；本机时钟比 OKX 快 **10.34 s**
   （`scripts/ops/exchange_drift_check.py:164-174`，`clock_skew_ms=10340`、flag `CLOCK_SKEW`）⇒ 跨源时间窗判据必须写偏置容差；
   装载指纹只 `print` 不落盘（`start.py:49-51`、`:382`）⇒ 把 `Git 提交` 同时写进 `data/start_fingerprint.json`。
4. **⑤ B1 剩余面**：#308/#318 已装载并实盘反证通过（`config.yaml` mtime 停在 11-22 14:49:19、`file_status.state="ok"`、`gaps=[]`，
   改前红证 = `docs/ops/_r75_b1_pre_fix_red.txt:100-107` 的 `ModuleNotFoundError: core.config_file_audit` ＋ 路由 `404 NOT FOUND`），
   下一批是 **#257/#259/#282 实施**（单写主 ＋ 原子性 ＋ 权威路径；前置 #288 已装载：`role="engine"`、`claimed = true`、pid 66360）。
   **#287 与任何 `services/regime_arbiter.py` 行为批同批**——本轮 arbiter 读数已把失效键直接印在
   `fold.worst_repeat_key`（同键 60 s 窗内落盘 10 次），可见性够了，缺的是行为。
5. **待签字不变**：#275 未知币 fail-closed、#148/#241 告警投递凭据、#139 receipt-ledger 瘦身、遗留 ③⑤⑦、
   **#286 暂停语义**（本轮补齐第三条实测：boot 不恢复 `is_paused`，但引擎自身的周期写保全了运营者暂停——T+21 age 3.9 s 仍 `is_paused=true`）、
   #312 归属阈值分母（安全相关）、**#296 是否推 origin**（本地领先 ⇒ `ci.yml` 六道门禁仍不执行）。
6. **资金面维持**：`is_paused=true`、0 单（本地 `active_orders=0` ＋ 交易所 `fills_since_baseline.total=0`）、
   KillSwitch `enabled=false` mtime 11-23 14:25:37 未动、不注资（#255）。


## 九十九、第 77 轮·#322 反向结论修复 ＋ #323 丢弃出声 ＋ #324 幻影持仓回执：**一条「稳态也在吞」的结论被我自己的第二次采样杀掉**

### 1. 结论（一句一条）

1. **本轮生产码只在 `5a2ce68` 一处批次**（`data/redis_cache.py` 逐条出声＋进程内计数、`core/arbiter_audit.py` 与
   `eval/alert_evaluator.py` 反向结论拆读、`orchestration/scheduler/_signal_pipeline.py` 发布失败不再写 `status=open`），
   `f286807` 是纯测试提交。**未重启 ⇒ r77 已提交未装载**，实盘仍是 r71–r75（boot 17:57:03.876、引擎 pid 66360）；
   取向＝**接线而不是加严**：零阈值改动、零新增拦截、零下单语义改动、零资金动作。
2. **本轮最重要的动作是撤销自己上一小时的判断**。初稿证据（20:08:39）写「对照第 76 轮 3/1456 ⇒ 本进程窗内 3→108，
   约 +0.8 笔/分钟，稳态运行期同样在吞」——这是拿 `data/signal_flow_stats.json` 的**单次读数**做减法，却没先证明
   相减的两个数属于同一进程、同一口径。四次采样把这句话推翻。
3. **#325 由静态主张变成实盘证伪**：`kernel/signal_funnel.py:67-68` 明写「启动时回放历史计数（计数跨重启累积，
   `started_at` 仍为本进程起点）」，`flush()` 是整份 tmp＋`os.replace`（`:140-144`）后写者覆盖前写者的全账 ⇒
   磁盘上的 `candidate/published/publish_failed` 不是本进程读数。实测吻合：本进程 2h32m、吞吐 ≈3.05 笔/分钟，
   只应产生 ≈465 笔 candidate，磁盘却是 **30800**（差 66 倍）⇒ `snapshot()` 印的 `scope:"current_process"`（`:162`）
   **是假字段**，任何拿这份文件做「本窗」判读的证据都必须另找同进程出口。
4. **启动窗改用不吃磁盘计数的正证**：`RedisCache initialized`→`setup_signal_routing:350` 在今日两次启动里分别是
   08:11:01.383→08:11:22.216＝**20.833 s** 与 17:57:12.456→17:57:39.802＝**27.346 s**；两个字面量在 204527 行日志内
   各命中 **2** ⇒ 每一次启动各 1 对，窗可复现、非偶发。顺序由代码固定（`_scheduler.py:33` 建缓存 → `:163` 注册路由，
   注释「必须在策略启动后执行」）⇒ 这是结构性次序，不是竞态。
5. **归因上限如实写**：因此「108 笔落在 17:57 那次启动窗」这句**不成立**——磁盘数字可能含任一次启动的存量。
   能按启动归主的出口是 #323 的进程内 `signal_drop_stats()`（`data/redis_cache.py:172`），它随 `5a2ce68` 未装载
   ⇒ 正证待运营者下令重启。已成立的正面读数：`rejections.by_reason[callback]=30686` 与 `published=30686` 完全相等、
   `redis`/`serialization_error`/`redis_and_callback_failed` 皆无键 ⇒ 存量发布 100% 走回调路径（本机 redis 未启用）。

### 2. 会话红：判据读环境态（#302 的同一课，第 N 次发作）

1. 本轮首次全量（STAMP 19:59:23，`commit=5a2ce68`）红一条：`1 failed, 7100 passed`——而该用例**单独跑必绿**。
   该份按 #236 归档为 VOID，原件 `docs/ops/_regression_20261124_195923.txt` 保留不删。
2. 机制（`docs/ops/_r77_323_session_red_repro.txt`）：Python 3.12.4 下，同进程一旦有人执行过 `asyncio.run(...)`，
   之后 `asyncio.get_event_loop()` 就抛 `RuntimeError: There is no current event loop in thread 'MainThread'.`；
   而 `data/redis_cache.py:194` 的 `loop = asyncio.get_event_loop()` 正落在 `try` 里 ⇒ 异常被 `:206` 吞成
   `logger.error("Signal callback error: …")` 并返回 False ⇒ `publish_signal` 返回 False 且记
   `reason=redis_unavailable_no_callback`。**断言判的是环境，不是契约**。
3. 元凶面（带分母）：`tests/unit` 内调用 `asyncio.run(` 的文件 **64** 个，字母序第一个是
   `test_251_tuning_ledger_closure.py`；两文件同跑即可稳定复现 `1 failed, 41 passed`。
4. 修法（`f286807`）：新增 `owned_loop` 夹具——**自己建循环、退出时把「当前循环」这个进程级状态还原**，
   并让成功路径用 `run_until_complete` 驱动（含一次 `await asyncio.sleep(0)` 让 `create_task` 投出去的回调真执行，
   否则那条 True 是空头承诺）。另加一条常驻正证：`monkeypatch` 让 `get_event_loop` 抛同样的 RuntimeError，
   断言「循环故障也被记成无回调」＋同批必须有 `Signal callback error` 行（分母自证），把 #316 家族的字面量歧义钉死。
5. 复验：改后本文件 22 passed；两序（323 前后）各 43 passed；r77 三件 77 passed；
   所有涉 publish/callback 的文件 **337 passed**。新谓词规则入库：**判读环境态的测试必须自己拥有该态或还原它**。

### 3. 背书与门禁

1. **背书 `7102 passed / 0 failed / 48 warnings in 647.94s (0:10:47)`**，STAMP 20:24:09、`commit=f286807`、`file_count=1039`。
   双路一致（行扫描候选集=1 ∧ `Select-String` 同串），`REGRESSION-FAILED|NO-SUMMARY|ENDORSEMENT-VOID` grep=0，
   `.err` 0 字节；runner 的 `CHECK/SUMMARY` 块连续第 5 轮缺失 ⇒ **#146 根因仍未闭**，手工 `py_mutation_guard.py check --marker`
   仍是常规而非兜底（本轮 **CLEAN rc=0**，起点 20:24:09）。
2. 算式带分母：第 76 轮 7055 ＋ 本轮新增 47（`test_r77_reverse_conclusion_322.py=9` ＋ `..._324.py=16` ＋ `..._323.py=22`）
   ＝ 7102；与 runner 完全同 ignore 的 `--collect-only` 独立测得 **7102 tests collected** ⇒ 收集数＝通过数，无「写了没跑」（#222）。
3. mtime 反查（不引用守卫结论，独立测）：tracked `.py` **1038** ＋ `complexity_baseline.json` ＝ 1039 与 marker 对账；
   STAMP 之后被改的 `.py`/基线 **0** 个。
4. 复杂度：`--report` 494 文件 / 250,313 LOC，与基线（`generated_at=19:58:10`）差值 **0/0**；超长函数 **101** 个未变。
   与第 74 轮的 493 / 249,844 相比 +1 文件 / +469 LOC，来源＝`5a2ce68` 的生产改动，**已正式重锚而非静默漂移**。
5. 其余门禁：`architecture_metrics` PASS 包=21 环=1；`dependency_guard` PASS 反向边=0；
   `blocking_rest_guard` PASS 存量=8 敏感方法=40；`ledger_row_gate` 加行后 105 条结构 OK。
   运维陷阱登记：`complexity_freeze.py` **没有 `--check`**（读模式 `--report`，判据本体是回归内的常驻门禁测试），
   我按惯性传 `--check` 得 rc=2 —— 这是用法错不是判据红，若不写明就是一条假红。

### 4. 资金面（只读，零动作）

1. `data/risk_status.json` age 6.5 s：`is_paused=true` **保持**（未解除暂停、未重锚 `effective_peak`、无注资 #255），
   `current_drawdown=0.002925`、`effective_peak=29.656058`。
2. #298 的三个分母磁盘上直接可读：`drawdown_basis.denominators = {effective_peak 29.656058, peak_equity 156.973164, initial_capital 29.654724}`；
   `writer = {role: engine, pid: 66360, claimed: true, entry: main.py}` 与进程普查里 pid 66360 的 `main.py` 同一条
   ⇒ 这是装载栈（r71/r72）的常态读数，本轮只作旁证。
3. KillSwitch `enabled=false`，mtime **11-23 14:25:37**（age ≈30.2 h）未触碰；备份
   `backup/pre_regression_r77b_20261124_202321` VERIFY OK（45 json，`active_orders=0`）。
4. 本窗订单 **0**：`trading.db` `active_orders` 行数=0；`orders.db` 最后一行 `create_time=11-21 10:56:08`；
   `order_attempts` 今日 11900 行只有 `REGIME_SWITCH=7848` 与 `signal_rejected=4052`，零下单类事件。
   取证陷阱：`orders.db.create_time` 是 **epoch 浮点**，用 `like '2026-11-24%'` 判今日**天天得 0**（假干净，#327 家族）——
   已改用本地午夜界 `>=1795449600` 重测。
5. 进程普查再次踩到 #313：探针自身 `-c` 源码里含字符串 `main.py`，被自己的 cmdline 判据算成第三个进程 ⇒ 真数=2（引擎 66360 ＋ venv 桩 63544）。
   规则补一句：**自匹配防护不只管仓库内探针，也管一次性 `python -c` 的源码文本**。

### 5. 队列（按序）

1. ①r77 已提交未装载，激活仍待运营者下令（重启后测 #323 进程内 `signal_drop_stats()` 能否按启动归主、
   #324 幻影回执、#322 反向结论是否不再自我印）——**重启由运营者下令，我不自作**。
2. ②同批工具项 #325（本轮已拿到实盘证伪，改述＝`scope` 字段与 `_load()` 矛盾且不可归窗）、#326（本机时钟比 OKX 快 10.34 s）、
   #330（启动指纹不落盘）。
3. ③#311 遗留：`tests/unit/test_258_adaptive_audit.py:41` 的写死 `NOW` ＋ #313/#327 常驻化。
4. ④B1 余下 #257/#259/#282 实施（前置 #288 身份认领；#287 与任何 `services/regime_arbiter.py` 行为批同批）。
5. ⑤待签字：#275 未知币 fail-closed、#148/#241 告警凭据、#139 receipt-ledger 瘦身、#286 暂停语义、#312 守护归属分母。
6. ⑥运营者未决项 #296（本地领先 origin ⇒ `ci.yml` 六道门禁从未执行）。
