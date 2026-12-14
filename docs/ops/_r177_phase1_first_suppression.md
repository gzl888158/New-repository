# r177 Phase 1 里程碑：SUI SL 触发平仓、容量释放、影子首单抑制（零委托）

日期：2026-12-14 14:14　｜　阶段：2 第二子项 Phase 1 窗内事件
　｜　性质：**只读核对**（引擎自行运行，代理仅取证）；未下单/撤单/改配置。

## 一、触发与平仓（交易所侧，引擎未干预）

- 14:11 前后 SUI 上穿 SL 触发价 0.583（last 峰值 0.5838），**交易所条件单 `sl sz=9` 触发**
  → SUI 空仓 -9 整体平仓（引擎日志 14:11:15 `Position removed: SUI-USDT-SWAP short`、
  RiskGate 移除 stale 仓位、grid 清理 3 档挂单层、orphan DB 记录回收）。
- 交易所探针确认：**positions=1**（仅剩 XRP -0.14）；SUI 条件单全部消失；
  账户 cashBal 14.85→17.39、frozen 8.13→5.42（保证金释放）、totalEq≈30.52
  （SUI 实现亏损 ≈ -0.053U 量级，符合 SL 价差测算）。

## 二、容量释放（信号侧样本启动）

- 容量 2/2 → **1/2**：14:14 起 `position_capacity_full` 拒绝数 = 0（此前累计 44+）。
- `data/shadow_intents.jsonl` / `data/allocation_decisions.jsonl` mtime 14:13:57，
  **影子窗首批信号样本落盘**。

## 三、影子首单抑制（端到端零委托的黄金证据）

同一信号完整穿透链路，逐级留痕：

| 阶段 | 时间 | 证据 |
|---|---|---|
| intent 落盘 | 14:13:57.721 | SUI grid short qty=9.4525 @0.5816 → **名义 5.50U**（5–6U 口径 ✓；>8U 笔数 0） |
| 风控门 verdict | 14:13:57.72x | **passed**（容量 1/2 放行） |
| 分配层决策 | 14:13:57.724 | `allowed=true reason=allow allocation=1.0`（本次走聚焦放行；`allow_pool` 尚无样本，待池符号样本） |
| 提交层拦截 | 14:13:58.428 | 日志 `[shadow] suppressed live order: SUI-USDT-SWAP`；orders.db 新增行 **status=rejected、reject_reason=shadow_mode、exchange_order_id=NULL**（clOrdId 仅本地生成） |
| 交易所侧 | — | **零委托**（orders.db rejected 14605→14606 即该行；交易所挂单 0、无条件单新增） |

原始行见 `docs/ops/_r177_phase1_first_suppression.out`。

## 四、当前状态与继续观察

- XRP：pos -0.14（含手动 0.07），14:14 时 SL0.07@0.7938 距离 **+0.49%**、SL0.01@0.7953 +0.68%；
  若 0.07 SL 触发仅部分平仓、**不释放容量**（仍 1 个仓位）；裸口 0.06 维持原提示。
- 首单名义 5.50U 合规，`over_8U=0`；影子侧无任何交易所委托。
- 距离监控继续（第四轮运行中）；后续关注：`allow_pool` 首次出现、intent 名义分布、
  引擎是否再发 SUI 开仓信号（每次都将被影子抑制并留痕）。

## 五、判读

- **影子链路在容量释放后的第一个真实信号上全链验证通过**：intent→risk pass→allocation allow
  →submit 前抑制（status=shadow_mode）→交易所零委托。此前「0 intents」确系容量门所致，
  与 shadow 开关无关，深化归因获事实闭环。
- 窗口安全侧与信号侧证据现均已开始积累；24h 窗口按原计划至 2026-12-15 12:07。
