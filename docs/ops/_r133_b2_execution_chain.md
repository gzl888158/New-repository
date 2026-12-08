# r133 B2 批次交付：执行链与订单生命周期（体检 / 修复 / 延迟预算 / 状态机方案 / 纸面镜像）

> 2026-12-08，只读体检＋最小修复。引擎/看板/watchdog 未重启；暂停/L0/交易所手动仓未动；未下单/撤单/划转。
> 证据：`docs/ops/_r133_bill_attribution_20261208.txt`、`data/orders.db`（mo=ro）、`logs/trading_2026-12-01..08`（含 zip）。

## 1. #426 filled_quantity=0 专项

### 1.1 体检（全量分布）

`data/orders.db` 16,548 行：status×filled 零值桶＝cancelled/0 559、filled/0 **1,521**、filled/>0 **444**、rejected/0 14,024。
**filled 的零值率 77.4%；12-01 以来 93/102 ＝ 91.2%**（与 r131 证据一致）。

12-01 以来 filled 的分布（零值/总数）：

| 维度 | 分布 |
|---|---|
| symbol | XRP 31/36、BTC 28/30、ETH 22/24、ARB 6/6、SUI 5/5、BTW 1/1 |
| order_type | limit 51/55、market 42/47 |
| strategy | trend 51/56、ema_trend 27/29、risk_l3 6/7、profit_lock 6/6、donchian 2/2、exchange_orphan 0/1 |

零值弥漫全品种/全类型/全策略 → 非单策略问题，是**终态落盘路径**问题。>0 行另有单位不一致（BTC 0.0002 vs 0.02；XRP 13 vs 0.13 为张→币；exchange_orphan 46.73 原样）——历史行不可回填：`raw_json` 是决策载荷，不含 accFillSz。

### 1.2 根因（代码复核，当前树）

1. `execution/order_executor/_order_tracking.py` filled 分支已按 `accFillSz→contracts_to_coins` 算出**币数** `filled_qty`（含下单量兜底），但只用于回调，**从未写回 `order_info["filled_quantity"]`**；
2. 唯一终态落盘点 `_persist_order_terminal(order_id, _oi)`（`_order_tracking.py:956` 附近）传入原挂单字典 → `_dependency_setup.py` 用 `float(fill_quantity or fill_qty or 0)` 把「未知」塌成 **0**（违反 #206 None 语义）；
3. 后续 sync/patrol/reconcile 路径（`order_persistence.py` ~800/840/1169/1195）虽已做张→币换算并写 filled_quantity，但**不会改写已终态行** → 0 永久留存。
4. 部分成交、超时撤单、交易所撤单三分支同样未回写，且 `_persist_order_terminal` 把 `failed` 也映射为 CANCELLED（见 §3 不一致清单）。

### 1.3 修复（本批，已提交）

- `_order_tracking.py`：filled 分支回写 `order_info["filled_quantity"] = filled_qty`（币数，accFillSz 缺失时回退下单量）；partially_filled 分支回写 `contracts_to_coins(accFillSz)`；post_only/等位超时撤单分支（有成交时）与 cancelled/failed 分支（accFillSz>0 时）同样回写。
- `_dependency_setup.py::_persist_order_terminal`：`filled_quantity` 取 `filled_quantity | filled_qty`，**未知保持 None**（本次不携带、不覆盖），不再落 0。
- 红证先行：`tests/unit/test_r133_terminal_filled_quantity.py` 4 例（filled 换算币数 / 无 accFillSz 回退下单量 / 撤单携带部分成交 / 未知=None）——修复前 4F，修复后 4P；连同既有 r212/契约用例 17P。

**验收指标（装载后）**：新产生的 `status='filled'` 行 `filled_quantity>0` 占比 **≥99%**；抽查 3 笔 accFillSz 与落库值误差 ≤1e-9；cancelled 行若交易所回执有 accFillSz>0，filled_quantity 必须 >0。

### 1.4 #432（部分成交探测链）现状

本轮未改探测链本身：`_track_active_orders→_handle_partial_fill` 的 ssl read 停在旧行号（`_order_tracking.py:189` 时代）仍为开放项；但部分成交的**落账**（成交量回写）已随 §1.3 补齐。探测链加固（重试用 `_timed_call`＋超时上抛）留在 B2 收尾小批。

## 2. 报单延迟现状（日志逐段重建）与 ≤5s 预算改造点

### 2.1 实测（12-01→12-08，日志事件配对）

| 段 | 定义 | n | p50 | p90 | p95 | p99 | max |
|---|---|---|---|---|---|---|---|
| A 队列 | `[FUNNEL] pass` → `EVENT_START execute_order`（同 symbol，≤10s 配对） | 1,939 | 0.10s | 0.18s | 0.20s | 0.22s | 0.64s |
| B 门禁链 | `EVENT_START` → `place_order request body` | 113 | **19.87s** | 36.44s | **37.83s** | 47.15s | 72.95s |
| C 受理 | `place_order request` → `Order executed`（交易所 ack） | 105 | **2.02s** | 5.14s | **6.49s** | 8.21s | 10.21s |
| B+C 端到端 | `EVENT_START` → ack | 105 | **22.84s** | 38.46s | **40.09s** | 51.46s | 73.96s |

说明：r128 的 4.2s/13.3s 基线来自决策审计口径（该链 trace_id 全 0，无法逐笔复核）；本轮以日志事件重建，**以本表为 B2 新基线**。队列不是问题（p99 0.22s）；**33 倍预算超标集中在 B 段门禁链与 C 段 REST ack**。

### 2.2 B 段耗时归因（113 笔，≥0.3s 间隙共 ≈2,343s ≈20.7s/单）

| 前一条日志（即耗时归属段） | n | p50 | p90 | 合计 |
|---|---|---|---|---|
| `order_lifecycle_manager:update_status` 尾部（无埋点段） | 88 | 5.0s | 18.2s | 650s |
| `_executor:_adjust_order_price`（滑点优化器取价） | 60 | 5.0s | 8.6s | 362s |
| `_position_eviction:_set_leverage:569`（设杠杆 REST 验证） | 34 | 8.8s | 16.0s | 303s |
| `_executor:_apply_fingerprint_masking` 尾部 | 38 | 4.4s | 12.4s | 215s |
| `_position_eviction:_set_leverage:551`（缓存 miss → REST） | 20 | 10.8s | 16.0s | 203s |
| `order_persistence:create_order` 尾部（SQLite 同步写） | 50 | 2.7s | 6.4s | 161s |
| `_executor:_apply_fingerprint_masking:962` 尾部 | 13 | 9.5s | 16.1s | 139s |
| `_executor:_check_no_trade_volatility` 尾部 | 47 | 2.3s | 4.8s | 125s |
| `_executor:_adjust_order_price:579` / `_determine_order_type` | 4/2 | 11.6/22.9s | 20.7/29.9s | 51/46s |
| `_run_trade_auditor` / `anti_debounce` / `get_account_info` / `_rotate_key` | — | 2.7–14.2s | — | 15–28s |

（尾部=该日志之后到下一日志之间的未埋点工作；主要包含风控裁决/preTrade 复验/账户查询等 REST。）

### 2.3 ≤5s 预算分配与改造点清单

预算（信号→报单 ack，P(trace ≤5s) 目标 ≥95%）：
队列 ≤0.3s ＋ 本地静态检查 ≤0.5s ＋ 报价刷新 ≤0.5s ＋ 风控裁决 ≤0.7s ＋ place REST ≤2.5s ＋ 余量 0.5s。

| # | 改造点 | 位置 | 目标 | 要点 |
|---|---|---|---|---|
| L1 | 杠杆设置/验证完全缓存化 | `_position_eviction.py::_set_leverage` | 506s→≈0 | 启动后按 symbol×posSide 预热；成交后异步 verify；REST 失败不阻塞（下单前只读缓存，缺失才同步设一次并限时 2s） |
| L2 | 滑点优化器取价禁止同步 REST | `_executor.py::_adjust_order_price`、`slippage_optimizer` | 413s→≈0 | 强制消费 `prefetched_ticker`（失败则跳过优化、按信号价）；orderbook 深度判断改为下单前一次性快照或按名义额豁免 |
| L3 | 门禁期内零 SQLite 阻塞 | `order_persistence.create_order/transition_status` 调用点 | 161s＋update_status 尾部→≤0.2s | 执行器热路径统一 `asyncio.to_thread`；INIT 落盘与内存生命周期解耦（先入队、落盘异步化，失败补写） |
| L4 | 风控裁决/账户查询单次快照 | `_run_risk_adjudication`、`_ensure_trading_balance`、`get_account_info` | 650s 尾部的账户 REST→≤0.3s | 每笔订单只取一次 account/positions 快照（TTL 5s，fail-closed 上限 60s 已有）；裁决器输入全部来自快照 |
| L5 | 波动率/成本/审计门并行化 | `_run_pretrade_checks`/`_run_post_risk_prechecks` | 125s＋尾部→≤0.5s | 无依赖的门禁 `asyncio.gather`；ticker 24h 字段复用 prefetch；Cost/Audit 全本地 |
| L6 | TradeAuditor 后置化 | `_executor.py::_run_trade_auditor` | 28s→≈0 | 改为成交后后台审计（观察语义），不阻塞报单 |
| L7 | place REST 预算化 | `_submit_order`、`core.okx_client._timed_call` | C 段 p95 6.5s→≤3s | 埋点 `place_order run=`；软预算 3s 告警 `PLACE_LATENCY_BUDGET`；幂等单可 1 次快速重试；保留 15s 硬超时兜底 |
| L8 | 埋点补齐 | 生命周期/裁决器 | — | 每段开头单调时钟打点，输出 `latency_breakdown` 到 trace/order_attempts，替代"尾部归因" |

验收（装载后）：`EVENT_START→ack` p50 ≤3s、p95 ≤5s（新基线）；B 段无 >1s 的同步 REST；告警面板新增延迟预算面板。

## 3. 订单状态机单一权威（评估＋方案，本轮不改）

### 3.1 现状盘点

唯一物理写者已是 `OrderStore.transition_status`（`order_persistence.py`，`can_transition` 状态矩阵＋OKX 状态映射＋#206 None 语义，SQLite 单库锁）。但**调用方五路**、规则各写各的：

1. 执行器终态：`_dependency_setup._persist_order_terminal/_persist_order_rejected`（本批修 filled 语义；`failed` 仍映射 CANCELLED，与 `map_okx_state(failed)=REJECTED` 不一致）；
2. 启动同步：`OrderStartupSynchronizer.run`（adopt/对账、合成 trace、`_resolve_missing_local`）；
3. 巡检＋自愈：`OrderPatrolService._patrol_once` / `OrderSelfHealMixin.heal_init_residue/apply_patrol_gate`；
4. 执行器内对账：`_reconciliation.py`（独立于 2/3 的第三套比对与补回执）；
5. 成交同步：`order_persistence` sync 路径（~800/840/1169/1195）。

另有两套"并行业务账"：`trade_records`（sqlite_storage：pending_fill/open/closed，幽灵仓治理用）与内存 `OrderLifecycleManager`（8 态枚举）；`orders.db` 与它们在状态名/时序上无强制投影关系。

### 3.2 已识别不一致（均需收口）

- `failed` 终态：执行器→CANCELLED；同步映射→REJECTED（同一交易所状态两种本地终态）；
- PARTIAL_FILLED 状态矩阵存在，但执行器终态永不写 PARTIAL_FILLED（部分成交+撤单被写成 CANCELLED，成交量靠本批 filled_quantity 弥补）；
- REJECTED→FILLED 允许（本地误拒后被交易所证实），但无 `status_source` 字段，无法区分"谁在何时改的"；
- 启动同步/巡检/执行器对账三处都会"发现交易所状态并回写"，无 single-flight 租约：同一订单可能被先后写两次（幂等靠终态拒绝，但告警/事件会重复）；
- 时间基准不一：本地 `time.time()` vs OKX `ts`，巡检超时/宽限（INIT 600s）与账本 epoch 混用。

### 3.3 改造方案（分三期，先不动交易判定）

- **P1 口径收口（小改，可随 B2 尾批装载）**：新增 `OrderStore.apply_exchange_observation(trace_id, okx_order_dict, source)` 作为**唯一观测入口**：内部用 `map_okx_state` 得目标态（failed→REJECTED、partially_filled→PARTIAL_FILLED），成交量统一 accFillSz→币；`source ∈ {executor, startup_sync, patrol, reconciler}` 写入 `extra_fields`（新增 `status_source` 列）；执行器终态改走该入口。验收：五路写点全部改调用；状态映射单测矩阵 8×8。
- **P2 单飞租约（中改）**：`OrderStore` 增加 `observation_lease(trace_id, ttl)`，启动同步/巡检/对账互斥（执行器实时回报优先）；同一订单 60s 内只允许一个"巡检类"写者。验收：注入并发写者压测无重复告警、无终态回退。
- **P3 投影统一（较大，留 B4）**：`trade_records` 状态改为 `orders.db` 的投影（由同一 transition 事件驱动）；dashboard/verification 只读 `orders.db`＋事件流。验收：两账一致性巡检 0 差异。

工作量：P1 ≈ 1.5d＋测试；P2 ≈ 1d；P3 归 B4。风险：P1 改动执行器终态写点（已有红证覆盖），P2 需注意暂停期间巡检仍应运行（只读观测不受影响）。

## 4. 纸面镜像 MVP（shadow/mirror，已实现，默认 off）

### 4.1 设计

- 模块：`execution/shadow_mirror.py`（`ShadowMirror` / `load_shadow_mirror`），挂载点 `_executor.py::_submit_and_finalize` 的报单前一刻（全部门禁之后、`place_order` 之前）。
- 模式：`off`（默认，零开销）/ `shadow`（只记录不下单：订单经统一 `_reject_order_async(status="shadow_mode")` 落终态——orders.db 为 REJECTED+`shadow_mode`，队列/生命周期标记为影子拒单，交易所零委托）/ `mirror`（记录后照常实盘提交）。
- 账本：`data/shadow_mirror.jsonl`（append，fail-open）：ts/trace/order_id/clOrdId/symbol/side/pos_side/order_type/price/quantity/leverage/reduce_only/signal_type/strategy＋prefetched 盘口摘要。
- 开关：`execution.shadow_mirror.{mode,path}` 或环境变量 `OKXQT_SHADOW_MIRROR`（进程启动读取一次）；**默认 off，不需要为装载签字的行为变化**；启用需签字。
- 报告：`scripts/ops/shadow_mirror_report.py`（只读）——shadow 零委托率、mirror placed 覆盖率、影子价 vs `fill_quality.filled_price` 漂移 bp。
- 测试：`tests/unit/test_r133_shadow_mirror.py` 5 例（off 惰性/ shadow 抑制交易所/mirror 下单且记录/env 覆盖/配置回退）。

### 4.2 验收口径（启用后跑 24h）

1. **shadow：交易所零委托率 100%**（影子 trace 对应 orders.db 全为 rejected/shadow_mode；同窗口交易所账单无新增 ordId）；
2. **mirror：覆盖率 ≥99%**（影子行 trace 中 orders.db 出现 placed/filled 的比例；手动/外部单除外）；
3. **执行漂移**：mirror 影子价 vs 真实成交价 p50 ≤10bp、p90 ≤30bp（超限说明门禁链价格时效不达标，回指 §2 L2/L7）；
4. **零侵入**：off 时单测全绿且 `_submit_and_finalize` 仅多一次 `getattr`（无 I/O）；
5. 次日报告脚本输出可直接进每日报表。

### 4.3 边界

本 MVP 是"意图镜像"，不含虚拟撮合/虚拟资金曲线（阶段 2：mirror 行→用后续 1m K 线撮合 paper fill，产出纸面 PnL；依赖 B1 K 线缓存，另批实施）。`sandbox/paper_trading_bridge` 的既有模拟盘未接线，本轮不动。

## 5. −440.05 缺口归因（只读账单，补 r132 恢复清单①）

`scripts/ops/_r133_bill_attribution.py`（只读 `/account/bills` 全类型＋`/asset/bills`），窗口 12-06 22:37:29→12-08 10:58:23，证据 `_r133_bill_attribution_20261208.txt`：

- 成交账单（type=2）84 条：pnl **−451.68**、fee **−5.34**、净 **−457.02**；资金费（type=8）+0.27；合计 **−456.75**；
- 分品种：STRK **−316.00**（54 条）、ETH **−237.78**（8 条）、PIEVERSE **+59.35**、AZTEC +35.16、JCT +2.52、CP −0.02；
- 资产账单窗口内净 0（12-08 10:58 的 −150.15 提现已由外部流 #18 计入）；
- 残差 **+16.70**（账单已实现 vs 权益按标记价计价的时点差＋资金费）。

**结论：−440.05 全部为引擎暂停/硬停期间的手动/框架外平仓与费用（STRK/ETH 为主），不是未记录的划转**；恢复清单①的逐笔依据补齐（peak_repair 签字项不变）。另 −218.98 缺口（12-02→12-05）建议同法归因（脚本改窗口即可）。

## 6. 回归与装载

- 定向：`test_r133_terminal_filled_quantity.py`（4）＋`test_r133_shadow_mirror.py`（5）＋`test_executor_contract.py`＋`test_212_filled_quantity_unit.py` 全绿；全量分块回归见台账 r133 详节。
- 装载注意：§1 修复改执行器终态落账（行为变化：filled_quantity 真实化），随下次签字重启生效；§4 默认 off 无行为变化；§2/§3 为方案文档，无代码装载项。
