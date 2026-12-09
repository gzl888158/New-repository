# r144 B3-P4 批次：成本前置期望门槛（期望<1.5×p90成本 拒绝/降档＋追价衰减档）

- 依据：r134 §4 P4（下单前用 fill_quality p90 滑点＋taker 往返＋资金费做期望值门槛，与
  `min_tp_cost_mult` 同源数据；期望 <1.5×成本拒绝或降档；入场侧对「SL 族 MFE p50 0.29%」
  的追价信号加衰减。验收：成本/毛利 30d 88.3%（全期 44.1%）→ ≤30%；SL 出场中
  「从未先盈利」占比 80.0% → ≤40%）。
- 状态：**不装载**（装载体等用户签字）；本批只改代码/配置/测试/文档，不动引擎/看板/watchdog。
- 红证：`docs/ops/_r144_red_proof.txt`（HEAD d72ce7d 上 **25F/1P**；唯一通过项为
  「缺省不注册 ev 门」的向后兼容断言）。
- 提交：`3c0ffee`（10 files +987/−17）。

## 1 勘察（成本数据源与既有门禁）

| 组件 | 现状 | P4 关系 |
|---|---|---|
| `core/roundtrip_cost.py` | 已实现成本模型：中位/p75 成本率＋14d 净期望；`entry_verdict` 仅 grid 消费 | **扩展**：p90 成本率＋`ev_verdict` 判定梯 |
| grid `_check_cost_viability`（AGI-Enh1） | spacing×cost + 净期望锁（fail-open） | 双门并存，口径同源不冲突（ev 门为全局兜底） |
| trend 费用门（`_entry.py`） | 仅 taker×2 往返 vs 预期毛利（不含滑点/价差/资金费） | 保留；其后叠加真实成本 EV 门 |
| trend 追单铁则 `_detect_chase` | 单根K线≥3%/8% 或 ≥1.5×ATR → 硬拦截（无中间档） | **分级**：新增 mild 衰减档，hard 不变 |
| scalping 滑点门 | 有效滑点/TP1 ≥0.5 禁用、≥0.3 降权×0.5 | 保留；EV 门叠加（降档取积） |
| `decision/churn_budget.py` | 换手预算（流量而非期望值） | 不重叠（笔数 vs 每笔期望） |

30d live 基线（只读 DB 复算，n=117，与 r134 逐位一致）：成本 4.5230 / 毛利 5.1236 →
成本占比 **0.8828**；SL 族 20 笔，`mfe_usdt≤0`（从未先盈利）16 笔 → **0.8000**。
分策略 30d：ema_trend 34 笔（成本 0.1421%/毛利 0.2509%，止损 11/从未先盈利 8）、
grid 39（0.1412%/0.5229%，2/2）、trend 31（0.1399%/0.1318%，2/1）、scalping 5、spot_grid 5。

## 2 设计

1) **成本/期望口径**（`core/roundtrip_cost.py`）：
   - `CostSample.cost_rate_p90`＝已实现成本率（fees+slippage+spread+funding）/全名义的 0.90 分位；
     prior 分支取 `prior×1.5`；旧字段（median/p75）不变，positional 构造向后兼容。
   - 期望＝14d 窗口的**中位净期望率**（状态量短窗，避免被 45 天前负期望锁死）。
2) **判定梯**（纯函数 `ev_gate_verdict`，`ratio=期望/成本_p90`）：
   `ratio<reject_mult(0.5)` → reject；`[0.5,1.5)` → degrade（仓位 ×0.5）；`≥1.5` → pass。
   无数据/先验/样本<20 一律 pass（fail-open，与既有门禁语义一致）；`EvVerdict` 输出
   action/reason/ratio/edge_bps/cost_bps/samples/source/degrade_factor。
3) **公共闭包**（`decision/ev_gate.py`）：只拦开仓（`is_close_signal` 豁免、伪来源豁免），
   reject → `EV_COST_GATE` error（60s/symbol 限频日志）；degrade 由策略层按数量落地。
   `validator_factory` 仅当 `anti_harvest.ev_gate.enabled: true` 才注册（缺省零行为变化）。
4) **策略层降档**：trend `_entry_ev_gate`（拒绝 return／降档 quantity×0.5＋指标）；
   scalping 同一助手（滑点降权之后叠加，双重衰减取积；拒绝 `record_filter ev_cost_gate`）。
5) **追价分级**（`strategies/trend/_positions.py::_detect_chase_level`）：hard 沿用原铁则；
   mild＝单根K线 ≥0.6×阈值 或 偏离 >1.0×ATR（config `chase_attenuation`，默认关闭、装载即开）；
   mild → 仓位 ×0.5（新指标 `trend_chase_attenuated_total`）。`_detect_chase` 保留为
   hard-only 包装（既有调用零变化）。
6) **审计**（`scripts/ops/exit_arbiter_audit.py`）：`EV_BASELINE_SCHEMA="ev_gate_baseline.v1"`；
   `ev_summary`（成本/毛利占比＋SL 从未先盈利占比）与 `ev_verify_rc`（基线缺失→2 fail-honest；
   超目标→1；恰等达标→0）；CLI `ev-baseline`/`ev-verify`（默认基线 `data/_ev_gate_baseline.json`）。

## 3 验收对照（装载后观察窗）

| 指标 | 现状（30d live 复算） | 目标 | 验证方式 |
|---|---|---|---|
| 成本/毛利占比 | 0.8828（全期 0.4411） | ≤0.30 | `python scripts/ops/exit_arbiter_audit.py ev-baseline` 建档 → 窗后 `ev-verify` rc=0 |
| SL 出场「从未先盈利」占比 | 0.8000（16/20） | ≤0.40 | 同上（ev-verify 双指标） |
| 数据同源 | — | 与 `min_tp_cost_mult` 共用已实现账本 | 复用 `RoundtripCostModel`（同源实现） |

## 4 风险与边界

- **门槛烈度**：trend 类 14d 中位净期望≈0（毛利 0.13% vs 成本 0.14%）→ 装载后 trend 开仓量
  预计显著下降——这是设计目的；若观察窗出现「近乎不开仓」，属预期行为，阈值调整走配置
  （target_mult/reject_mult），不需改代码。
- **小样本 fail-open**：14d 内 (策略,币种) 桶 <20 笔时门槛近似无效（保护性取舍，与既有门禁一致）。
- **grid 双门并存**：既有 spacing/期望锁（AGI-Enh1）在前，ev 门为全局兜底；两者数据同源，
  不会产生矛盾判定。
- **复杂度门**：冻结文件增长（roundtrip_cost +98、trend/_entry +41、scalping/_entry +33、
  trend/_positions +33、ev_gate 新文件 110）计入已知红 c04 归因，不 `--update`。
- 不改平仓链路与 profit_lock/EnhancedStopLoss（P3 已交付）；平仓/止损永不消费本门。
- 外来 r118 WIP（config give_back hunk＋8 个 orchestration py＋`_r118_*` 文档）不触碰不代提交；
  config.yaml 选择性暂存，仅提交 `ev_gate` 与 `chase_attenuation` 两处 hunk（已验证
  `git show HEAD:config.yaml` 不含 give_back hunk）。

## 5 测试清单（`tests/unit/test_r144_b3p4_ev_gate.py`，25 用例）

config 3（ev_gate 钉参/chase_attenuation 钉参/p90 字段）＋p90 口径 1＋判定梯 4（pass/degrade/reject/
fail-open 三态）＋模型口径 1（14d 窗＋p90 成本）＋校验闭包 4（拒绝/平仓豁免/pass 静默/异常 fail-open）
＋工厂 2（开启注册/缺省不注册）＋追价分级 4（hard/mild K 线/mild ATR/关闭还原）＋接线助手 3
（拒绝/降档/关闭）＋审计 3（summary 合成复算/rc 语义/CLI 往返）＝25。

邻接回归：churn_budget/roundtrip_cost/trend/scalping/grid/validator 共 193 例绿
（r144 25＋邻接 168）；dependency_guard PASS（违规 0）；architecture_metrics PASS（环 1=基线）。

## 6 全量回归收口

| run | 起点 | 结果 | 说明 |
|---|---|---|---|
| 首跑 | 3c0ffee | 8,711P/9F/0E/0S | c04 已知／c17 已知（3）／**c15 5F 新红** |
| 复跑 | 6a1aae0 | **8,715P/5F/0E/0S** | guard CLEAN@6a1aae0（0 个 .py 保存） |

- **c15 新红根因（已修复）**：新用例 `_run` 误用 `asyncio.get_event_loop().run_until_complete`；
  前序用例关闭默认循环后触发 `RuntimeError`（events.py:702），协程对象未 await 泄漏，
  连带 `test_r38_override_liveness_129` 泄漏断言失败（同源 5F）。改为 `asyncio.run(coro)`
  （6a1aae0，test-only +2/−2），同序复跑 `r38 + r144` 41P 全绿；复跑 c15 转绿。
- **复跑 5F 全归因**（证据 `docs/ops/_regression_20261209_181046_chunked_final.txt`）：
  c04＝复杂度冻结 [A] 264,597→268,408（+3,811）；**本批 +288 numstat 精确**
  （roundtrip_cost +98／ev_gate +80／validator_factory +6／scalping/_entry +33／
  trend/_entry +43−2／trend/_positions +41−11；scripts/tests 不入 [A]），不 `--update`；
  c10＝`test_param_opt_loop_offload::test_mc_phase_does_not_freeze_loop` 事件循环滞后
  321.3ms>250ms 阈值的负载时序 flake（同一桶首跑绿；单文件隔离复跑 8 passed/15.41s；
  本批只改测试文件无因果）；c17＝r74/r77 普查＋r85 killswitch（已知 3 红）。
- 对比 r143 收官 8,690P：**+25P 全为 r144 新用例，零新增不可归因红**。
