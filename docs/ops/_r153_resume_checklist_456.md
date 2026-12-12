# r153 装载后：恢复清单 ④⑤⑥ 可签字稿（2026-12-10 07:5x）

> 背景：装载窗口加载 HEAD `e5deb70`（代码树 `7db55d1`）完成，六项验收通过（boot
> commit=e5deb70、dirty_py=[]、is_paused+DD 35.62%、orders.db 零新单、交易所探针三空、
> shadow_intents 续增、health 正常），观察窗进行中。本文件把恢复清单第 ④（手动仓登记策略）、
> ⑤（恢复时点评估）、⑥（签名回执流程）推进到**可签字状态**。
> 性质：只读分析＋流程文档。未改代码/配置/阈值；未动暂停、L0、手动仓、交易所条件单；
> 未下单/撤单/划转；`.env` 与密钥不打印不提交。
> **状态（2026-12-10 拍板）**：④ 已定稿（§1.4）；⑤ 冻结至 Stage 1 转绿（§2.6）；
> ⑥ 已按稿收口存档（§3.5）。Stage 1 红查见 `_r153_stage1_red_analysis.md`。

## 0. 当前事实快照（2026-12-10 07:40–07:46）

| 项 | 值 |
|---|---|
| HEAD / boot | `e5deb70`（代码树 `7db55d1`）；engine pid 25612（venv shim 30020），boot 07:40:55 |
| boot 指纹 | commit=e5deb70, tree_clean=false, dirty_count=978（untracked-only）, **dirty_py=[]**, **config_dirty=[]** |
| 账户（只读探针） | totalEq=**14.1415**；POSITIONS=0 / PENDING=0 / ALGO=0 |
| 风控状态 | is_paused=**true**, pause_owner=**engine:risk_drawdown**, pause_time=2026-12-10T07:41:17.824930, repair_id=None |
| 回撤 | drawdown=**35.62%** = (21.9721−14.1447)/21.9721；`engine_peak_equity=21.9721`；阈值 `trading.max_drawdown=0.12` |
| 回撤口径 | `external_pnl_exclusion.enabled=true`（#500）⇒ 回撤按引擎归属权益 vs engine_peak（global_risk.py:1199–1203） |
| L0 | kill_switch `enabled=true`，`arm_class=operator`（12-08 11:21 武装，未动） |
| 影子 | `OKXQT_SHADOW_MIRROR=shadow`（只记录、零真实委托）；shadow_intents 1,006 行且续增 |
| 订单面 | orders.db mtime 12-08 16:01（零新单）；持仓/挂单/条件单全空 |

（09:12:06 该仓已**外部平仓**：两笔 @61.25 合计 pnl **+9.522**、fee −0.1014；余额 → 23.2755。
orders 基线不变 16,551；09:14:00 保护随连续无持仓确认释放，登记保留。见窗口记录 §八。）

**权益跳变归因（供⑤使用，只读）**：12-09 17:00 权益 27.03 → 23:14 14.14。窗口账户账单
（`GET /account/bills`，只读）仅 4 条：EDEN-USDT-SWAP 两笔手动开仓成交于 12-09 17:30:53
（orders.db 零新单 ⇒ 框架外），18:08:10 **强平** `type=5/subType=106` pnl **−12.1485**＋fee
−0.0733；另有系统换币 1 条、成交费 2 条；**无划转/入金/提现类账单**。与 orders.db 零新单
互证：该损失为框架外/手动仓位事件（EDEN 强平），非引擎交易。

**观察窗事件（07:45:55 起，详见 `docs/ops/_r153_load_and_window.txt`）**：07:45:55 账户出现
框架外 SOL-USDT-SWAP 空仓 −8.28@62.40（账单 type=2/subType=2，order_attempts 零新增 ⇒ 非
引擎所下）；07:46:06 L3 风控在“开仓→白名单重登记”的 ~16s 无保护窗口内发起 1 次平仓/止损
尝试，被 **shadow_mode 本地拒绝**（orders.db 新增 1 条 rejected，exchange_order_id=null，
交易所零委托未破；orders 基线更新为 **16,551**）；07:46:11 登记 orphan、07:46:14 写入白名单
并即时豁免，此后引擎动作全部跳过。仓现状（08:14）：short −8.28，liq=63.7863，活动 SL=63.04
（另有冗余 SL 64.39 高于 liq 不会先触发）、TP 59.87×4.14；totalEq 15.94、engine_equity
14.2152（#500 外部盈亏不计入）⇒ 引擎口径 DD≈35.3%，暂停保持。

---

## 1. ④ 手动仓登记策略（建议定稿，签认即完成）

### 1.1 策略文本

**「手动/框架外仓位：代码归属门为准、白名单为第二道」**（沿用 r132 拍板方向）：

1. **第一道——正面归属门（#527，r132 已装载）**：`TradingRecoveryService` 在减仓/全平处置前
   读引擎持仓台账 `data/position_state.json`（`EngineBookReader`，trading_recovery.py:36–47）；
   署名空/`sync`/`unknown`/`manual_override` 一律**不算引擎仓**；台账不可读 ⇒ **fail-closed
   整批跳过**（宁可少处置，不碰外部仓）。减仓（L395）与全平（L622）双路径同门。
2. **第二道——白名单（#190/#117/#121）**：`data/manual_override_positions.json` 是「非自己
   下的单不撤不改不碰」的唯一数据源。执行器对账发现框架外持仓且
   `execution.orphan_position_auto_close=false`（当前值，config.yaml:68）时：
   自动登记 `strategy=manual_override`＋**即时豁免发布**（set_protected_symbols，消除 5s
   同步竞态）＋CRITICAL 风险事件与告警；`true` 时自动平仓（当前不建议开启）。

### 1.2 登记操作（运营者侧）

- **预登记（可选、推荐）**：手动开仓前把 `"SYMBOL:side"` 键写入白名单文件（消除 0.4s
  登记竞态，覆盖 #527 历史事故窗口——BTW 11:58:30 被减仓、11:58:31 才登记的教训）。
- **自动登记（兜底）**：不预登记也会在对账周期登记为 manual_override（registered_at/note
  留痕）；#129 liveness：连续 2 次经交易所确认无持仓 ⇒ 放开自动处置保护（登记保留，
  持仓重现立即恢复保护）——今日 boot 已对 23 条历史登记执行该例程（正常）。
- **边界**：系统不对登记仓主动平仓/减仓/撤改挂单；该仓位风险由操作者自担。

### 1.3 验收状态

- 代码在位（当前装载树）：EngineBookReader 双路径门＋fail-closed；白名单加载审计
  （#117）与键归一自愈（#121）；`orphan_position_auto_close=false`。
- 行为见证：`[#527]` 回执只在减仓/全平路径出现——当前零持仓、零仓位动作，装载后
  **无场景触发**（与清单③"下次启动后现场验证一轮"口径一致；下次减仓场景或演练时见证）。

### 1.3.1 现场实证（2026-12-10 07:45:55 SOL 事件）

框架外 SOL 空仓 −8.28@62.40 于 07:45:55 开仓（账单实证），07:46:06 引擎 L3 即发起平仓/
止损尝试（07:46:07–31 本地 shadow_mode 拒绝，零真实委托）；07:46:11 orphan 登记、07:46:14
写白名单完成保护。⇒ **无预登记时「开仓→保护生效」竞态窗口实测 ~16–19s**（此前按 0.4s
估计），期间代码门（EngineBookReader）不覆盖 L3 保护单路径，唯有预登记能消除该窗口。
结论：1.2 的预登记从“可选、推荐”升级为**强烈推荐**；未来恢复实盘（mirror/off）时，
未预登记的新手动仓有在 6–16s 内被引擎平掉的风险（本次由影子拦截演示）。

### 1.4 签字栏（已定稿，2026-12-10）

- [x] **定稿**：以 1.1 策略文本为定稿——**代码门为主＋白名单为辅、预登记**（2026-12-10
  按全权授权拍板；§1.3.1 实证支持，预登记按强烈推荐执行）。④ 完成。
- [x] 备选 `orphan_position_auto_close=true`（自动平框架外仓）：**不采用**（会平用户手动仓）。
- [x] 备选 白名单为唯一防线（弃用代码门）：**不采用**（竞态窗口不可关闭）。

---

## 2. ⑤ 恢复时点评估（决策稿）

### 2.1 解除通道事实（为什么"重启一下"不解决）

1. **运行期 resume 被设计性拒绝**：`classify_resume`（utils/pause_ownership.py:126–140）对
   `Max drawdown exceeded`（risk 子码 max_drawdown）返回
   `rejected:pause_not_operator_resumable` —— 系统不允许自助解除 DD 暂停（设计保持）。
2. **boot 不承接磁盘暂停（#286/#372），但 boot 内会重新判定**：07:40:55 本次 boot 于
   07:41:15–17 由启动风控事件链**重新置位**暂停（`Max drawdown 35.62% exceeded threshold
   12.00%` → #MAX_DRAWDOWN → `_handle_max_drawdown` → pause_owner=engine:risk_drawdown）。
   ⇒ **重启不解除；重启时 DD 必须已 <12%**，否则 30s 内复现。
3. 当前分母：`engine_peak_equity=21.9721`（12-08 签 r136 修复值，12-09 23:06 boot 消费，
   journal `pr-605a9d5a9a4e`）；分子 engine_equity=14.1447。

### 2.2 三条恢复路径（算术门槛，二选一可签）

| 路径 | 动作 | 门槛/效果 | 评价 |
|---|---|---|---|
| **A 权益修复** | 充值/权益回升 ≥ 门槛后再重启 | 需 engine_equity ≥ 21.9721×0.88 = **19.3354**；若届时重签 basis A 修复（peak=max(current,initial)=21.5341）则 ≥ **18.9500** | 不改变峰值语义；等资金 |
| **B 新签 peak_repair（推荐候选）** | 提案（basis C=当前权益）→ 签字 → boot 消费 | 三峰同置 **14.1415** ⇒ DD=0、不再暂停；未来 12%/阶梯阈值从新基线起算 | 需先扩提案脚本；把 12-08→12-09 框架外损失（EDEN 强平 −12.15 等）**定格为沉没基线** |
| C 调阈值 | `trading.max_drawdown` 12%→>35.62% | 直接放行 | **安全削弱，不推荐、不列可签** |

**路径 B 的实现边界（如实）**：现网提案脚本只产 basis A（`BASIS_A="A_max_current_initial"`，
scripts/ops/peak_repair_proposal.py:40/146，`--out` 是唯一 CLI 参数）；`apply_signed_repair`
对 basis 只做字符串哈希覆盖、无枚举校验（risk/peak_repair.py:57–120），因此 **basis C 提案
可被 boot 正常消费**，但生成侧需小改：给 scripts/ 提案脚本加 `--basis` 参数（运维脚本、
非交易链路；按惯例红证＋定向回归即可，生产净增保持 0 或走 scripts 不计入冻结）。

**路径 B 语义披露（签前必读）**：把三峰置为 14.1415 等于承认"当前净值即历史最高水位"，
12-08 峰值 21.9721→现在 14.1415 的 −7.83（含框架外强平）不再被视为可回撤区间；10%/15%/20%
阶梯与 12% 总闸全部从 14.1415 起算。

**口径提醒（签前必读）**：A/B 门槛均按 **engine_equity**（引擎归属权益，#500 外部盈亏
不计入）核算——手动仓盈亏（无论浮盈还是已兑现）**不能抵扣**门槛。实证（09:16）：09:12
外部平仓兑现 +9.522 后 totalEq=**23.2897** 已高于路径 A 门槛 19.3354，但
engine_equity=**14.1322** ⇒ 此刻重启仍会判 DD **35.68%** 并暂停。**路径 A 只能靠引擎归属
权益回升或充值入引擎口径**；不要用 totalEq/展示口径判断恢复条件（08:14 时 totalEq=15.94、
engine_equity=14.2152、展示口径 DD~27.5%，同理）。

### 2.3 L0 决定（与⑤绑定的第二个开关）

现状：kill_switch `enabled=true`、operator 武装。恢复实盘前必须二选一：

- **i）解除（需令牌）**：`POST /api/kill_switch/toggle`
  `{"enable": false, "confirm_token": "<KILLSWITCH_DISABLE_TOKEN>", "reason": "..."}`
  （.env 令牌键已存在，不打印值；解除是削弱安全动作，无令牌 403 拒绝）。
  回执 `applied:operator_token`，control_audit.jsonl 落
  `actor{ip,ua,token_fp,receipt}`＋`disable_proof`＋`request_id`。
- **ii）保持武装＋限时授权窗口（#388）**：`POST /api/kill_switch/authorization_window`
  下发窗口（starts_at/expires_at/scope/limits/reason；proof=`disable_proof(token,
  "window_id|expires_at")`）；窗口内配额订单逐单举证放行，过期立即恢复阻断；运维
  GET/revoke 同路由。当前无窗口文件。窗口不可压过 risk_auto 武装（当前 operator 武装，
  可用）。
- 注意：授权窗口**不解除回撤闸门**——①②未决前，窗口对开仓没有实际意义（pause 在更内层
  直接拒单）。

### 2.4 影子开关（恢复实盘的必要第三项）

现 `OKXQT_SHADOW_MIRROR=shadow`（只记录、REJECTED shadow_mode、交易所零委托，
r133/r147 语义）。恢复实盘须把该键从 .env **移除**（默认 off）或设 `mirror`（记录＋真实
下单）；该键进程启动时读取一次，随装载窗口生效。改值属运营者动作，回执中只记录键状态。

### 2.5 恢复时点评估结论

- **影子纸面证据（Stage 1，2026-12-10 07:43，`--fetch` 跑于装载后）**：九项
  5 真/2 假/2 null（drift p50/p90 无配对样本照 null）⇒ `stage1_ready=false`；
  mean_net=−0.1649/笔、纸面最大回撤超 10%（正文证据 `_r153_shadow_stage1.out`）。
  按 r148 预注册口径，Stage 1 未达标前**不建议恢复实盘**——与暂停自锁方向一致，
  也与 ⑤ 的"先修 DD 语义、再等绩效证据"排序一致。样本仍在累积（400ms 级信号节拍），
  该结论随新样本可重跑复核。
  （09:16 观察窗后重跑：intents 753 / filled 592，九项 flag 与首跑一致，
  stage1_ready=false 不变；证据 `_r153_shadow_stage1_post_window.out`。）
- **执行窗口有利**：0 持仓/0 挂单/0 条件单、栈稳定、树干净（dirty_py=[]）——决策一旦给出，
  随下一维护窗即可执行；但触发时应同时满足 §2.2 与上述 Stage 1 证据条件。
- **建议顺序**：④签认 → ⑤二选一（A 充值 / B 重签 C 基准）＋ L0 决定 ＋ 影子模式决定 →
  ⑥回执包签字 → 维护窗执行（见 §3.3）。
- **不建议**：DD 未处理时重启（30s 内复现暂停）；或只解 L0 不改 DD（pause 在内层，仍拒单）。

### 2.6 签字栏（已冻结，2026-12-10）

**拍板（2026-12-10，按全权授权）**：Stage 1 未达标期间，⑤-路径、⑤-L0、⑤-影子三项一律
**维持现状、不动、不签、不解锁**——保持暂停＋L0 武装＋`OKXQT_SHADOW_MIRROR=shadow`
（只记录零委托，**不得**切 `mirror` 实盘）；待 Stage 1 转绿后，再把资金口径 A/B 签字稿
呈用户决策。§2.2/§2.3/§2.4 保留为届时决策材料。

- [x] ⑤-路径：**冻结**（A/B 均为届时候选）
- [x] ⑤-L0：**保持武装**（不解除、不下发授权窗口）
- [x] ⑤-影子：**保持 shadow**（不切 off / 不切 mirror）

---

## 3. ⑥ 签名回执流程（可签字稿）

### 3.1 原则

- fail-safe 方向：解除/削弱安全动作必须带证明；`pause_not_operator_resumable` 设计保持
  （系统不允许自助恢复）。
- 所有回执可审计（journal/archive/control_audit）、可复验（哈希/指纹）、可撤销（反悔零成本）。

### 3.2 回执件五件套（恢复动作的完整签名材料）

| # | 件 | 生成方式 | 验证/落点 |
|---|---|---|---|
| 1 | **恢复决策书** `docs/ops/recovery_decision_YYYYMMDD.json`（新签，纯文档） | 按 §2.6 勾选后落盘：`{schema:"recovery_decision.v1", decisions:{dd_path,l0_mode,shadow_mode}, acceptance_doc_sha256, signed_by, signed_at}` | 与 §3.3 各步回执互链；无代码消费者，人工审计 |
| 2 | **peak_repair 签字件**（仅路径 B） | 提案 JSON 原样复制为 `data/peak_repair.json`＋顶层 `signature{signed_by,signed_at}`（不改数字） | boot `apply_signed_repair`：五字段哈希==proposal_sha256 → 消费 → `data/peak_repair_applied/`＋journal＋`risk_status.repair_id`；拒绝则隔离 `.rejected_<ts>` |
| 3 | **L0 动作回执** | disarm：/api/kill_switch/toggle；window：/api/kill_switch/authorization_window | `data/control_audit.jsonl`：receipt＋actor{ip,ua,token_fp,receipt}＋request_id（[＋disable_proof/window proof） |
| 4 | **影子模式变更记录** | .env 键移除/改值（不打印值） | 装载回执（件5）中记录"键状态"；引擎启动日志 shadow 模式行 |
| 5 | **装载验收回执** | `docs/ops/_rXXX_load_and_window.txt`（r142/r153 格式） | 预检/备份/最小停机/boot 指纹/启动链/观察窗；异常清单 |

### 3.3 维护窗执行时序（样例，供最后一次签字启动照单执行）

1. **T-1** `backup_state.py --label pre_recovery`（rc=0＋VERIFY OK）。
2. **T0** 决策书（件1）＋（路径 B）peak_repair 签字件（件2）落盘。
3. **T1** L0 动作（件3）：解除或下发授权窗口（按 §2.6 决定）。
4. **T2** 影子键调整（件4）。
5. **T3** `taskkill //F //PID <main-real-pid>`（仅 engine；watchdog 自动重拉；dashboard 不动）。
6. **T4** boot 验收：`risk_status` is_paused=false（DD 按新基线）、无 `[MAX_DRAWDOWN]` 链、
   kill_switch 状态==决策、探针三空、orders.db 零新增、无 traceback。
7. **T5** 观察窗 ≥30min（心跳/日志/账户只读三指标）。
8. **T6** 归档回执：journal/archive/control_audit 行号、决策书 sha256、装载回执（件5）。

### 3.4 撤销/反悔

- 路径 B 启动前反悔：删除 `data/peak_repair.json` ⇒ 零消费；被拒收的 `.rejected_*` 可原样
  改回重签。
- 授权窗口：`POST /api/kill_switch/authorization_window/revoke`。
- L0 重新武装：`enable=true` 不受限（control_audit 留痕）。

### 3.5 收口存档（2026-12-10）

按全权授权：⑥ 无待用户拍板项，本流程（3.1–3.4）**按稿收口存档**；恢复动作时照 3.2 五件套
与 3.3 时序直接执行，不再改稿。与之联动的 ⑤ 动作时点由 Stage 1 转绿触发（§2.6）。

---

## 4. 边界

- 本文件为只读分析＋流程文档：未改代码/配置/阈值；未动暂停、L0、手动仓、交易所条件单；
  未下单/撤单/划转；r118 WIP 不触碰；`.env`/密钥不打印不提交。
- 与清单①–③的关系：①对账表在案（r132/r133，−440.05 已账单归属）；②peak_repair 已签并
  于 12-09 23:06 消费（journal `pr-605a9d5a9a4e`）；③#527 代码已装载（本文件 §1 即其运行
  语义与见证口径）。**④ 已定稿（§1.4）；⑤ 冻结至 Stage 1 转绿（§2.6）；⑥ 已按稿收口
  存档（§3.5）。**
