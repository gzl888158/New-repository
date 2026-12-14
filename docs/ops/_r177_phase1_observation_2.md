# r177 Phase 1 窗口内观察 #2：持续抑制、allow_pool 标签归因、前置闸门拒单族

日期：2026-12-14 ~15:00　｜　阶段：2 第二子项 Phase 1 窗内观察（纯只读）
　｜　窗口：2026-12-14 12:07:07 → 2026-12-15 12:07:07（运行中）

## 一、持续抑制（里程碑之后的第 2–4 次影子拒单）

trading 日志 `[shadow] suppressed` 全窗合计 **4 条**（1 条里程碑 + 3 条新增）：

| 时间 | 币 | 方向 | qty | px | 类型 | trace |
|---|---|---|---|---|---|---|
| 14:13:58.428 | SUI | short | 9.0 | 0.58 | limit | evt-mxmvn9hm-00221（里程碑首单） |
| 14:37:32.196 | SUI | short | 9.0 | 0.5826 | post_only | evt-mxmwh8aw-00236 |
| 14:48:32.543 | XRP | short | 7.0 | 0.7866 | limit | evt-mxmwvfoq-00246 |
| 14:51:52.885 | XRP | long | 7.0 | 0.7866 | limit | evt-mxmx007h-00248 |

对应 orders.db 行 17172/17178/17179/17180 均 `status=rejected, reject_reason=shadow_mode,
exchange_order_id=NULL`；名义均 ≈5.5U（5–6U 口径），>8U=0。

## 二、拒单族（17173–17180 共 8 行新增，全部零委托）

`filled 1994 / cancelled 572` 自装载来逐项不变 → **交易所侧零真实委托**。新增 rejected +8：

- `shadow_mode` ×4（上表，提交层抑制）。
- `failed` ×1（17173 SUI）：来自 `_enforce_concurrent_limit` L1849「exchange position state
  unavailable」——对应当前代理 TimeoutError 族（14:20 前后），属提交前失败，非交易所失败。
- `rejected_by_cost` ×1（17174 ARB）：成本门（L823/844），提交前。
- `delayed_by_agent` ×1（17176 XRP）：代理延迟门（L903），提交前。
- 空串 reason ×2（17175 SUI / 17177 XRP）：`_reject_order_async(order_id, order_data)` 无
  status 的旧调用（并发上限 L1904/1913、保证金预检 L1937 等），属提交前闸门；历史遗留的
  无标签拒单，非安全异常。

判读：影子期内订单被两道独立屏障保护——提交前闸门（成本/延迟/并发/保证金）先拒一批，
残存到提交函数的全部在 L1232–1247 被 shadow_mode 抑制。两类均 exchange_order_id=NULL。

## 三、`allow_pool` 标签仍为 0 的归因（非安全项，审计口径）

证据：14:13 以来 allocation_decisions 22 行 = allow 9 / strategy_not_focused 8 /
single_position_limit 5；`allow_pool` 0 行，但池符号订单已实际穿透并被抑制。

代码归因（`core/capital_adaptive_allocator.py` L645–686、`kernel/focus_starvation.py`）：

1. 落盘器把空串 reason 映射为 `"allow"`（L629 `reason or "allow"`）；`allow_pool` 仅在
   「池内且非聚焦币走正常门」分支返回（L686）。
2. **饥饿旁路先于池标签**：`try_bypass()`（L652）在池判定之前直接 `return True, ""`
   ——900s 无正常放行即开 300s 旁路窗（旁路窗内全符号放行、标签丢失）。窗口初段
   （14:13:57、14:18、14:32–14:33）的 allow 恰好全部落在旁路窗内（
   14:13:57→14:18:57、14:28:57→14:33:57、14:43:57→14:48:57）。
3. 代理超时导致持仓缓存瞬时归零时，`open_position_count=0` 使 single_position 门放行，
   非聚焦币也可能经持仓死锁防御分支返回空串（→"allow"）。

结论：**池门功能已由链路侧证实**（SUI/ARB/XRP 信号→风控 passed→分配 allow→提交层
shadow 抑制），只是审计标签被旁路窗口遮蔽。不构成安全风险、不改运行态。窗末判读建议：
以「池符号订单实际穿透+抑制」作为验收②的功能证据；若届时仍无 `allow_pool` 样本，可立
r177.x 小项（把 pool_pass 在旁路前记录或独立记 `pool_pass` 字段，仅审计口径，窗口外做）。

## 四、信号侧累计（14:13:57 起）

- `shadow_intents`：46 行 = 23 intent + 23 verdict，**verdict 全 passed（23/23）**
  → 容量释放后风控门不再卡信号。intent 币分布：SUI 11 / XRP 9 / ARB 3。
- `allocation_decisions`：22 行（见 §三）。
- 名义分布：已穿透的 4 笔 5.50–5.52U，>8U=0。

## 五、异常与仓位

- ERROR 全部为 TimeoutError 族（对账/持仓同步/账户风检/挂单更新，~14:30–14:59 共 8 条尾部
  样本），**零 Traceback**；代理 127.0.0.1:7897 抖动不归引擎管，属已知告警项。
- 仓位：XRP -0.14 唯一持仓（SUI 已平）；14:57 XRP SL0.07 距 +1.06%、SL0.01 距 +1.25%、
  0.06 裸口不变；监控轮次 4→6 连续（当前第六轮运行中）。

## 六、证据

`docs/ops/_r177_phase1_observation_2.out`（本批入库）；
`data/orders.db`、`data/shadow_intents.jsonl`、`data/allocation_decisions.jsonl`（运行态）。
