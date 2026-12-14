# r177（T2.2）多币候选池：代码+测试批次（未装载，等 Phase 1 发令）

日期：2026-12-14　｜　阶段：2（自适应调度）第二子项　｜　依据：用户拍板「池 {XRP,SUI,ARB} /
影子窗 24h / 仅放 symbol 门 / 5 条回滚阈值 / 先代码+测试后装载」（推荐项全采纳）
　｜　方案：`docs/ops/_r177_t22_candidate_pool_plan.md`（Phase 0 重放基线
`docs/ops/_r177_pool_replay_20261214.json`）
　｜　状态：**代码+测试+门禁完成，未装载**。未改 config/`.env`、未重启引擎（23328 继续运行）。

## 一、变更

- **新增 `kernel/focus_candidate_pool.py`**（82 行，纯判定，fail-closed）：
  - `CandidatePool.from_config(cfg, provider_getter)`：解析 `candidate_pool_mode` /
    `candidate_pool`（裸币名，接受字符串单元素；合约全称按 `_base` 归一）；
    关闭 / 空池 / 解析异常 → 池关闭，调用方行为与旧实现逐字节一致。
  - `allows(base)`：池外 / 未启用 → False；黑名单每次调用**活取**（provider 经 lambda
    注入，后置 `set_blacklist_provider` 立即生效）；提供器异常 → 拒绝池路径
    （fail-closed；聚焦币不受影响，AUTO 黑名单递补语义不变）。
- **`core/capital_adaptive_allocator.py`**（692→701 行，净 +9，均为接线不含业务逻辑）：
  - `__init__` 构造 `CandidatePool`（provider_getter 闭包读取 `_blacklist_provider`）；
  - `_evaluate_open_core` 增加 `pool_pass`：**仅**放宽 symbol 门
    （`... and base != focused_symbol and not pool_pass → symbol_not_focused`）；
  - 池放行返回 `(True, "allow_pool")`；聚焦币放行仍返回 `(True, "")`。
  - 不变量：`strategy_not_focused`、`single_position_limit`、held 死锁防御、
    `no_eligible_symbol`、饥饿旁路全部原序原判据。
- **审计**：`allocation_decisions.jsonl` 现有字段即可分辨池放行
  （`allowed=true & reason=allow_pool`），**schema 仍 `allocation_decision.v1`**；
  `allocation_decision_audit.py` 按 allowed 布尔计数、`signal_processor` 仅拒绝时消费
  reason（均已核对）→ 无兼容风险。

## 二、验收（先红后绿）

- 新增 `tests/unit/test_r177_candidate_pool.py`（18 项）：A. `CandidatePool` 策略对象
  8 项（默认关/坏类型/空池/字符串池/归一/黑名单活取/提供器异常 fail-closed）；
  B. 门控 10 项（mode off 逐字节等价、池放行 allow_pool、池外拒、黑名单拒、策略门/
  单仓上限/死锁防御不变、非聚焦模式不变）；C. 审计 1 项（落盘 reason=allow_pool、schema 不变）。
- **红证**：临时以 stash 回退 allocator 接线（新模块与测试在位），
  **5 failed / 13 passed**（门控与审计测试失败：池放行未生效），
  输出 `docs/ops/_r177_candidate_pool_red.out`；随后 `stash pop` 恢复。
- **绿证**：恢复接线后 **18 passed（2.45s）**。
- **定向回归**（14 文件：r177 + focus/allocator + r84/r140/r160 + capital_config +
  config_consistency + 197 配置键 + open_chain + r396 min_notional + r147 shadow_intent +
  r122 pause_open + r86 L0；BelowNormal）：
  **208 passed / 0 failed，40.22s**，输出 `docs/ops/_regression_20261214_r177_targeted.out`。

## 三、门禁

- 复杂度冻结：**`[B]` 违规条目集 46=46、新增 0、消失 0**；`capital_adaptive_allocator`
  属既有条目，数值 611→701 平移（r176 后基线 692，本批 +9）；`[A]` 264597→270972
  （+6375）属长期已知红（含本批新模块）。输出 `docs/ops/_regression_20261214_r177_complexity.out`。
- 架构指标：**PASS**，包 21、环 1（基线环 1）；kernel fan-in 13 不变，无新 fan-out 边。
  输出 `docs/ops/_regression_20261214_r177_arch.out`。

## 四、安全边界与下一步

- 本批**未**触碰：config.yaml、`.env`、暂停/L0/shadow、运行中引擎（23328）、
  手动仓（XRP manual_override 与交易所侧 SL）。
- 下一步（Phase 1，等用户发令）：用户把 `.env` 的 `OKXQT_SHADOW_MIRROR=off` 改为 `shadow`
  → 代理最小停机窗装载（stop → config 备份+diff → `candidate_pool_mode: true` → start）
  → 24h 影子窗口按方案 §四验收/中止条件执行。
- 回滚：Phase 2 任一阈值触发 → `candidate_pool_mode: false` + 最小停机窗重启（≤2 分钟）。
