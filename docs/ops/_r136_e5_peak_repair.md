# r136（E5）签字 peak_repair 流程化（2026-12-08）

> 依据：B4 方案批（r135，`docs/ops/_r135_b4_risk_treasury.md` §2 E5/§5）＋操作者 2026-12-08 拍板
> 「peak_repair 基准＝A（max(current,initial)）；按 E5 流程化实施（提案脚本→签字文件→boot 校验
> hash→消费→归档＋repair_id），B 值（244.52）仅作看板/归因展示口径」。
> 本批红证＋定向回归，未重启引擎/看板/watchdog、未下单/撤单/划转、未动暂停/L0/交易所手动仓；
> **无签字文件时零行为变化**；真实装载仍待签字启动。

## §1 交付物

| 文件 | 性质 | 说明 |
|---|---|---|
| `risk/peak_repair.py` | 新模块 | 提案构造＋五字段规范化哈希＋签名校验＋消费/归档/journal（唯一消费通道） |
| `risk/global_risk.py` | 钩子 | `_initialize_equity` 在 r117 engine_peak 恢复之后调用 `_consume_peak_repair()`；`risk_status` 新增 `repair_id/peak_repair` 溯源字段 |
| `scripts/ops/peak_repair_proposal.py` | 只读脚本 | 由 risk_status＋equity_monitor 流窗口＋equity_curve 重建两套基准，产出签字用提案 JSON |
| `docs/ops/peak_repair_proposal_20261208.json` | 提案原件 | 待操作者签字（见 §5），sha256=`605a9d5a…c3629` |
| `tests/unit/test_r136_peak_repair.py` | 红证测试 | 10 项（提案幂等/未签字 0 消费/哈希不符 0 消费/应用归档 journal/重放幂等/boot 钩子×2 等） |
| `docs/ops/_r136_red_proof.txt` | 红证记录 | 三段红证＋真实提案端到端演练（case1 未签字/case2 签字/case3 篡改） |

## §2 流程与实现口径

1. **提案**（`peak_repair_proposal.py`，只读交易面）：基准 A=`max(current_equity, initial_capital)`；
   同时重建基准 B（流调整峰值，展示口径）与 superseded 四峰现场。输出仅
   `docs/ops/peak_repair_proposal_YYYYMMDD.json`，不写 `data/`、不调交易所 API。
2. **签字**（操作者）：把提案文件**原样**复制为 `data/peak_repair.json`，仅追加
   `signature: {signed_by, signed_at}` 块，不改任何数字。签字＝对语义核心五字段
   `{basis, values, superseded, note, evidence}` 的承诺。
3. **boot 校验**（`apply_signed_repair`）：签名字段完整 → 五字段存在 → 三个峰值有限且 >0 →
   `sha256(canonical(core)) == proposal_sha256`。任一不过 ⇒ **0 消费**，文件隔离为
   `<name>.rejected_<ts>`（留证、不静默删除），峰值族不动。
4. **消费**：设置 `_peak_equity/_effective_peak/_engine_peak_equity`＝签字值 →
   归档 `data/peak_repair_applied/peak_repair_<repair_id>.json`（含 applied{boot_pid,at,repair_id}）
   → journal 追加 `data/peak_repair_journal.jsonl`（`repair_id="pr-"+sha[:12]`，同 id 重放不重复记账，
   归档覆盖幂等——覆盖「归档后/删源前」崩溃窗口）→ 源文件删除 → `risk_status.repair_id` 溯源。
   归档失败 ⇒ 不消费（宁可下次重来，不可无痕应用）。消费异常不阻断 boot（fail-safe）。
5. **不碰暂停**：修复只下移分母；`is_paused` 解除仍是运营者动作（#354/#500）。
6. **幂等**：哈希与 `created_at/inputs/flow_adjusted` 无关，同输入同 hash；重放同 repair_id 幂等。

## §3 验收指标对照（r135 §2 E5 四项＋§6 #8）

| 指标 | 验收口径 | 本批证据 | 状态 |
|---|---|---|---|
| ① 死螺旋 boot 复现=0 | 修复后 boot 回撤 <tier0（10%） | 算术：修复后分母 21.9721，当前权益 21.9721 ⇒ 引擎回撤≈0.03%（修复前 461.2169 ⇒ ≈95.4%） | **待装载验证**（代码就位；无签字文件不生效） |
| ② repair 应用产生审计行 | journal＋`risk_status.repair_id` | 端到端演练 case2：journal 1 行、archive 含 applied 块、repair_id=`pr-605a9d5a9a4e`；钩子测试断言 risk_status 导出 repair_id/peak_repair | 通过（演练/测试） |
| ③ proposal 幂等 | 同输入同 hash | 同一现网输入两次生成 sha256 相同；改 values ⇒ hash 变 | 通过 |
| ④ 未签字文件 boot 0 消费 | 峰值不动＋隔离留证 | 演练 case1（无 signature）与 case3（签字后篡改）：均 None＋`.rejected_*`；模块测试同断言 | 通过 |
| §6#8 流程闭环 | 提案→签字→消费→溯源 4 步可审计 | 提案 JSON＋签名块定义＋boot 校验＋journal/archive/repair_id | 通过 |

## §4 真实提案（基准 A，2026-12-08 17:47 生成）

- `proposal_sha256` = `605a9d5a9a4ea38d7158b919aeaf97bcf6739dbfe7ead34875e3b0fcf79c3629`
  （repair_id 将为 `pr-605a9d5a9a4e`）
- `values`（三峰统一）= **21.9721**（=max(当前权益 21.9721, 初始资本 21.5341)；操作者口径里的
  「21.95」按签约时点的字面值落地，proposal 按现网实时值计算并在 `inputs` 记录来源）
- `superseded` = peak 759.347 / effective 21.3298 / engine_peak 461.2169（仅陈列，便于审计）
- `flow_adjusted`（**展示口径，不进分母**）= peak 244.5223 @ 11-26 23:46:40（raw 178.6388）、
  current_adj −562.8778、net_flow +584.8318、flows 20 条（flows_digest 见文件）
- `note`/`evidence` 固化四峰来历与证据路径（`_r132_flow_peak_reconcile.md`＋`_r135_b4_risk_treasury.md`）

## §5 签字步骤（操作者）

1. 审阅 `docs/ops/peak_repair_proposal_20261208.json` 的 `values/superseded/note`；
2. 原样复制为 `data/peak_repair.json`（可用：`cp docs/ops/peak_repair_proposal_20261208.json data/peak_repair.json`）；
3. 在该文件的 JSON 顶层追加（**不改任何数字**）：
   ```json
   "signature": {"signed_by": "<签署人>", "signed_at": "2026-12-08T18:00:00"}
   ```
4. 下次签字启动：boot 校验 hash → 应用 → 归档＋journal＋`risk_status.repair_id`。
   若启动前想反悔：删除 `data/peak_repair.json` 即零变化；boot 拒绝的文件会隔离为
   `data/peak_repair.json.rejected_<ts>`，可原样改回重签。

## §6 边界与遗留

- 未重启引擎/看板/watchdog；未下单/撤单/划转；暂停/L0/交易所手动仓未动；r118 外来 WIP 未触碰。
- `equity_monitor_state.json` 的 `peak_equity`（759.35 族）不在本轮范围——E1 单一 Equity Ledger
  切读者时统一（risk_status 峰值族已由本流程可控）。
- 装载后验收（待签字启动）：①启动日志出现 `r136 PEAK REPAIR APPLIED id=pr-…`（或按最终签字
  sha 的 id）；②boot 后无 `Max drawdown exceeded` 暂停重发；③`data/peak_repair_applied/`
  与 journal 各 1 份；④`risk_status.repair_id` 非空。若签字文件被 boot 拒绝：检查
  `.rejected_*` 日志原因（未签字/哈希不符/字段缺失），按 §5 重签。
- 回滚：删除 `risk/peak_repair.py` 的导入与 `_consume_peak_repair()` 调用即恢复旧行为；
  已应用的修复值随 `risk_status.json` 峰值族保留（历史修复不撤销，重修复需另签新文件）。
