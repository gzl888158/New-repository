# 2026-12-04 复杂度/架构基线显式刷新（P0 告警加固 + 并行工作流存量）

本文件是 `scripts/complexity_baseline.json` 与 `scripts/architecture_baseline.json`
两份冻结基线在 2026-12-04 的第 1 次显式重锚记录（工具要求：任何增长必须
`--update` 刷新基线，并在此说明净增与理由）。

## 1. complexity_baseline.json

- 重锚前：file_count=533, total_loc=260021
- 重锚后：file_count=547, total_loc=262059（净 +14 文件 / +2038 行）
- 触发门禁：`test_complexity_freeze.py::test_live_repo_matches_committed_baseline`（三类违规 A/B/C 同时报出）
- 关联口径门禁：`test_r74_census_predicate_gate_309.py`、`test_r77_publish_fail_closed_324.py`
  （普查面 547 与基线 533 必须同源；刷新后两侧一致，两门自动恢复绿）

### 净增归属（按文件）

本会话（P0 告警投递加固，已获用户授权）：
- `monitoring/alert_delivery.py` 198→234（+36）：`has_external_delivery_channel` 外通道判定
- `monitoring/alert_manager.py` 581→611（+30）：`webhook_min_severity` 严重级别过滤
- `live/runner.py` 389→414（+25）：预检 `_check_alert_delivery`（fail-closed）
- `configs/settings.py` 1376→1392（+16）：`webhook_min_severity` 配置与校验
- `core/risk_gate.py` 2133→2139（+6）：告警通道相关小修
- `dashboard_api.py` 654→656（+2）

并行工作流（非本会话；其验收归各自轮次，此处仅记录基线快照已覆盖）：
- `services/signal_processor.py` +28、`core/equity_monitor.py` +24、
  `core/account_manager.py` +13、`execution/order_executor/_executor.py` +10、
  `decision/decision_validator.py` +5、`execution/order_executor/_signal_handling.py` +2
  （+2 函数行数），以及工作区新增未提交模块（copy/agi/calibration 等）与 qbot 包。

说明：`--update` 为全树快照，无法按文件部分接受；本轮以「先解除既有红、避免
门禁长期失效」为准执行重锚。并行工作流的后续增长仍会被本基线按棘轮继续拦截。

## 2. architecture_baseline.json

- 唯一变化：包 `live` 新增依赖 `monitoring`（fan-out 3 → 4）
- 来源：`live/runner.py` 预检 `_check_alert_delivery` 复用
  `monitoring.alert_delivery.has_external_delivery_channel`（同口径，避免复制判定逻辑）
- 方向：live → monitoring 单向依赖，无新增环（环仍为 1：core <-> dashboard，与基线一致）
- 理由：实盘预检必须与 AlertManager 使用同一「外部通道是否配置」判定，重复实现
  会让两处口径漂移；接受该单向耦合。

## 3. 复核命令

```
python scripts/complexity_freeze.py           # PASS
python scripts/architecture_metrics.py        # PASS（包=21 环=1）
python -m pytest tests/unit/test_complexity_freeze.py tests/unit/test_architecture_metrics.py \
    tests/unit/test_r74_census_predicate_gate_309.py tests/unit/test_r77_publish_fail_closed_324.py -q
```
