# r146 L8 批次：订单生命周期分段延迟埋点（单调时钟 latency_breakdown 入 trace/order_attempts；不装载）

- 依据：`docs/ops/_r133_b2_execution_chain.md` §2.3 L8——“生命周期/裁决器每段开头单调时钟打点，输出 `latency_breakdown` 到 trace/order_attempts，替代‘尾部归因’”。§2.1 口径：ack 预算 ≤5s（装载后 p50≤3s/p95≤5s），**post-trade 不计入 ack 预算**。
- 状态：**不装载**（引擎保持 b296747 / pid 28688 运行；本批只提交代码/测试/文档，不重启、不动看板/watchdog）。commit **4f8c18bd**（父 b296747，4 文件 +388/−23）。
- 约束遵守：L0/暂停保持（risk_status paused=True、repair_id=pr-605a9d5a9a4e、DD≈35.62%、kill_switch enabled=dashboard_web）；零下单/撤单/划转；shadow 相关代码**未动**（影子 0 样本问题另议，方案未定）。

## 1 实施（纯观测设施，不改任何交易分支）

新建 `execution/latency_trace.py`（71 行）：

- `STAGE_ORDER = (queue_wait, prelude, pretrade, risk, post_risk, submit)`——分段顺序即漏斗顺序；单段钳制 600s，NaN/负值归零，全部毫秒、3 位小数。
- `LatencyTracer(t0=入队单调时刻)`；`begin(stage)` 关闭上一段并开启新段（“每段开头打点”）；`finish()` 关闭最后一段并**冻结 total**（只到 submit 返回为止，post-trade 不计入——与 §2.1 ack 预算一致）；未 finish 时 `snapshot()` 也给“截至当前 total”，保证中途拒绝事件仍带总耗时。

接线（`execution/order_executor/_executor.py`，+81/−20）：

| 位置 | 动作 |
|---|---|
| `execute_order` | 入队前 `order_data["_latency_queued_at"] = time.monotonic()`（队列等待从此刻起算） |
| `_execute_order` | 取出时消费 `_latency_queued_at`、清陈旧 `latency_breakdown`，建 tracer 并 `begin("queue_wait")` |
| `_execute_order_impl` | 各段开头推进 `prelude → pretrade → risk → post_risk`；`finally` 收敛 finish＋日志 `[LATENCY] trace= symbol= strategy= breakdown=<紧凑JSON>` |
| `_submit_and_finalize` | shadow 分支之后 `begin("submit")`；`_submit_order` 返回即 `finish()`（成功/失败都在 finally 再兜底一次，幂等） |
| `_record_successful_submit` / 超时回写 | ORDER_PLACED 载荷新增 `latency_breakdown`（含 total） |
| 拒绝路径 | `build_rejected_payload` 附带当时快照（前缀分段＋截至当前 total） |

落库（`execution/order_attempt_tracker.py`，+22/−3）：`order_attempts` 增加 `latency_breakdown TEXT` 列（幂等迁移，旧库自动 ALTER）；`event_to_row` 20 列（原 19＋latency 末位）；dict→紧凑排序 JSON（上限 2000 字符），字符串透传，None 落 NULL。`log_regime_switch` 传 None 保持兼容。

观测纪律：所有埋点异常在 helper 内吞掉（`try/except: pass`），**不阻断下单/拒绝**；本批无任何交易行为变更。

## 2 红证先行（先红后绿）

- 新用例 `tests/unit/test_r146_latency_instrumentation.py` 5 条：placed 全分段（六段齐全、Σ≈total）/ rejected 部分分段（连续前缀、total≥Σ）/ `event_to_row` 20 元组 JSON / rejected payload 携带 breakdown / tracker 新库写入＋旧库迁移。
- 红：在 L8 前代码（b296747）上 **5 failed**（KeyError `latency_breakdown`、19≠20 列、no such column）——证据 `docs/ops/_r146_red_proof.txt`。
- 绿：commit 4f8c18b 上定向套件 **25 passed**（新增 5＋order_attempt_tracker 12＋r133 shadow 8），隔离 worktree 复跑，5.71s。

## 3 全量回归（commit 4f8c18b，隔离 worktree `_r146_verify`，避免写实盘 data/）

- 结果：**16 failed / 8,682 passed / 4 skipped / 758.74s**；完整输出 `docs/ops/_r146_regression_full.out`。
- 归因一（12 条＝环境缺失，非 L8）：隔离 worktree 无生产 `.env`（8 条 killswitch 族：test_kill_switch 4＋r84 磁盘面 4，权限门依赖 `KILLSWITCH_DISABLE_TOKEN`）、无 `data/manual_override_positions.json`（3 条白名单）、无 `data/risk_status.json`（1 条 r72 走 skip 分支时模块未 import pytest 的 NameError）。
  - 复跑验证：注入生产 `.env`（不落盘、不打印值）＋只读复制上述两个数据文件后，**16 passed**（4.25s）；证据 `docs/ops/_r146_env_parity_rerun.txt`。
- 归因二（4 条＝已知红，非本批引入）：在 L8 前基线 b296747 同 worktree 复跑，**同形状 4 failed**（证据 `docs/ops/_r146_base_known_reds.txt`）：
  - 复杂度冻结：基线为 r126 口径，b296747 已 +3397（267,994 vs 264,597），本批再 +151 → 268,145；52 条违规条目与基线完全同集，**零新增违规项**（无超长函数新增）。按 r144 先例**不 `--update`**，计入已知红。
  - r74/r77 普查分母：562（b296747）/563（4f8c18b）≠ 冻结基线 553——基线陈旧引起的口径分叉，与 L8 无关。
  - r85 写方普查：`qbot/live_runner.py` 额外写 L0 状态文件——存量已知红。
- 结论：**L8 引入的新增回归 = 0**。

## 4 本批复杂度净增（对照 L8 前 HEAD 实测）

| 范围 | 行数变化 |
|---|---|
| 生产总 LOC | 267,994 → 268,145（**+151**） |
| `execution/latency_trace.py`（新） | +71 |
| `execution/order_attempt_tracker.py` | 225 → 244（+19） |
| `execution/order_executor/_executor.py` | 2,349 → 2,410（+61） |
| 违规条目 | 52 → 52（零新增） |

（测试文件 +214 不计入生产 LOC；L8 前基线由 `_r146_base` worktree 在 b296747 上生成，生成件留存 `E:/新建文件夹/_r146_pre_l8_baseline.generated.json`。）

## 5 验收对照（§2.3 L8 口径）

| 要求 | 实现 | 证据 |
|---|---|---|
| 每段开头单调时钟打点 | `LatencyTracer.begin`：queue_wait（入队单调时刻）/prelude/pretrade/risk/post_risk/submit | `latency_trace.py`；定向 5P |
| 输出 `latency_breakdown` 到 trace | ORDER_PLACED 载荷＋拒绝 payload 携带（含 trace_id 对齐） | 定向用例 placed/rejected 2 条 |
| 输出 `latency_breakdown` 到 order_attempts | 新列（幂等迁移）＋20 元组落库＋日志 `[LATENCY]` | 迁移/落库用例 2 条＋tracker 既有 12P |
| 替代“尾部归因” | total 冻结于 submit 返回（ack 预算口径），分段可聚合出漏斗瓶颈 | `finish()` 幂等冻结；post-trade 明确排除 |
| 纯观测不改行为 | 埋点 helper 异常全吞；shadow 分支原样；无交易分支改动 | 全量回归零新增红；shadow 8P |

## 6 不装载 / 实盘安全证据（23:42 复核）

- 引擎仍为 **b296747 / pid 28688**（`data/boot_fingerprint.json`，dirty_py=[]、config_dirty=[]）——未装载 L8。
- `data/risk_status.json`：is_paused=True、DD 35.62%、repair_id=pr-605a9d5a9a4e；`data/kill_switch_state.json`：enabled=True（dashboard_web）。
- `data/orders.db`：装载后（23:05 起）新单 **0 行**；`data/shadow_mirror.jsonl` **不存在（0 样本）**——影子问题维持现状，未动 shadow 代码。
- 观察窗/装载动作全部待用户签字，本批不触发。

## 7 边界与待办

- 边界：引擎/看板/watchdog 未重启；零下单/撤单/划转；暂停、L0、交易所手动仓未动；外来 r118 WIP 不触碰不代提交。
- 待办：①L8 装载随下一轮签字执行（启动栈即生效，无需额外配置；验收看日志 `[LATENCY]` 与 `order_attempts.latency_breakdown` 聚合 p50/p95，对照 §2.1 预算 ≤5s / p50≤3s）；②影子 0 样本方案待用户拍板（本批未动）；③后续周排期 L1→L2→L3→L4。
