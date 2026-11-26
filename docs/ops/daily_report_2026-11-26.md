# 运维日报 2026-11-26

> 第 85 轮的装载与观察窗、以及 07:50 的 `KillSwitch 解除` 留痕，见 `docs/ops/daily_report_2026-11-25.md` §一四／§一五 与台账 11-26 行；本文件从第 86 轮起笔。
> 依据 `docs/ops_agent_charter.md` §5.5：每轮结论三处落地（本日报 ＋ `docs/ops_action_ledger.md` 顶部摘要 ＋ 完整回复）。

## 一、第 86 轮·把运营者那条链路从纸面接成代码：L0 → 授权窗口 → 待授权队列 → 超时回武装（**#388 #389 #390**）

运营者给的链路五步里，第 1 步（信号依次过全部闸门）与第 3 步（regime 同步）此前已在，第 **2/4/5** 步（无窗口即入队告警等待授权、全部结论写 `control_audit.jsonl`、窗口超时立刻停止消费并重启 L0 阻断）在 HEAD 之前**一条都不存在**——此前 L0 拦到的信号是**直接丢弃**的：`core/risk_gate.py::validate` 在 `is_enabled()` 为真时返回 `passed=False`，`services/signal_processor.py::_handle_risk_block` 记一条 `risk_gate_blocked:L0_kill_switch` 后 `push_dead_letter`，没有任何「等授权」的状态。本轮把它接成可治理的三件东西。

**① #388 授权窗口 `core/authorization_window.py`（441 行，新）**。一份 `data/authorization_window.json` 描述「谁、在什么范围内、到什么时候、最多几笔、多少名义」可以放行：

- 封闭键集 `WINDOW_KEYS`＋封闭结论集 `WINDOW_VERDICTS`（含本轮新增的 `audit_unavailable`）——词表外即缺陷，读侧不许把「不认识」塌成「通过」；
- 证明绑定本次窗口：`proof = disable_proof(token, f"{window_id}|{expires_at}")`，**改有效期即毁掉验证**，与 r85 的 `#375` 磁盘凭证同源同尺；
- **已用量存在窗口文件内部**（`usage`），不是另开一本账 ⇒ 重启不会把额度重新填满；
- 默认 `DEFAULT_MAX_DURATION_S=3600`、硬上限 `HARD_MAX_DURATION_S=4h`、`DEFAULT_MAX_ORDERS=10`、`DEFAULT_MAX_NOTIONAL_USDT=10`，越界即拒；
- 显式范围才生效：`--symbols/--strategies` 缺省即拒签发（不给「无限范围」留后门）。

**② #389 待授权队列 `core/deferred_signal_queue.py`（325 行，新）**。**只有「等授权」这一类结论才可排队**：`DEFERRABLE_VERDICTS = ("no_window","expired","not_started")`；其余 verdict 一律走 `signal_archived` 审计行、不入队——把「被风控实质否决」的信号攒起来等窗口，等于攒一批等着被越权放行的单子。队列是 append-only JSONL，`ENTRY_STATES = ("queued","dispatched","expired","denied","voided_overflow","voided_restart")` 封闭、`max_entries=500`、`max_age_s=120`、2 MB 轮转；**`push()` 写盘失败返回 None，绝不把「写失败」解释成「已放行」**（落盘优先）。

**③ #390 编排环 `orchestration/scheduler/_authorization_chain.py`（300 行，新）**。5 s 一拍：窗口有效 → 把到期条目**交回 `signal_processor._process_signal` 重过全链**（判据 2：排队时的结论不算数，本环自己不判该不该下）；窗口失效的**沿上**（`_authz_last_active` 记录上一拍结论）只做一次「停止消费 ＋ 回武装 L0 ＋ CRITICAL ＋ `authorization_window_lapsed` 审计」，否则每 5 s 刷一条 CRITICAL 会把历史冲干净；队列里有人在等而窗口没开 ⇒ 120 s 节流告警 `deferred_signals_waiting`，把「有多少信号在等授权」说出来。回武装用 `by="authorization_window"`，经 `derive_arm_class` 归为 `policy_expiry`——**新窗口能覆盖它，而 `risk_auto`/`boot_fail_closed` 永远盖不过**。

**接线面（生产其余文件）**：`core/risk_gate.py` 的 `RiskGateResult` 加 `deferred`／`authorization` 两字段并 `to_dict()` 带出，`validate` 里 L0 分支改走 `_evaluate_l0_branch`；L0 分支本体拆进新模块 `core/risk_gate_l0_chain.py`（247 行 mixin，含 `set_authorization_chain()`、`_authz_audit` 失败即让放行 fail-closed、`_arm_class`、每 `(symbol,verdict)` 60 s 去重告警）；`core/kill_switch.py` 加 `ARM_CLASSES` 封闭集与 `policy_expiry` 判定；`services/signal_processor.py::_handle_risk_block` 把 `deferred`/`authorization` 带进 `[FUNNEL]` 告警与 `_risk_interceptions`；看板 `/api/kill_switch/status` 现回 `arm_class`，`toggle_kill_switch` 的成功回执统一由 `_audit_toggle_success` 写；只读出口＋签发/撤销/查询队列四个路由在新 `dashboard/authorization_routes.py`（126 行，`register_routes(app)` 由 `dashboard_api.py` 注册）；CLI `scripts/ops/issue_authorization_window.py`（136 行，令牌只经 `ENV_TOKEN_KEY` 读键存在性、**永不打印值**）。

**安全单调性（本轮的取向）**：窗口永远盖不过真实风控熔断或开机 fail-closed；审计写不进去 ⇒ 放行不成立；没接授权链的 gate 行为与今天逐字相同（旧 reason 串不变）；队列写失败不等于允许；窗口过期 L0 自动回武装。**这条链是收紧不是放宽**——它把「人可以解除 L0」改成「放行必须有范围、有期限、有额度、有 rid 同源审计，且到期自动回到阻断」。

**测试与门禁**：改前红证 `docs/ops/_r86_red_evidence.txt`——在 HEAD 的独立 worktree 上跑新用例 **23 failed / 0 passed**（红的是行为，不是 import）；改后三份合计 **74 passed**（`test_l0_deferral_chain_r86.py` 23 ＋ `test_authorization_window_r86.py` 29 ＋ `test_clock_skew_freshness_r86.py` 22），定向引用面 310 passed；复杂度红证 `docs/ops/_r86_complexity_red.txt`（13–14 项，含 `core/risk_gate.py` +230、`register_routes` 518→631）⇒ 按判据把 L0 分支与看板路由**拆成新模块**而不是就地加长，再重锚基线（披露本轮新增约 +1,759 LOC）。同批改写 `test_r85_killswitch_disk_proof_375.py` 的读侧名单，把新的合法只读站点 `dashboard/authorization_routes.py` 登记进去（`readers == ["dashboard/authorization_routes.py","dashboard/risk_routes.py","live/runner.py","utils/account_alignment.py"]`）。另自捕一条判据形状：`test_only_the_kill_switch_class_writes_the_state_file` 曾报 `writers == ['core/authorization_window.py','core/kill_switch.py']`——文件级谓词把「docstring 里提到 `kill_switch_state.json` ＋ 模块里有 `atomic_write_json`」算成写主；**不是给判据加例外，而是把那句 docstring 改写为不点文件名**（零功能改动），避免写侧口径被一个字符串提及污染。

## 二、39 笔订单 39 笔同因：把「不出单」从闸门改判为时钟（**#362 的实盘闭环**）

本轮最硬的产出不是代码，是一处归因改判。**今天进入 `executing` 的订单（08:53 前 37 笔、09:07 累计 39 笔）全部失败，且失败原因 100% 是同一条**：

```
2026-11-26 08:52:55 | WARNING | execution.order_executor._position_eviction:_check_price_freshness:49
  Price stale for SUI-USDT-SWAP: ticker age 14.1s > 10.0s
2026-11-26 08:52:55 | WARNING | execution.order_executor._executor:_determine_market_data:1835
  Price stale for SUI-USDT-SWAP (scalping_entry_mean_reversion), rejecting open order
```

按 event_id 关联 `executing -> failed` 与它的 reject 行，37 笔逐笔归因：SUI-SWAP 19、XRP-SWAP 10、XRP 现货 3、ETH 现货 2、ARB-SWAP 1、SUI 现货 1、ETH-SWAP 1 —— **全部**是这一条，没有第二种死法。而 `data/clock_skew_status.json` 记的偏移正是 **13,045 ms（`sign_convention=local_minus_server`，07:59:20 由 `exchange_drift_check` 写下）**；我在 08:5x 用 `/api/v5/public/time` 独立复核得 **13.049 s**，与盘上一致（差 4 ms）。公盘 ticker 现场对表：

| 标的 | 裸本机时间算出的 age | 扣 13.045 s 后 | 阈值 |
|---|---|---|---|
| SUI-USDT-SWAP | 14.10 s | **1.05 s** | 10.0 s |
| XRP-USDT-SWAP | 13.94 s | 0.90 s | 10.0 s |
| XRP-USDT | 13.71 s | 0.66 s | 10.0 s |
| SUI-USDT | 13.64 s | 0.59 s | 10.0 s |

`5c58792` 改的就是开火那一行（`_position_eviction._check_price_freshness` 换用 `utils.clock_skew.exchange_aligned_now()`，并给每条 reject 追加 `clock_basis=`），**阈值 10 s 一字未放宽**。同源的还有 `core/okx_client._is_ticker_server_fresh`（5 s 判据，今日 `Ignoring stale ticker response` 421 条）与 `_executor` 的下单前预检。

**读侧判据核对（不看代码看判据）**：`utils/clock_skew.py` 的 `_offset_decision` 只在 `state ∈ {failed, stale}`、`skew is None`、或 `|skew| > COMPENSATION_CAP_S(60 s)` 时拒补偿；`read_status` 里 `exceeds_tolerance` 只追加进 `gaps`、**不降级 state**——否则「偏移大到必须补偿」恰好会撞上「偏移大到不许补偿」的自我否定。盘上这份：error 为 null、age 未超 `TRADING_MAX_AGE_S=6h`、13.045 s < 60 s ⇒ `applied=True offset_s=13.045 basis="applied"`。所以「装载即见效」这条不是推测，是逐判据走出来的。

**同时必须承认：08:40:39→09:04:07 这段 `[FUNNEL]` 普查（共 97 行）是** 54 条 `gate=capital_allocation` ＋ 27 条 `gate=signal_processor` ＋ **13 条 `pass`** ＋ 2 条 `threshold` ＋ 1 条 `pnl_projection`——**L0 与 regime_gate 各 0 条**；按 reason 细分聚焦类 54 条（`capital_focus_symbol_not_focused` 21／`capital_focus_strategy_not_focused` 2）、`high_value_symbol_low_equity` 13、`rule_risk_min_margin` 4，全打在**非焦点标的**上（焦点是 `spot_grid`/`SUI`）。**而漏斗放行的那 13 条，与执行器 `executing -> failed` 的 13 笔（08:48:22→08:52:55）一比一配对**——焦点单一路畅通走到执行器才死于新鲜度。这与 r85 段内的判断相反——r85 说「出单只差运营者推 L0」，那是对的（那时 L0 是武装的），但没看到 L0 之后还有这一层。**教训归位：`Price stale` 不在 `[FUNNEL]` 词表里，它是执行器 reject，不是漏斗 reject**——我先前按「窗内 freshness reject = 0」下过「新鲜度已不是卡点」的结论，错在用了不含该站的尺子。

**这条死法在重启前一刻仍是活的（不是早晨的快照）**：09:06:57 `evt-mwwur4zd-01078`（SUI-SWAP buy，`Price stale ... 13.9s > 10.0s`）与 09:07:09 `evt-mwwure5l-01080`（ETH-USDT 现货 buy，`ticker age 14.0s`）两笔照样 `executing -> failed`，09:07:33 第三笔 `evt-mwwurwwa-01082` 正卡在 `init`。`orders.db` 用 `create_time`（**real 型 epoch**，不是 ISO 串——我第一次按 `like '2026-11-26%'` 查得到 0 行，是尺子错了）按当日零点重算：**今日 40 行＝39 `rejected`＋1 `init`，`reject_reason` 39 条全是 `failed`，无一例外**。交易所侧只读对表（签名走 `.env` 凭证＋`127.0.0.1:7897`）：`/trade/orders-pending` **0 条**、`/account/positions` **0 条**、`/account/balance` USDT `availBal=22.169136863878993`——与 `data/position_state.json` 分毫不差。⇒ 重启不会留下任何未跟踪的在途委托，本地那条 `init` 从未提交到交易所（新鲜度 reject 发生在提交之前）。

## 三、背书自捕：我把复杂度基线锚在了最后两次 `.py` 保存之前（**#236 一族第 6 形态**）

第一份全量回归（`docs/ops/_regression_20261126_084656.txt`，STAMP **08:46:56 commit=0501726 file_count=1163**，`.err` **0 字节**，BelowNormal 与引擎同跑）结果：

```
============ 2 failed, 7474 passed, 69 warnings in 761.78s (0:12:41) ============
FAILED tests/unit/test_complexity_freeze.py::test_live_repo_matches_committed_baseline
FAILED tests/unit/test_r74_census_predicate_gate_309.py::test_309_census_denominator_equals_the_frozen_baseline
```

**这份不作背书**。守卫 `py_mutation_guard.py check --marker …` 复跑 **CLEAN rc=0**（起点后零 `.py`/基线保存），工作树 `git status --porcelain` 除台账/回归原件外无一个 `.py` 改动，HEAD 仍是 `0501726` ⇒ 被测树就是提交的那棵树，红因在提交之前：**我 08:44:02 跑 `--update` 锚基线，之后又保存了两个跟踪 `.py`——`tests/unit/test_r85_killswitch_disk_proof_375.py`（08:45:55）与 `core/authorization_window.py`（08:46:17）**，然后才提交。逐文件对账精确命中：`[('core/authorization_window.py', 440, 441)]`——就是我为躲开写主谓词而改写的那句 docstring 多出一行，`file_count`/超长函数不变，只有 `total_loc` 差 1（盘上 255,783 vs 基线 255,782）。

处置：09:01:11 重锚基线（512 文件／**255,783**／超长函数 101），两条原红用例定向复跑 **50 passed**，然后重跑全量作为本轮唯一签字件。红的那份原件**保留不删、不改名**，只在本节声明它不作背书——它是「基线必须在最后一次 `.py` 保存之后锚」这条判据的实物证据。

**新谓词规则入库**：`--update` 不是收尾动作而是**收尾之后的动作**——凡是「改代码 + 重锚基线 + 跑背书」三连，锚基线必须排在最后一次 `.py` 保存之后；守卫只能证明「STAMP 之后没人动」，**不能证明「STAMP 之前那次锚动在了正确的时点」**。#236 前五种形态是「STAMP 后保存」，这第六种是「STAMP 前锚早」，形状不同、后果相同。

## 四、装载语义：L0 此刻是解除态 ⇒ r86 整条链装载后是休眠的（**装载 ≠ 见效，本轮是反向**）

`core/risk_gate.py::validate` 里 L0 分支的位置是 `if self._kill_switch.is_enabled() and not is_close:`，**窗口/队列/编排环全在它里面**。而运行盘 `data/kill_switch_state.json` 现态是顶层 `enabled=false`／`reason=dashboard_web`／`enabled_by=dashboard:sha256:306ca828`，解除凭据在 **`authorization` 子字典**里（可复现取法：`json.load(...)["authorization"]`）：`receipt=applied:proof_verified`／`at=2026-11-26T08:40:39.602490`／`request_id=55ab104462e44e99879392606b38b4f7`／`proof=sha256:17236fec08ede46376f52c50e4bf57fc`／`pid=90016`／`actor.actor_token_fp=sha256:306ca828`／`actor.actor_receipt=applied:operator_token`——运营者本人第二次经看板凭证解除（这是 r85 段内那条「唯一签字件」之后的新事件，且**无论顶层还是 `authorization` 里都没有 `arm_class` 字段**，证明它是 r86 代码之前写的；装载后 `KillSwitch._load` 会用 `verify_disable_block(authorization)` 复核这条凭证，凭证有效 ⇒ 解除态跨重启保留）。

所以：

1. 装载 `0501726` 之后，若 L0 仍解除，`_authorization_chain_tick` 每 5 s 会跑，但因为闸门不走 L0 分支，**队列里不会有条目、不会有告警、不会有窗口消费**——看板 `/api/kill_switch/authorization_window` 会回 `verdict=no_window` 而 `deferred_queue.pending=0`，这是**正常**而不是「没生效」；
2. 第一笔真实下单会走「L0 已解除」的老路，**不经过**本轮那条链；
3. 要让链路第 2/4/5 步真正工作，需要 L0 处于武装态——武装是**收紧**方向（`enable` 不需要令牌），可以由我做，但做完之后不出单，直到运营者下发窗口（`scripts/ops/issue_authorization_window.py` 或 `POST /api/kill_switch/authorization_window`，令牌取 `.env`，我不自造）。

`utils/clock_skew.py` 的周期重测环（`clock_skew_refresh`，1800 s）则相反：装载即生效，且是 #362 长期成立的前提——盘上那份读数一旦超过 `TRADING_MAX_AGE_S=6h`，`basis` 会变成 `stale_reading`、补偿停止、37 笔那种死法就会回来（fail-closed 方向正确，但不该靠人记得跑工具，这也是我把环接上的原因）。

## 五、新登记与待运营者决策

**#391（链路第 3 步未实现，登记未修）**。`core/capital_adaptive_allocator.py` 里确实有 regime 驱动的聚焦轮换 `_rotate_regime_blocked_strategy`（`:334`），但它的生效前提是候选列表长度 > 1：显式聚焦时 `enabled = [self._focus_strategy]`（`:182`），生产配置 `focused_allocation.focus_strategy: spot_grid`＋`focus_symbol: SUI`＋`single_position: true` ⇒ 单元素列表，`_rotate_unproductive_strategy` 在 `len(eligible)<=1` 早退，regime/slippage 轮换的 `return remaining or eligible` 又把它回填成原列表 ⇒ **轮换恒为 no-op**，聚焦只能靠 `kernel/focus_starvation.py::FocusStarvationBreaker`（900 s idle → 300 s 旁路）周期性泄压，今日已触发 **7 次**（最近 08:48:01）。链路第 3 步要的是「仲裁说 breakout 就切趋势、退出就切回 spot_grid」，需要一个新的运行期聚焦覆盖层（读 `regime_gate._resolve_regime_info` 同源的仲裁结论、带滞回与到期、每次切换写 `control_audit.jsonl`），并受复杂度门禁约束（新模块，不在存量文件里加长）。**取证已说明它不是当前卡点**，排在装载 #362 之后。

**待运营者**：① **重启装载 `5c58792`＋`0501726`——运营者已于 09:07 选定 A 案：直接重启装载、沿用 08:40:39 那条已验证的解除令**（不预先武装 L0）。含义按第四节：装载即出单，走「L0 已解除」的老路；本轮那条窗口/队列链装载后仍是休眠态，要让它承重需要一次**收紧**动作（武装 L0）＋运营者下发窗口。② 若之后走窗口，签发命令是 `python scripts/ops/issue_authorization_window.py --minutes 30 --symbols SUI,XRP --strategies spot_grid,scalping --max-orders 10 --max-notional 60 --reason "..."`（实参名逐条核过：`--minutes/--start-in/--symbols/--strategies/--allow-all-symbols/--allow-all-strategies/--max-orders/--max-notional/--reason/--revoke/--request-id`；令牌只读 `.env` 键，我不打印也不自造）。③ **#340 告警投递通道**在本轮之后变成链路的承重件——链路第 2 步写着「告警」，而今日 `data/alert_delivery.jsonl`（截至 09:03）564 行＝`no_channel_configured` **534** ＋ `logged_only` **30**、**外部送达 0**，其中 CRITICAL **64** 条（`agi_alert_action` 31／`LOG_CRITICAL` 30／**`kill_switch_disabled` 2**／`orphan_position` 1；`channels` 字段 564 行全为空数组）；`ALERT_WEBHOOK`/`TELEGRAM_BOT_TOKEN` 为空、email 有凭证但 `channels.email.enabled=false`。顺带这条 `kill_switch_disabled` CRITICAL **2 次**正是 r80 升级＋今日两次人工解除（07:50、08:40:39）留下的回执——**解除是有声的，只是声音出不了本机**。④ 旧队列不变：#387（regime 归因挪到真正开火的 `signal_processor:1293/:1339`）、#384 的三个出口、#381/#383、#363、#353、#369 正证、#321、#312、#332/#334、B2/B3、#296、#341、#346/#350/#351/#352/#357。

**资金面（本轮只读零动作）**：`risk_status.json` 的字段名是 **`current_equity`**（不是 `equity`）：**09:03 读 29.402365506409154、09:06 读 29.39154698441579**（同为 mark-to-market 抖动，非成交——`orders.db` 期间零新单）；peak 156.97316417947096、`initial_capital` 29.116986242906133、`is_paused=false`、三档 tier 全 false、`consecutive_losses=0`、`daily_pnl` 0.285379263503021 → 0.2745607415096565、`current_drawdown` −0.009785601684097086 → −0.009414053764321008。`position_state.json`（08:56:30）**`positions={}`、`position_count=0`、`used_margin=0.0`、`available_balance=22.169136863878993`**；`orders.db` 今日 **67 笔全 `rejected`（10:35 定稿，见第二节）**、在途 0；拟下单名义逐笔核过 **≤6.4 USDT**（SUI-SWAP short 3.92@0.6706＝2.63、XRP-SWAP short 1.58@0.9396＝1.49、XRP 现货 buy 6.80@0.9404＝6.39），无放大。引擎 pid **90016** 与看板同栈仍是 02:12:41 那一代 ⇒ 本轮无非计划重启；我未解除任何保护、未下任何开仓令、未动 `config.yaml`。

## 六、不开单根因链（10:35 定稿，运营者令「分析不开单根因」）

**一句话**：今天 0 笔成交与「交易所从未收到过我们任何一张单」是同一件事——**本机时钟比 OKX 快 ≈12.8 s，而价格新鲜度门的阈值是 10 s，于是 67 笔走到执行器的订单 67 笔必死**。根因不在任何一道安全闸门里。

**因果链（每一层都有盘上实物，不是推断）**

| 层 | 事实 | 取证 |
|---|---|---|
| ① 终端现象 | 今日 67 笔订单 67 笔 `rejected`，`cl_ord_id` 里 **`okxqt` 前缀 0 条** ⇒ 交易所侧从未收到本系统任何委托 | `orders.db` 按 `create_time>=当日零点` 实查 |
| ② 死因唯一 | 67 笔逐笔按 `trace_id` 关联到 `Price stale`——**交集 67、订单里没有一笔不带这条** | `evt-*` 关联集合运算 |
| ③ 数值机制 | 裸本机算出的 ticker age **13.20／13.90／15.00 s**（min/中位/max），阈值 `config.yaml:93 price_freshness_max_age_sec: 10.0` ⇒ **恒真**；扣掉实测偏移 12.751 s 后 **0.45／1.15／2.25 s**，全部 >0 且全部 <10 ⇒ 数据其实新鲜，且 `local_minus_server` 的符号方向被这批正数反向验证（方向反了会得到 ≈26 s） | 同一批 reject 行的数字 + 现场 `measure_once()` |
| ④ 偏移从哪来 | **`W32Time` 服务 `Status=Stopped / StartType=Manual`，而机器 `LastBootUpTime=2026-10-15 11:01:54`**——开机 42 天零时间同步，实时钟自由漂移出来的 ≈13 s（≈9 s/月量级） | `Get-Service W32Time`、`Win32_OperatingSystem` |
| ⑤ 为什么没人知道 | 三处观测面同时失灵：`orders.db.reject_reason` 只有裸 `failed`（无机器码，#142 家族）；`Price stale` 是**执行器 reject，不在 `[FUNNEL]` 词表**里（漏斗 67 条全 `pass`，看板看着一路绿灯）；`alert_delivery.jsonl` 564 行 **外部送达 0**（#340）——所以「闸门在拦」是唯一能被看见的叙事，而它在拦的其实都是非焦点标的 | 见第二、五节 |

**同源的第二个受害者（比 67 笔更大）**：`core/okx_client._is_ticker_server_fresh` 用同一把被污染的尺子做 **5 s** 判据，今日 **`Ignoring stale ticker response` 625 条**——行情被当成过期丢掉，喂给 regime/决策的数据质量同时在掉。这不是「挡住开仓」的代价，是纯粹的数据浪费。

**排除清单（今天不是这些造成的，逐条给反证）**
- **L0 熔断**：`risk_gate_blocked:L0_kill_switch` 全天 288 条，但 **08:40:39 之后 0 条**（解除态，`authorization.receipt=applied:proof_verified`）。
- **regime 门**：全天 241＋59＋35＋4＋1 条，**08:40:39 之后 0 条**。
- **权益/暂停/档位**：`is_paused=false`、三档 tier 全 false、`consecutive_losses=0`、equity 29.39。
- **交易所可达**：公盘 `/public/time` 与私盘 `/account/balance`、`/positions`、`/trade/orders-pending` 全部 `code=0`（09:08 实测，0 挂单 0 持仓）。
- **签名时间窗**：`core/okx_client.py:864` 用 `datetime.utcnow()`（同样受污染）签 REST，但**今日零条时间窗报错**——OKX 的时间容差比 10 s 新鲜度阈值宽，所以「先坏的是新鲜度门，不是鉴权」。（今天 12 条 `50110` 是**出口 IP 不在密钥白名单**（IPv6 漂移，#341/#381 一族），与偏移无关，我当时误把它当时间戳证据，已推翻。）
- **#391 焦点死锁**：它是 `pass` 只有 67 条的原因（全天漏斗 1,759 行＝488 `high_value_symbol_low_equity`／288 L0／241+59+35+4+1 regime／198+63+57 聚焦／180 优先级／67 pass），但它**不是 0 笔的原因**——因为 67 条 pass 全死在同一个地方。

**残余缺陷（本轮新登记 #392）**：新鲜度判据是 `abs(本机 now - ticker ts)`——**带符号的信息被 `abs()` 吃掉了**。偏移为正（本机快）时它挡住一切，偏移为负（本机慢）时它会把 26 s 的真过期行情算成 ≈0 s 一路放行。#362 补的是「量级」，`abs()` 的「方向盲区」还在：应额外断言 `ticker ts <= aligned_now + 容差`（未来时间戳＝异常，必须 fail-closed 报警），并把 `skew_ms` 与 `basis` 落进每笔 reject 的机器可读字段。

**处置顺序（谁修什么）**
1. **装载 `5c58792`（#362）**：让系统在**任何**时钟状态下都按交易所时间判新鲜度——不依赖 OS 修好，这是它必须先行的理由。
2. **修 OS**（需运营者点头）：`net start W32Time && w32tm /resync`。⚠️ 一次性 −12.8 s 阶跃落在跑了 42 天的实盘进程上会牵动日志时序、WS 重连与所有 `time.time()` 差值，**建议放在装载后的下一个自然停栈点**，而不是此刻。
3. `clock_skew_refresh` 环（1800 s）保证 6 h 后读数不失效（失效方向是 fail-closed，会重新变成「不出单」）。
4. 修完之后的**可证伪预测**：reject 行带 `clock_basis=applied`；`Price stale` 从 67/日 掉到 ≈0；`Ignoring stale ticker` 从 625/日 显著下降；`orders.db` 今日首次出现 `okxqt` 前缀与 `submitted`/`filled` 状态。若装载后这些预测不成立，说明还有第二层卡点，按 #392/#340 继续挖。

## 七、装载后验证（10:37:30–10:50，A 案执行完毕）

**装载证明**：`stop.py`（10:37:30，端口 8080 释放、零残留进程）→ `rotate_contaminated_ledgers.py`（rc=0）→ `start.py`（10:38:00，`Git 提交: 7d07e3e`，引擎 PID 86740、看板 62076、看门狗 56852，总耗时 22 s）。`read_boot_fingerprint()`＝**`commit=7d07e3e / tree_clean=true / tree_matches_boot=true / dirty_count=0 / matches_head=true / load_proof_complete=true / state=ok / gaps=[]`**——`5c58792`(#362) 与 `0501726`(r86) **自此为运行码**。L0 仍解除：`enabled=false`、`authorization.receipt=applied:proof_verified`、`at=08:40:39`、`pid=90016`——**旧栈签发的解除凭证跨重启被 `_load` 复核通过并保留**（第四节预测成立，我未自造窗口、未自解除任何保护）。

**#362 的预测逐条命中（窗 10:38→10:50，只读）**：`Price stale` **0 条**（装载前今日 67 条）、`Ignoring stale ticker` **0 条**（装载前 625 条）。因为已无新鲜度 reject，`clock_basis=` 自然也是 0 条——这条要等下一次真出现 reject 才能正证，我不把它记成「已验证」。

**但重启本身制造了第二个（临时的）卡点，且是我造成的**：`stop.py` 落在 10:37:24 那笔 ETH-USDT 的在途瞬间——`orders.db` 留了一条 `status=init`、`exchange_order_id=NULL`、`cl_ord_id=NULL` 的残留（`evt-mwwxzghl-01382`）。新栈 10:38:36 启动同步按 fail-closed 判脏：`ALERT [order_dirty]` → **`trading gate CLOSED: dirty_orders`** → `暂停新委托`。自愈链按 `execution/order_selfheal.py` 的设计走完：`INIT_RESIDUE_GRACE_SECONDS=600`（10:37:24＋600 s＝10:47:24）→ **10:47:28 `init residue -> rejected`** → `patrol_reopen_successes=2`×`patrol_interval=4 s` → **10:47:32 `trading gate OPENED`**。全程 8 分 56 秒，**我没有绕过闸门、没有手改数据库**——这是 #38＋#49 那条「巡检是唯一还能自愈的地方」的第一次实盘正证。（中途 10:44:07 还有一次 `patrol_api_failed` 短关，属交易所 API 抖动。）

**归因新缺陷 #394（本轮由它把结论带偏过一次）**：装载后头 9 分钟漏斗 31 行全是 reject、0 个 `pass`，其中 19 行标着 `gate=pnl_projection reason=bear_case_threshold`，看起来像「AGI 下行投影否决」。取 `data/events/events_2026-11-26.jsonl` 的原文才发现**今日 42 条 bear_case 事件 100% 是 `bear_case_projection:execution_unavailable:trading_gate_closed:*`（35 条 `patrol_api_failed`＋7 条 `dirty_orders`），真·下行投影否决 0 条**——`_reject_bear_case_open_signal` 把「执行链路不可用」和「投影超阈」折叠进同一个 `reason_code`，看板/漏斗上就再也分不开。闸门 10:47:32 重开后这类事件立刻归零，因果闭合。修法：拆 `reason_code`（`execution_unavailable` vs `bear_case_threshold`）并把 `reason` 原文带进 `[FUNNEL]` 行——登记 **#394**，与 #392（`abs()` 符号盲区）、#395（**重启链应在停栈前确认在途单归零/落终态**，否则自伤 600 s＋两轮巡检）同批。

**10:47:32 之后的实况**：窗内 9 行漏斗＝7 `capital_focus_symbol_not_focused`＋2 `high_value_symbol_low_equity`，**焦点标的 SUI 在 10:45:43 之后再没有产生过信号**——也就是说新鲜度这道墙已经拆掉，眼下等的是焦点信号本身；这与 #391（显式聚焦时候选列表恒长 1、轮换 no-op）直接相关，链路第 3 步不实现，焦点就只能等市场自己送 SUI 信号或等 900 s 的 `FocusStarvationBreaker` 泄压。观察窗继续。

## 八、第 87 轮：把「判据骗自己」的三处一次改掉（#392／#394／#395，生产 `5b9bca4`，未装载）

运营者令「按待办与建议执行」→ §七 待办的三件登记项本轮做成交付。OS 时钟本身仍修不了：
`net start W32Time` 在非提权 shell 里返回拒绝访问，`w32tm /query /status` 报服务未启动
（0x80070426），10:38:51 现场读数 **skew_ms=12778**——机器照旧快 12.8 s。正因如此 #392
从「nice to have」升格成 **修时钟的前置安全网**：不先给它带符号，OS 一 resync 就会把
系统打回零出单（盘上旧读数 `TRADING_MAX_AGE_S=6h`、重测环原为 1800 s 都不会立刻失效）。

**#392 一把尺、带符号**。新增 `utils/clock_skew.ticker_freshness(ts, max_age_s)`：
`signed = aligned_now - server_ts`，只在 `applied` 且 `signed < -FUTURE_TOLERANCE_S(2.0)`
时改记 `basis=offset_inconsistent` 并**退回裸比较**（方向是「不让一把可疑的尺子挡住真数据」，
与 #362 同源心法）；无 ts 记 `no_ts`、`age_s=None`，绝不塌成「0 秒所以新鲜」。三个消费点
全部改走它——`_position_eviction`（10 s 开仓门）、`core/okx_client._ticker_server_age_seconds`
（5 s 数据门，今日 625 条丢弃的来源）、`_executor` 的 3 s 预下单校验；**阈值一个字节没动**。
`COMPENSATION_BASES` 封闭词表补 `offset_inconsistent`/`no_ts`（#148/#230 纪律）。
重测环 `clock_skew_refresh` 1800→600 s，把错读数的最大暴露窗压到十分钟级。
源码门禁（test_14）禁止任何消费点再自写 `abs(aligned…)`／`abs(_aligned…)`。

**#394 漏斗词表不再折叠因果**。`_reject_bear_case_open_signal` 过去把
`execution_unavailable:trading_gate_closed:*`（发单通道关着）与
`bear_case_horizon=… below_threshold=…`（AGI 真否决）都打成
`layer=pnl_projection reason_code=bear_case_threshold`——今日 **42/42 全是前者**，
我据此差点去查投影阈值。现在执行链路不可用走 `layer=execution_gate` 且 `reason_code`
带真实尾串，`_classify_reject_reason` 补 `execution_unavailable → execution_gate` 前缀映射。

**#395 停栈自伤变得可见**。判据与落盘放进新模块 `utils/stop_inflight_census.py`
（在途词表从 `kernel.order_state_machine` 的非终态推导，并上账本侧的 `init`/`partial_filled`）；
`stop.py` 在 [0/4] 步、任何 kill 之前普查一次并写 `data/stop_inflight.json`；
读侧 `read_stop_inflight_note()` 由 `write_boot_fingerprint()` 调用，把
`stop_inflight_count/worst_trace/expected_selfheal_s` 一并写进装载指纹并当场出声
（2 h 以上的旧标记不再报，免得制造新的误导）。**宽限期由 `stop.py` 注入真值**：
`utils` 一旦 import `execution` 就会新增包级依赖环（架构门禁 [A] 首次跑出
`execution <-> utils` 即为此），改注入后环数回到基线 1、`dependency_guard` 反向边 0。

**门禁与签字件**：改前三段红证 `docs/ops/_r87_red_evidence.txt`（首证 **20 failed／5 passed**；
第二段是 test_14 扩到第三处判据；第三段是 #395 读侧与模块拆分——`git show HEAD:utils/boot_fingerprint.py
| grep -c note_stop_inflight_for_boot`＝0，普查模块在 HEAD 里不存在）。首证之后我更正了自己的
夹具错误（把「ticker 滞后 1.2 s」相对本机裸钟造数据，参照系应是补偿后的 `aligned_now`），
更正记录原样写在红证文件里，没有借此删掉任何断言。签字件 32 条（14＋5＋13）全绿；
r86 的 22 条因消费点改走统一尺，把注入层从「模块函数名」下移到 `clock_skew.status_path`，
判据本体未动。复杂度按 [B]/[C] 的要求先把新逻辑搬出冻结文件（`stop.py` 229→242、
`start.py::main` 回到 276→不增）再重锚：**513 文件／256,078 LOC／超长函数仍 101**；
架构、依赖、阻塞 REST（8／40）、INIT 残留（0）、台账列结构（123 行）五门禁 PASS。

## 九、装载后观察窗（10:47:32 重开 → 11:25，只读）＋ 新登记 #396

`Price stale` 自 10:37:20（旧栈 pid 90016）之后 **0 条**；新栈 86740 心跳 11:17:39 年龄 0 s、
`status=running`、23 线程。闸门重开后 `orders.db` 今日新增 **5 笔**（全天 74 笔，全 `rejected`），
逐笔到日志里对上了死因，**没有一笔是新鲜度**：

| 时间 | 标的 | 策略 | 死因（原文） |
|---|---|---|---|
| 10:53:45 | SUI-USDT-SWAP | scalping | `Rejected micro-trade: notional=2.56 < min=5.00` |
| 10:54:48 | ARB-USDT-SWAP | grid | `Rejected micro-trade: notional=1.54 < min=5.00` |
| 10:55:46 | SUI-USDT-SWAP | scalping | `Rejected micro-trade: notional=2.18 < min=5.00` |
| 10:56:11 | SUI-USDT-SWAP | scalping | `Rejected micro-trade: notional=2.15 < min=5.00` |
| 11:04:29 | SUI-USDT | spot_grid | `Order blocked: 24h volatility 11.5% > threshold 10%`（`config.yaml:73`） |

结论：**#362 之后链路的卡点已经从「尺子」挪到「钱」**。`_get_min_notional`
（`execution/order_executor/_dependency_setup.py:199-236`）在 `equity≈29.4` 下取
`max(min(手续费反算≈3.0, totalEq*0.25≈7.35), 5.0) = 5.0` USDT 硬下限（注释自称「全链路统一开仓下限」，
`except` 分支也返回 5.0），而定单规模算出来只有 1.5–2.6 USDT——**下限与规模互斥，4/5 必死**。
这不是阈值该不该放宽的问题（放宽＝削弱护栏，须运营者签字），而是两件事：

- **#396（本轮登记）**：5.0 USDT 下限与实际下单规模没有闭环校验。规模侧（focus 分配 ×
  `position_boost` × 名义上限）应在**信号阶段**就判「这笔够不够下限」并把结论写进漏斗，
  而不是烧掉一个订单槽、写一条 INIT 行、再在执行层拒——后者还顺带把 #395 的残留形态
  每天复制 74 次。修法方向：`signal_processor` 侧只读预检（复用同一个 `_get_min_notional`
  的尺，不新造常量）＋ 漏斗新增 `execution_gate/below_min_notional_at_signal`；
  规模本身若需上调，属另一件需签字的事。
- 11:04 那笔（现货网格、24 h 波动 11.5%）是**按设计否决**，与 §六 的结论一致：门槛在的时候它就该挡。

**待办更新**：① 等本轮背书回归（`docs/ops/_regression_20261126_111730.txt`）跑完 → 验签字件 →
**请求重启确认** → 装载 `5b9bca4`（#392/#394/#395）；装载前先手查 `orders.db` 在途归零，
不再重演 10:37 那次自伤。② 提权后由运营者执行 OS 校时，随后立刻
`refresh_measured_skew(proxy="http://127.0.0.1:7897")` 重测；#392 装载后即使忘了重测，
最坏也只是退回裸比较（`basis=offset_inconsistent` 会印在日志里），不会再变成零出单。
③ #391（链路第 3 步 breakout→趋势／退出→spot_grid）与 ④ #396 依次排在装载之后。

## 十、11:24 追加取证：闸门今天关了 **49 次**，其中 48 次不是停栈造成的（**登记 #397**）

装载后观察窗继续读到一条 §九 没覆盖的事实。把 `execution.order_persistence` 的
`trading gate CLOSED/OPENED` 全量成对统计（脚本口径：正则取时间戳＋reason，CLOSED→OPENED 配对累加）：

| 关闸原因 | 次数 | 累计停单 | 说明 |
|---|---|---|---|
| `patrol_api_failed` | **49** | **9.9 min** | 中位每 **416 s** 关一次，最近 11:23:53 |
| `dirty_orders` | 1 | **8.9 min** | 就是 §五 那次停栈自伤（8 min 56 s，与 #395 的读数逐位相同） |

**根因不是策略、不是任何安全阈值，是巡检 REST 挂到 10 s 超时**（11:23:53.854 原文）：

```
ERROR | execution.order_persistence:_run_patrol_io:1063 - patrol I/O timed out: operation=fetch_open_orders timeout=10.0s
ERROR | execution.order_persistence:_patrol_once:1081 - patrol pull timed out after 10.0s
ERROR | execution.order_persistence:_alert:1214 - ALERT [order_api_patrol_failed]: 巡检拉取挂单超时: 10.0s
ERROR | monitoring.alert_manager:send_alert:117 - Alert [order_api_patrol_failed] ...   ← 且无投递通道（#340）
```

同一出口同一天 `slow patrol I/O` **5,460** 行，`fetch_open_orders` 的耗时分布是
**中位 1.53 s／p90 4.17 s／最大 19.36 s**——而 `config.yaml:365` 的 `patrol_interval` 是 **4.0 s**。
**p90 已经大于节拍**，所以巡检环常态性追不上自己的调度周期，10 s 超只是这条右尾的必然出口。

`49` 次关闸 × `patrol_reopen_successes=2 × 4.0 s` 的重开代价，就是那 9.9 分钟的零出单。
方向上这是**对的**（拉不到交易所挂单＝不知道外面有什么单＝fail-closed 停手），
所以本轮**不动超时、不动重开条件**（那两道都是护栏，放宽须签字），只做登记与归因：

- **#397（登记不修）**：交易闸门的可用性现在直接绑在一个中位 1.5 s、p90 4.2 s 的 REST 调用上，
  且**每次关闸都发一条无投递通道的 CRITICAL**（同一条错误今天既停过 15 s 的单、也贡献过 412 条高危零送达）。
  修法候选，按危害从小到大：①把 `patrol_api_failed` 与 `dirty_orders` 两类关闸**分开归因**——
  前者重开只需要「一次拉通」而不是「两次连续干净巡检」，因为它没有需要等自愈的 INIT 残留（这是**收紧语义**
  不是放宽：脏单类仍走 600 s 宽限）；②巡检改用更小的载荷／独立会话，避开代理右尾；
  ③节点侧（运营者早前已「授权我切节点」）把 `fetch_open_orders` 的 p90 打回 4 s 以内。
- 归因纪律：本轮我先看到 11:23:53 那次关闸、**差点**把它记成「又一次停栈自伤」——
  它是 `patrol_api_failed`，与 #395 无关。**同一个观测量、不同 reason_code，就是不同的病**（#394 的同族教训）。

顺带把 #395 的概率说清楚（`orders.db` 今日 80 笔、活跃窗 3.49 h 实测）：每笔从写 INIT 到落终态
**中位 9.0 s、p90 21.2 s**，合计 **12.5 min** 的「在途可见窗」÷ 3.49 h ⇒ **≈5.96 %**；
把那次 604 s 的自伤本身算进去是 **10.73 %**。也就是说**随机时刻停栈，约每 17 次就会撞上 1 次**
「停在在途瞬间」——而代价每次是 9 分钟零出单。这不是运气问题，是 #396 那条
「先写 INIT 再在执行层拒」的形态把窗口每天撑开 20 多分钟：修掉 #396，#395 的暴露窗自己就缩掉一大半。

## 十一、背书回笼 ＋ 状态守卫一条误报的取证（**登记 #398**，未修）

**背书（`5b9bca4` 的生产树）**：`docs/ops/_regression_20261126_111730.txt` ＝
**7508 passed / 0 failed / 69 warnings in 762.92s (0:12:42)**，`.err` **0 字节**，
marker STAMP **11:17:30**／`commit=5b9bca4`／`file_count=1167`。三道独立复核：

1. `py_mutation_guard check --marker …` → **CLEAN rc=0**；
2. 自行 `git ls-files -z` 反查：**1166 个跟踪 `.py` 中晚于 STAMP 的 0 个**，基线 mtime **11:16:52** 早于起点；
3. 引用面 `git diff --name-only 5b9bca4..HEAD` ＝ 只有 2 个 docs 文件、**`.py` 0 个**
   ⇒ **被测生产树与 `5b9bca4` 逐字节相同**，这份背书覆盖现在要装载的代码。

签字件复跑 **106 passed**（#392 的 14 ＋ #394 的 5 ＋ #395 的 13 ＋ r86 的 22＋23＋29）。

**一个必须记下来的shell 陷阱**：守卫第一次跑我按 `… | tail -8; echo rc=$?` 取码——
`$?` 拿到的是 **`tail` 的 0**，不是守卫的。加上守卫自己在非 `-X utf8` 子进程下会先打一行
`FAIL-LOUD 子进程未开启 UTF-8 模式`（GBK 控制台里还是乱码），**这一行紧跟 CLEAN 之前**，
很容易被读成「守卫判红」。第二次用 `-X utf8` 且不接管道，才拿到干净的 `CLEAN rc=0`＋退出码。
判据：取守卫/门禁的退出码必须**单独 `rc=$?`，不接管道**。

### #398 守卫误报 `conditional_orders.json polluted_not_restored`（短会话专属）

复跑签字件时状态守卫出声（`tests/conftest.py:481`）。**这条不是测试污染**，取证如下：

- 静置不跑任何东西，`data/conditional_orders.json` 的 mtime 自己在走：11:32:07 → 11:32:23 → 11:32:55
  （大小恒 138 B）⇒ **写主是实盘引擎 pid 86740**，不是 pytest；
- 两次引擎自写相隔 40 s 做 `diff`，唯一差异是 `"saved_at"` 一行 ⇒
  `collect_persistent_state()`（`core/conditional_order_manager.py:265-293`）把**挂钟写进了 blob**，
  而守卫比的是**内容字节**（`current[path] != blob`）——只要引擎在会话中途刷一次，内容就必然不等；
- 为什么全量回归从没报过：`_LIVE_SAMPLE_INTERVAL=1.0` 的判据是「会话内 mtime 前进 **≥2 次** ⇒ `live_owned`（跳过）」，
  而引擎的刷新周期实测 **16–30 s**。12 分钟的回归里它前进几十次 ⇒ 归 `live_owned`；
  我这次 **9.75 s** 的定向复跑只前进 1 次 ⇒ 掉进 `polluted_not_restored`。

**为什么不直接塞进 `_NEVER_TOUCH`**：那个集合的语义是「回写会倒退实盘」，进去之后守卫**对这个文件彻底失明**；
而 `conditional_orders.json` 装的正是跨 boot 有意义的止盈止损条件单——真被测试写坏时必须能红。
`conftest.py:146-148` 给 monitor/enterprise_sync/startup/metrics 开这个口子是同样的代价，不该继续扩大。

**登记不修**（修它要动 `tests/conftest.py`，`.py` 一改这份 `5b9bca4` 背书当场作废，
而装载 #392/#394/#395 的优先级高于消一条误报）。修法候选，按危害从小到大：
①守卫对「写主是实盘」的文件先剥掉**已知时戳键**（`saved_at`/`updated_at`/`ts`）再比内容，
比的是状态而不是钟；②`live_owned` 的「≥2 次」改成按**该文件实测刷新周期**折算，
而不是按固定 1 s 采样；③定向复跑（<60 s）时把这类文件标 `short_session_inconclusive` 而不是 `dirty`。

## 十二、装载实况与观察窗（12:27:50 boot，运营者令「现在重启装载」）

**装载证据**：boot `12:27:50.045` / `role=engine` / `pid=50268` / `commit=57a0351`
`matches_head=True` `dirty_py=[]` `config_dirty=[]` `tree_matches_boot=True`；
生产 `.py` 与背书件 `5b9bca4` 逐字节相同（`git diff 5b9bca4..HEAD -- '*.py'` 为空），
HEAD 之后只多了两个取证 txt（`f8b6f34`）。心跳 `uptime=661s / threads=23 / running`，
`current_equity=29.4567`、`is_paused=False`、L0 仍 `enabled=false`（08:40 解除令经 `_load`
的 `verify_disable_block` 活过重启），启动至今 0 条 Traceback、无 watchdog 计划外拉起。

| 判据 | 装载前（旧运行件 `7d07e3e`） | 装载后（运行件 `57a0351`，含 `5b9bca4` 生产码 ⇒ #392/#394/#395 已装载，见 §15.1） |
| --- | --- | --- |
| 交易闸门 OPENED | 停栈后自愈 **8 min 56 s**，关因 `dirty_orders` | boot 后 **12 s**（12:28:02），**全程没有 `dirty_orders` 关闸** |
| `Price stale` / `Ignoring stale ticker` | 10:37:20 之后 0 条 | 0 条（此时 `skew_ms=12340` 仍未修） |
| #395 停栈普查 | 无此文件 | `data/stop_inflight.json`：`inflight_count=0`、`residue_count=0`、`expected_selfheal_s=608.0` |
| boot 指纹 `stop_inflight_count` | 字段不存在 | `None` —— **这是 PASS**（干净停栈读侧必须静默，test_09 定的就是这个） |
| #394 漏斗层归属 | 42/42 误记 `pnl_projection/bear_case_threshold` | 写作当时 boot 后 `trading_gate_closed` 拒绝 **0 条** ⇒ 无样本，**本次不得据此判定**（**13:0x 更正：样本已到，判定为「已生效」，见 §15.2**） |

### 全天委托实况（更正第九节的「74 笔全拒」）

按 `create_time`（epoch 列，不是文本列）重算：今日 **99 笔 = 98 `rejected` + 1 `filled`**。
唯一成交 **12:08:19 ETH-USDT buy 0.01 @ 1701.58（spot_grid，名义 17.02）** —— 它同时证明两件事：
链路第 1–2 步在实盘能走通；以及 #396 的 5.0 硬下限不是「一律必死」，17.02 就活了下来。
装载后（≥12:27:50）新增委托 **0 笔**。

### 卡点的当前位置：不在尺子，也不在闸门，在「钱」与「谁该出信号」

boot 后 6 条漏斗拒绝 **100 % 落在** `capital_allocation/capital_focus_*`
（SUI-USDT-SWAP×4 `strategy_not_focused`、ARB/XRP-SWAP 各 1 `symbol_not_focused`）。
全天 1 939 条拒绝里，被显式聚焦的 `spot_grid × SUI-USDT` 只有 **13 条**，且**最后一条停在 07:06:57**
——之后这个组合一条信号都没再进过漏斗。与之同向的是 `kernel.focus_starvation` 今天泄压 **20 次**
（「focus gate idle 900 s without allow → bypass 300 s」，约每 15 min 一次，最近一次 12:22:38）。
`spot_grid` 自己的信号大头死在 `signal_processor/high_value_symbol_low_equity`（55 条，全是 BTC-USDT：
equity 29.46 < `trading.high_value_equity_threshold` 默认 **2000**，`services/signal_processor.py:356-385`）。
这两条都是**设计内护栏**，本轮不动阈值；要动的是 #391 那句「链路第 3 步没实现」——
聚焦组合饿死时，`_rotate_regime_blocked_strategy` 在 `focus_strategy` 显式（生产＝spot_grid/SUI/single_position=true）
时列表长度恒为 1，永远是 no-op，现场只剩 900/300 s 的泄压阀在原地打转。

### 登记 #399：现货成交后的保护单全部空转，出场只剩进程内的软件止损

12:08:19 那笔 ETH 现货成交后，`#219` 保护单登记**逐条失败**：

```
12:08:19.743 WARNING core.conditional_order_manager:place_take_profit:946 - #219 ETH-USDT TP 净仓 0.0 < 层尺寸 0.004
12:08:20.261 WARNING core.conditional_order_manager:place_stop_loss:787  - #219 ETH-USDT SL 净仓 0.0 < 层尺寸 0.01
12:08:26.446 WARNING core.okx_client:_place_conditional_order:2425 - Conditional orders are not supported for spot trading: ETH-USDT
```

现状核查：`data/conditional_orders.json` 的 `active_orders/pending_orders/failed_orders` **全为空**
（`saved_at=12:38:50`），而 `trade_records` 里这笔仍是 `status='open'`、`close_time=None`；
`kernel.spot_holdings.filter_spot_ghost_groups` 每 ~15 s 报一次
「Spot ghost kept open by **cash balance** check: ETH-USDT:long」——交易所持仓接口对这笔现货给的是 0，
是现金余额校验把它救回来的。真实保护来自 `strategies/spot_grid_strategy.py:1123-1143`
（`_monitor_ticks` → `_process_tick` 里 ATR/配置 `sl_pct` 的软件止损）与 9 层卖出网格。
**结论：仓位不是裸奔，但保护是进程内的**——引擎一死，交易所侧没有任何止盈止损接管这笔 17 USDT 现货。
登记不修：改它要动下单/保护单接线（涉实盘下单语义），且「净仓 0.0」这一半属 #144 家族的读回缺口，须先取证再定改法。

### 登记 #400：asyncio 事件循环被主线程上的同步 REST 卡住

`kernel.loop_lag_monitor:_report_stall:80` 今日报 **199 次**「Event loop blocked」，
boot 后 11 分钟内 10 次，`lag` 2.0–2.5 s（今日最大 3.62 s），`blocked_total` 在 uptime 661 s 里已累计 23.3 s（≈3.5 %）。
随每条报告打出的线程快照里，**MainThread**（跑 `asyncio.run` 的那个）反复停在同一条链上：

```
main.py:413 <module> → runners.py:194 run → core/okx_client.py:_make_request:1211
  → requests/sessions.py:602 → urllib3/connectionpool → http/client.py:_read_status → socket.readinto   （阻塞在 SSL 读）
```

按线程快照里 MainThread 的最外层帧统计：`get_active_position_count` 26 次、`get_positions` 17 次、
`_get_effective_capital` 16 次。也就是说这些「看起来该在 executor 里」的同步 REST 调用直接在事件循环线程上发请求，
一次慢响应就把整个 loop 冻住。这与 #397 量到的 `fetch_open_orders` `run=4.203s`（`execution.order_persistence:_timed_call:1031`）
是同一台机器的两面：**节拍 4.0 s 的巡逻之所以超窗，是因为它和被它卡住的循环共用一条主线程**。
本轮不动超时值也不动关闸条件；候选改法按危害排序：①把这三处同步调用改走已有 executor（收紧而非放宽护栏）；
②`_get_effective_capital` 的 30 s TTL 已经有效，但首次与过期后的那一次仍会冻 loop，值得预热；
③loop_lag 的 `threshold=2.00s` 与 patrol 的 4.0 s 节拍之间没有任何关系约束，值得在报告里并排显示而非各自为政。

补一条 #391 的代码级实证（12:42 复核，只读）：`core/capital_adaptive_allocator.py:332` 与 `:375` 两处轮换都以
`return remaining or eligible` 收尾。`explicitly_focused`（生产）时 `eligible` 只剩聚焦策略本身，
把它轮换出去后 `remaining == []` ⇒ 表达式回落成原列表，**焦点一秒都没挪过**；而日志却已经打了
`[FOCUS-ROTATE] spot_grid regime_gate rejections +N → out of focus for …s`（今日 16 条，全部集中在
05:08 之前的旧 pid，之后 0 条）。也就是说这条「第 3 步」在显式聚焦配置下既不打真轮换、也不打假日志，
现场只剩 `FocusStarvationBreaker` 的 900/300 s 泄压在原地循环。

## 十三、链路指令逐条对账（对照运营者下发的 5 步，全部以运行码 `5b9bca4` 为准）

| 指令 | 实况 | 证据 |
| --- | --- | --- |
| 1 信号生成依次过全部风控闸门 | **成立** | 漏斗按 `signal_processor → regime_gate → threshold → risk_gate → strategy_priority → decision_validation → pnl_projection → capital_allocation` 分层记因，今日 1 939 条拒绝每条都有 `gate/reason` |
| 2 其余闸门全过 → 进 L0 熔断判断（窗口／入队＋告警／#386 rid 同源／#375 proof） | **代码成立、实盘未取样** | boot 12:28:15 `[AUTHZ-CHAIN] L0 授权链路接线完成 window=有 queue=有 alerts=有`，12:28:17 循环以 5.0 s 起；因 L0 自 08:40 起 `enabled=false`（运营者解除令），队列 `signal_deferred/signal_deferred_state` 今日 **0 条**、`kill_switch_toggle` 末条仍是 08:40:39 `applied:proof_verified` |
| 3 同步监测仲裁状态：breakout→趋势、退出→spot_grid | **机制与「拦」的一半已接线；「换」的一半没接（#391）** | 已接：`core/_agent_signal_checks.py:207-213` 用**子串**判定（`"grid" in "spot_grid"` 为真）⇒ 现货网格在强趋势/高波动/breakout 下确实被拒，今日 `spot_grid` 的 `gate=regime_gate` 拒绝 **34 条**（02:03–05:29）；`grid/scalping/trend` 配 `enabled: 'auto'` ⇒ `risk/adaptive_controller.py:965 _auto_strategy_active` 会读仲裁激活位。没接：`core/_agent_market.py`／`core/intelligent_agent.py:196` 的仲裁词表**根本没有 `spot_grid`**（只有 `{grid,trend,scalping,arbitrage}`），且 `core/capital_adaptive_allocator.py:181` 在 `focus_strategy` 显式时把候选集钉成 1 个 ⇒ 详见第十四节 |
| 4 切换／放行／下单／拒绝全部落 `control_audit.jsonl` | **半成立（登记 #401）** | 现有出口只覆盖 L0 与队列：`authorization_window_issue/_revoke`、`signal_deferred(_state)`、`kill_switch_toggle`、`risk_gate_reset`；文件今日仅 **14 行**（13＋1），最后一条 08:40:39，boot 后 **0 行**。**没有**任何逐信号审计 |
| 5 窗口超时立即停消费队列＋重启 L0 阻断 | **成立** | `orchestration/scheduler/_authorization_chain.py:177-184`：`was_active and not active → _lapse_rearm()`，且 `if not active: return` 早于 `q.due()` ⇒ 非激活态根本不取队列；`q.due()` 再把 `age > max_age` 的条目当场判 `expired`（旧信号不能靠窗口打开那一刻的结论下单） |

**#401 登记（未修）**：指令第 4 步要求「可随时导出举证」，而举证现在分在**三处**——
漏斗行（`logs/trading_*.log`）、委托终态（`data/orders.db`）、L0 决策（`data/control_audit.jsonl`）。
只读导出工具已具备原料：`utils/signal_flow_census.census()` 能吃日志路径并产漏斗计数。
修法候选（不动任何护栏，属加记不属加闸）：在 `services/signal_processor.py` 的
`_log_funnel` / `_push_dead_letter` 同一处补一行 `append_control_audit("signal_verdict", …)`
（带 `symbol/strategy/direction/gate/reason` ＋既有 `trace_id`），使举证**单一出口、可一键导出**；
代价是磁盘写放大，需要限流（如仅 open 类信号或按 秒 去重）。
**#391 修法候选**（同样须签字，因为它改变「谁可以下单」）：把
`return remaining or eligible` 改成「全被轮换出去时**返回空并触发降级告警**」，
或让 `explicitly_focused` 在 `regime_gate` 连续否决达阈值时**显式跨策略轮换焦点**，
并在 `control_audit.jsonl` 落一行 `focus_switch`——正好同时补上指令第 3 步与第 4 步。

观察窗补充（12:4x）：boot 后闸门仅 12:29:37 因 `patrol_api_failed` 关 11 s；
`Focused allocation blocked` 自 12:27:52 起共 21 次（12:31:12→12:41:08 连续），
`[FUNNEL] pass` **0 次**，委托 **0 笔**，`Price stale`／`Ignoring stale ticker` **0 条**；
`FOCUS-STARVE` 在 **12:47:01** 打点（boot+1151 s；计时只在 `evaluate_open` 被调用时评估，12:41:08 之后暂无信号，
所以没在 boot+900 s 整点点上——若据此判定「泄压阀停了」即为误诊）。另 12:49:02／12:49:16 两次
`patrol_api_failed` 关闸（#397 照旧），`Price stale` 仍 0 条，12:54:25 `orders_since_boot=0`。

## 十四、指令第 3 步的接线审计：机制都在，断在一个布尔上（运营者指正「已实现，只是没接」后复核）

逐个调用点核实，**仲裁本体确实在跑**：`core/_agent_market.py:334-340` 的 `breakout/breakdown/reversal`
分支把 `grid`/`scalping` 置 `False`、`trend` 提到 0.55（"trend-led"），极端态另有一支（`:326-332`）；
今日 316 次 `P32: Strategy switch`，boot 后 5 次全为 `GRID mode`。消费侧也只有一条路：
`risk/adaptive_controller.py:965-975 _auto_strategy_active()` → `:910 _strategy_deployability()<=0 即拒`
→ 而 `_auto_strategy_active` **只在 `strategies.<name>.enabled == "auto"` 时才被调用**（`:958-963`）。

断点有两处，都不在仲裁逻辑里：

1. **配置把聚焦点钉死成单元素列表**：`core/capital_adaptive_allocator.py:181`
   `explicitly_focused = self._focus_strategy and self._focus_strategy != "auto"`，
   `config.yaml:1099 focused_allocation.focus_strategy: spot_grid` ⇒ `enabled = [focus_strategy]`，
   `_enabled_strategies()`（那个按 `strategy_priority` 与各自 `enabled` 过滤的多策略入口）**永不调用**。
   于是三个轮换函数 `:332 / :375 / :330`（slippage／regime／unproductive）都只剩
   `return remaining or eligible` 这一条出口恒等回落——**代码全在，输入集合长度恒为 1**。
2. **在焦策略根本不在仲裁词表里**：`core/intelligent_agent.py:192-196` 的
   `_strategy_weights/_strategy_active` 只有 `{grid, trend, scalping, arbitrage}`；
   `config.yaml` 里 `spot_grid / ema_trend / donchian_breakout = enabled: true`（硬开），
   只有 `grid / scalping / trend = 'auto'`。⇒ `active.get("spot_grid", False)` 永远取不到，
   即使把 `spot_grid` 改成 `'auto'` 也只会得到**恒 False＝永久零放行**（fail-closed 方向，绝不能这么改）。

所以「breakout→趋势／退出 breakout→spot_grid」这半句要成立，缺的是**把 spot_grid 纳入仲裁词表**，
再让 focus 走 `auto`。两条候选，都需要签字（它们改变「谁可以下单」＝资金面）：

- **A 案（窄）**：`_strategy_active/_strategy_weights` 增补 `spot_grid`（映射到 `grid` 的同一判定），
  `focused_allocation.focus_strategy` 保持 `spot_grid` 不动；只在 regime 处于
  `breakout/breakdown/reversal` 时把 spot_grid 的 deployability 降为 0，退出后自动恢复。
  影响面＝现货网格在突破行情里不出手（正是指令要的），不动任何阈值。
- **B 案（宽）**：`focus_strategy: auto` ＋ A 案词表补全，让 `_rotate_*` 三件套真正生效，
  焦点按 regime/盈亏在 `strategy_priority` 上移动。这与 r5x 定下的「收紧入场、宁零单不追」
  方向相反（`project-strategy-core-falsification`：1614 回合无选股边际，成本 3.46×毛收益），
  **本轮不推荐**，除非同时给出焦点移动的额度上限与告警。

举证侧顺带补齐：新增 `scripts/export_evidence.py`（只读，签字件 `tests/unit/test_r88_evidence_export_401.py`
**8 passed**），一条命令把证据合成一个 dossier（**13:1x 更新：已接上第四源 `order_attempts`，
见 §15.4；该段当时报的「审计行 9」是 §15.8 的日筛 bug，真值 0**）：
`./.venv/Scripts/python.exe scripts/export_evidence.py --since 12:27:50 --out docs/ops/evidence_2026-11-26_r87_load.json`
boot 后窗口实测：漏斗拒 22／放行 0、闸门关 1 次（`patrol_api_failed` 11.0 s）、陈旧价行 0、委托 0 笔、
审计行 9（全是 08:40 之前的 L0 记录）。它同时把 #395 那条容易被读反的语义写进注释：
干净停栈时 `boot_fingerprint.json` **不带** `stop_inflight_*` 字段（`utils/stop_inflight_census.py:159`
对 `inflight_count==0` 刻意静默），普查的正证是 `data/stop_inflight.json` 本身。

---

## 十五、装载 lineage 更正 ＋ #394 拿到实盘样本 ＋ #401「已实现只是没接」定位（13:0x，只读＋举证面改动）

### 15.1 先更正上一节的一条过期事实

`data/boot_fingerprint.json` 的运行件是 **`57a0351`**，而
`git merge-base --is-ancestor 5b9bca4 57a0351` ⇒ **0（是祖先）**。
所以 §十二 里那句「`5b9bca4`/`38b9db7` NOT loaded，#392/#394/#395 不得用本次 boot 的日志判定」
是 12:27:50 重启**之前**写的，已失效：**#392／#394／#395 自 12:27:50 起已装载**，
本次 boot 的日志与 `order_attempts` 对三者**可判**。`stop_inflight.json` 也已落盘（写侧正证）。

### 15.2 #394 词表拆分：实盘证实（此前记「无样本，不判定」）

12:29:37 那次关闸窗口里，`order_attempts` 记入

```
layer='execution_gate'  reason_code='execution_unavailable:trading_gate_closed:patrol_api_failed'   1 条
```

改前这条会被归成 `pnl_projection/bear_case_threshold`（r87 量出的 42/42 全错标）。
⇒ **#394 LOADED ＆ 生效**，不再需要「等样本」。

### 15.3 #401 定位更正：指令第 4 步的账**早就在写**，缺的是导出与 join

`data/trading.db:order_attempts` 当天实况（只读统计）：

| event_type | 当天条数 | trace_id 非空 |
| --- | --- | --- |
| signal_rejected | 1,969 | 1,969（全部） |
| order_rejected | 97 | 97 |
| order_placed / order_filled | 1 / 1 | 1 / 1 |
| REGIME_SWITCH | 771 | **0** |

而 `data/control_audit.jsonl` 只有 14 行，且只有 `kill_switch_toggle`／`risk_gate_reset`
两类**人工**命令（最后一行 08:40）。⇒ 它是「人工控制面」账本，不是逐信号账本；
链路指令要的「切换／放行／下单／拒绝可举证」实体在 `order_attempts`。
**所以 #401 不是「没有审计」，是「三处账本没拼起来」**——正好是运营者那句
「链路指令已实现，只是没接」的第二个实例。接法选导出侧（零风险、不需重启），
而不是往 `signal_processor` 热路径加写。

**新的未接点登记为 #401-b**：`execution/order_attempt_tracker.py:149-156` 写 REGIME_SWITCH 时
trace_id 传的是 `None` ⇒ 第 3 步（切换）与第 1/2 步（信号／下单）**无法按 trace 关联**，
举证时只能按时间轴对齐。修法很小（把当次 fused 的 trace_id 带进去），但属生产码，待排期。

### 15.4 本次接上的导出（`scripts/export_evidence.py`，只读）

新增 `_iso_of()` ＋ `attempts()` ＋ dossier 里的 `signal_chain` 段。boot 后窗口实测：

```
$ ./.venv/Scripts/python.exe -X utf8 scripts/export_evidence.py --since 12:27:50 --until 13:05:00
  漏斗：拒 47 / 放行 0；闸门关 2 次；陈旧价行 0
  委托：{}；审计行 0
  逐信号链（order_attempts）：{'signal_rejected': 47, 'REGIME_SWITCH': 35}；trace 47 条
  死因 Top5：capital_allocation:capital_focus_strategy_not_focused 25 /
             capital_allocation:capital_focus_symbol_not_focused 13 /
             decision_validation:decision_validation_invalid 8 /
             execution_gate:execution_unavailable:trading_gate_closed:patrol_api_failed 1
```

两个互相独立的源（`logs/*.log` 的 `[FUNNEL]` 行 与 SQL `order_attempts`）**同窗同为 47 条**
⇒ 导出不是把日志换个说法，而是交叉验证。产物：`docs/ops/evidence_2026-11-26_postload.json`。

### 15.5 零单根因再确认（本轮不动任何阈值）

boot 后 32 分钟：委托 **0 笔**，拒单 47 条 **100 %** 落在
`capital_allocation` 38 ＋ `decision_validation` 8 ＋ `execution_gate` 1。
⇒ 卡点既不是新鲜度尺（#392 已证 stale=0）也不是 L0（无 `risk_gate_blocked:L0_kill_switch` 今日新增），
而是 §十四 的 #391 词表没接 ＋ #396 的 `min_notional=5.0` 硬下限。

### 15.6 时间列这条坑（写进模块头，别再踩）

`orders.db.create_time` 是 epoch 数值，`order_attempts.ts` 是 ISO 文本（`T` 分隔）。
绑成 `'2026-11-26 12:27:50'`（空格）时 `'T' > ' '` ⇒ 当天所有行 ≥ 下界，
「装载后 1,969 条拒单」是假的，真值 42→47 条。红证：`docs/ops/_r89_red_evidence.txt`（同文件 `:16` 已把「现窗口已走到 53 条」一起记下）。

### 15.7 签字件

- `tests/unit/test_r89_evidence_chain_401.py` **6 passed**；改前对 `60ba8fe` 版导出件跑 ⇒ **6 failed**
  （`AttributeError: ... has no attribute 'attempts'`），另把 r88 的 8 条在**恢复原样**的导出件上跑出
  **8 passed**，排除「新用例被旧实现的巧合撑绿」。
- r88 ＋ r89 合跑 **14 passed in 1.12s**。
- 本轮生产码零改动（只动 `scripts/export_evidence.py` ＋ 新增测试/文档），**不需要重启**。

### 15.8 顺手抓出举证面自己的两处「假空值」（比缺证据更危险）

导出件是我上一轮写的，这一轮第一次真跑就露出两个洞——都记进 `_r89_red_evidence.txt`：

1. **`control_audit.jsonl` 只比时刻、不比日期**：`--since 12:27:50` 报「审计行 9」，
   逐行看全是 11-11／11-17／11-20／11-23／11-25 的 `kill_switch_toggle`（时刻恰好都在下午）。
   按日筛后＝**0 行**（今日全天只有 07:52:26、08:40:39 两条解除令）。
   ⇒ 这个 bug 的方向是**凭空造出「运营者动过控制面」的假证据**，比漏证据更坏，必须留红证。
2. **脚本式调用下 `load_proof()` 静默降级**为 `{"error": "ModuleNotFoundError: No module named 'utils'}`
   （`python scripts/…` 时 `sys.path[0]=scripts/`），而举证包照样写盘。修法＝模块头把
   `ROOT` 放进 `sys.path`，并用**子进程**复现真实调用形态来签字。
   修好后这一段正好成了 lineage 的正证：`commit=57a0351 / current_commit=dc4974f /
   matches_head=False / dirty_py=[]` ⇒ 装载件与 HEAD 的差异**全是文档**，生产码即 `5b9bca4` 那批。

最终实盘 dossier（13:1x，窗口 12:27:50→）：

```
漏斗：拒 53 / 放行 0；闸门关 2 次（均 patrol_api_failed，合计 36.0 s）；陈旧价行 0
委托：{}（0 笔）；人工控制命令 0 行
逐信号链（order_attempts）：signal_rejected 53 / REGIME_SWITCH 40，trace 53 条（无一条跨阶段）
死因：capital_focus_strategy_not_focused 25 / capital_focus_symbol_not_focused 13 /
      decision_validation_invalid 14 / execution_gate:trading_gate_closed:patrol_api_failed 1
按策略：scalping 42 / grid 8 / trend 1
```

`trace 53 条、跨阶段 0 条`＝**#401-b 的量化**：逐信号有 trace，但它在「拒」这一步就断了，
既不上连 REGIME_SWITCH（trace_id 写的是 `None`），也不下连委托。
签字件现为 r89 **8 条**＋r88 **8 条**＝**16 passed**。


---

## 十六、第 89 轮下半：#391 A案落地（把 spot_grid 接进仲裁）

### 16.1 签字口径与实现

运营者签字：「把 `spot_grid` 纳入仲裁词表（映射到 `grid` 的同一判定），`focus_strategy` 保持
`spot_grid` 不动，仅在 breakout/breakdown/reversal 时把 `spot_grid` 的 deployability 降 0，
退出后自动恢复，不动任何阈值」。落四处接线，提交 `965f564`：

| # | 文件:行 | 改动 | 为什么这样接 |
|---|---|---|---|
| 1 | `core/intelligent_agent.py:196` | `_strategy_active` 词表加 `"spot_grid": False`（写在同一行，`__init__` 长度不变） | 词表缺键＝对在焦策略永远取不到值（关节 b） |
| 2 | `core/_agent_market.py:364` | `_commit_strategy_weights` 首行镜像 `active["spot_grid"] = bool(active.get("grid", False))` | 映射 grid 的同一判定；每轮重建 active ⇒ 离开 breakout 族自动恢复，无需人工复位 |
| 3 | `core/_agent_market.py:399` | 新谓词 `is_spot_grid_regime_blocked(symbol=None)`：只读 `_regime_confirmed`（180 s 确认窗）∈ `services.regime_gate.BREAKOUT_REGIMES` | 不用 `_strategy_active` 做门：它的初值与「未刷新 symbol」都是 False（fail-closed），拿它当门会新造永久零放行＝`enabled:'auto'` 禁忌的翻版。**【§16.8 作废此行的数据源**：`_regime_confirmed` 全仓无可达写点⇒谓词在生产恒 False＝#405；须改读同源 fused 读数后重新背书】 |
| 4 | `risk/adaptive_controller.py:985`＋`strategies/spot_grid_strategy.py:183/735` | `_strategy_deployability` 步骤 0（仅 `strategy_name=="spot_grid"` 且谓词为真时返回 0.0）；`_get_allocation` 透传 `symbol` | 谓词用 `getattr` 鸭子调用，**不 import core** ⇒ 不新增 risk→core 反向边（`risk` 的 fan_out 基线只有 configs/kernel/monitoring/utils，加 core 即造 `core<->risk` 新环） |

刻意不做：`_strategy_weights` 不加 `spot_grid` 键——加键会让 `_normalize_weights` 重归一化，
静默改掉其余四策略权重＝资金面，超出签字范围（已由签字件反向钉住）。

### 16.2 红证与门禁

- **改前红证**：把 HEAD 拉成纯净 worktree（`E:/新建文件夹/_r89red` @ `3cb99a6`，用完已删）跑
  `tests/unit/test_r89_spot_grid_arbitration_391.py` → **18 failed / 7 passed**；通过的 7 条
  全是「不得改变今天行为」的反向不变式（无证据仍 0.20、其他策略不受影响、老 agent 缺谓词仍 0.20、
  无 symbol 调用点仍可用）。取证 `docs/ops/_r89_acase_red.txt`。生产树全程未被改动。
- 改动后 **25 passed**（新增 `test_missing_predicate_on_real_agent_is_reachable` 正向锚）。
- 顺带修一处测试替身：`tests/unit/test_spot_grid_strategy.py:837` 的 `_get_allocation` 桩是零参
  lambda，透传 symbol 后 `TypeError` ⇒ 改 `lambda *a`（4 条 dust 用例先红后绿）。
- 复杂度冻结：`intelligent_agent` / `spot_grid_strategy` 两处改成**行中性**，`__init__` 不再增长；
  剩余增长集中在 `risk/adaptive_controller.py +30`、`core/_agent_market.py +21`，
  按既有轮次惯例 `--update` 重锚 **513 文件／256,129 LOC（+51）／超长函数 101（不变）**。
- 架构门禁 **PASS**：包=21 环=1（基线 环=1）——谓词不 import、regime 词表用惰性 import，
  `core→services` 是既有边。

### 16.3 装载后观察窗（13:4x，窗口 12:27:50→13:45:00，运行件仍是 `57a0351`＝A案未装载）

```
漏斗：拒 106 / 放行 0；闸门关 6 次（全 patrol_api_failed，合计 94.0 s）；陈旧价行 34（见 16.4）
委托：{}（0 笔）；人工控制命令 0 行；停栈在途普查 0 笔（12:27:16 那份，干净）
逐信号链：signal_rejected 106 / REGIME_SWITCH 69，trace 106 条（跨阶段仍 0 条＝#401-b）
死因：capital_focus_strategy_not_focused 43 / decision_validation_invalid 30 /
      capital_focus_symbol_not_focused 28 / execution_gate:trading_gate_closed 3 / regime_gate 2
按策略：scalping 92 / grid 13 / trend 1
装载证明：commit=57a0351 current_commit=965f564 matches_head=False dirty_py=[]（正证未装载）
```

`#394` 词表拆因果在本窗口继续成立：`trading_gate_closed:patrol_api_failed` 记的是
`execution_gate`（3 条），没再被标成 pnl_projection。`#397` 照旧复现（6 次关闸＝巡逻拉取超时）。

**背书回归窗内实况（13:39:08 起，BelowNormal，只读旁证）**：`data/heartbeat.json` mtime age **7.5 s**、
`logs/ops_watchdog.log` 最近 40 条 decision **全 noop**、`Event loop blocked` **0 条**（13:39 之后；
13:33:45/13:38:02/13:38:37 三条在回归开始前）。**但不等于零影响**：13:41:23 回归窗内仍出现一次
`patrol I/O timed out: fetch_open_orders timeout=10.0s running_for>=10.062s` ⇒ 13:41:24 关闸 8 s（#397）。

**观察窗更正（14:0x 只读，把「boot 后 stale=0」这句彻底改掉）**：boot 12:27:50→14:05 共 **35 条**新鲜度丢弃 ＝
**34 条 `clock_basis=measurement_failed`**（13:19:30–13:28:32，#403 那次刷新失败覆盖好读数所致）＋
**1 条 `clock_basis=applied`**（13:56:07 `ARB-USDT age=18.5s > 15.0s`）——后者是**尺子正常工作**的正证：
偏移确实补偿了（盘上 `skew_ms=12330`、13:58:36 刷新成功但 `rtt_ms=2274`＝代理往返 2.3 s），
被丢的是**真过期**的现货 ticker，不是被折成未来的好 ticker。⇒ #392 的实盘判据应从「stale 条数＝0」改为
**「`basis=applied` 的丢弃只对应真过期，且 `basis=measurement_failed` 不再成批出现」**。
另 `REGIME_SWITCH` 取证 99 条（boot 后）**全部 `regime=range_bound`** 且 **trace_id 99/99 为 `None`**（#401-b 实盘复现）
⇒ 今日此刻 A案无 breakout 样本可验，与 §16.9 的前瞻判定一致。

### 16.4 新登记 #403：时钟读数超龄后退回「裸尺」，把行情全判成过期（实盘失明 9 分钟）

- 13:18:28 `[CLOCK-SKEW] 偏移刷新失败，沿用上一次读数`：`SSLError ... /api/v5/public/time
  (UNEXPECTED_EOF_WHILE_READING)`（代理链路抖动，与 #397/#400 同源）。
- 机制（13:5x 二次取证更正了首稿的「读数超龄」说法）：**不是超龄**——`TRADING_MAX_AGE_S=6h`、
  `DEFAULT_MAX_AGE_S=24h`，10 分钟前的读数远未过期。真机制是 `measure_once(persist=True)` 在失败分支
  照样落盘（`utils/clock_skew.py:188-191`），把那份好读数**覆盖成 `skew_ms: null` + `error`**，
  读侧据此判 `STATE_FAILED` ⇒ `_offset_decision` 返回 `basis="measurement_failed"`、`offset_s=0`
  （`utils/clock_skew.py:216-221`）⇒ `ticker_freshness()` 退回裸本机比较（`:313-325`），而本机快 **+13.4 s**
  （盘上 `data/clock_skew_status.json`：12:28 12,340 → 12:38 11,925 → 13:28 13,406 → 13:38 13,002 ms，
  70 min 净漂 +662 ms、抖动 ±740 ms——**这就是「复用旧偏移」方案的误差预算**）。
- 后果：`age=15.9s > 15.0s`、`age=16.2s > 15.0s` 这类**看着像行情迟到、其实是尺子没补偿**。
  13:19:30–13:28:32 共 **34 条** `Ignoring stale ticker`（`clock_basis=measurement_failed`，
  今日该 basis 仅此 34 条），覆盖 BTC/ETH/SUI 的现货与合约；13:28:32 刷新成功后自动归零。
- **登记 #403-b（同一处的文案说谎）**：`orchestration/scheduler/_monitoring.py:558` 打的是
  「偏移刷新失败，**沿用上一次读数**」，而 `utils/clock_skew.py:190` 的 `persist=True` 已经把盘上
  那份读数替换成 `skew_ms=null` 的错误记录——日志与磁盘不一致，事后取证会误判「旧偏移还在用」。
  模块 docstring（`_monitoring.py:537-541`）也写的是「不抹掉旧读数（会写 error 记录）」，
  括号里的实现恰恰就是抹掉数值、只留 error。**本轮只登记不改**（改它＝改降级方向，须签字）。
- 方向是 fail-closed（宁可丢行情不乱下单），但代价是整段行情失明；**修它=改降级方向＝须签字**。
  候选修法（推荐①，均不改任何标称阈值）：
  ① **失败时保留上一次的好 `skew_ms`**（读-改-写），读侧把「有 error 但 skew 仍在 N 个刷新周期内」
     判成 `basis="stale_offset_applied"` 继续补偿并告警；N=3（1,800 s）时由 662 ms 净漂＋740 ms
     抖动给出的误差 ≤1.5 s ⇒ 15 s 门实际 ≥13.5 s，而不是今天的 ~2 s。
  ② 失败时把阈值按 `|last_skew|` 加宽（等于放宽，不推荐）。
- 根因侧仍是那件交回运营者的事：OS 时钟没同步（`W32Time` 非提权起不来）。**修好 OS 时钟，
  #403 的杀伤力立刻从 13 s 降到 0**——这也是 #392 带符号尺要保护的场景。

### 16.5 新登记 #404：spot_grid 自 12:07 起漏斗零流量 ⇒ A案今日无样本可验

- `[FUNNEL] ... strategy=spot_grid` 今日 168 条，按小时 24/11/15/12/19/9/8/15/25/14/8/5/3，
  **最后一条 12:07:52（还是 pass）**；12:27:50 装载后 **0 条**。
- 不是「被拦了不记」：`strategies/spot_grid_strategy.py` 里没有任何 `_log_funnel`/`_push_dead_letter`
  写点——网格层出价不经 `signal_processor`，所以漏斗天然看不见它。同期网格仍在建
  （13:40:50 `Spot Grid built for XRP-USDT: 7 levels`），`Reclaim PARTIAL: spot_grid 0 USDT
  (utilization=0.0%)`（`risk/dynamic_allocator.py:1529`，reclaim 金额＝0，小账户下符合设计），
  `Signal-threshold relaxation skipped: reason=non_relaxable_rejections_dominant 702/1654`
  （`risk/_adaptive_signal_relaxation.py:307`，即 #248 家族「拒得不可放宽就拒不放宽」成立）。
- 结论：A案的实盘判据只能前瞻——首次出现**已确认** breakout/breakdown/reversal 且 spot_grid 有
  信号时，应看到 `risk` 侧 `[SPOT_GRID_REGIME_BLOCK]` 证据行（节流 60 s，刻意不加 `[FUNNEL]`
  前缀，避免漏斗双计）＋该币 `get_allocation("spot_grid", symbol)`＝0；退出后无新行、分配回升。
- 今日真正卡住开单的仍是 **#396**（`_get_min_notional` 硬下限 5.0 vs 层名义 0.4–2.6）
  与 #391 的关节 (b)：见 16.6。

### 16.6 A案之后仍存在的互动（重要，别把 A案读成「链路第 3 步已通」）

已确认 breakout 期间：spot_grid 被本闸降 0（新），而 trend 仍被焦点门
`capital_focus_strategy_not_focused`（本窗 43 条）挡住——因为 `config.yaml:1099
focus_strategy: spot_grid` 使 `explicitly_focused=True`，`core/capital_adaptive_allocator.py:182`
起 `enabled=[focus_strategy]` 恒 1 个元素，`:330/:332/:375` 三处 `return remaining or eligible`
恒等回落，`[FOCUS-ROTATE]` 轮换打不出去。**净效果＝breakout 期间整本书零新单**（方向保护，
但「自动切为趋势」仍未发生）。要让第 3 步真的切过去，得单独签字动关节 (b)（B案
`focus_strategy: auto`，或把 `spot_grid` 纳入轮换词表并让回落分支排除在焦策略）。

### 16.7 观察窗内的另外两条实盘事实（只登记，未改）

1. **#340 复现且规模已量出**：今日 **90 条 CRITICAL 告警「无投递通道（provider 未配置）」**
   （`monitoring.alert_manager:send_alert:144`），其中 **86 条 `agi_alert_action`**、3 条
   `trading_gate_closed`；12:27:50 装载后本窗 **9 条**。也就是说 `agi_alert_action:
   动作起效率偏低 0%（0/300 改善，阈值 30%）` 这条 CRITICAL 反复触达 13:38/13:43 却**没人收到**
   ——运营者看到的「安静」不等于系统安静。修 #340 的优先级因此高于功能迭代（资金安全 > 稳定性 > 收益）。
2. **#397/#400 的现场铁证**：13:41:23 `patrol I/O timed out: operation=fetch_open_orders
   timeout=10.0s running_for>=10.062s` → 13:41:24 闸门 CLOSED（`patrol_api_failed`）→ 13:41:32 OPENED
   （8 s）。即「巡逻拉取挂单」一次 10 s 超时＝停单 8 s；本窗共 6 次、合计 94.0 s。
   这条与 16.4 的 skew 刷新 SSL 失败是**同一个网络面**（代理链路抖动 + 同步 REST 跑在主线程，见 #400）。


### 16.8 #405：AGI-Enh3 regime 滞后稳定器是死代码 —— 连带使 `965f564` 的 A案谓词**在实盘永不触发**（未修）

**发现方式**：跑完 A案后想做「今日 breakout 族窗口有多长」的旁证，去捞 `AGI-Enh3: Regime confirmed` 举证行 ⇒ **全天 0 条**，
而同一条调用链（`_select_active_strategies_impl:227 → _apply_regime_hysteresis`）的 `P32: Strategy switch` INFO 有 **329 条**
⇒ 不是日志级别吞了，是那一支根本没走到。逐行核静态逻辑即得证：

```python
# core/_agent_market.py:289-294（未改动，非本轮引入）
_regime_confirmed = getattr(self, '_regime_confirmed', None) or {}
prev_regime = _regime_confirmed.get(symbol, regime_str)   # ← 缺键时默认值＝「当前读数本身」
if regime_str != prev_regime:                              # ← 对没有条目的 symbol 恒 False
```

`_regime_confirmed` 全仓只有一个写点（`:313`，在「差异成立且已持续 180 s」的分支里），而 `:293` 的默认值就是拿来比较的
`regime_str` ⇒ **「与自身的差异」不可能成立** ⇒ 写点不可达 ⇒ 该 dict 永远是 `{}`（`core/intelligent_agent.py:219` 初始化后再无人填）。
连带后果三条，按危害排序：

1. **#391 A案（`965f564`）的谓词读的就是这个 dict ⇒ `is_spot_grid_regime_blocked()` 在生产恒 False ⇒ 已提交的门禁是空的。**
   我原先在 §16.1 写的「只读 180 s 确认窗、防噪声跳变」这条理由**不成立**（确认窗本身从不生效），必须更正。
2. AGI-Enh3 号称的「新 regime 需持续 3 分钟才切换」从未生效：`:310` 的 `regime_str = prev_regime` 也走不到 ⇒
   `_select_regime_target_weights` 每次拿到的都是**即时原始读数** ⇒ 今日 `active["grid"]=False` / `active["scalping"]=False`
   全部由未防抖的 regime 直接驱动（防抖缺失＝抖动方向，不是放行方向，故不构成新风险，但文档与实现不符）。
3. 反向证明 A案确有可拦之物：今日 `P32: Strategy switch -> breakout|reversal` **207 条**
   （breakout 154 ＋ reversal 53，覆盖 SUI/XRP/ARB/ETH/BTC 五个 swap 币，02:03:03–08:20:24）
   ⇒ 若谓词接的是活尺，这些窗口内 spot_grid 的 deployability 会被归零；接死尺则一次都不会。

**修法（A案范围内的最小更正，不动阈值、不动稳定器本身）**：谓词改读**与 `active["grid"]=False` 同源**的即时 fused 读数
`self._get_fused_regime_data(symbol)["regime_str"]`（`core/_agent_market.py:101`，自带 Hygiene-1 新鲜度守卫，
词表与 `services/regime_gate.BREAKOUT_REGIMES` 一致：`services/market_regime_engine.py:26 MarketRegime.BREAKOUT = "breakout"`）；
`symbol=None` 退化为「已评估过的 symbol 集合（`_strategy_active_by_symbol` 键）任一命中」；fused 缺失/None/stale ⇒ False＝改动前行为。

**为什么本轮不顺手修 #405 本体**：修它＝给 `:293` 加种子（`_regime_confirmed.setdefault(symbol, regime_str)`），
一旦生效就会把 grid/trend 的切换推迟最多 180 s —— 那是**在焦策略的资金面行为改变**，超出「仅动 spot_grid 可部署性」的签字范围，
须单独取证＋签字。A案刻意改成不依赖它，故 #405 留在台账不阻塞装载。

**装载计划更正（重要）**：因生产码要再改一版（谓词数据源＋测试夹具），**`965f564` 的背书回归不足以支撑装载**
⇒ 本次 13:39 起跑的全量回归只作为「A案结构无回归」的证据保留；#405 修完须**重跑一次全量背书**再谈重启，
一次重启同时带上两件事（不占用额外重启次数）。在此之前运行中的引擎仍是 `57a0351`（不含 A案），行为与昨天一致。


### 16.9 A案数据源更正已交付（`2b64de3`，未装载）——谓词改吃**活的** regime 引擎读数

按 §16.8 的结论重做数据源，改动只在 `core/_agent_market.py:396` 一个方法内部（＋`risk/adaptive_controller.py:987` 一句过时注释）：

| 环节 | 现口径 | 为什么是它 |
|---|---|---|
| 币种级读数 | `engine.get_symbol_regime(symbol)`，且须 `symbol_specific=True` **且** `data_stale=False` 才算该币证据 | 与 `core/_agent_market.py:117` Hygiene-1 同一姿态：未跟踪币/陈旧币的「全局冒充值」不得当币种证据（真引擎 `services/market_regime_engine.py:1294` 回退分支就把 `symbol_specific` 置 False） |
| 全局回退 | 币种级不可用 ⇒ `engine.get_regime()`；**它自己优先 `_get_fused_regime()`**（detector/arbiter 融合，`:1217`） | 这正是 `services/regime_gate.py:_resolve_regime_info` 的主链，也是今日 34 条 `spot_grid × regime_gate` 拒绝用的那把尺 |
| 全局也陈旧 | `data_stale=True` ⇒ 不算证据，返回 False | 「无证据⇒不拦」是本闸的既定不变式，宁可退回改动前行为，也不拿过期 regime 归零可部署性 |
| 词表与归一化 | `from services.regime_gate import BREAKOUT_REGIMES, REGIME_ALIASES`，先 `strip().lower()` 再过别名表 | 一把尺：不在 core 另立口径；`trending_down`／`high_vol` 这类别名必须先归一 |

**新数据源是活的（实证，非推理）**：`data/regime_arbiter/conflicts.jsonl` mtime **14:01:26**（引擎正在写），
今日 **2757** 条 conflict 里 `main_regime` 取值分布为 `range_bound 2117 / breakout 488 / trend_bullish 119 / reversal 32 / unknown 1`
⇒ 全局尺确实会进 breakout 族（≈18.9 % 的取样时刻），不像 `_regime_confirmed` 那样恒空。
此刻（14:0x）实况为 `main=range_bound, detector=reversal` ⇒ A案装载后**不会**立刻归零 spot_grid，判定要等下一次真实 breakout 取样。

**证据与门禁**：改前红证 `docs/ops/_r89c_red.txt`＝**13 failed／26 passed**（首跑 15F 中 2 条是我夹具自己写错，
已按红证第 1 节「夹具自纠」记录；后补的 stale-全局特征测试改前后都通过，不计入红证）；
改后本文件 **40 passed**，关联批 64 个文件 **1524 passed／1 failed**（唯一那条＝r74 普查分母钉基线，属重锚范畴），
`complexity_freeze` 重锚 **513 文件／256,141 LOC（较 `965f564` +12）／超长函数 101 不变** 并 **PASS**，
`architecture_metrics` **环=1**（仍是 `core<->dashboard` 基线）、`dependency_guard` **PASS 反向边=0**
（谓词仍在 core 内部延迟 import services，`risk` 侧一律走 `getattr` 鸭子调用，未新增 risk→services 边）。

**仍存的边界（不再用「已接」含糊过去）**：
① #405 本体未修——`_apply_regime_hysteresis` 的 180 s 确认窗仍是死的，A案刻意不依赖它，
   `TestHysteresisDeadCode405` 按现状钉住，将来真去修会转红逼回看切换时序（grid/trend 会被推迟最多 3 min＝资金面，须签字）。
② 引擎只 watch 7 个 **-SWAP** 币，现货对 `SUI-USDT` 没有自己的 regime ⇒ 对在焦组合本闸只能吃全局尺；
   要 per-spot-symbol 判定得先把现货对纳入 `_symbol_regimes`（登记候选 **#406**，不在本轮）。
③ 本闸只动 deployability／allocation，不动入场阈值、不动 `focus_strategy`、不动任何超时（签字范围守恒）。

**装载计划**：`2b64de3` 的背书全量回归 **14:02:55** 起跑（BelowNormal，`docs/ops/_regression_20261126_140254.txt`）；
`965f564` 那份只作「结构无回归」的历史证据保留。背书 0 failed＋守卫 CLEAN＋分母复核通过后，
经运营者确认再走 backup→stop→ledger-rotate→start 一次装载。

## 十七、#399 修法设计（**只有设计与取证，未写一行 `.py`，须签字**）

**为什么排在最前**：这是当前唯一「实盘资金」级敞口。`data/trading.db` 此刻仍有 **1 笔 `status='open'`**
＝`ETH-USDT / long / 0.01 / 1702.18`（现货，12:08:19 成交，名义 ≈17.02 USDT ≈ equity 29.45 的 **58 %**），
而交易所侧对它的保护单数量是 **0**。裸仓的唯一下行防线是 `strategies/spot_grid_strategy.py:1123-1143`
的**进程内**软件止损（ATR→fallback `sl_pct=0.08`）＋9 层卖出网格——**引擎进程一死（或被停）即无人接管**。

### 17.1 三段断点（逐条读过，14:1x，运行码 `57a0351`）

| 环节 | 位置 | 现状 | 单独修的后果 |
|---|---|---|---|
| 尺子 | `core/conditional_order_manager.py:199-230` | `_get_net_position_for_symbol` 只调 `get_positions()`（衍生品持仓接口），现货对匹配不到 ⇒ 走到 `:229 return 0.0`，**不是 `None`** | 0.0 与「查询失败 None」语义相反：调用方把「尺子看不见现货」当成「确实没仓」 |
| 消费 | 同文件 `:781-794`（SL）、`:940` 附近（TP） | `if net_pos < quantity: quantity = net_pos` → `if quantity <= 0: ... 跳过注册` | 即便尺子修好，这两处仍会把量校成 0（12:08 的两条 `#219 ... 净仓 0.0 < 层尺寸` 日志即此） |
| 写侧 | `core/okx_client.py:2422-2426` | `is_spot = "-SWAP" not in symbol` ⇒ 直接 `logger.warning("Conditional orders are not supported for spot trading")` + `return None` | 前两段全修好也下不出单——本条是硬拒，且**这句话本身与 OKX v5 现状不符** |

⇒ 三段必须同一批改；少任一段＝仍零保护。补两条取证边界（避免把结论说过头）：
① 全仓 grep 无 `attachAlgoOrds` 实现 ⇒ 「随下单附带 TP/SL」这条路从未存在；
② **读侧/撤侧其实早就认识 `oco`**——`core/okx_client.py:2586` 与 `dashboard/ops_data_routes.py:293`
都在 `("conditional","oco","trigger","move_order_stop")` 四类里枚举算法单并过 `is_own_algo_id`／`own_algos` 归属过滤，
但**没有任何生产调用点把 `algo_type="oco"` 传进 `_place_conditional_order`**（默认 `"conditional"`，另一支是 `"move_stop"`）
⇒ A3 的「按归属安全撤单」已现成，缺的只有「下得出单」和「一条 algoId 盖两条腿的登记形状」。

### 17.2 交易所能力（14:1x 复核官方 v5 文档原文，非推测）

| 事实 | 出处口径 | 对本设计的约束 |
|---|---|---|
| `POST /api/v5/trade/order-algo` 的 `tdMode` 支持 `cash`（非保证金＝现货），`ordType` 含 `oco`（one-cancels-the-other）与 `conditional` | 文档 `tdMode`: "Non-Margin mode `cash`"；`ordType` 枚举含 `oco` | 现货**能**挂独立于父单的 TP/SL；现注释那句「not supported」是过时判断 |
| 与父单无关的 TP/SL 走 `order-algo`；`attachAlgoOrds` 只在父单成交后生效，且**不支持** market buy(`tgtCcy=base_ccy`)／market sell(`tgtCcy=quote_ccy`) | 文档 Place order 段注 1/2 | 不能用「下单时附带」这条捷径；必须在**成交后**补挂，`order-algo` 是唯一路径 |
| `closeFraction=1`（整仓平掉）**仅适用 FUTURES/SWAP** | 文档 `closeFraction`: "only applicable to `FUTURES` or `SWAP`" | 现货必填 `sz`，得自己算量并取整 |
| 现货卖单 `sz` 默认以 **base_ccy** 计（买单默认 quote_ccy） | 文档 `tgtCcy`: "Default is `quote_ccy` for buy, `base_ccy` for sell" | 卖 0.01 ETH 就填 `sz="0.01"`，无需 `coin_to_contracts`（那是 swap 的张数换算，`:2429`） |
| `tpOrdPx`/`slOrdPx` = `-1` ⇒ 触发后市价 | 文档 "If the price is `-1`, take-profit will be executed at the market price." | 与 swap 现路径 `:2470-2478` 同口径，不引入新行为 |
| `algoClOrdId` ≤32 位字母数字 | 文档 `algoClOrdId` | 归属标签必须走它，接 `kernel/algo_order_scope.py` 的自有判据 |

### 17.3 A案设计（3 个改动点，全在写侧；不改任何阈值/超时/配置）

1. **A1 尺子改接现货现金**（读侧）：`_get_net_position_for_symbol` 加现货分支，复用**已存在且有测试**的
   `kernel/spot_holdings.py`（`is_spot_symbol` / `spot_base_currency` / `fetch_spot_holdings` / `spot_quantity_held`）——
   也就是今天每 ~15 s 把这笔仓从「幽灵」里救回来的那把尺。**`None`（尺子坏）与 `0.0`（真没仓）的分工保持不变**，
   失败仍然 fail-closed 跳过注册。
2. **A2 现货写侧改单请求 OCO**：spot 分支不再 `return None`，构造
   `{"instId","tdMode":"cash","side":"sell","ordType":"oco","sz","tpTriggerPx","tpOrdPx":"-1","slTriggerPx","slOrdPx":"-1","algoClOrdId"}`，
   `sz` 按现货 stepSz **向下**取整（与 swap `:2435 round_up=False` 同向，宁少卖不超卖）。
   **刻意不沿用 swap 的「TP、SL 各一张 conditional」**：现货无 `reduceOnly` 语义，两腿各自触发＝重复卖出或下单失败；
   OCO 的「一撤另一」正是现货要的语义。
3. **A3 登记与生命周期**：一张 algoId 盖两条腿 ⇒ `ConditionalOrderManager` 现在的 `_active_orders`（TP/SL 分开记、
   分别撤）要能表达「同一单的两侧」；撤/换一律先过 `kernel/algo_order_scope.own_algos`，只碰带我们 `algoClOrdId` 标签的；
   `#144` 那套读回缺口在这条路上必须一次做对（挂完就回读确认，别只信 200）。

### 17.4 明确排除的做法

- **B：只加强软件止损**（引擎退出前强制平仓／把止损持久化后由别的进程跑）——被 SIGKILL、断电、OOM 时同样裸仓，
  等于没解决；且给停栈链塞进一条市价下单路径，风险大于收益。
- **C：手工给这笔 0.01 ETH 补一张保护单**——违反「绝不动 bot 未下的单」（`okxqt` 归属律），
  造的账外单还会与 spot_grid 的 9 层卖出网格形成双卖；**不做**。

### 17.5 三个签字点（确认后才写码）

| 签字点 | 为什么必须问 |
|---|---|
| 新增一条**现货下单**路径 | 资金面写操作，历史上任何新下单路径都要单独签字 |
| `algoClOrdId` 词表（拟 `okxqt` + `spotoco`，≤32 字符）＋ `kernel/algo_order_scope.py:20 ALGO_OWN_PREFIXES` 增项 | 归属判据一旦写歪，轻则清不掉自己的单，重则误撤用户条件单 |
| OCO 与网格卖出层的互斥规则 | 最危险的双卖窗口：卖出层成交后 OCO 仍在场＝下一层会被同价再卖一次；拟「层成交即撤 OCO，撤成再挂下一层」，需认可 |

### 17.6 改前红证计划（写码前先立，遵 #236 与红-绿次序）

夹具＝`trade_records` 一笔现货 `status='open'` ＋ `spot_holdings` 返回该 base 量 ＋ `okx_client` 网络层替身。
改前必须为红的三条断言：
① `_get_net_position_for_symbol("ETH-USDT","sell")` 现值 `0.0`（应为现金尺给的 0.01）；
② `_place_conditional_order("ETH-USDT", ...)` 现返回 `None`（应发出 `ordType="oco"` 请求并落登记）；
③ 写侧从未构造过 OCO：`_place_conditional_order` 的 body 里 `"ordType"` 只会是 `conditional`/`move_stop`
（生产调用点无人传 `algo_type="oco"`），且 spot 分支在进入 body 构造前就 `return None`。

## 十八、装载后观察窗续（14:1x，运行码仍是 `57a0351`，全程只读）

### 18.1 #394 判定：**实盘证实，可关闭**

| 窗口 | `trading_gate_closed` 漏斗行 | 落在哪一层 |
|---|---|---|
| 装载前（00:21:07 起，旧码 `7d07e3e`） | 49 | **全部** `gate=pnl_projection reason=...:bear_case_threshold`＝因果错位 |
| 装载后（12:49:21 起，`57a0351` 含 #394） | 7 | **全部** `gate=execution_gate reason=...:patrol_api_failed`；旧标签 0 条 |

拆分前后同一件事（巡逻拉不通⇒停单）不再被读成「PnL 预测走熊」，词表改动本身零阈值变动。
`services/signal_processor.py:490-506` 的前缀表把 `execution_unavailable` 排在第一支，实测生效。

### 18.2 装载后漏斗 159 行的分布（#391 的现场证据继续加长）

| 层/原因 | 条数 | 归属 |
|---|---|---|
| `capital_allocation / capital_focus_strategy_not_focused` | 69 | #391：焦点恒为 `spot_grid`，其余策略在仲裁眼里不存在 |
| `capital_allocation / capital_focus_symbol_not_focused` | 41 | 同上（只放行聚焦币） |
| `decision_validation / decision_validation_invalid` | 40 | **全部含 `NOTIONAL_TOO_SMALL`**＝#396 的另一层投影（见 18.3） |
| `execution_gate / trading_gate_closed:patrol_api_failed` | 7 | #397 |
| `regime_gate / trend` | 2 | 既有按设计拦截 |

### 18.3 #396 复现两次，并量出「三把尺三种答案＋一条先后次序错」

14:05:22 ARB-USDT-SWAP 与 14:07:07 XRP-USDT-SWAP 各一笔 `trend_entry` 写成 INIT 后被执行层拒；
同一条链在三个位置对「名义额」给出三个不同答案（14:0x 逐行取证）：

| 位置 | 读数 | 之后发生了什么 |
|---|---|---|
| `orchestration/scheduler/_risk_monitor.py:199`（`_compute_unified_position_size`） | `below_min_notional: 0.0000 < 5.00` | **只记 DEBUG，没拦住**：5 s 后仍写出 INIT |
| `services/signal_processor.py:1132`（决策校验器） | 代码 `NOTIONAL_TOO_SMALL` 今日 56 次出现（33 单独＋13 伴 churn＋10 伴方向连发＋4 三者） | 拦下了，但漏斗只写 `decision_validation_invalid`，把码丢了 |
| `execution/order_executor/_executor.py:618` | `Rejected micro-trade: notional=1.63 / 2.02 < min=5.00` | 烧掉订单槽→写 INIT→落 `rejected`＝#395 在途残留的来源 |

⇒ #396 的正确修法不变（信号阶段只读预检＋漏斗按原因拆桶），但**新增一条次序结论**：
sizing 已经算出 0.0000 却仍允许下游下单，说明「预检」缺的不是尺子，是把 sizing 的拒绝变成硬闸。
今日委托 101 笔＝100 `rejected` + 1 `filled`；装载后新增 2 笔，死因均为微单名义额，**无一笔与新鲜度有关**（#392/#362 继续成立）。

### 18.4 登记 #407（未修）：决策校验的码在漏斗里丢了

`decision_validation_invalid` 是今日装载后第二大拒绝桶（40 条），但漏斗只记桶名；
真码只存在于同一时刻的 WARNING 行（`services/signal_processor.py:1132` 的 `[e.code for e in validation_errors]`），
举证面（`scripts/export_evidence.py`／漏斗汇总）读不到 ⇒ 与 #394 同族的因果错位：**看板说「决策无效」，实况是「钱太小」**。
修法＝`reason` 带上码（`decision_validation:notional_too_small` 等），纯读侧词表，不动任何阈值。排在 #396 之后。

## 十九、第 90 轮：#403-① 交付、#408 拆弹、r90 背书转绿并装载（14:2x–14:5x）

### 19.1 交付与装载 lineage（运营者指令「背书绿了就直接重启装载」）

| 件 | commit | 内容 |
|---|---|---|
| #403-① 生产码＋#408 拆弹 | `a9c35aa` | `utils/clock_skew.py` 有界沿用＋`stale_offset_applied` 入词表；r86 夹具锚点改活钟＋新增自钉门禁 |
| 红证＋背书判红原件 | `1f5deaa` | `docs/ops/_r90_endorse_red.txt`（5F 隔离复跑＋#408 历元算术＋#403-① 改前 13F／4P） |
| 签字件补入库＋r90 背书原件 | `3a2d372` | `tests/unit/test_r90_skew_stale_reuse_403.py`（17 条）原漏在工作区未 `git add`；`.txt`／`.err`／marker 一并入库 |

**背书（有效）**：`docs/ops/_regression_20261126_142656.txt` ＝ **7582 passed／0 failed／68 warnings／786.26 s**；
`.txt.err` **0 字节**；marker STAMP `14:26:56`／commit `1f5deaa`／file_count 1171。
三道反查：`py_mutation_guard check --marker` **CLEAN rc=0**（`-X utf8`，且**不接管道**取码——`… | tail; echo $?` 拿的是 tail 的 0）；
独立反查 **1170 个跟踪 `.py` 晚于 STAMP 的 0 个**；`git diff 1f5deaa..HEAD` 空 ⇒ 被测树与 marker commit 逐字节相同。
**一条如实说明**：`3a2d372` 相对 `1f5deaa` 只多了一个**磁盘上早已存在并已被本次回归执行**的测试文件与 5 个取证原件（该文件 mtime `14:20:18`，早于 STAMP），故这份背书对被装载的树成立；但「签字件没入库」本身就是缺陷——干净克隆里 #403-① 的 17 条纪律一条都测不到。

**分批链实况**（一次成功，无返工）：`backup_state.py --label pre_restart_r90` → `VERIFY OK`（`backup/pre_restart_r90_20261126_144113`，trading.db 92,839,936 B integrity=ok）→ 重读 `stack_pids_to_kill()` ＝ 6 个 pid（2× watchdog、2× main.py、2× dashboard_api.py，逐个核过命令行）→ `stop.py`：「停栈前在途单普查：0 笔（干净）」＋全部优雅退出＋`app.lock`/`heartbeat.json`/`startup_status.json` 清理＋8080 释放 → `rotate_contaminated_ledgers.py`：rotated=2 → `start.py`：13 s，**`Git 提交: 3a2d372`**。

**装载证明**：`data/boot_fingerprint.json` ＝ `commit=3a2d372 role=engine pid=90360 recorded_at=14:42:09 tree_clean=True dirty_count=0 config_dirty=[]`。
`git grep` 直查 HEAD：`core/_agent_market.py` 含 `is_spot_grid_regime_blocked`（3 处）、`utils/clock_skew.py` 含 `stale_offset_applied`（3 处）⇒ **#391 A案与 #403-① 均已 LOADED**，boot 后日志可直接用于判定。

### 19.2 #403 的实盘因果闭合（修的就是这一段）

`_clock_skew_refresh_loop` 13:18:28 报一次刷新失败 → 盘上记录被整体覆盖成 `skew_ms=None`＋`error` →
**13:19–13:28 的 34 条新鲜度丢弃 100 % 带 `clock_basis=measurement_failed`**（按分钟：13:19×5、13:20×4、13:21×10、13:24×1、13:25×5、13:26×2、13:27×3、13:28×4）→
13:28:32 刷新恢复 `basis=applied`，丢弃同时归零。⇒ 「测不到」被实现成「从没测过」，**一次失败＝一个 600 s 周期的实盘失明**，且与行情、与风控都无关。

装载后新盘载荷首跑成立：`data/clock_skew_status.json` 现有 `skew_ms=12640, error=None, last_good_skew_ms=12640, consecutive_failures=0`（写侧字段全部到位）；
boot 后 14:42:46 一条 `[CLOCK-SKEW] 偏移刷新 skew_ms=12640 basis=applied rtt_ms=1700 egress=proxy`。OS 时钟仍未修（skew 仍 ≈12.6 s），运营者提权动作仍在队列第④项。

### 19.3 A案装载后的判定：此刻「没有拦截行」才是正确结果

boot 后 `[SPOT_GRID_REGIME_BLOCK]` **0 条**，同时全局 `[REGIME]` 自 14:42:09 起**没有任何离开 `range_bound` 的转换**。
14:49:29/14:49:38/14:49:57 三条 `[FUNNEL] ... gate=regime_gate reason=reversal confirmation insufficient` 是 **RegimeGate 对 `direction=short` 的「反转需确认」拒单**，不是全局尺进了 breakout 族 ⇒ 不能拿它们当 A案的正证或反证。
接线链逐点核过（这是「已实现只是没接」纪律的正面样本）：`_config_builder.py:496` 构造 `MarketRegimeEngine` → `:503` 注入 `intelligent_agent` → `_agent_market.py:412-419` 币种级不可用即退 `get_regime()` → `adaptive_controller.py:988` deployability 归零 → `get_allocation` 返回 0 → `signal_processor.py:628/2162` 拒。**#406（现货对不进币种级 watch）不削弱 A案**：全局回退就是给它留的路。

### 19.4 登记 #409（未修，本轮最强的「为什么不出单」证据）：焦点策略被自己的资金帽挡住，且漏斗看不见它

`strategies/spot_grid_strategy.py:775` 的买入前置是 `total_exposure + base_position > trading_capital × allocation`。今日实况：

```
14:49:26 Spot Grid ARB-USDT: skip buy, total exposure 16.84 + 0.82 > strategy cap 0.82
```

今日该条 **27 次**（00/01/02 时各 1，07 时 3，08 时 3，09 时 4，12 时 5，13 时 1，**14 时 8**；其中装载后 14:47–14:49 有 5 次），
`strategy cap` 取值同日漂移过 **0.82／0.95／0.97／0.98／2.34／3.50／4.09／4.22**。
算术闭合：`trading_capital = equity 29.11 × trading_capital_ratio 0.95 = 27.65`，日志转储 `_dynamic_allocations` 里 `spot_grid: 0.1667` ⇒ cap ＝ **4.61 USDT ＜ `min_notional` 5.00**。
即：**在当前权益下，现货网格按定义就开不出任何一张合规单**，而现有一笔 ETH 现货（17.02 名义）已超过所有 cap 变体 ⇒ 焦点策略数学上不可能加腿。

两个施压者（都在 AGI 侧，都不是风控）：
1. `spot_hold_guard`（`config.yaml:2402-2407` `enabled: true`，`max_spot_currencies: 3`，`reduce_target: 0.1`）：判据是**持币种类数**，`diagnose_spot_hold_guard` 读到 `perception["spot_holdings"]["count"]=74` ⇒ 每 5 min 生成 `reallocate decrease → target 0.1`（`_guard_actions.py:1408-1416`），落地行 `[AGI] reallocate deploy: spot_grid -> target 0.1000 (shift -0.0970/-0.0998/-0.1104)`。一个 29 USDT 的账户里 74 个「币」绝大多数是碎币——**种类数不是资金占用**，这条前提在这账户上恒真。
2. `dynamic_allocator._reclaim_underutilized:1528` 每周期报 `Reclaim PARTIAL: spot_grid 0 USDT (utilization=0.0%, opportunity_cost=0.00/day)`。

`_apply_allocation_shift` 的 `min_alloc=0.02 / max_alloc=0.60 / max_shift_ratio=0.15` 使「降到 0.1」永不收敛：每轮被 `_adaptive_sizing` 归一化拉回 ≈0.2，再被拖一把——AGI 自己的监控也承认无效：`动作起效率偏低 0%（0/300 改善，阈值 30%）`。
**举证面缺口**：这些 skip 只打 DEBUG，不进漏斗 ⇒ 今日装载后 190 条漏斗里现货网格 0 条，看板读起来像「焦点没轮换」（#391），真相还包括「焦点的资金帽低于最小名义额」。与 #396 同一堵墙的另一面：#396 是「sizing 已知太小仍下单」，#409 是「连单都不生成，且不计入拒绝」。

修向（两条都要签字，都动资金分配方向）：(a) 守卫判据由「持币种类数」改为「现货资金占用／占比」，碎币不进分母；(b) `strategy cap < min_notional` 时记一条 `execution_gate/strategy_cap_below_min_notional` 进漏斗并停止逐币重复 DEBUG。本轮**一个字未改**。

### 19.5 一条过时文字（登记，随下一次 `.py` 改动同批处理）

`orchestration/scheduler/_monitoring.py:537-538` 与 `:557-559` 仍写「测量失败 ⇒ 读侧停止补偿＝挡住（fail-closed）」，这是 #403-① 签字**之前**的口径。
没有任何测试钉这段文字，为它单独跑一次全量背书不值当 ⇒ 与 #399 码同批改，改的是文字与注释，不是行为。

### 19.6 装载后观察窗读数（14:42:09→14:5x，只读）

| 判据 | 读数 | 结论 |
|---|---|---|
| `Price stale`／`Ignoring stale ticker` | **0 条** | #362＋#392＋#403 三层补偿在实盘一致工作 |
| `[SPOT_GRID_REGIME_BLOCK]` | 0 条（regime 全程 range_bound） | 与预期一致，非反证；须等真实 breakout 样本 |
| 漏斗 | 9 条＝6 `capital_focus_*`＋3 `regime_gate/reversal` | #391 现场证据继续加长；现货网格 0 条＝#409 的举证缺口 |
| 交易闸门 | 14:42:27 开；14:49:53 `patrol_api_failed` 关一次 | #397 与装载无关，照旧复现 |
| `dirty_orders` | **0 次** | #395 停栈自伤未复现 |
| 委托 | orders.db 装载后 **0 笔** | 卡点仍在钱上（#396／#409），不在尺上 |
| L0／暂停 | `kill_switch_state.json enabled=false`（08:40:39 跨重启保留）；`is_paused=false` | 运营者 08:40 的解除仍然有效 |
| 账户 | equity 29.11；持仓 1 笔 ETH-USDT 现货 0.01 @1702.18；交易所侧保护单 **0** 张 | #399 未修，敞口 ≈58 % 权益裸奔（出场仅进程内软件止损） |


---

## 二十、#409 算术更正＋A案首样本反证（15:0x，运行件 `3a2d372`，全程只读）

### 20.1 §19.4 的算术是错的，错在资金基数取错了字段

§19.4 写的是 `trading_capital = equity 29.11 × 0.95 = 27.65`，`× 0.1667 = 4.61 < 5.00`。
真实字段在 `strategies/spot_grid_strategy.py:193-219`：`_get_effective_capital()` **优先返回
`get_account_info().details[ccy=="USDT"].eq`（USDT 现金腿）**，只有该值 ≤0 时才回退 `totalEq`。
只读复核（15:0x，代理 `127.0.0.1:7897`）：

```
totalEq        = 29.1118      ← §19.4 误用此值
USDT eq        = 5.1533       ← 代码实际取此值
ETH  eq        = 0.00999      （= 16.84 USDT 名义，即日志里的 total exposure）
trading_capital_ratio = 0.95
```

⇒ `strategy cap = 5.1533 × 0.95 × 0.16667 = 0.8165`，与 `skip buy ... > strategy cap 0.82`
逐位吻合（`logs/trading_2026-11-26.log` 14:43:25.602 ARB-USDT、14:44:38.467 SUI-USDT、
14:49:26.468 ARB-USDT，三行 `pid=90360`＝装载件）。**真实缺口不是 4.61 vs 5.00（差 0.39），
而是 0.82 vs 5.00（差 6.1 倍）**。§19.4 的结论方向没错，量级低估了 5.6 倍。

更要紧的是**同一笔买入被扣了两次**：`:752` 的分母是「剩余 USDT 现金」，`:763-774` 的分子是
「已持币种的市值」——买入既让分母缩小又让分子增大，所以**只要有一张现货成交，该策略的总仓帽
必然被自己撑破**。ETH 那 16.84 已 > 任何可达 cap，故现货网格在卖出之前数学上不可能再买。

可达性边界（不涉阈值改动，纯算术）：
- 需要 `allocation ≥ 5.00 / (5.1533 × 0.95) = 1.0213` 才容得下一层——**> 1，不存在**。
- 即便 `allocation = max_alloc 0.60`（`_apply_allocation_shift` 上界），cap 也只有 **2.94 < 5.00**。
- 要恢复可行性需 **自由 USDT ≥ 5.00/(0.95×0.60) = 8.77**，而当前 5.15——**卖出 ETH 腿之前无解**。

**未解释项（取证子项，不做推断）**：12:08:19 那笔 `ETH-USDT 0.01 @1701.58`（名义 17.02）
与本节公式不相容——`:754` 把买单的 `base_position` 硬夹在 `trading_capital × allocation`，
17.02 需要 `alloc ≥ 0.81`（超 `max_alloc 0.60`）。它走的不是这条路径（`boost` 也过不去 `:754`
的钳位），下一轮须先定位写点再谈 #409 的修法，否则会把「已成交的那条路」和「被帽挡住的路」混成一条。

### 20.2 A案的首个 live reversal 样本没有触发——原因是 #406，已登记 #410

装载后终于出现币种级 `reversal`（`BREAKOUT_REGIMES = {"breakout","breakdown","reversal"}`，
`services/regime_gate.py:33`），且正好在**焦点币种**上：

```
14:49:03 起  [RegimeArbiter] conflict symbol=SUI-USDT-SWAP main=reversal ...（14:50/51/52/53/54/55/56/57/58 持续）
14:53:02／14:58:03  P32: Strategy switch -> reversal for SUI-USDT-SWAP (grid/scalping off, trend-led)
同期全局尺    [REGIME] range_bound | moderate | strength=0.34 | confidence=0.52 | stable=True | age 0→898s
```

`regime_arbiter.py:187` 的 `main=` 取自 `get_symbol_regime(symbol)`＝**symbol_specific 读数**，
所以币种级 reversal 是引擎真读到的，不是我推测的。但 A案谓词 `core/_agent_market.py:412-419`
查的是**现货对 `SUI-USDT`**，引擎只 watch 7 个 `-SWAP`（boot 行 `watching 7 symbols`，#406）
⇒ `symbol_specific` 为假 ⇒ 退全局 `range_bound` ⇒ **不拦**，`[SPOT_GRID_REGIME_BLOCK]` 装载后仍 **0 条**。

⇒ **判定更正**：§19.3/19.6 写的「0 条＝符合预期」只在「没有样本」的意义上成立；现在有了样本，
样本给出的答案是**闸门该响而没响**。方向＝保护缺失（fail-open），不是误拦。
**登记 #410**：A案在现货对上吃不到币种级读数，导致 swap 孪生已 `reversal` 时现货网格不被降 0。
修法候选＝`is_spot_grid_regime_blocked` 在币种级缺失时**先查同名 swap 孪生（`SUI-USDT` →
`SUI-USDT-SWAP`）的 symbol_specific 读数，再退全局**（纯收紧、只读，不动阈值），须先出改前红证＋签字。
今日**实际危害被 #409 掩盖**：cap 0.82 本来就让网格买不进，所以 #410 今天没有额外敞口——
但一旦资金面松动，#410 就是那条静默失效的保护，优先级按「资金安全 > 稳定性」排在 #409 之后、其余之前。

### 20.3 AGI 减仓动作的两条代码路径口径不一致（供 #409 取证）

同一个 5 min 决策周期里两行并存：
- `orchestration/scheduler/_agi_orchestrator.py:277` `[AGI] reallocate deploy: spot_grid -> target 0.1000 (shift -0.0667)`——点名 **spot_grid**（14:47:48／14:52:50／14:57:51，装载后 3 次，全日 105 次）。
- `_guard_actions.py:1403` `[AGI-Act] spot hold reallocation skipped for strategies outside the active allocation plan: ['spot_martingale']`——点名 **spot_martingale**（装载后 3 次，全日 172 次）。

⇒ 守卫的「降现货」动作在部署层落到 `spot_grid`，在动作层却把目标解析成不在计划内的
`spot_martingale` 并跳过；同时 `_apply_allocation_shift:541` 报 `suppressed for spot_grid (grace 900s)`。
装载后 `spot_grid` 实际在 0.1258–0.1784 之间摆（等权 1/6＝0.1667 是稳态），**没有真的降到 0.1**。
本节只登记矛盾，不改代码。

### 20.4 观察窗读数（14:42:09→15:00:40，只读，`pid=90360`）

| 判据 | 读数 | 结论 |
|---|---|---|
| `Price stale`／`Ignoring stale ticker` | **0 / 0** | 装载后持续成立 |
| `[CLOCK-SKEW]` 刷新 | 14:42:46 `skew_ms=12640 basis=applied rtt=1700`；14:52:50 `skew_ms=11966 basis=applied rtt=2852` | 节拍 ≈604 s 符合 600 s；**两次都成功⇒`stale_offset_applied` 分支尚未在实盘出现**（复用误差预算实测：604 s 内 skew 漂 −674 ms） |
| `[CLOCK_SKEW_STALE_REUSE]` | 0 条 | 与上一条同源，非缺陷 |
| 漏斗 | **21 条**＝8 `capital_focus_*`＋7 `regime_gate reason=reversal confirmation insufficient`＋4 `decision_validation_invalid`＋2 其他 | 现货网格仍 **0 条**＝#409 的举证缺口在装载件上复现 |
| 关闸窗 | 14:49:53 `patrol_api_failed` 关 → 14:50:07 开（**14 s**）；窗内拒绝 **0 条** | **#394 的实盘样本仍未取得**（继续等一次「关闸窗内有信号」） |
| `fetch_open_orders` 慢日志 | n=128，p50 **1.75 s**／p90 **4.16 s**／max **13.47 s**，`patrol_interval=4.0 s` | #397 在装载件上原样复现（p90 > 节拍），13.47 s 那次即 14:49:53 关闸主因 |
| `Event loop blocked` | 16.5 min 内 **14 次**，`blocked_total=33.8 s` ≈ **3.4 %** 占空 | #400 未修，速率与装载前同量级 |
| `[FOCUS-STARVE]` | 14:57:17 `focus gate idle 900s without allow -> bypass 300s (#1)` | 恰在闸门开启后 900 s＝#391 关节 (b) 的确定性现场 |
| `skip buy … strategy cap` | 装载后 **3 条**（14:43:25 ARB、14:44:38 SUI、14:49:26 ARB，cap 全 0.82） | 见 20.1；全日 36 条只在 `logs/trading_*.log`（DEBUG），不进漏斗 |
| 网格状态 | boot 后建 5 档：BTC 6／ETH 9／XRP 8／ARB 7／SUI 5 层，`Spot Grid state restored: grids=5, positions=1` | 网格在跑，出价全被自家帽吃掉 |
| 委托 | orders.db 装载后 **0 笔**（最新一笔 14:07:07＝装载前） | 卡点在钱，不在尺 |
| 持仓 | `trade_records` open **1** 笔 ETH-USDT 现货；`Spot ghost kept open by cash balance check` 每 ~15–20 s 一次 | #399 未修，交易所侧保护单仍 0 张 |
| L0／暂停 | `enabled=false`（08:40:39 凭证跨重启有效）；`is_paused=false` | 运营者 08:40 的解除仍生效 |

## 二十一、第 91 轮：「签字执行」交付——#409-a/b、#410 落地，12:08 写点结案并登记 #411/#412（16:5x，运行件仍 `3a2d372`，**未装载、未重启**）

签字范围：运营者「签字执行」＝#410（孪生纯收紧）＋#409 两条修向（资金基数口径／`strategy cap <
min_notional` 进漏斗）。取证过程中在同一笔 12:08 订单上又坐实两个缺陷 #411/#412，按「实盘资金安全」
优先级随批交付（均为收紧方向、未动任何阈值）。**装载须另行下令**——本节所有推演都基于源码，不代表
盘上行为已改变。

### 21.1 12:08 那笔 17.02 的写点结案：不是策略帽漏的，是 FingerprintMasker 把量放大 6.64 倍（#411）

§20.1 留了一个「未解释项」：17.02 名义需要 `alloc ≥ 0.81`，与当时 0.82 的帽算式不相容。按单事件
`evt-mwx17svr-00269` 把全天日志串起来后，完整链路如下（全部同一 evt id）：

```
12:07:48.784  Unified position sizing: ETH-USDT spot_grid qty 0.002458 -> 0.003764   （4.18 → 6.41 USDT）
12:07:52.311  建单 ORD00000028 → INIT
12:08:05.367  P30: Min profit ok ETH-USDT spot_grid notional=6.4071                  （=0.003764×1702.38）
12:08:05.367  IntelligentAgent REDUCED ETH-USDT: 0.0038 -> 0.0015（高风险时段，40%）
12:08:07.961  FingerprintMasker: ETH-USDT qty 0.001505->0.010000, price 1702.3828->1702.1800
12:08:15.549  place_order {"instId":"ETH-USDT","sz":"0.01","px":"1702.18","clOrdId":"okxqtspotETH…"}
12:08:19.384  fill 0.01 @ 1701.58 → margin_used=17.02；12:08:19.682 "Open position with overdrawn capital"
```

**根因（#411）**：`kernel/order_fingerprint_masker.py:88-103` 的 `SYMBOL_PRECISION` 全部是 `-SWAP`
键，现货对 `ETH-USDT` 落到 `DEFAULT_PRECISION{qty_step=0.01, min_qty=0.01}`；旧 `_jitter_quantity`
末两行 `round(0.001505/0.01)*0.01 = 0.0` → `max(min_qty, 0) = 0.01` ⇒ **被最小量地板放大 6.64 倍**。
掩盖发生在执行器内部（`_executor.py:932-952`）、即**所有风控与 IntelligentAgent 减仓之后**，所以
17.02 完全绕过策略帽与减仓结论。这也解释了 12:08 当时并不存在「帽 0.82」：按交易时段推算
`trading_capital=USDT_eq×0.95 ≈ 21.1`、`alloc≈0.20` ⇒ 帽 ≈ 4.21，4.18 的信号本来就过帽；
0.82 是这笔买入把钱花掉之后（USDT 现金腿 5.15）的帽——**#409 的「帽被覆盖」与 #411 的「放大」是两件事，
同一笔单两件都发生了**。

修法（`kernel/order_fingerprint_masker.py`）：数量对齐**只许向下**，`aligned <= 0`／`< min_qty`／
`> 原量` 任一成立即退回原量（原量已过风控与交易所 lot 校验）；拆分路径同步改为逐片向下取整、末片
吸收余量，任何一片低于 `min_qty` 即放弃拆分、退回单笔原量。签字件
`tests/unit/test_r91_masker_no_inflate_411.py`（4 条，含「任何路径输出 ≤ 原量」与拆分不变式）。

### 21.2 #409 两条修向交付（a 资金基数＝totalEq；b 策略帽随信号走并进漏斗）

a) **资金基数**（`strategies/spot_grid_capital.py:effective_capital`，原 `_get_effective_capital` 的
机械搬移＋口径修正）：先取 `totalEq`（今日 29.1118），USDT 现金腿只作回退，失败 fail-closed 0；
可买性仍由执行器 `_get_available_usdt_balance` 在出价前把关，两者口径不混用。**未改任何
`trading_capital_ratio`／`allocation`／`min_notional` 阈值**。

b) **策略帽随信号走**：`kernel/models.py` 的 `Signal` 新增 `max_notional_usdt`；策略买入分支把
`remaining_cap = max(0, trading_capital×alloc − 已持币市值)` 挂到信号上；
`services/signal_sizing_gate.py:enforce_strategy_cap` 在**统一仓位之后**执行：帽 < 执行器同一把尺
`_get_min_notional`（`execution/order_executor/_dependency_setup.py:199`，含 5.0 下限）时**在写 INIT
之前**拒绝并落 `layer=execution_gate, reason_code=strategy_cap_below_min_notional`（同时进漏斗与
`order_attempts`，堵住 #395 的「烧订单槽」窗）；否则把数量钳到 `cap/price`。尺子取数失败 fail-open
但钳制照做。**今日若已装载**：`29.1118×0.95×0.16667 = 4.61 < 5.00` ⇒ 现货网格新买单会以明确
原因被拒（不再静默 DEBUG），帽要抬到 ≥5.0 需 `alloc ≥ 0.181`；12:08 那笔在当天条件下同样会先被
钳到 5.60 再吃减仓，masker 修复后不会再放大。

### 21.3 #412：`ref_price` 从未定义——名存实亡的一行打断整条下单

`strategies/spot_grid_strategy.py` 旧买入分支 `pos_price = ref_price` 在一个 `_active_positions`
含本币种、但已持币市值读数为 0 的窗口里必 `NameError`，直接把 `_trigger_grid_order` 抛断（被外层
吞掉＝静默不出价）。修复＝`pos_price = float(ticker["last"]) if ticker else price`（ticker 上几行
已取过，见 `strategies/spot_grid_capital.py:70-72`），并由 `test_r91_spot_grid_signal_cap_409.py`
的接线用例钉住。

### 21.4 #410 交付：A案谓词接同名 `-SWAP` 孪生（**只加拦截**，纯收紧）

新模块 `core/_regime_twin.py:twin_breakout_evidence`：仅当查询对象是现货对（无 `-SWAP` 后缀）、
孪生读数 `symbol_specific and not data_stale`、且归一化后 regime ∈ `BREAKOUT_REGIMES` 时返回孪生
读数；其余一律返回空、由调用方照旧回退全局尺。接线在 `core/_agent_market.py:419`：
`info = info or twin_breakout_evidence(...)`。**孪生不得取消全局拦截**——这是签字里的「纯收紧」，
第一条实现让 `range_bound` 孪生抵消了全局 `breakout` 拦截，被既有 r89 用例
`test_untracked_symbol_falls_back_to_global_ruler` 判红后改正，并新增
`test_twin_cannot_cancel_global_block` 把它钉死。签字件 `tests/unit/test_r91_regime_swap_twin_410.py`
（8 条）。今日 14:49 的 `SUI-USDT-SWAP main=reversal` 样本在装载后应首次触发
`[SPOT_GRID_REGIME_BLOCK]`。

### 21.5 同批附带：`_monitoring.py` 的 #403-① 文字对齐（零行为）

`orchestration/scheduler/_monitoring.py:537-538/557-559` 的 docstring 与告警文案仍写着签字前的
「失败即抹掉读数」口径，改成实现语义（三条界内有界沿用、超界退回改动前口径）。纯文字，无逻辑变更
（r90 台账已预告「随下一次 `.py` 改动同批修正」）。

### 21.6 门禁与测试

- **改前红证**：临时 worktree `../_r91red`（HEAD=`02a914a`）内跑三份签字件 **13 failed／9 passed**
  （9 条过的是「不得改变今天行为」的不变式），生产树全程未动，worktree 已删除。
- **改后**：R91 三份＋r89 仲裁 = **63 passed**；更宽的关联批（spot_grid／models／漏斗／
  order_attempts／anti-targeting 集成）= **200 passed**。
- **复杂度冻结**：先按门禁要求把新增逻辑拆进三个新文件（`strategies/spot_grid_capital.py`、
  `services/signal_sizing_gate.py`、`core/_regime_twin.py`），再把 `core/_agent_market.py` 压回
  505 行基线（原 507，压 docstring 并合并一行分支）；残余 [A] 总 LOC +123（全部来自三个新模块）与
  `kernel/models.py` +1（单个 dataclass 字段，无法再拆）按门禁提示执行 `--update` 显式接受，
  新基线 516 文件／256368 行。
- **架构**：`architecture_metrics` PASS 21 包／环 1（未新增）；`dependency_guard` PASS 反向边 0。

### 21.7 边界与下一步

- 本轮**未装载**：盘上引擎仍是 `3a2d372`（pid 90360，booot 14:42:09），装载要单独下令。
- **未动**：任何阈值／护栏（`min_notional` 5.0、`trading_capital_ratio`、焦点白名单、L0 授权窗）、
  下单路径本身（仅新增「钳制＋拒绝」与「量只许向下」）、#399 三个签字点、#410 之后仍存在的
  #406（孪生只是代读，引擎 watch 列表未扩）。
- 提交后跑 **BelowNormal 全量回归背书**（绝不全量高优），三件套核完再报，等装载令。
  队列不变：#399 ＞ #400/#397 ＞ #396 ＞ #407 ＞ #405 本体/#406 ＞ #398 ＞ 其余；w32tm 提权仍待运营者。

### 21.8 背书结果（17:09 收工）

`docs/ops/_regression_20261126_165601.txt`＝**7605 passed／0 failed／69 warnings／758.91 s**，
`.err` 0 字节；marker 16:56:02／commit **`b3e8f39`**；`py_mutation_guard check --marker` **CLEAN rc=0**；
独立反查 1177 个跟踪 `.py` 晚于 STAMP **0 个**；`git diff b3e8f39..HEAD` 空（HEAD 即被测件）。
唯一 state-guard 警告是 `clock_skew_status.json<-polluted_not_restored`——实盘引擎每 600 s 自己写该文件，
属守卫对「实盘在写」的既定告警（与 #398 同族），非回归红。⇒ 本批（#409-a/b＋#410＋#411＋#412）
**代码与背书齐备，待装载令**；盘上仍 `3a2d372`（pid 90360）。

### 21.9 装载（17:35，运营者令「装载」）

分批链一次成功：`backup_state.py --label pre_restart_r91` **VERIFY OK**（`backup/pre_restart_r91_20261126_173457`，
trading.db 92,626,944 B 逐表行数＋integrity=ok，orders.db 13,494 行）→ `stack_pids_to_kill()` 4 pid
逐个核命令行（main ×2 含被 `app.lock` 挡住的第二实例、watchdog、dashboard）→ `stop.py`
「停栈前在途单普查：**0 笔（干净）**」、锁清理、8080 释放 → `rotate_contaminated_ledgers.py`
rotated=2 → `start.py` **13 s**，引擎 `pid=85600`、dashboard 75004。

boot 核对：`data/boot_fingerprint.json` = `commit=eac03c2 role=engine pid=85600 tree_clean=True
dirty_count=0`；`startup_status` phase=running（main_ready／dashboard_ready，elapsed 12 s）；
heartbeat age 4–5 s；`trading gate OPENED 17:35:41`；`Spot Grid state restored: grids=5, positions=1`；
L0 `enabled=false`（08:40:39 dashboard_web 的 proof_verified 解除跨重启保持，boot 未重申）、
`is_paused=false`；boot 窗无 Traceback（仅两条 CRITICAL 字样＝告警桥安装 INFO）。
**观察项**：①首个 spot_grid 买单在今日帽口径（4.61 < 5.00）下应落
`execution_gate／strategy_cap_below_min_notional` 漏斗行且**不写 INIT**；②首个币种级
breakout/reversal 应首现 `[SPOT_GRID_REGIME_BLOCK]`（#410 孪生）；③任何 masker 日志的
输出量必须 ≤ 输入量（#411）。

## 二十二、第 92 轮：「自动运维深化」——#400 持仓 REST 移出事件循环＋#397 巡检关闸不得洗白启动硬锁（18:2x–19:0x 交付；**21:18 已装载**，见 22.8）

### 22.1 本轮范围（队列 ②）

上一轮装载后的观察窗先验（见 22.6），随后执行队列 ②：#400（同步 REST 走 executor）＋
#397（两类关闸分开归因）。两件都在「系统稳定性」优先级内、方向均为**收紧**，无阈值改动。

### 22.2 #400：每开仓信号 2 次同步 REST 跑在事件循环上

根因（逐点核过）：`core/risk_gate.py:2005-2035` 的 `get_active_position_count` 本有
「L1 缓存优先」分支，但全仓没有任何 `get_cached_positions` 定义 ⇒ 该分支是**死代码**，
每次都是 `get_positions_checked()` 同步 REST。两个热调用点都在事件循环线程上：
`_process_signal` 的容量预检（`services/signal_processor.py:959` 一带）与 `_run_rule_gate`
的持仓数注入（`:578-586`）。栈 dump 佐证：`loop_lag_monitor._report_stall` 抓到的
MainThread 反复停在 `core/okx_client.py:_make_request → urllib3 → socket.readinto`，
外层帧 `get_active_position_count`（26）／`get_positions`（17）／`_get_effective_capital`（16）。

修法（语义不变，只挪线程）：
- `_process_signal` 在容量预检处 `await asyncio.to_thread(self._risk_gate.get_active_position_count)`
  取一次，`position_count` 向后传给规则门复用；开仓每信号 **2→1 次**，平仓 **1→1 次**
  （平仓无容量预检，规则门存在且 `_risk_gate` 存在时在 loop 外补取一次——与原触发条件一致）。
- `_run_rule_gate` 删除 REST 调用，只消费注入值：`position_count is None` 时不注入
  `current_position_count`＝原「取数失败不注入」的 fail-open 语义；开仓取数失败仍走
  原有 `position_capacity_unknown` fail-closed 拒绝，未动。
- `kernel/loop_lag_monitor.py`：`MAX_FRAMES_PER_THREAD` 15→30（15 帧在 urllib3/ssl 内截断，
  外层协程帧取不到＝今天定位 #400 的实际障碍）。

**未动**：`get_active_position_count` 的缓存死分支本身（修它会改变风控读数的刷新语义，
资金面，另登记）、巡检节拍、任何超时。

### 22.3 #397：巡检关闸能把启动硬锁「洗白」成可重开原因

根因：`TradingGate.close(reason)` 无条件覆盖 `_reason`。启动同步因 `not_synced`／
`db_integrity_failed`／`order_api_failed` 关闸（硬锁，只有对应链路自己能解）后，
巡检任何一次 `patrol_api_failed` 都把原因覆写成可重开原因 ⇒ 两次干净巡检（`_reopen_successes=2`）
即重开一个**启动同步从未成功**的闸门。这是 fail-open 的洗白路径，不是理论风险：
巡检拉取超时今日仍在高频发生（22.6）。

修法：
- `execution/order_selfheal.py` 新增封闭词表 `GATE_HARD_LOCK_REASONS`
  （`not_synced`／`db_integrity_failed`／`order_api_failed`），与既有 `GATE_REOPEN_REASONS`
  同处一源。
- `TradingGate.close(reason, *, by_patrol=False)`：`by_patrol=True` 且当前是硬锁且新原因不是硬锁
  ⇒ 抑制并留 INFO（硬锁保持）；`reason_class()` 归因进 `get_state()`（hard／patrol／unknown）。
- 只给**四个巡检关闸点**打 `by_patrol=True`（`run_loop` 异常、`_patrol_once` 拉取失败、
  db 超时、`apply_patrol_gate` 的 mismatch）。启动同步自己的关闸（含初始 `not_synced` 之后的
  `dirty_orders`）**不受限**——首版曾做成「任何非硬锁原因都不得覆盖硬锁」，会把启动同步的
  `dirty_orders` 关闸也拦掉、永久打断 #38/#395 自愈链，被 r92 用例判红后改为显式归因。
- `_reopen_successes=2` **一字未动**（收紧重开条件＝另一件事，须签字）。

### 22.4 红证与关联批

- 改前红证：worktree `../_r92red`（HEAD `62e1e02`）跑 `tests/unit/test_r92_gate_attribution_400.py`
  **9F**（AST 两条用例因 `inspect.getsource` 缩进先红一次，加 `textwrap.dedent` 后为真实断言失败）。
- 改后：本文件 10 passed；`test_order_patrol_recovery + test_loop_lag_monitor + test_patrol_timeout_scope`
  = 38 passed；`test_rule_gate_liveness + test_rule_gate_margin_after + test_r85_margin_floor_account_relative_378
  + test_238_log_rotation_zip` = 36 passed；signal_processor 关联批 20 文件 = 325 passed。
- 门禁：`complexity_freeze --update` 显式接受（[A] +37 行全在四处生产改动；新基线 516 文件／256,405 行）；
  `architecture_metrics` PASS 21 包／环 1；`dependency_guard` PASS 反向边 0。

### 22.5 背书：一个测试基建假红，定因后第二场转绿

- 第一场（18:21，`docs/ops/_regression_20261126_182129.txt`）：**1 failed／7614 passed／798.98 s**。
  唯一失败 `test_r47_db_gate_211.py::test_c6_test_named_db_is_redirected`＝
  `CREATE TABLE probe` 撞表。定因：该用例把 `data/*test*.db` 经 #211 门禁重定向到
  `%TEMP%/okq_test_dbs_<pid>/`，目录**从不清理**，而 Windows 会复用 pid——本场进程 pid=71532
  正是 **14:26 场**（r90 背书）的 pid，撞上那场留下的探测库。与 r92 生产改动无关（该文件 11-20 起未动、
  单跑 6 passed）。确定性复现：同 pid harness 先造残留 ⇒ 旧版 1F（即回归所见）、新版 1P。
  修：该用例连接前清自己的探测库（测试自有产物，不动 conftest）。失败场三件原件原样入库
  （`b0dd4ac`），不冒充背书。
- 第二场（18:37，终树 `b0dd4ac`）：`docs/ops/_regression_20261126_183753.txt`＝
  **7615 passed／0 failed／70 warnings／757.47 s**，`.err` 0 字节，marker 18:37:53／commit `b0dd4ac`。
  三件套：`py_mutation_guard check --marker` **CLEAN rc=0**（`-X utf8`、不接管道）；
  独立反查 1178 个跟踪 `.py` 晚于 STAMP **0 个**；`git diff b0dd4ac..HEAD` 空。
  ⇒ 被测树与 `b0dd4ac` 逐字节相同，**代码与背书齐备，待装载令**。

### 22.6 观察窗（`eac03c2`，17:35:27 boot，本轮全程只读）

- **#394 实盘样本首获**：18:15:43 `patrol_api_failed` 关闸，7 s 后 18:15:50 一笔
  `scalping long SUI-USDT-SWAP` 被拒——`[FUNNEL] gate=execution_gate
  reason=execution_unavailable:trading_gate_closed:patrol_api_failed`，`order_attempts` 同刻同码
  （修复前会误记为 `pnl_projection`）。r89 起挂的判据闭合。
- **#397 照旧复现**：`patrol_api_failed` 关闸 3 次（17:45:16／17:48:01／18:15:43）；
  `fetch_open_orders` 慢日志 374 条——r92 未装载，即应如此。
- **#400 照旧**：`Event loop blocked` 20 次／47 min。
- 漏斗 76 条：32 `capital_focus_symbol_not_focused`＋22 `regime_gate/reversal`
  ＋11 `capital_focus_strategy_not_focused`＋10 `decision_validation_invalid`＋1 `execution_gate`。
- 观察项①②③（r91 装载）：首个现货买单落 `strategy_cap_below_min_notional`、
  首个币种级 breakout/reversal 首现 `[SPOT_GRID_REGIME_BLOCK]`、masker 输出量 ≤ 输入量——
  **仍无样本（各 0 条）**，判据继续前瞻。

### 22.7 边界与下一步

- **未装载**：盘上引擎仍 `eac03c2`（pid 85600，boot 17:35:27），装载要运营者下令。
- **未动**：任何阈值／护栏／重开次数／下单路径；`get_active_position_count` 的缓存死分支、
  #405 本体、#396 阈值、#399 三个签字点均原样。
- 队列不变：#399（三签字点）＞ #396 ＞ #407 ＞ #405 本体/#406 ＞ #398 ＞ 其余；
  w32tm 提权仍待运营者。新增登记：**#413**＝本次测试基建假红（`test_c6` 探测库跨会话
  pid 复用撞表，已修）；**#414**＝`get_active_position_count` 的 L1 缓存死分支（未修）。

### 22.8 装载记录（21:18–21:19，`a71491a` 上线）

- 备份 `backups/trading_20261126_211814.db`（`backup_state.py` VERIFY OK）＋
  `data/backups/order_store_20261126_211859.db`；`stop.py` 停栈前在途普查 **0 笔**；
  `rotate_contaminated_ledgers.py` rotated=2；`start.py` 13 s。
- boot 指纹 `data/boot_fingerprint.json`：commit **`a71491a`**、pid **84908**、21:18:14、
  `tree_clean=true dirty_count=0` ⇒ 运行树与背书树（`a71491a`）逐字节相同。
- 21:19:03 `trading gate OPENED`；21:19:03 `Spot Grid state restored: grids=5, positions=1`；
  L0 `kill_switch_state.json` `enabled=false`（`reason=dashboard_web`、`is_paused=false`）保持解除。
- boot 窗异常（启动突刺，随后未复现）：21:18:51 `SYSTEM_API_LATENCY_CRITICAL`（avg 12,748 ms）、
  21:18:53 `core.position_manager._check_account_risk` TimeoutError；`Traceback` 0。
- 已知桩进程（#184）：`startup_status.json` 记 stub pid 85304，实引擎 84908 写心跳。

### 22.9 观察窗（装载后至 21:30，新码行为）

- gate：**零关闸**（0 `CLOSED`、0 抑制行）⇒ r92 的 `(patrol)` 后缀与「巡检不得洗白硬锁」
  路径暂无实盘样本，判据继续前瞻（下一次 `patrol_api_failed` 关闸即可验）。
- **#400 目标路径消失**：post-boot 7 份 MainThread dump 内 `get_active_position_count` **0 次**；
  残余 `Event loop blocked` 23 次／50.6 s（boot 重建为主，21:24 后仅 1 次），归因见 22.10。
- `fetch_open_orders` n=91：p50 1.81／p90 **5.58**／max 9.30 s（vs 节拍 4.0 s）＝#397 根因照旧
  （r92 只防洗白，不改超时）。
- 漏斗 19 条＝13 `capital_focus_strategy_not_focused`＋6 `capital_focus_symbol_not_focused`；
  `Rejected micro-trade` 0；`orders.db` 装载后 **0 笔**；`Traceback` 0。
- 观察项①②③（r91）仍 0 样本（`strategy_cap_below_min_notional` 0、`[SPOT_GRID_REGIME_BLOCK]` 0、
  masker 0）；#394 样本待下一次关闸。

### 22.10 新登记 #415：网格自身同步 REST 仍在主线程（#140 家族）

- 21:20:44／21:23:11：`_dynamic_adjust_loop → _check_volatility_adjust → _contract_grid →
  _rebuild_stale_grid → _config_init.py:254/259 _get_symbol_net_position → okx_client.get_positions
  → _make_request → urllib3/ssl.read`。
- 21:21:34／21:29:34：`_tick_one → _process_tick → _process_tick_legacy → _trigger_grid_order →
  _config_init.py:191 _get_existing_symbol_margin → get_positions → …`。
- 21:24:21：AGI `run_cycle → _persist_state → atomic_write_json`（短 I/O，非 REST）。
- 定性：**#140 家族**、网格自身调用，不是 #400 回归（该路径 dump 内已 0 次）。修法候选＝同形
  `asyncio.to_thread`（解阻方向，须改前红证＋签字）。

## 二十三、第 93 轮：#396 信号阶段最小名义额预检（21:3x–21:5x，运行件仍 `a71491a`，**未装载**）

### 23.1 根因（「为什么拒单都死在执行层」）

- 执行器判据（`execution/order_executor/_executor.py:599-625`）：`notional = quantity * price`，
  `min_notional = await asyncio.to_thread(self._get_min_notional, symbol, price, strategy_name)`，
  `notional < min_notional` ⇒ `_reject_attempt(order_data, "min_notional", "micro_trade", …)`。
- 尺子本体（`_dependency_setup.py:199-236`）：
  `max(min(手续费*3/目标利润率≈3.0, totalEq*0.25≈7.35), 5.0)`（`except` 同返 5.0）。
- 实盘单笔规模 1.5–2.6（#409 实参 0.82–2.6）**恒低于 5.0 硬下限** ⇒ 每条注定被拒，却先写
  INIT、占订单槽、落 rejected 行（今日 `order_attempts` **45 条** `min_notional/micro_trade`；
  日志 33 条 `Rejected micro-trade`）。#395 的「烧订单槽」窗即由此而来
  （80 笔中位 9.0 s／p90 21.2 s ≈5.96 %）。

### 23.2 修法（只收紧；阈值一字未动）

- `services/signal_sizing_gate.enforce_strategy_cap` 扩展为「统一仓位＋策略帽＋**信号阶段
  最小名义额预检**」：开仓信号在写 INIT 之前按 `executor._get_min_notional`（**同一把尺**，
  `asyncio.to_thread`）比对 `quantity * price`（与执行器同式、同输入、未取整数量）；
  低于下限 ⇒ `reject(layer="execution_gate", reason_code="below_min_notional_at_signal")`
  ⇒ `[FUNNEL] reject … gate=execution_gate reason=below_min_notional_at_signal`。
- 平仓信号不查尺（与执行器 `is_close_signal` 分支一致）；尺子不可得＝fail-open 保持原行为
  （执行器仍兜底）；#409 帽码 `strategy_cap_below_min_notional` 先判，两码互不吞并。
- **不可能误杀**：执行器在失败侧用的是同式同输入，预检只在同一判据为真时拒绝。

### 23.3 红证与测试

- worktree `../_r396red`（HEAD `a71491a`）：新用例 **6F／6P**——6 条红＝「低于下限拒绝」
  「平仓豁免且不查尺」「帽 ≥ 下限但数量不足落 #396 码」「尺子走 to_thread」「apply 透传
  close 标志」「死信＋漏斗码落点」；6 条绿全是「不得改变今天行为」锚点（恰等下限放行、
  高于下限不动、尺子失败 fail-open、无效价量、帽码、执行器同式门禁）。
- 本树：新用例 12 passed；`test_r91_spot_grid_signal_cap_409` 邻接批 37 全绿。

### 23.4 门禁与背书

- 复杂度 `--update` 显式接受（+18 行；516 文件／256,405→**256,423** 行；
  `_process_signal` 457→458 为注释行）；架构环 1、依赖 0。
- `docs/ops/_regression_20261126_213041.txt`＝**7627 passed／0 failed／75 warnings／870.71 s**
  （marker 21:30:41／commit **`f100be7`**）；guard **CLEAN rc=0**（`-X utf8`、不接管道）；
  1179 个跟踪 `.py` 晚于 STAMP **0 个**；`git diff f100be7..HEAD` 空。
- 唯一告警 `clock_skew_status.json<-polluted_not_restored`＝#398 同族短会话误报
  （引擎 21:39:24 自写 `skew_ms=12735`，内容正常），非缺陷、不夹带修。

### 23.5 边界与下一步

- **未装载**：盘上引擎仍 `a71491a`（pid 84908），装载要运营者令。
- 未动：5.0 硬下限、`totalEq*0.25`、任何阈值/护栏、下单路径；#399 三个签字点原样。
- 队列：#399（三签字点）＞ #407 ＞ #405 本体/#406 ＞ **#415（新）** ＞ #398 ＞
  #387/#384/#340/#381/#383 ＞ 旧队列。
- **提权（w32tm）仍卡运营者**：本会话非管理员（`net session` rc=2），`w32tm /config` 返
  0x80070005、`net start W32Time` 报系统错误 5，UAC 弹窗被取消。需在管理员终端执行
  `w32tm /config /manualpeerlist:"ntp.aliyun.com,0x1 pool.ntp.org,0x1" /syncfromflags:manual /update`
  → `net start W32Time` → `w32tm /resync /force`，随后 `refresh_measured_skew(proxy="http://127.0.0.1:7897")`
  （盘上 skew 仍 ≈12.6–12.7 s，[#392] 的符号尺已把影响挡在日志可见面）。

## 二十四、第 94 轮：#407 交付 ＋ r93/r94 同批装载（运营者令「装载」，注资后首跑）

### 24.1 #407 交付：决策校验拒绝词带码（纯读侧，阈值零改动）

- 根因复述（§18.4）：漏斗只记桶名 `decision_validation_invalid`（累计 **1,153** 条，今日 WARNING 254 条
  全为 `['NOTIONAL_TOO_SMALL']`），真码只在同刻 WARNING ⇒ 看板说「决策无效」，实况「钱太小」。
- 改动（`services/signal_processor.py`）：新增 `_decision_validation_reason()`（码按首见去重、小写，
  无码回退 `decision_validation_invalid`）与 `_reject_invalid_decision()` 统一出口
  （警告行原样保留 `[e.code for e in validation_errors]`；DECISION_REJECTED 事件／死信／漏斗同一字符串）；
  `_process_signal` 的 invalid 分支收敛到该出口（净缩 2 行）。
- **改前红证**：worktree `_r407red`（HEAD `df25f99`）跑新签字件
  `tests/unit/test_r407_decision_validation_codes.py` ＝ **8 failed／2 passed**，
  过的 2 条是锚（旧桶名与带码串都仍归 `decision_validation` 层）；生产树全程未动。
- 邻近批 **88 passed**（含 r93 的 23 条与拒单溯源全套）。
- 门禁：复杂度冻结 +25 LOC（256,423→256,448，`signal_processor.py` 2,262→2,287）已**显式** `--update`
  接受并复验 PASS；架构指标 PASS（21 包／环=1＝基线）；导入检查通过。
- 提交 `e0d4276` → 背书 `docs/ops/_regression_20261126_221751.txt`＝**7637 passed／0 failed／
  74 warnings／905.38 s**（BelowNormal），`.err` 0 字节；三件套：`py_mutation_guard check --marker`
  **CLEAN rc=0**（STAMP 22:17:51／commit `e0d4276`／file_count 1181，`-X utf8` 不接管道）＋
  独立反查 **1,180 个跟踪 `.py` 晚于 STAMP＝0** ＋ `git diff e0d4276..HEAD` 空。
- 停栈被本会话权限分类器连拦两次（"Stage 2 classifier error"）后由运营者放开重跑通过。

### 24.2 装载链（r93 `f100be7` ＋ r94 `e0d4276` 同批，一次 boot）

| 步骤 | 实况 |
|---|---|
| 备份 | `backup/pre_restart_r94_20261126_222612` **VERIFY OK**：trading.db 91,914,240 B integrity=ok、orders.db 10,846,208 B ok、JSON 49 份 |
| 停栈 | 23:47:53，`[0/4]` 在途单普查 **0 笔（干净）**，`stop_inflight.json` inflight=0／residue=0／`expected_selfheal_s=608.0`，6 进程优雅退出，`app.lock`/heartbeat/startup_status 清理，8080 释放 |
| rotate | `rotated=2 skipped=0` → `data/archive/ledger_pre_rotate_20261126_234814`（清掉 905 s 回归留下的测试写） |
| start | 23:48:27，**`Git 提交: 90752d4`**，总耗时 12 s；watchdog 91104／dashboard 92548／引擎 boot 指纹 pid **55404**（start.py 回显 54056＝#184 桩 PID 家族，取指纹为准） |
| 装载证明 | `data/boot_fingerprint.json`＝`commit=90752d4 pid=55404 tree_clean=True dirty_count=0 stop_inflight_count=None`（None＝干净停栈读侧必须沉默，test_09 语义） |
| 交易面 | gate 23:48:42 **OPENED**；KillSwitch 仍 `enabled=false reason=dashboard_web`（未由本次装载改动）；Spot Grid 恢复 `grids=5, positions=1` |

### 24.3 观察窗（23:48:27–23:56，注资改判）

- **注资落地**：`core.equity_monitor` NEW PEAK EQUITY **178.84 → 178.86**（此前 equity 29.45）；
  `_get_min_notional` 的 `totalEq*0.25≈44.7` 帽不再紧，**5.0 硬下限未动**；
  `high_value_equity_threshold=2000` 仍未达 ⇒ BTC/ETH 的 `high_value_symbol_low_equity` 按设计继续挡。
- **#396 无样本，且「NOTIONAL_TOO_SMALL 风暴停」不能记在它头上**：boot 后
  `below_min_notional_at_signal` 0 条、`Rejected micro-trade` 0 条；`_risk_monitor.py:199`
  仍打 5 条 DEBUG `below_min_notional: 0.0000 < 5.00`，但这些信号的**策略自身数量名义 ≥5.0**，
  通过预检后死于 `capital_allocation/capital_focus_*`（6＋1 条）。⇒ 254 条/日的停止由注资解释，
  判据要等「小名义开仓」真出现才能验。
- **#407 无样本**：boot 后 `Decision validation failed` 0 条（同上，注资把量做大了）。
- **#394／#397 复现**：23:51:39 `CLOSED: patrol_api_failed (patrol)`→23:51:57 OPENED（17.5 s），
  同窗 `order_attempts` 落 `execution_gate/execution_unavailable:trading_gate_closed:patrol_api_failed` 1 条。
- **零 INIT／零委托**：boot 后 `orders` 0 笔；`order_attempts`＝regime 8＋`capital_focus_symbol_not_focused` 6
  ＋trend_bearish 2＋`capital_focus_strategy_not_focused` 1＋execution_gate 1。
- 停滞：boot 后 24 份 dump，`blocked_total` 49.8→53.9 s（约 8 min）；MainThread 命中计数
  `get_active_position_count` **0**（#400 那处确已下线）／`get_positions` 7／`_get_effective_capital` 6
  ＋`get_account_info` 6／`_get_symbol_net_position` 2（**#415 复现**）／`_make_request` 21／
  `get_trade_stats` 6；热点叶 `_make_request` 8、`_calculate_max_drawdown` 6、`_ssl_wrap_socket_impl` 5。

### 24.4 新登记 #416／#417／#418（同族＝REST 与重算留在主线程，纯收紧方向）

- **#416**：AGI 感知链 `quant_agi_orchestrator._agi_orchestrator_loop → _perceive → analyze →
  analysis/contribution_analyzer.py:879 _get_unrealized_pnl_by_strategy → okx_client.get_positions →
  _make_request`＝**7/24** dump。⇒ **#400 只收了 `get_active_position_count` 那一处**，
  `get_positions` 的另一消费方仍在主线程同步 REST（r92 报「该路径 dump 内 0 次」只对该函数成立，
  不得读成「`get_positions` 已全下线」）。
- **#417**：策略信号链 `_monitor_loop → _check_signals → strategies/_trend_base.py:229 _calculate_quantity
  → _get_effective_capital → okx_client.get_account_info → _make_request`＝**6/24** dump
  （#140/#64 家族未覆盖站点）。
- **#418**：分析链 `orchestration/scheduler/_analysis.py:227 _optimization_loop → analyze_all_strategies
  → get_trade_stats / _calculate_max_drawdown / _extract_success_patterns / _analyze_overview`
  ＝**6/24** dump，热点叶即 `_calculate_max_drawdown`（重计算而非 REST，属 #60 家族残留）。
- 三者修法同一：走既有 executor／`asyncio.to_thread`（#400 方案），纯收紧、不动阈值。

### 24.5 边界与下一步

- 装载未触碰：KillSwitch、任何阈值/护栏、下单路径、`config.yaml`、`.env`；#399 三个签字点原样未动。
- 队列：**#399（§17.5 三签字，未给）** ＞ **#416／#417／#418（新，同族下线）** ＞ ⑦#405 本体／#406
  ＞ #415（并入同族批）＞ #398 ＞ #387/#384/#340/#381/#383 ＞ 旧队列。
- 待样本：#396 的 `below_min_notional_at_signal`、#407 的 `decision_validation:<code>`、
  r91 观察项 ②（`[SPOT_GRID_REGIME_BLOCK]` 首个 live reversal）与 ③（masker 量只向下）。
- **注资后的新风险面须另开一轮**：equity 178.86 使此前「规模太小被挡」的路径重新可达
  （底仓/网格层名义上移），`high_value_equity_threshold`、`position_boost=2.0`（#250）
  与 L0 自武装判据都需在新分母下重测；提权（w32tm）仍未做，盘上 skew 读数继续靠符号尺补偿。


## 二十五、第 94 轮续观（跨零点 23:48:27→00:02:10，同一 boot，只读取证）

### 25.1 闸与节拍

- 装载后 14 分钟内 gate 两次巡检关闸：23:51:39.917 `patrol_api_failed **(patrol)**` → 23:51:57.394 OPENED（16.2 s）；
  23:59:56.085 同因 → **00:00:12.046** OPENED（15.2 s，跨零点一次）。当前 **OPENED**。
  两次的 `reason_class()` 后缀 `(patrol)` 均在，且两次都在 `order_attempts` 落
  `layer=execution_gate`＋`reason_code=execution_unavailable:trading_gate_closed:patrol_api_failed`
  （**#394 取得第 2、3 个样本**，与 #397 超时根因同窗复现）。
- `Event loop blocked` 累计 **27 次／60.2 s**（末次 00:00:32，lag 2.17 s），全部落在 boot 重建＋#416/#417/#418 站点，
  无新增站点。

### 25.2 新件仍零样本（不记成生效）

- **#396**：`below_min_notional_at_signal` **0 条**；`Rejected micro-trade` **0 条**；`orders` 装载后 0 笔
  （今日 11-27 亦 0 笔）。⇒ 上节「注资解释」结论不变。
- **#407**：post-boot `Decision validation failed` **0 条**、`decision_validation*` 漏斗 **0 条**
  （改前桶名累计行只到 23:41:53，即 boot 前）⇒ 词表已上线但无流量可验。
- 漏斗 post-boot 拒 25 条：`capital_focus_symbol_not_focused` 17／`capital_focus_strategy_not_focused` 6／
  `execution_gate` 2（即上面两次关闸）；`[FUNNEL] pass` **0** 条。equity 178.94／peak 178.96。

### 25.3 新登记 #419：统一算仓把「名义 0」报成「低于最小名义额」

- 现场：post-boot **26 条** DEBUG `Unified sizing rejected for {ETH,SUI,XRP,ARB}-USDT-SWAP: below_min_notional: **0.0000 < 5.00**`
  （`orchestration/scheduler/_risk_monitor.py:199` 只是转印），写点＝
  `core/adaptive_position_sizer.py:374-379`：`notional = min(notional_raw, max_notional)` 先算、
  `quantity = notional / price` 再舍入，最后才和 `self._min_notional_usd` 比。
- 全天基线（11-26）：`Unified sizing rejected` **1,925** 条／`Unified sizing OK` **63** 条 ⇒ **96.8 % 的调用死在这一步**，
  且 post-boot 26/26 全为 `0.0000`——**不是「单太小」而是风险法算出的名义为 0**（`risk_amount`／`stop_distance`／
  `risk_fraction` 上游归零），文案与 #396、执行器 `_validate_quantity_and_notional` 三处同名不同义。
- 为什么现在登记不现在修：①**与 #396 严格区分**，防止后续把 `0.0000 < 5.00` 读成 #396 生效；
  ②修它要动 `core/adaptive_position_sizer.py` 的判定顺序或文案＝资金面＋词表面，须红证＋签字；
  ③按队列，#416/#417/#418 同族下线优先。
- 修法候选（待签）：把「名义为 0」与「名义>0 但低于下限」拆成两个码（`zero_notional_from_risk_sizing` vs
  `below_min_notional`），只改分类与文案、阈值 `_min_notional_usd` 与判据不动。


## 二十六、00:05–00:10 **运行制度变化**：注资后引擎开始真实出单（跨零点续观，只读）

### 26.1 事实（`logs/trading_2026-11-27.log` ＋ 只读探针 #201 两次）

- **00:04:29→00:05:12 第一笔真实开仓**：scalping `evt-mwxqtdm6-00037` SUI-USDT-SWAP buy 27 limit，
  提交价 0.6642，成交 0.6641（`ordId=4134130615359090689`，margin 3.59，fee 0.00896），
  `Position opened: long SUI-USDT-SWAP @ 0.6641 qty 27.0000 strategy=scalping`。
- **保护单确实落到交易所**（与 #399 的现货侧不同，本笔是 SWAP）：分段 TP 0.6843(40 %)/0.6977(50 %)/0.7145(10 %)
  ＋SL 0.6616（`algoId=4134131544749748225`，00:05:35 `confirmed live after 2s`）。
- **00:06:31→00:06:42 全仓市价平**：`signal_type=dynamic_tp1_breakeven_stop` sell 27 reduceOnly
  → filled 0.6639，`trade_records` 落 `pnl=-0.0054 fees=0.008962 slippage_cost=0.0108`，`exit_reason=dynamic_tp1_breakeven_stop`。
- 第二笔 XRP-USDT-SWAP long 4 @0.949（00:08:28 开）→ 00:09:42 同因平 `pnl=-0.0008 fees=0.0019`。
- **只读探针（00:08:37／00:10:0x）**：00:08:37 交易所 1 仓（XRP long）＋1 张自有 live 限价＋**2 张自有条件单**
  （`takeprofitXRP…`/`stoplossXRP…`，本地 `active_orders=2` 同步）；00:10:0x **0 仓／0 条件单／2 张自有 live 限价**
  （SUI buy 29 与 22，`okxqt` 前缀）⇒ **平仓后条件单确被撤销，无孤儿保护单、无幽灵登记**。
- 归属核对：**外部有标识 0／空前缀无标识 0** ⇒ 未触碰任何非本引擎委托（`okxqt` 自律仍成立）。
- 闸与 KillSwitch：00:05:22 `CLOSED: patrol_mismatch **(patrol)**`、00:05:51 `patrol_api_failed (patrol)`、
  00:06:59 OPENED；L0 仍 `enabled=false reason=dashboard_web`（**未由本会话触碰**）；equity 178.94→178.88。

### 26.2 新登记 #420／#421／#422／#423（均**未修**，方向＝取证已完成）

- **#420 网格底层价落在交易所价格带之外**：`okxqtgridARBSWA…grid` sell sz=8.7／5.6 `px="0.11"`
  → `sCode=51006 Order price is not within the price limit (max buy 0.11397, **min sell 0.11058**)`（00:05:28 与 00:06:08 两次）。
  同刻 `_grid_lifecycle:_contract_grid:413` 报 ARB 区间 `[0.1104, 0.1145]` ⇒ **网格下边界价＝带内不可卖价**，
  该层注定被拒；与 tick／价格带（`tickSz` 驱动的 band）不同源。影响＝拒单噪声＋该层永不成交流水，
  未损资金（限价未成交即拒）。修法候选＝建格前用价格带裁边界（须红证＋签字，动网格构造）。
- **#421 分段 TP 与动态保本停赛跑**：00:06:27/31 生成 `tp_tp1`(16.2) 与 `tp_tp2`(10.8) 市价 reduceOnly，
  00:06:33 `dynamic_tp1_breakeven_stop` 市价 27 先全平 → 两张 TP 于 00:06:37 吃
  `sCode=51169 you don't have any positions in this direction … to reduce or close`（`status=rejected`）。
  reduceOnly 决定了它**不可能**开新仓＝资金面安全，但同一触发条件被两套出口重复申报＝出口归属不清。
- **#422 每笔下单的锁资金静默失效**：`execution/order_executor/_executor.py:1091`（及
  `_capital_checks.py:57` 的解锁）调 `self._capital_manager.lock_funds(...)`，但注入的类
  `core/capital_manager.py:1653 CapitalManager` **没有 `lock_funds`/`unlock_funds`**
  （它们属于 `:80 CapitalPoolController:299/314`）⇒ 每次必抛 `AttributeError`，
  被 `except Exception` 降级成一行 DEBUG：`lock_funds error for 4134130615359090689: 'CapitalManager' object has no attribute 'lock_funds'`
  （00:05:08 与 00:06:35 两笔均现）。⇒ `_order_locked_amounts` **恒空**＝执行器内的"在途占用"账从不记，
  解锁路径同死。属资金面，修它＝接线或补方法，须红证＋签字。
- **#423 开仓→保护单落交易所 22.5 s 窗口；整笔 `execute_order` 43.2 s 触发 `patrol_mismatch`**：
  成交 00:05:12.578 → SL 落交易所 00:05:35.101＝**22.5 s 裸仓**；`EVENT_END … completed in 43224ms`
  ⇒ 巡检 `resolve_missing timed out … after 10.0s`（`_patrol_once:1145`）→ `apply_patrol_gate:114` → 关闸 16 s。
  即"下单链路太长"现在会**自己制造关闸**（#397 超时家族的下游新表现，装载前不会发生：那时根本没有真实出单）。

### 26.3 口径与下一步

- 本节结论**只在"注资后"成立**：equity 178.88 使 `totalEq*0.25≈44.7` 与 5.0 硬下限同时不再紧，
  被挡了三天的 scalping 通道一次性打开（00:04–00:09 内 4 笔进入下单链路、2 笔成交并平）。
- 两笔平仓都是 `dynamic_tp1_breakeven_stop`＝保本停，净额 -0.0062＋手续费 -0.0109 ≈ **-0.017 USDT**；
  这是**制度变化的第一手证据**，不是收益结论（样本 2 笔）。
- 队列更新：**#420/#421/#422/#423（新，注资后才暴露）** 与 #416/#417/#418 同批考虑；
  #399 三签字仍未给；#419 保持登记。观察项改为「**真实出单期的保护链**」：
  裸仓时长（#423）、条件单撤销是否始终跟上（今晚 2/2 跟上）、`lock_funds` 恒空是否造成重复占用（#422）。

## 二十七、第 95 轮：「授权自主签字」后首件——#422 资金锁定接线交付（00:2x–00:5x，运行件仍 `90752d4`，**未装载**）

### 27.1 授权语义与自我边界

运营者令「**授权自主签字**」＝把原先须逐次请示的**资金面签字**（#405 本体/#406/#410/#420/#421/#422/#423
与 §17.5 三签字）交给我判。三条边界我没有顺手扩：
① **装载/重启仍须运营者令**（红线「实盘重启与安全削弱类改动仍须确认」）；② 签字只放宽**我这边是否动手**，
不放宽**护栏数值**（5.0 最小名义、`totalEq*0.25`、新鲜度 10/5/3 s、巡检 2 次重开阈值一字未动）；
③ KillSwitch 仍不得由我解除（盘上 `enabled=false reason=dashboard_web` 是运营者此前动作，本轮零触碰）。

### 27.2 #422 根因（已核实，非推断）

`execution/order_executor/_executor.py:1091` 调 `self._capital_manager.lock_funds(...)`，
`_capital_checks.py:57` 调 `unlock_funds`，`_order_tracking.py:275` 调 `convert_locked_to_used`，
而注入对象 `core/capital_manager.py:1653 CapitalManager` **四个方法一个都没有**
（实测 `[n for n in ("lock_funds","reconcile_locked_capital") if hasattr(CapitalManager,n)] == []`）——
它们属于 `CapitalManager.capital_pool`（`CapitalPoolController`，`:299/:314/:328/:619`）。
于是每笔锁资金必抛 `AttributeError` → 被 `except` 吞成一行 DEBUG → `_order_locked_amounts` 恒空 →
`reconcile_locked_capital()` 首行 `if ... or not self._order_locked_amounts: return {}` 恒早退。
**整套 P0-2 锁定资金机制（含其交易所对账）从写下那天起就未在实盘运行过**，且第 96 行的
`self._capital_manager.reconcile_locked_capital(...)` 同样接错对象（真到那步也是 AttributeError）。

### 27.3 修法（提交 `9a653f3`）

新增 `execution/order_executor/_capital_lock.py`（`CapitalLockMixin`，198 行）：

- `_capital_lock_api()` / `_capital_reconcile_api()`：先看 manager，再退到 `capital_pool`，两边都不满足才判失败；
- `_record_order_lock()`：**账本必记**——订单此刻已在交易所挂着是既成事实，池侧拒锁（`available < amount`）
  或解析失败都不能让账本失明；是否真加锁记进 `pool_locked`，`_unlock_order_locked_funds` /
  `_settle_order_lock_on_fill` 只在 `pool_locked=True` 时动池，保证加/解锁严格对称、池侧 `locked_amount` 永不转负；
- 接线失败从 DEBUG 抬到 `[CAPITAL_LOCK_WIRING]` **节流 WARNING**（300 s）——静默是 #422 能活这么久唯一的养分；
- `reconcile_locked_capital()` 触发条件改为「账本非空 **或** 池侧仍有锁定」，补上重启后账本清空、
  池侧留痕的那段失明（此前池侧恒 0 所以从未暴露）。

调用点收敛：`_capital_checks.py` 541→359 行（回到冻结值 408 以下），`_executor.py`/`_order_tracking.py`
各减 8/9 行。门禁 `test_source_gate_executor_never_calls_lock_api_on_manager` 禁止再写
`self._capital_manager.lock_funds(` 这类形态（#392 同一手法）。

### 27.4 资金面定性＝纯记账（这是本轮敢自己签字的依据）

实盘额度与开仓门径全部来自 `AccountManager.get_available_capital`/`can_open_position`、
`capital_adaptive_allocator.evaluate_open`、`decision_coordinator` 用的交易所 `availBal`，
**没有一处读 `CapitalPool.available`**。逐一 grep 调用方（排除 tests 与 `core/capital_manager.py` 自身）：
`allocate_capital(` `.allocate(` `get_symbol_usage(` `release_funds(` `get_symbol_capital`
`get_symbol_weight` `get_capital_allocation` `update_capital` `assign_leverage` `check_leverage`
`get_total_available` → **全部零命中**。⇒ 本改动只改「账面」，不可能改变下单尺寸或门闸；
副产物是登记 **#424′（观察）**：`CapitalPoolController` 三池设计在实盘是纯报表子系统，无任何资金决策消费方。

### 27.5 取证与门禁链

- 红证（改前，一次性 worktree `E:\新建文件夹\_r422red` @ `e54a831`，生产树全程未动）：
  **15 failed / 3 passed in 2.18s**，原件 `docs/ops/_r95_red_lock_wiring.txt`。
  过的 3 条正是「不得改变今天行为」的钉（空账本早退、交易所查询失败 fail-open、`CapitalManager` 无锁 API 的事实锚点）。
- 改后定向：新例 18/18 ＋ `test_p2_defensive_regressions`/`test_order_executor_metrics`/
  `test_fill_quantity_correction`/`test_capital_integration` **73 passed**；执行器＋集成族 **177 passed**；
  `test_ghost_retry_offload` 3 passed。`OrderExecutor.__mro__` 含 `CapitalLockMixin`，
  五个 helper 全部可达（运行时验证，非静态推断）。
- 门禁：complexity 重锚 **256,584 LOC / 517 文件**（+136＝新模块 198 − 调用点 62；超长函数集合不变）、
  architecture PASS（21 包 1 环＝基线）、dependency-guard PASS（反向边 0）、blocking-rest-guard PASS（存量 8，
  新代码的 `get_open_orders` 仍走 `to_thread`）。
- 备份 `backup/r95_pre_regress_20261127_003718` **VERIFY OK**（trade_records 809／order_attempts 134,412／
  orders.db 13,532／active_orders **0**／49 json）→ 提交 `9a653f3` → 全量回归 BelowNormal（00:37:35 起，marker `9a653f3`）。

### 27.6 本轮顺带挖到的两件更大的事

**(1) #420 的根因不是网格，是错误码分类表。** 对照官方 v5 错误码原文：
`51000`=Parameter {param0} error、`51001`=Instrument ID ... doesn't exist、
`51006`=Order price is not within the price limit (max buy price/min sell price)、
`51169`=没有该方向持仓不能 reduce/close，而**真正的限频是 `50011`/`50013`**。
`_executor.py:323-325` 却把 51000/51001/51006 全标成 `RetryableError.RATE_LIMIT`，
且 `_handle_submit_failure:1470-1475` 的默认分支对**任何**未列白名单的失败都再 `_retry_order` 一次——
即「价格越界／合约不存在」这类**重下必败**的委托照样吃满退避重试（3 次上限），
只放大 REST 压力与 `retry_count` 指标，永不换来成交。修法＝按官方语义重分类＋把确定性业务拒绝并入
`non_retryable_codes`＋把 sMsg 里的 `max buy/min sell` 解析成币种级价格带缓存（`GET /public/price-limit`
存在但需要新 REST；从拒绝回执学带＝零额外调用，是本案更优解）。**纯收紧**：交易所已拒的单不可能因重试变成交，
网格本身每 tick 仍在重新出价（00:05:28 与 00:06:08 同一 clOrdId 两次被拒即证）。

**(2) #425 背书回归的 BelowNormal 一直是空的。** `run_regression_lowprio.ps1` 把优先级设在
`.venv\Scripts\python.exe` 上，而它是 venv trampoline，真正跑 pytest 的是它 re-exec 的子进程
`C:\Program Files\Python312\python.exe`（实测 pid 57852 BelowNormal → 子 62272 **Normal**，
同一命令行）。⇒ 历轮「BelowNormal 背书」实际与实盘同优先级竞争（#141 的实测现象由此解释），
本轮我手工把 62272 降到 BelowNormal 后，00:39:4x–00:41:52 窗内**事件循环停摆 0 起**（同日前段有 25 起）。
修脚本（遍历后代设优先级）留到背书窗之后，窗内不动任何文件。

### 27.7 装载窗口与观察项

装载须运营者令。装载后看四件事：① `[CAPITAL_LOCK_WIRING]` 是否出现（出现＝还有一层没解析到）；
② `_order_locked_amounts` 是否随挂单变非空（指标 `order_executor.locked_capital_usd`>0）；
③ 首条 `Locked capital discrepancy` WARNING 的 internal vs exchange 差值＝账实不符的真实幅度；
④ 重启后账本清空时，池侧读数是否仍能触发对账（新触发条件的正证）。

---

## 二十八、第 95 轮收口：#422 背书闭合、#424/#425/#426 登记、#423 危害值更正

### 28.1 背书闭合（三件套，全部照 r93 的坑做）

- 全量回归 `docs/ops/_regression_20261127_003734.txt`：**7655 passed／0 failed／98 warnings／848.26 s**，
  stderr 原件 0 B。相比 r94 的 7637 条，＋18＝本轮新增 `tests/unit/test_capital_lock_wiring_r95.py` 的用例数，
  数目对得上才算「新测试真进了集合」。
- `scripts/ops/py_mutation_guard.py check --marker **docs/ops/_regression_20261127_003734.txt.mutation-marker**`
  ⇒ **CLEAN，rc=0**（原件 `docs/ops/_r95_mutation_guard.txt`）。两处踩坑实录：① `--marker` 收的是
  **marker 文件路径**，不是 commit——传 commit 会得到 `FAIL-LOUD 标记缺失 …\9a653f3`，那是工具在说
  「没有起点」，不是「有改动」；② 取码必须 `-X utf8` 且**不接管道**（`… | tail; echo $?` 拿到的是 tail 的 0）。
- 自跑反查：跟踪文件中 mtime>STAMP(00:37:35) 的只有 `docs/ops/daily_report_2026-11-26.md`（00:43:51 的 §二十七 追加），
  **`.py` 计 0**；`git diff 9a653f3..HEAD` 为空 ⇒ 被测树与 marker 提交逐字节相同。
- 窗内唯一告警＝state-guard 的 `intelligent_agent_state.json<-polluted_not_restored`，即 **#398** 已知的短会话误报，
  未据此改任何文件。

### 28.2 #422 的资金面定性：本轮把「谁读池」查到底

上一节（§27.4）用「零调用者」证明池 API 不参与钱的决策。本轮补上**属性级**消费者，因为
`lock_funds()` 改的是 `pool.locked_amount` 字段，只 grep 方法名会漏掉直接读字段的地方：

- `core/capital_manager.py:59`（`available = total − used − locked`）与 `:66`（utilization）是**池自己的属性**，
  实盘无人调用（`get_total_available(` 零调用者，本轮复核）。
- 读 `locked_amount` 字段的地方只有两处：`core/capital_manager.py:2251` 的 `_check_utilization_anomaly()`
  （纯告警文本：LOW/HIGH 利用率提醒，不下单、不设闸）与 `to_dict()` 报表。
- `decision/rl_agent.py:508` 与 `kernel/capital_utilization_engine.py:887` 的 `utilization_rate` 来自
  `UtilizationSnapshot`（`kernel/capital_utilization_engine.py:382`，由 total_equity／used_margin／available 算出），
  **与 `CapitalPoolController` 的池无关**；`StateEncoding` 两个构造点（`decision/rl_agent.py:493`、
  `orchestration/quant_agi_orchestrator/_action_dispatch.py:946`）都不取池字段。

结论保持：**修 #422 不改任何一单的大小、不改任何一道闸**，改的是「账上是否记得哪些挂单占着钱」。
唯一可见的文本变化＝`[CapitalUtilization]` 告警里的 `locked=` 从此可能是非零（以前恒 0，是假的）。

### 28.3 新登记三件（均未修）

**#424＝私有 WS 的 orders 推送在实盘全丢。** `core/okx_client.py:2880` 订阅 `{"channel":"orders","instType":"SWAP"}`，
`:3356` 处分发进 `_dispatch_order_callback`（`:3378`），而该函数要求 `self.order_callback` 非空——`order_callback`
在 `:201` 初始化为 `None`，全仓只有 `run_local.py:46` 与 `scripts/run_local.py:43` 会赋值，**实盘 `main.py` 链上没人赋**。
后果＝成交确认只剩轮询节拍，这也是 #423 那个「裸仓」窗口的直接机制。修法属读侧接线，不碰下单，但会**改变成交探测时序**，
须红证。

**#425＝历轮「BelowNormal 背书」其实没降优先级。** `scripts/ops/run_regression_lowprio.ps1` 里
`$pi.PriorityClass='BelowNormal'` 设的是 venv 的 trampoline 进程；真正跑 pytest 的是它 re-exec 的
base 解释学子进程（`C:\Program Files\Python312\python.exe`），仍是 Normal。本轮实测：父 57852／子 62272 同 cmdline，
手工把 62272 设 BelowNormal 后，**窗内事件循环停滞 0 次**（此前当日累计 25 次）。这解释了 #141 当年「回归期间实盘卡顿」的
测量，也说明以后每轮背书都得**显式设到后代进程**。脚本改动留到窗后（窗内不动任何文件），本轮未动。

**#426＝`orders.filled_quantity` 对成交行结构性为 0。** 普查（`data/orders.db`，13,532 行）：
`status='filled'` 共 1,748 行，其中 **1,325 行（75.8 %）`filled_quantity=0`**；今日 9 笔 filled 里 7 笔为 0。
机制＝`_order_tracking.py:927` 交给 `_persist_order_terminal` 的是内存里的 `order_info`，而全仓**没有任何一处**写
`order_info["filled_quantity"]`（`:204` 只写 `filled_price`），于是 `_dependency_setup.py:131` 的
`float(... or ... or 0)` 把「未知」塌成 0 写进列——顺带违反 #206 自己定的规矩（None＝本次不携带，不得覆盖原值）。
消费者普查＝只有 `scripts/ops/_probe_r50_*`、`_inspect_20261119_*` 这类取证脚本，**不在资金路径**，
所以它是「举证面失真」而不是「钱算错」。修法＝在成交分支把 `accFillSz` 经 `#212` 的张→币换算写入
`order_info["filled_quantity"]`，并把 `or 0` 改成 `None` 保持。

### 28.4 #423 的危害值更正（作废 22.5 s 那个读数）

台账 r94 行写的是「成交→SL 落交易所 **22.5 s 裸仓**」。本轮把 `orders.db` 与日志对齐后，正确的读数是：

- 00:04:29 SUI-USDT-SWAP buy limit（`…scal`，0.6644）落 INIT → **00:05:22 终态落盘**（`update_time`，即本地探测到成交）；
- 00:05:22.362 `place_conditional_order` TP 0.6843（`algoClOrdId=takeprofitSUIUSDTSWAPlong0684372`）→ 00:05:25 `Take profit placed`
  → 00:05:28.247 `Validated take_profit … active on exchange`；
- 00:05:28.910 `place_conditional_order` SL `slTriggerPx=0.6427`（`algoClOrdId=stoplossSUIUSDTSWAPlong0642772c6`）。

⇒ **本地探测到成交 → 保护挂上 ≈ 6 s**，不是 22.5 s；22.5 s 是整笔 `execute_order` 的耗时，被误当成裸仓窗口。
00:05:33 那条 `Restored missing SL` 是心跳在**确认**，不是首次挂单（同日 ETH 00:24:38 成交→00:24:56 同理 18 s，
仍远小于 22.5 s 的指控）。诚实的边界：因为 **#424** 推送丢失，「真实成交时刻」本地无法确证，
所以裸仓窗口的**下界**是 6 s、真值只能落在 `[交易所成交时刻, 6 s + 探测延迟]` 区间内——要钉死它得先接上 `order_callback`。
今日全天 `TP/SL deferred` 2 条／`TP/SL flushed` 0 条，说明延后载荷那条路当日没有承担保护职责（保护都由
`conditional_order_manager` 心跳与成交分支挂上），这一点也支持把 #423 从「资金安全级」下调为「时序效率级」。

### 28.5 装载窗口（未做，等运营者令）

`_order_tracking.py` 的成交分支不动，装载后按 §27.7 四项验证，但把证明逻辑说清楚，免得下轮误读：

1. **静默＝成功**：三个失败分支现在都会打 `[CAPITAL_LOCK_WIRING]`（节流 300 s），修前的失败是**必然发生且无声**的，
   所以「有出单且该词 0 次」本身就是正证。
2. 指标 `order_executor.locked_capital_usd`（`execution/order_executor/_signal_handling.py:580`，
   经 `monitoring/metrics_collector` 落 `data/metrics_latest.json`）今日 51 个样本**全为 0**＝修前基线。
   ⚠ 该量表约 60–75 s 采一次，而挂单只活 10–50 s，存在**采样混叠**：修后仍可能读到 0，
   所以它不能作为「装载失败」的证据，只能作为命中时的正证。
3. 首条 `Locked capital discrepancy` WARNING 的 internal vs exchange 差值＝账实不符真实幅度（可能长期不出现，
   出现才有信息）。
4. 重启后账本清空、池有残留时新触发条件是否真的走到对账（`_capital_lock.py:166`）。

### 28.6 背书窗内的实盘旁证（窗内只读，未动任何文件）

- **零事件循环停滞**：`logs/trading_2026-11-27.log` 里 `event loop stall` 计数＝**0**，而 00:39:4x 之前当日已累计 25 次。
  差别正好落在手工把 pid 62272 设成 BelowNormal 的那一刻之后 ⇒ #425 的因果不是推测而是同窗对照。
- 窗内仍有一次完整往返：00:46:47 `order_placed`（is_close=0）→ 00:46:50 `order_filled` → 00:47:15 `order_placed`（is_close=1）
  → 00:47:25 `order_filled`（`order_attempts`，SUI-USDT-SWAP scalping）。这几行 `layer/reason` 为空是正常的
  （placed/filled 不是拒绝），不要读成漏记。
- 00:55:32 一次 `trading gate CLOSED: patrol_api_failed` → 00:55:45 OPENED（13 s），同刻 `order_attempts` 落
  `execution_gate / execution_unavailable:trading_gate_closed:patrol_api_failed` ＝ **#394 的第 4 个样本**；
  根因仍是 #397（`fetch_open_orders` 超时），装载与它无关。
- **#407 的首个实盘正样本**：00:49:55.533 WARNING `Decision validation failed for scalping SUI-USDT-SWAP:
  ['CHURN_BUDGET_BUCKET_HOUR...']` ＋同刻漏斗 `gate=decision_validation reason=decision_validation:churn_budget_bucket_hour`。
  修前这里只会写桶名 `decision_validation_invalid`，看板与实况的错位（§18.4）到此闭环。
- 心跳 age 6.7 s／pid 55404／uptime 4,207 s；equity 178.77（peak 178.96）；KillSwitch 未触碰。
- 窗后跑 `test_r71_tooling_gates_*` 时 state-guard 报 7 个 `polluted_not_restored`，逐个复核为 **#398 家族的误报**：
  文件内容全是新鲜实盘值（`risk_status.current_equity 178.77`、`global_state.uptime 2026-11-26T23:48:29`、
  mtime 0–27 s），不是测试残值。未据此改 `tests/conftest.py`。

### 28.7 #425 窗后即修（`640545e`，只动脚本，不动生产 `.py`）

`scripts/ops/run_regression_lowprio.ps1` 原来是 `Start-Process -PassThru` 后给 `$pi.PriorityClass` 赋值，
而 `.venv\Scripts\python.exe` 只是转接桩：它 re-exec base 解释器作**子进程**跑 pytest，子进程在返回后数毫秒内创建并
继承 Normal。改后＝启动后轮询整棵后代树（按 `Win32_Process.ParentProcessId` 建图，BFS 到孙进程）逐个设 BelowNormal，
前 60 s 每 500 ms、之后每 5 s（测试自身也会短促拉起 python），并把每个命中的
`priority-set: pid=… name=… parent=… class=BelowNormal` 与收尾的 `descendants-demoted=N` 打进取证面——
以后"是否真降了级"不再靠推断。

验证：`[PSParser]::Tokenize` 0 错误、UTF-8 BOM 保留（#291 要求含非 ASCII 的 `.ps1` 必须带 BOM，
否则 Windows PowerShell 5.1 按 cp936 解码会造出 `字符串缺少终止符` 而 pytest 从未启动）、
`tests/unit/test_r71_tooling_gates_222_223_236_262.py` **23 passed**（其中 test_222 钉收集口径、
test_236 钉 `stamp < Start-Process < SUMMARY: < check` 的前后置顺序）、复杂度冻结 517 文件／256,584 LOC 与
架构门禁（21 包／环=1）均 PASS。遗留：脚本自身与 `Get-CimInstance` 仍在 Normal（每 5 s 一次枚举，代价可忽略），
且**降级子进程会让个别计时类用例更慢**——本轮 848 s 与历轮 905 s 同量级，未见新增超时型失败。

## 二十九、第 96 轮：#420 提交错误码按官方语义重分类＋51006 价格带取证（01:17–01:32 背书，运行件仍 `90752d4`，**未装载**）

### 29.1 判据从哪来

第 95 轮把 #420 记成「注释与官方语义无关」，本轮先把它钉成**可复核的原文**。取证件
`docs/ops/_r96_okx_error_codes.md` 逐字抄自官方 v5 错误码页
（https://www.okx.com/docs-v5/en/#error-code-rest-api-public-data ，2026-11-26T17:06:18Z 抓取，
存证文件 114,044 行，页内表格在纯文本里拆成「码／HTTP 状态／原文」三行一组，故证件标了行号）：

| sCode | HTTP | 官方原文 | 该不该重投 |
|---|---|---|---|
| 50011 | 200 与 429（文档里出现两次） | `Rate limit reached. Please refer to API documentation and throttle requests accordingly.` ／ `Too Many Requests` | 该（真限频；**修前不在表里＝被当硬失败一次不重试**） |
| 50013 | 429 | `Systems are busy. Please try again later.` | 该（官方明说稍后再试；**修前同样缺席**） |
| 51000 | 400 | `Parameter {param0} error` | 不该（参数错，同参数必同果） |
| 51001 | 200 | `Instrument ID, Instrument ID code or Spread ID doesn't exist.` | 不该（标的都不存在） |
| 51006 | 200 | `Order price is not within the price limit (max buy price: {param0} , min sell price: {param1} )` | 不该（报价出带；**sMsg 自带当次价格带**） |
| 51121 | 200 | `Order quantity must be a multiple of the lot size.` | 不该（原内联集合已有） |
| 51169 | 200 | `Order failed because you don't have any positions in this direction for this contract to reduce or close.` | 不该（平仓侧另有清理链） |

### 29.2 危害定量：不是"可能浪费"，是"确证重复"

`logs/trading_2026-11-27.log` 里今日 51006 命中 2 次，而 `_retry_order … error_type=rate_limit` 也恰好 2 条，
同一条 trace `evt-mwxqtsyq-00041`、**同一个 `clOrdId=okxqtgridARBSWA1795709111740grid`**、同一个报价：

- 00:05:28.409 交易所拒（带＝`[0.11058, 0.11397]`）→ 00:05:28.414 `Retrying order in 1.8s (attempt 1/3, error_type=rate_limit)`
  → 00:05:30.273 重新写 INIT 并原样再投 → 00:06:08.292 再拒（带已移到 `[0.11057, 0.11395]`，旧价仍出带）。

`_reconciliation.py:42` 的重投是 `await self._execute_order(order_data)`——**不重新取价**，所以"当限频重试"
对这类码的全部产出就是多烧一次 REST 配额＋把链路拖长约 38 s（#423 的分母）。11-25 那两个码 0 命中，
说明危害是事件性而非持续性的，这一点也写进证件，免得夸大成"每天白烧"。

### 29.3 改动：一把尺，外加一条只记不用的取证面

- `execution/order_executor/_idempotency.py` 新增模块级 `RETRYABLE_ERROR_CODES`、`DETERMINISTIC_REJECT_CODES`、
  纯函数 `classify_submit_error()`／`parse_price_band()` 与 mixin 侧 `_note_price_band()`
  （币种级缓存 `{buy_max, sell_min, seen, first_ts, last_ts}`＋首见 300 s 节流的 `[PRICE_BAND]` WARNING）。
- `_classify_error` 收敛成薄封装，**不再读 `self._retryable_error_codes`**（实例镜像表只保留给旧调用点与仪表，
  否则每个执行器实例都是一把独立的尺——这是 #392 同一族的"两把尺"病）。
- `_handle_submit_failure` 删掉内联 `non_retryable_codes`，改判共享集合，并在确定性分支里顺带取证价格带。
  原内联十个码一个不少地搬进共享集合：**少一个＝凭空给它加上重投＝资金风险**。
- 刻意不动：未知码的"默认退避重投"兜底（收紧它＝削弱保障，须另签）、平仓 51169 的 `_handle_close_failure`
  清理链、重投次数与退避参数、`config.yaml`、任何阈值。

### 29.4 两处老判据的更正（测试把缺陷钉成了规范）

`tests/unit/test_rate_limit_degradation.py` 与 `tests/unit/test_execution_position.py:288` 原本断言
51000／51001／51006 → `RATE_LIMIT`——照的就是 `_executor.py` 那三行错注释。本轮把它们改判为
确定性拒绝，并把 50011／50013 纳入限频断言；`test_rate_limit_degradation.py` 里那份本地 `_RETRYABLE_CODES`
副本改为直接引用共享常量（不留第二张表）。改判依据写进 docstring 并指向取证件，
不是"为了让测试变绿"。

### 29.5 门禁、红证与三件套

- 用例：新文件 `tests/unit/test_submit_error_codes_r96.py` **18 passed**（含 5 条源码/取证面门禁）；
  改动两文件 26 passed；邻接批 124 passed（`test_execution_position`／`test_conditional_order_manager`／
  `test_r52_disposition_receipt_230`／`test_r40_reconcile_fail_closed_182`，全部 0 failed）。
- 复杂度门禁先 **FAIL**（[A] +126 LOC、[B] `_idempotency.py` 236→355、`_executor.py` +7），
  按门禁自身给出的路径显式 `--update` 重锚（517 文件／256,710）后复验 PASS；架构门禁 PASS（21 包／环=1＝基线）；
  台账结构行门禁 OK（144 条）。新增模块而非塞进 `_executor.py` 是 #422 的做法，本轮判据与它唯一的消费者
  （`_classify_error`）同处一个 236 行小文件，且 [A] 的总 LOC 增长在任何拆分方案下都要重锚，故选前者并在此留痕。
- 红证：一次性 worktree `../_r420red`（HEAD `4e8b63e`＝改前树）跑同一文件 **16 failed／2 passed**，
  原件 `docs/ops/_r96_red_error_codes.txt` 头部带 `tested-tree` 自证行（指向 worktree 内的
  `_idempotency.py`，防止"红在改后树"的假象）；过的 2 条正是两条"不得收紧"锚。生产树全程未动。
- 背书：`docs/ops/_regression_20261127_011717.txt`＝**7675 passed／0 failed／74 warnings／852.96 s**，
  `.err` 0 字节；marker STAMP 01:17:17／commit `e7a5cc7`／file_count 1,184。三件套独立复核＝
  guard **CLEAN rc=0**（`-X utf8` 且不接管道）＋跟踪 `.py` 晚于 STAMP＝**0**＋`git diff e7a5cc7..HEAD`＝**空**。
  计数闭合：7655（r95）＋18（新文件）＋2（参数化净增，`test_non_retryable_business_errors` 3→6、
  `test_rate_limit_codes` 4→3）＝**7675**，逐项对得上，不是"莫名其妙多了几个"。

### 29.6 #425 的定量复核（更正我上一轮自己写的话）

第 95 轮我写下"手工把子进程设成 BelowNormal 后，同一窗内事件循环停滞从当日累计 25 次降到 **0** 次"。
本轮第一次用**修好的启动器**跑背书，拿到 `descendants-demoted=5`（真跑 pytest 的子进程 89760／88360 等确被降级），
但窗内停滞并不为 0。三段对照（`kernel.loop_lag_monitor` 的 `stalls=` 计数与 `lag` 求和）：

| 窗口 | 时长 | 停滞次数 | 窗内 lag 合计 |
|---|---|---|---|
| r95 背书窗（#425 未修＝与实盘同优先级） | 14.2 min | 9 | 20.3 s |
| r96 背书窗（已修，整棵后代树 BelowNormal） | 15.0 min | 7 | 16.1 s |
| 两窗之间**没有任何回归**的空档 | 24.0 min | 7 | 17.1 s |

诚实结论：#425 的修复有效（同等优先级→更低优先级，窗内密度从 0.63/min 降到 0.47/min），
但"0 次"是单样本偶然；更关键的是**没有回归的 24 分钟里也有 7 次停滞**，
说明停滞的主源是盘上自身的阻塞 I/O（#400 家族的 #415–#418 与 #397），不是回归抢占 CPU。
这条更正直接把 #415–#418 的优先级抬到 #424 之前。

### 29.7 新登记 #427（未修，今日不影响资金）

`execution/order_lifecycle_manager.py:444` 内联着一份与旧执行器**逐字相同**的十字码 `non_retryable` 集合
（不含 51000／51001／51006），用在 `check_recovery()` 的"最后一个错误是否可重试"判断上——
这是第三把尺的候选。但 grep 全仓（排除 tests 与 docs 快照）显示 **`check_recovery()` 没有任何生产调用点**，
只有定义本身 ⇒ 它今天决定不了任何一次重投，故不改本轮代码、不与 #420 混批。修法＝并入共享表＋补红证＋
顺带确认它是否该被接进恢复循环（接它＝新增一条重投路径，须另签）。

### 29.8 盘上血统更正与观察项的两种读法

boot 指纹 `data/boot_fingerprint.json`＝`commit 90752d4`（23:48:27，pid 55404，`tree_clean=true`），
`git merge-base --is-ancestor` 正证 `a71491a`／`f100be7`(#396)／`e0d4276`(#407) 均 **IN-BOOT**，
而 `9a653f3`(#422)／`e7a5cc7`(#420)／`640545e`(#425) **NOT-in-boot**。
所以"盘上只有 r92"的旧记忆是 stale：**#396 与 #407 已在跑**，待装载只剩 #422＋#420
（#425 属启动器侧，下一份背书已按新逻辑跑，无需重启）。

观察项自 boot（23:48:27→01:32）：`below_min_notional_at_signal` **0**、`[SPOT_GRID_REGIME_BLOCK]` **0**、
`[FUNNEL] … strategy=spot_grid` **0**、`CAPITAL_LOCK_WIRING` **0**。四种沉默有三种不同含义，
不得打包成"全部正常"：① #396 已装载但注资后名义普遍 ≥5.0，路径不可达 ⇒ 沉默＝**没样本**不是生效；
② #410 的"该响没响"疑点仍未闭合；③ 网格不经 `signal_processor`（#404 结构性盲区）；
④ #422 未装载 ⇒ 本就该沉默。
其余窗内实况：出单 10／成交 8（全在 00:05–00:47，其后无新单）、`order_rejected` 里
`insufficient_volatility` 15＋`agent_rejected` 5＋`agent_blacklist_or_pause` 3＋`agent_timeout` 1＋
`stale_price_drift` **1**（单条，不构成模式）；`patrol_api_failed` 关闸 16 条＝#397 根因照旧；
盘上 skew 升到 **13,313 ms**（tolerance 10,000 ms，rtt 1,375 ms）——⑧ 的 w32tm 提权仍卡在运营者；
`orders.db` 残留 1 笔 `init`（#395 家族，非新增在途）。

### 29.9 队列与下一步

装载（须运营者确认重启链）＝**#422 `9a653f3` ＋ #420 `e7a5cc7` 同批一次 boot**，
装载后按 §27.7 四项验证，另加 #420 的两项：确定性拒绝不再出现 `error_type=rate_limit` 重投、
`[PRICE_BAND]` 首见告警（无 51006 时保持沉默＝没样本）。
其后排：#415/#416/#417/#418（#400 方案，同族下线，§29.6 已把它们抬级）＞ #424（实盘接 `order_callback`，
改变成交探测时序，须红证）＞ #426（成交分支回填 `filled_quantity`，纯举证面）＞ #421 ＞ #399
（三签字现可给）＞ #405 本体／#406／#410／#427 ＞ #398 ＞ #419。



