# P0-4 依赖解耦方案（core ↔ risk / execution）

## 1. 现状矩阵（dependency_guard --report）

| 方向 | 次数 | 性质 |
|---|---:|---|
| core → risk | 37 | 正向（编排调用风控） |
| core → execution | 12 | 正向 |
| execution → core | 35 | **反向** |
| execution → risk | 2 | **反向** |
| risk → core | 8 | **反向** |

反向边合计 **45 次 / 15 个不同模块**。

## 2. 根因

`core` 包同时承载两类职责：

1. **基础设施**：`okx_client`、`models`、`enums`、`event_id`、`direction_unifier`、
   `signal_flow_stats`、`unified_layer`、`order_state_machine`、`enterprise_sync`、
   `mini_backtester`、`capital_attrition_analyzer`、`capital_utilization_engine`、
   `order_fingerprint_masker`；
2. **编排层**：`core/scheduler`（26 条正向边）与 `core/quant_agi_orchestrator`（10 条）。

`risk`/`execution` 依赖的是第 1 类底层模块，而第 2 类编排层又反过来依赖 `risk`/`execution`，
于是包级形成环。

## 3. 目标架构

```
orchestration/           # 编排层（从 core 迁出）
  scheduler/
  quant_agi_orchestrator/
      │
      ├──> risk/  ──┐
      ├──> execution/ ──┤──> kernel/   # 共享底层（从 core 下沉）
      └──> kernel/  ─────┘        │
                                  └──> utils/ (无反向依赖)
core/                    # 保留兼容 shim（re-export），外部 import 不变
```

解耦后：`risk -> core` 与 `execution -> core` 变为 0，环消失。

## 4. 分步实施（每步独立验收）

### 第 1 步（已完成）：冻结反向依赖
- `scripts/dependency_guard.py` + `scripts/dependency_baseline.json`（45 次 / 15 key）
- CI 增加门禁；新增或加重的反向依赖直接失败，减少视为解耦进展。

### 第 2 步：`kernel/` 下沉（3 批）
按反向边频次从低到高迁移，每次迁移：
1. 物理移动模块到 `kernel/x.py`（内部 import 改为 `kernel.`）；
2. `core/x.py` 保留兼容 shim：`from kernel.x import *`（或显式 re-export）；
3. 改所有反向调用方 import 到 `kernel.x`；
4. `dependency_guard` 反向边应下降，全量测试通过。

批次建议：
- **2a（低频）**：`order_fingerprint_masker`、`order_state_machine`、`mini_backtester`、
  `capital_attrition_analyzer`、`capital_utilization_engine`（反向边 5 次）
- **2b（中频）**：`enterprise_sync`、`signal_flow_stats`、`unified_layer`、`event_id`（13 次）
- **2c（高频，需评估 fan-out）**：`direction_unifier`（23 次）、`models`/`enums`（风险模块到处引用）

### 第 3 步：编排层迁出（`orchestration/`）
- 移动 `core/scheduler`、`core/quant_agi_orchestrator` 到 `orchestration/`；
- `core/scheduler/__init__.py`、`core/quant_agi_orchestrator/__init__.py` 保留 shim re-export；
- 更新 `main.py`、`dashboard`、`tests` 中直接引用子模块的路径（需先盘点）。

验收：`dependency_guard --report` 中 `risk->core`、`execution->core` 均为 0；
`core -> risk/execution` 仅剩 shim 层（或归零）。

## 5. 风险与回滚

- 模块移动会触发大量 import 变更，**每批必须全量回归**（当前基线 4604 测试）；
- shim 层保证外部调用方零改动，回滚只需把文件移回并恢复 shim；
- 第 2c/3 步涉及 >20 个文件的引用面，建议在低波动时段执行并保留部署回滚点。

## 6. 进度记录

| 步骤 | 状态 | 反向边 |
|---|---|---:|
| 冻结基线 | ✅ 2026-10-26 | 45 |
| kernel 2a（5 个低频模块 + core 别名 shim） | ✅ 2026-10-26 | **36** |
| kernel 2b（enterprise_sync/signal_flow_stats/unified_layer/domain_events） | ✅ 2026-10-26 | **26** |
| kernel 2c（direction_unifier/enums/models/log_redactor/event_id） | ✅ 2026-10-26 | **2** |
| profit_optimizer 下沉 kernel（消除 execution→risk） | ✅ 2026-10-26 | **0** |
| 编排层迁出（`orchestration/`：scheduler + quant_agi_orchestrator） | ✅ 2026-10-30 | **0** |

迁移结果（2026-10-30）：
- `core/scheduler/`（11 文件）→ `orchestration/scheduler/`；`core/quant_agi_orchestrator/`（17 文件）→ `orchestration/quant_agi_orchestrator/`；
- 全仓 63 个 .py 的 import 路径一次性切换（生产 9 文件、测试 54 文件），**未保留 shim**：`core` 因此不再依赖 `orchestration`，包级环保持 0（若保留 re-export shim 会新增 `core ↔ orchestration` 环，与门禁目标冲突）；
- 门禁口径同步：`complexity_freeze.PRODUCTION_DIRS` 增加 `orchestration`，避免迁出的 28 文件脱离统计；
- 复杂度基线 `--update` 留痕：文件 402→403、LOC 219258→219259（+1 仅 `orchestration/__init__.py`），超长函数 74 不变（迁移不改函数体）；
- 架构基线 `--update` 留痕：`orchestration` fan-out=15 / fan-in=1（顶层编排包语义使然），`live` 新增依赖 `orchestration`（原为 `core.scheduler`）；
- 全量回归 4757 passed；四门禁 PASS（环=0、反向边=0、阻塞 REST=0）。

> 结论：`risk -> core` 与 `execution -> core` 反向边已归零，core↔risk、core↔execution 的包级环已断开。
> 仅剩 `execution -> risk::risk.profit_optimizer`（2 次），属 execution↔risk 这一独立方向，
> 建议后续用接口注入（`kernel/interfaces.py` Protocol）消除，不在本轮 core 解耦范围内。
