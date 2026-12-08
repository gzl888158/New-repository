# r138 E1 批次：单一 Equity Ledger（W1–W2 双写＋observe-only 读者＋漂移审计；代码已提交，装载待签字）

> 对照设计：`docs/ops/_r135_b4_risk_treasury.md` §2 E1。本批＝迁移期第一步：
> **只加双写与观察面，不切换任何决策读源**（W3 读切换另行签字）。

## §1 交付物

| # | 文件 | 变更 | 说明 |
|---|---|---|---|
| 1 | `risk/equity_ledger.py`（新，~170 行） | 模块 | schema `equity_ledger.v1`：`build_ledger_payload`（纯函数，统一回撤口径）／`atomic_write_ledger`（同目录 tmp→fsync→os.replace，revision 单调）／`read_ledger`（缺失/损坏/超龄>30s→None）／`ledger_drift_pct`（|ledger−ref|/ref） |
| 2 | `risk/global_risk.py` | +26 | `_export_risk_status` 每 tick（5s）双写 ledger；旧 `risk_status.json` 原样保留；ledger 失败 best-effort 不影响 risk_status |
| 3 | `core/capital_adaptive_allocator.py` | +21 | 新增 `get_equity_ledger_observation()` observe-only；`get_equity()` 决策口径**未切换** |
| 4 | `core/equity_monitor.py` | +19 | `get_equity_status()` 增 `ledger_observation` 键（缺失/超龄→fresh=False）；判定路径不变 |
| 5 | `dashboard/capital_routes.py` | +17 | `/api/capital_allocation` 响应增 `equity_ledger` 观察块（缺失→null）；不参与任何判定 |
| 6 | `scripts/ops/equity_caliber_audit.py` | +60 | 读 ledger：`equity_ledger_drift`(critical>0.5%)／`equity_ledger_missing`(warning)／`equity_ledger_stale`(warning>60s)；ledger.account_equity 并入 currents 一致性集；`_collect_live` 读取 `data/equity_ledger.json` |
| 7 | `tests/unit/test_r138_equity_ledger.py`（新，18 项） | 测试 | 见红证 |
| 8 | `docs/ops/_r138_red_proof.txt` | 红证 | red#1 ImportError→green 18P；相邻 56P＋44P＋69P |

## §2 实施规则

1. **写方唯一**：仅 `GlobalRiskControl._export_risk_status` 写 ledger（复用 5s `_monitor_loop` 节拍）；
   其余组件一律只读。
2. **原子写**：同目录 tmp 文件 → `flush+fsync` → `os.replace`；读者永不见半截 JSON；
   revision 落盘时取旧值+1（单写者 ⇒ 单调、跨 boot 连续）。
3. **读者窗口**：`read_ledger(max_age_s=30)` 超龄返回 None ⇒ 观察面显示 fresh=False，
   调用方语义上回退旧源（本批本来就不用 ledger 做决策）。
4. **决策路径零切换**：`allocator.get_equity()`、`equity_monitor.feed()`、风控回撤判定全部
   仍走旧源；新增的都是 observe-only 只读视图。
5. **口径统一**：`drawdowns.account=(peak_equity−current)/peak_equity`、
   `drawdowns.engine=(engine_peak−engine_equity)/engine_peak`（分母 0 → 0）。
6. **审计为唯一漂移告警出口**：漂移 >0.5% critical（与 `current_equity_divergence` 同一容忍度）。

## §3 验收对照（r135 §2 E1 四项指标）

| # | 指标 | 本批状态 |
|---|---|---|
| ① | `current_equity_divergence` critical=0 连续 72h | **运行时门（装载后起算）**：本批保证 ledger.account_equity 与 risk_status.current_equity 同 tick 同源（测试证明漂移=0）；72h 观察窗装载后开启 |
| ② | ledger 写入 p99 间隔 ≤5s、原子写 0 撕裂读 | 写点挂在 5s tick 上（代码证明）；原子写 roundtrip/无残留/revision 单调（测试）；**p99 间隔以装载后实测复核** |
| ③ | 全部读者切换后旧源只写不读（grep 证据） | **未到 W3**：本批读者不切换（observe-only），决策 grep 证明 `get_equity()`/`feed()` 未改；W3 另行签字 |
| ④ | 审计脚本 exit 0 于一致快照 | 审计已接 ledger（drift/missing/stale 三码＋currents 并入）；装载后预期：miss→warning 消失、drift 恒 0；当前栈未装载 ⇒ 实跑应出 `equity_ledger_missing` warning（正确反映） |

## §4 红证与回归

- 红证 `docs/ops/_r138_red_proof.txt`：red#1 `ModuleNotFoundError: risk.equity_ledger`（collection
  1 error）→ 实现后首跑 17/18（1 红为测试自身构造错误：对未落盘 payload 断言 revision）→ 修正后 **18P**；
  相邻 `test_r135_equity_caliber_audit`＋`test_equity_monitor` **56P**、r137/r80/capital/equity 系 **44P**、
  r136/r486/r72/r84/weekly **69P**。
- 全量分片回归：见本批台账 r138 行（提交 #2 附证据文件）。

## §5 边界 / 装载 / 回滚

- 边界：引擎/看板/watchdog 未重启；未下单/撤单/划转；暂停、L0、交易所手动仓未动；
  r118 外来 WIP 不触碰不代提交；密钥红线不变。
- 装载（待签字）：下次重启后 `_export_risk_status` 每 5s 产出 ledger；验收＝
  `data/equity_ledger.json` 出现且 revision 递增、`equity_caliber_audit.py` 的
  `equity_ledger_missing` 转消失、drift 恒 0（72h 窗口起点）。
- 回滚：revert 五处消费/写点 + 删 `risk/equity_ledger.py` 即回到旧口径（旧源本来就没动）。
- 待办：①装载后 72h 双写观察（drift 恒 0、revision 单调、p99≤5s）②W3 读切换（四读者，另行签字）
  ③E4／E3 ④B3 P1–P4 ⑤peak_repair 签字（sha 605a9d5a…）。
