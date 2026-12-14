# r176（T2.1）regime 三链归一：单一解析链 + 来源标注

日期：2026-12-14　｜　阶段：2（自适应调度）首子项　｜　基线：r175 收口提交 `076f4b8`（引擎运行 `06c74a9`）
　｜　状态：代码+测试+文档完成，全量回归与装载验收见文末补录。

## 一、现场与根因

阶段 2 任务口径（计划原文）：「T2.1 统一 regime 口径：main/detector/arbiter 三套 regime 判定归一
（当前可互相矛盾）。验收：同一时刻三处 regime 一致。」T0 审计补充：「归一后应补 regime 来源字段再审计。」

勘察证实三条消费链各自解析、口径可矛盾、审计断链：

1. 主引擎 `MarketRegimeEngine.get_regime/get_symbol_regime`：融合链 = arbiter → detector（经
   `_coerce_detector_regime` 归一到主引擎词表）→ 原生。检测器词表被归一后才下游可见。
2. 门控 `RegimeGate._resolve_regime_info`：原链 = arbiter → **检测器原始输出（未归一）** → 引擎全局。
   检出器 `high_volatility` 不在门控任何风险档（默认放行），而同刻引擎已归一为
   `extreme_volatility`（应只平不开）——同一时刻两处结论相反的结构性风险。
3. 仲裁器 `RegimeArbiter.arbitrate`：输出无来源字段；`log_regime_switch` 的 reason 只有
   regime/confidence/phase，REGIME_SWITCH 行与 conflicts.jsonl 事后无法分辨该次判定出自
   consensus / 加权 / 接管 / 回退。

## 二、变更（行为增量仅标注，判据不变）

新逻辑全部落新模块，存量门禁文件净变短（复杂度 [B] 零新增，见 §四）：

- **新增 `services/regime_provenance.py`**（唯一解析链与来源标注）：
  - `regime_source` 词表：arbiter_consensus / arbiter_weighted_main / arbiter_weighted_detector /
    arbiter_detector_reversal / arbiter_main_fallback / arbiter_unavailable / detector_direct /
    main_engine_native / main_engine_symbol / main_engine_global / gate_arbiter / gate_detector_raw，
    另 Agent 侧 ADX 合成为 `adx_synthesized`；
  - `regime_components = {main, detector, detector_mapped}`：冲突时逐字段证伪；
  - `resolve_fused_regime(engine)`：arbiter → detector（经 `_coerce_detector_regime` 归一）→ None；
  - `resolve_gate_regime(gate)`：arbiter → **引擎融合**（词表归一）→ 检测器原始（末级降级，显式
    `gate_detector_raw`）；每级合入 `apply_symbol_freshness`（D1-a 语义不变）；
  - 仲裁四分支（conflict / consensus / main_fallback / minimal）从 `regime_arbiter` 逐字迁入，
    仅补来源标注；`_num` 与 `_safe_float` 同义（NaN/Inf 回退默认值）。
- `services/market_regime_engine.py`：`_get_fused_regime` 一行委托；原生/symbol/global 三处返回
  分别 `tag(...)` 为 `main_engine_native / main_engine_symbol / main_engine_global`。
- `services/regime_gate.py`：`_resolve_regime_info` 一行委托 `resolve_gate_regime`；门控不再直接
  消费未归一检测器词表（历史分歧点消除）。
- `services/regime_arbiter.py`：四个组装方法体替换为一行委托；unmapped 回退把检测器原始词表
  带入 `regime_components.detector`。615 → 514 行。
- `core/_agent_market.py`：`_get_fused_regime_data` 迁至新模块 `core/_agent_market_regime.py`
  （data_stale 卫生门控、ADX/DI 合成逐字保留），并透传 `regime_source`；`_select_active_strategies_impl`
  将其写入 `log_regime_switch(..., source=...)`。505 → 447 行。
- `execution/order_attempt_tracker.py`：`log_regime_switch` 增参数 `source: str = ""`，reason 追加
  ` source=…`（纯观测，不影响任何交易路径；该文件属既有 [B] 违规，数值 +20→+28 平移）。

无 config/.env 变更；无下单/撤单/划转；未触碰暂停/L0/shadow/手动仓。

## 三、验收（先红后绿）

新增 `tests/unit/test_r176_regime_unification.py`（19 项），覆盖：
A. 仲裁器六个来源分支（consensus / weighted_detector / weighted_main / reversal 接管 /
unmapped 回退带原始检测器词 / 主引擎不可用 → arbiter_unavailable）；
B. 引擎全路径来源（native / symbol / global / detector_direct / arbiter 融合）；
C. **同一时刻三处一致**（arbiter.arbitrate / engine.get_symbol_regime / gate._resolve_regime_info
同 regime 同 source，含 weighted_detector 场景）；arbiter 缺席时 gate 必须走引擎融合而非检测器原始
`high_volatility`；gate 末级降级显式 `gate_detector_raw`；
D. 审计链：REGIME_SWITCH reason 含 `source=`；Agent 融合数据透传来源；ADX 合成标 `adx_synthesized`。

- 红证：实现前 `19 failed`（KeyError 'regime_source' 等），输出 `docs/ops/_r176_regime_unification_red.out`。
- 绿证：实现+重构后 `19 passed`（3.26s）。
- 定向回归（regime 域 + agent/止损 + 相邻消费者，60 文件，BelowNormal）：
  **900 passed / 0 failed，73.73s**，输出 `docs/ops/_regression_20261214_r176_targeted.out`。

## 四、门禁

- 复杂度冻结（`scripts/complexity_freeze.py`）：exit 1 属长期已知红（[A] 总 LOC +6284，含本批两个新
  模块；新增逻辑按项目纪律落新模块）。**[B] 违规条目集与 HEAD 逐条一致 46=46、新增 0、消失 0**；
  `order_attempt_tracker` 为既有条目仅数值平移；触碰的四个冻结文件全部短于基线（615→514、
  505→481、1497→1483、505→447），不产生新条目。输出 `docs/ops/_regression_20261214_r176_complexity2.out`。
- 架构指标（`scripts/architecture_metrics.py`）：**PASS**，包 21、环 1，无新 fan-out 边
  （provenance 位于 services 内部互导不计边；core→services 已在基线）。输出
  `docs/ops/_regression_20261214_r176_arch2.out`。

## 五、遗留与下一步

- `resolve_gate_regime` 末级 `gate_detector_raw` 仅在仲裁器与引擎双双不可用时出现，仍属未归一
  词表——保留原降级语义，但已带显式来源可供审计；如需彻底拒绝可另立批次评估。
- `annotate_conflict` 保留为公共 API（现由 `resolve_conflict` 内联判定来源），无调用方。
- 全量回归与装载验收：见下节补录（停机窗内执行）。
- 下一步按序：T2.2 多币候选池影子/暂停安全窗口方案（先报方案不动代码）。

## 六、补录：全量回归与装载验收（2026-12-14 11:04–11:15）

- **窗口**：`stop.py` 11:04:49 停栈（port 8080 释放、`app.lock` 清除、引擎 11172 退出）→ 停机窗内全量回归 →
  `start.py` 11:13:53 拉起（引擎 23328）。
- **全量回归**：`pytest tests -q --ignore=tests/integration/test_capital_integration.py` →
  **4 failed, 8932 passed, 72 warnings / 509.24s**；4 红与 `docs/ops/_r146_base_known_reds.txt` 逐条一致
  （complexity [A]、r74/r77 普查、r85 killswitch），无新增红。输出 `docs/ops/_regression_20261214_r176_full.out`。
- **父子链**：watchdog 32776→27132、engine 23264→23328、dashboard 26776→1652；
  `data/app.lock`、`heartbeat.pid`、日志 `pid=` 三处均为 23328；8080 LISTENING（HTTP 200）。
- **指纹**：`data/boot_fingerprint.json` = commit `6809e78`、`tree_clean=true`、`dirty_count=0`、`config_dirty=[]`。
- **运行态**：`OKXQT_SHADOW_MIRROR=off`（实盘）、kill_switch off、paused=False、回撤≈0
  （`drawdown_basis.engine_denominator='effective_peak'`）；启动至 11:15 零 Traceback、零 `order_placed`。
- **r176 实盘证据**：boot 后 REGIME_SWITCH 4 行 reason 全部带 `source=`——SUI `arbiter_consensus`、
  ARB `arbiter_weighted_main`、XRP/ETH `arbiter_main_fallback`（审计链生效，口径可事后证伪）。
- **只读探针（11:14:21，exit 0）**：totalEq=30.8301；持仓 1 笔 XRP short `-0.07`（11:04:44 grid 限价开仓，
  停栈前 5s；boot 对账识别为框架外持仓→自动登记 manual_override 白名单并跳过处置，未平仓）；
  挂单 0；条件单 1 笔（XRP SL buy 0.07 @0.7938，交易所侧仍有效）。
- **预期内启动日志**：`#486 权益未可信` 首 tick 跳过处置（r175 设计）；`#174 mgnRatio 量纲门禁`（既有）；
  orphan_position ERROR/CRITICAL 为上述 XRP 停栈间隙仓，登记保护后不再动作；
  停栈笔记「在途 2 笔，dirty_orders 关闸 ≤608s 自愈」属既有 `stop_inflight` 机制。
- **残余风险**：① 该 XRP 仓已被登记为手动白名单，引擎不再接管（SL 在交易所侧），去留由用户决定（D5 只告警）；
  ② `gate_detector_raw` 末级降级仍为未归一检测器词表（带显式来源，待评估是否彻底拒绝）。
