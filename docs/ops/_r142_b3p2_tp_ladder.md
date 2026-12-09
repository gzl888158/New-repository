# r142 B3-P2 批次：阶梯 TP 对齐 MFE 分布（fixed-pct 档位＋小资金单档近 TP＋审计 tp 口径）

- 依据：r134 §4 P2（near 0.6×TP→固定 0.5–0.8%；mid 1.2–1.5%；far ≥2% 仅尾仓；保留 `min_tp_cost_mult=3.0`；
  小资金张数不足退化为「单档近 TP＋移动止盈」；验收：TP 触发率 20.5%→≥35%、TP 族合计 ≥45%）。
- 状态：**不装载**（装载体等用户签字）；本批只改代码/配置/测试/文档，不动引擎/看板/watchdog。
- 红证：`docs/ops/_r142_red_proof.txt`（HEAD 44484b3 上 19F/10P；10 通过项均为向后兼容保留项）。

## 1 勘察（三处阶梯实现）

| 位置 | 角色 | 现状 |
|---|---|---|
| `core/conditional_order_manager.py::place_staged_take_profit` | 交易所条件单真路径 | 硬编码 near=0.6×range / mid=base_tp / far=1.5×range；配比 0.40/0.50/0.10 |
| `core/adaptive_tp_sl_engine.py::_staged_levels/_staged_take_profit` | 引擎信息口（看板/日志） | ratio×tp_pct；不读固定距离 |
| `execution/order_executor/_tp_sl_management.py::_place_staged_take_profit` | 包装层（管理器优先，异常回退直连） | 回退分支重复硬编码 0.6/1.0/1.5 + P17 市价防护 |

Live 30d 出场分布（只读 DB 复算，n=117）：tp_direct=24（take_profit 11＋tp_tp1 10＋tp_tp2 3）＝**20.5%**；
TP 族（tp_direct＋partial 13＋trailing 11）＝**41.0%**。与 r134 逐位一致。

## 2 设计

1) **config.yaml** `adaptive_tp_sl.staged_tp.levels` 增加可选 `pct`（距入场固定比例）：
   near `0.006`（0.6%，带内 0.5–0.8%）/ mid `0.0135`（1.35%，带内 1.2–1.5%）/ far `0.022`（2.2%，≥2% 仅尾仓）；
   close_ratio 维持 0.4/0.5/0.1。缺 `pct` 回退旧 ratio×tp_range 口径（向后兼容）。
2) **引擎**：解析仅在配置存在 `pct` 时加入该键（不破坏旧 `_staged_levels` dict 等值测试）；
   `_staged_take_profit` 有 pct 用固定距离、无则 ratio 回退；输出 schema 不变。
3) **管理器**：新增 `resolve_staged_tp_levels(entry, base_tp, side) -> [(price, close_ratio, stage)]`
   （pct 优先、ratio 回退；3 档命名 near/mid/far，其余 stage_N）；`place_staged_take_profit`
   改为走 resolver 出档与配比；保留逐档：张数取整>0、价格相对 entry 方向性校验、`_tp_stage_edge_ok`（0.3% 费用门槛）。
4) **小资金**：`allocate_staged_quantities` 总张数<档位数时由 r121「每档 1 张」改为**全部给近档**
   （1 张→[1,0,0]，2 张→[2,0,0]）；0 量档在放置时被跳过 ⇒ 单档近 TP 全量出。r121 的 2 张 [1,1,0] 语义被替代，
   测试同步更新并注明。尾随兜底沿用外部既有保本/移动系统（P3 再强化）。
5) **包装层回退分支**：管理器存在时复用 resolver 出档（异常才退回旧硬编码）；P17 市价防护改为逐档通用
   （long 1.002+0.001×i / short 0.998−0.001×i，i=档序）。
6) **审计脚本扩展**（`scripts/ops/exit_arbiter_audit.py`）：
   - `TP_BASELINE_SCHEMA="tp_ladder_baseline.v1"`；`tp_summary(rows)` 输出 total/tp_direct/tp_family/tp_trigger_share/tp_family_share；
   - `tp_verify_rc(summary, baseline=_MISSING, target_trigger=0.35, target_family=0.45, tolerance=0.0)`：
     基线显式缺失→2（fail-honest）；触发率或 TP 族低于目标−容差→1；否则 0（≥ 语义，恰等达标通过）；
   - CLI 增加 `tp-baseline` / `tp-verify`（默认基线 `data/_tp_ladder_baseline.json`）。

## 3 验收对照（装载后观察窗）

| 指标 | 现状（30d live 复算） | 目标 | 验证方式 |
|---|---|---|---|
| TP 触发率（任意档） | 20.5%（24/117） | ≥35% | `python scripts/ops/exit_arbiter_audit.py tp-baseline` 建档 → 窗后 `tp-verify` rc=0 |
| TP 族合计出场占比 | 41.0%（48/117） | ≥45% | 同上（tp-verify 双指标） |
| 费用门槛 | min_tp_cost_mult=3.0 | 保留 | config pin 测试 |
| 小资金 | 2 张 [1,1,0]（r121，近档仅 1 张） | 单档近 TP [2,0,0] | 单测＋放置集成测试 |

## 4 风险与边界

- near 档由「0.6×目标距离」（典型 0.3–0.9%）改为固定 0.6%：距离更可预期；快速行情下 near 触发价可能高于入场瞬间市价被
  OKX 51279 拒单——逐档 fail-open 跳过（较旧口径距离更远，拒单率预计不升）。
- 目标距离 <2.2% 时 far 档价可能越过 base TP：方向仍为盈利止盈，无正确性问题；引擎信息口不再保证
  entry<档位<take_profit（仅 pct 配置生效后，属预期展示差异）。
- 本批不改 local EnhancedStopLoss 动态止盈（tp_tp1/tp_tp2 族），归 P3。
- 外来 r118 WIP（config give_back hunk＋8 个 orchestration py＋`_r118_*` 文档）不触碰不代提交；
  config.yaml 编辑须选择性暂存，仅提交 staged_tp pct 与注释两处 hunk。

## 5 测试清单（`tests/unit/test_r142_b3p2_tp_ladder.py`，21 用例）

config 4（pct 档位/带宽/min_tp_cost_mult 保留/注释去 stale）＋引擎 5（pct 解析、旧 dict 等值、long/short 出档、ratio 回退）
＋resolver 4（long/short/回退/两档命名）＋费用门槛 1＋小资金分配 3（1/2/常规不变含合计不变式）
＋放置集成 4（long 3 档价量、short、2 张单档、far 低于门槛被跳过）＋审计 3（117 行基线复算、rc 语义、schema 常量）
＝21（另 test_r121 2 张期望更新为 [2,0,0]，均为本批新增/修改）。
