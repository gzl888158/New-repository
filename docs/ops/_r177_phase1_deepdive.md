# r177 Phase 1 深化：容量耦合、条件单保护矩阵与影子样本产出路径

日期：2026-12-14 12:27　｜　阶段：2 第二子项 Phase 1 窗口内深化（纯只读取证）
　｜　状态：影子窗口继续（起点 12:07:07）；本批未改任何配置/运行态。

## 一、结论摘要

1. boot 以来 **0 intents / 0 allow_pool / 0 委托**均为容量门的确定性结果，非 shadow 失效：
   全部 44 条开仓信号在 `signal_processor` 容量预检被拒（`position_capacity_full:2/2`），
   而 intent 落盘点在风控门入口（其下游）。
2. 容量释放需**至少一个仓位整体平掉**（部分 TP 不减计数）；唯一现实路径是 SUI
   （SL 9@0.583 = +0.97%，或 3 档 TP 全梯 -2.22%）。XRP 即使全部条件单触发也不会整体平仓。
3. 10 笔条件单**全部 `posSide=net + reduceOnly=true`**：任何残留条件单只减仓、不可能反向
   开仓（SUI 重复的全仓 SL 属无害冗余）。
4. **XRP 交易所侧 SL 覆盖仅 0.08/0.14（0.06 无保护）**——手动仓部分；强平价 1.1720（距
   +50%），即时风险低，去留/补 SL 仍由用户决定（never_touch，引擎不接管）。
5. 影子抑制点代码已核：`_executor.py` L1232–1247——record → `status=shadow_mode` 拒 →
   return（交易所零调用）；boot 以来 `[shadow] suppressed` 日志 0 条 = 尚无任何订单到达提交层。

## 二、容量门链条（证据）

- `trading.max_concurrent_positions = 2`（config.yaml；r150 21U 成长计划口径）。
- 计数源 `core/risk_gate.py::get_active_position_count`（L2024）：优先 L1 缓存持仓、回退
  OKX 直查；按「非零 pos 的仓位数」计 → 当前 SUI + XRP = 2/2。
- 仅拦开仓：`is_close_sig` 穿透（`signal_processor.py` L1016–1037，含容量查询失败的
  fail-closed `position_capacity_unknown`）。
- 自 12:07 全部 44 条 FUNNEL 拒绝 reason 均为 `position_capacity_full:2/2`；
  同时段 `[ema_trend] 开仓信号` 32 条（≈1.7/min），策略端信号流正常。

## 三、影子样本产出路径与量级预估

- 落盘顺序：信号 → **风控门入口记录 intent**（`signal_processor.py` L1429 `record_intent`，
  `_run_risk_check` 前，`execution/shadow_intent.py` L56–89）→ 分配层
  （`allow_pool` 可积累于 allocation_decisions）→ 提交层 shadow 拒单（`[shadow] suppressed`）。
- 容量释放前上述三者都到不了 → 当前 0 行全部可解释。
- 参照 12-10 影子窗（12h）：**1192 intents（99/h）**，池内 XRP 359 / SUI 302 / ARB 96
  （合计 64%）；策略分布 scalping 571 / ema_trend 424 / grid 175 / trend 21；
  verdict passed 156（13%）。→ 容量释放后按当前流量（~100 信号/h 量级）推算，
  24h 窗可积累数千 intent、allow_pool 分布足以对照重放基线。

## 四、条件单保护矩阵（12:26 原始字段取证）

`docs/ops/_r177_phase1_algo_detail.out`：全部 10 笔 `state=live`、`posSide=net`、
`reduceOnly=true`；历史查询 SUI/XRP 均 n=0（窗口内无任何触发/撤销记录）。

| 币 | 类型 | sz | 触发价 | 距 last（12:26） | 判读 |
|---|---|---|---|---|---|
| SUI | TP | 3 | 0.5738 | -0.62% | TP 阶梯合计 9 = 全仓 |
| SUI | TP | 4 | 0.5695 | -1.37% | |
| SUI | TP | 2 | 0.5646 | -2.22% | 三档全触 = 整体平仓 → 释放容量 |
| SUI | SL | 9 | 0.5830 | +0.97% | **整体平仓，容量释放最快路径** |
| SUI | SL | 9 | 0.5958 | +3.19% | 全仓冗余 SL（reduceOnly 兜底，无害） |
| XRP | TP | 0.01 | 0.7783 | -0.64% | TP 合计 0.03 < 0.14，不整体平仓 |
| XRP | TP | 0.01 | 0.7724 | -1.39% | |
| XRP | TP | 0.01 | 0.7658 | -2.23% | |
| XRP | SL | 0.01 | 0.7953 | +1.53% | SL 合计 0.08/0.14 |
| XRP | SL | 0.07 | 0.7938 | +1.34% | **剩余 0.06 无交易所侧止损** |

补充：持仓 avgPx SUI 0.5771 / XRP 0.7849；liqPx SUI 0.8595 / XRP 1.1720（+50% 外，
瞬时强平风险低）。`manual_override_scope` 对两币的止损循环/条件单心跳补挂按白名单
**按设计跳过**（窗口内 142/23/23 次）→ 条件单一旦被外部撤销，引擎不会补挂；窗口内以
只读探针定期核对在挂状态（已完成 3 次：10/10/10 live）。

## 五、窗口判读与待拍板建议

- SUI/XRP 距最近触发均 <1.6%：SUI SL1（+0.97%）或 TP 全梯（-2.22%）在 24h 内触发概率
  高；一旦 SUI 整体平仓，容量 1/2，信号侧样本（intent/allow_pool）即刻开始积累。
- 若至 2026-12-15 12:07 SUI 仍未整体平仓：本窗只有安全侧证据（零委托/条件单/零异常）。
  届时二选一（待用户拍板）：① 延长窗口至容量释放后满 24h；② 按安全侧结论进入 Phase 2，
  信号侧验收并入实盘首日观察。
- 遗留风险不变：XRP 0.06 无 SL；两仓条件单保护依赖在挂 10 笔；shadow 依赖本次进程
  env 注入（重启失效）。

## 六、证据

`docs/ops/_r177_phase1_algo_detail.out`（本批入库）；
`_r177_phase1_spot_probe_1.out`、`_r177_phase1_post_probe.out`（已入库）；
`data/shadow_intents.jsonl`（2384 行，全为 12-10 旧窗）、`data/shadow_mirror.jsonl`
（35 行，mode=shadow）、`data/orders.db`（三态计数自我后零变化）。
