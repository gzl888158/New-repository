# r140（E3）nano 分层预算显式优先级 resolver ＋ allocation_decision 日志

批次：B4/E3（r135 §2）。目标：把「动态资金占比 = 组合分配器取值后又被聚焦模式
静默覆写」改为命名解析器显式优先级，并让每笔 `evaluate_open` 可审计。
落地方式：观察/审计面加固，逐步等价，不装载（装载待签字）。

## §1 交付物

| # | 文件 | 内容 |
|---|---|---|
| 1 | `core/capital_adaptive_allocator.py` | `evaluate_open` 拆分为判定本体＋`_record_allocation_decision` 审计旁路（schema `allocation_decision.v1`，JSONL 追加，fail-open）；新增 `trace_id` 透传参数；常量 `DECISION_LOG_SCHEMA`/`DEFAULT_DECISION_LOG`（`focused_allocation.decision_log` 可覆盖路径） |
| 2 | `orchestration/scheduler/_risk_monitor.py` | 新增命名解析器 `resolve_dynamic_allocation()`＋`AllocationResolution`＋`ALLOCATION_LAYER_PRECEDENCE`；`_compute_unified_position_size` 删除两段静默覆盖，改经解析器；sizing 拒绝 debug 行补 `alloc_layer/alloc_reason` |
| 3 | `services/signal_processor.py` | `evaluate_open` 调用透传 `trace_id`（与死信/拒单事件逐笔互证） |
| 4 | `scripts/ops/allocation_decision_audit.py` | 只读互证审计：`snapshot`（装载前抓 funnel 基线）/`verify`（JSONL 拒绝计数 vs stats 增量，rc 0/1/2） |
| 5 | `config.yaml` | 漂移修正：`focused_allocation` 注释对齐现值 `spot_grid`（行为零改动） |
| 6 | `tests/unit/test_r140_e3_allocation_resolver.py` | 17 测试（含行为等价矩阵、AST 源门禁、config 漂移门禁、审计脚本互证＋基线缺失 rc=2 钉测试） |

## §2 分层预算口径（显式声明）

### 2.1 资金占比层（resolver 优先级，`ALLOCATION_LAYER_PRECEDENCE`）

| 优先 | 层 | 机制 | 生效条件 |
|---|---|---|---|
| 1 | focused_allocation | `CapitalAdaptiveAllocator.get_strategy_allocation`（聚焦策略 1.0 / 其余 0.0），`evaluate_open` 硬门同层 | 权益 ≤ `nano_equity_threshold`(500) 且 enabled |
| 2 | tier_budget | `AdaptivePositionSizer` 币种档位预算 `currencies.{tier}_settings.position_limit` 下游裁剪（resolver 返回 allocation=None 时的默认预算） | 恒常（无动态占比来源时唯一预算） |
| 3 | portfolio_allocator | `AdaptiveController.get_allocation`（DynamicAllocator 三级池 / allocation_shift） | 非专一模式且组件可用 |

删除的静默覆盖：旧实现先取组合分配器值、聚焦模式命中时无条件覆写且不记录来源。
新解析器聚焦层命中即胜出、组合层不再被调用；层级与理由码随 `Unified sizing` 日志输出。
组件异常按旧语义降级（聚焦层炸→组合层；组合层炸→tier 默认）——等价矩阵 12 例逐值核对。

### 2.2 拒绝计数层（by_layer 看板口径）

| 层 | 计数来源 | 历史基线（r135 审计） | 互证方法 |
|---|---|---|---|
| capital_allocation（nano 聚焦硬门） | 死信 `capital_focus_*` → funnel `rejections.by_layer.capital_allocation` | `capital_focus_strategy_not_focused` 472 次 | `allocation_decision_audit.py verify`：JSONL 拒绝计数 ↔ stats 增量（逐笔一致，见 §3②） |
| tier / sizing 预算 | `AdaptivePositionSizer` 输出 `reject_reason`（`Unified sizing rejected` debug 行） | —（日志面） | sizing 日志含 `alloc_layer/alloc_reason` |
| **high_value_gate（独立第三层预算）** | 死信 `high_value_symbol_low_equity`（`services/signal_processor._check_high_value_symbol`，阈值 `trading.high_value_equity_threshold`=2000） | `ema_trend` 拒 10,197 次 | funnel `by_reason.high_value_symbol_low_equity`；**不经过 `evaluate_open`、不进 allocation JSONL** |

口径纪律：`high_value_symbol_low_equity` 是「高价 BTC 门」的独立预算门，与 nano 档
（`capital_adaptive_allocator`）资金语义不同源，禁止混入 capital_allocation 计数；
审计脚本以 `REASON_LAYER_HINT` 显式登记（`high_value_gate`），互证映射只覆盖
`capital_focus_*` 域。

## §3 验收指标对照

| # | r135 指标 | 本次证据 | 状态 |
|---|---|---|---|
| ① | allocation_decision 覆盖率 100% 的 evaluate_open | `evaluate_open` 统一包装：全部 return 分支（非聚焦放行/饥饿旁路/no_eligible_strategy/no_eligible_symbol/symbol_not_focused/strategy_not_focused/single_position_limit/正常放行）逐条落日志，测试逐分支断言 7 连调 → 7 行且理由码一一对应；日志 fail-open（路径不可写不影响判定） | 单元验证 ✔（运行时覆盖率待装载后按 JSONL 行数核对） |
| ② | 472/10,197 类拒绝可由 by_layer 与 decision 日志逐笔互证 | `capital_focus_*` 域：`allocation_decision_audit.py verify` 以装载前 snapshot 基线对 stats 增量，逐理由码与 JSONL 计数比对（合成夹具 +2/−1 双向错配均检出）；`high_value_symbol_low_equity` 独立登记为 high_value_gate 层（§2.2），不入本映射 | 单元验证 ✔（装载后跑 snapshot→verify 出实况数） |
| ③ | config 漂移=0 | config.yaml `focused_allocation` 块注释对齐现值 `spot_grid`（git blame：值 2026-11-25 87c814dfc 改，注释停在 11-11 的 auto 语义）；AST/文本门禁测试 `test_focus_strategy_comment_matches_value` 防回归（注释必须提及当前值） | ✔ |
| ④ | 行为等价性回归（同输入同拒绝/同额度） | resolver vs 旧两段式参考实现 12 例矩阵逐值相等（含组件异常降级）；`evaluate_open` 返回值与日志解耦（包装拆分，判定本体零改动）；AST 源门禁：`_compute_unified_position_size` 只调 resolver、不再直连 `get_allocation/get_strategy_allocation` | ✔ |

## §4 红证

`docs/ops/_r140_red_proof.txt`：实现前 15 failed / 1 passed（fail-open 防护测试按设计
先绿）；实现后 16/16 绿；修复轮 r140a 补基线缺失 fail-honest 钉测试后 17/17 绿。红态覆盖：decision 日志缺失（3 例）、resolver 缺失（6 例）、
AST 门禁（1 例）、config 漂移（1 例）、审计脚本缺失（2 例）、高价门登记缺失（1 例）。

## §5 边界与装载

- 本批不重启引擎/看板/watchdog；暂停/L0/交易所手动仓未动；未下单/撤单/划转。
- 装载即生效项：decision JSONL 开始落盘（`data/allocation_decisions.jsonl`）；
  sizing 日志新增字段。判定/额度行为不变。
- 装载后验收②：`python scripts/ops/allocation_decision_audit.py snapshot`（装载前）→
  观察窗后 `verify`；flush 滞后可加 `--tolerance`（stats 每 N 笔落盘）。
- 回滚：revert 本批 3 个 py ＋ 1 个脚本（config 注释回退无运行时影响）。
- 备注：`focused_allocation.decision_log` 为可选配置键；tests 以 tmp 路径沙箱，
  邻居测试（`test_focus_blacklist_fallback.py`）加 cwd 沙箱，杜绝写实盘 data/。

## §6 LOC 记录（`git diff --numstat` 实测）

| 面 | 文件 | +/- |
|---|---|---|
| [A] 生产源 | core/capital_adaptive_allocator.py | +62/−1 |
| [A] 生产源 | orchestration/scheduler/_risk_monitor.py | +58/−19 |
| [A] 生产源 | services/signal_processor.py | +3/−1 |
| [A] 小计 | | **+123/−21（net +102）** |
| [B] 脚本/测试/文档 | scripts/ops/allocation_decision_audit.py（新 186 行）、tests/unit/test_r140（新 402 行）、test_focus_blacklist_fallback.py（+10）、docs（本文件 73 行＋红证 48 行） | 不入 [A] 口径 |
| config | config.yaml（仅本批注释 hunk +5/−4；give_back 外来 WIP 不计） | +5/−4 |
