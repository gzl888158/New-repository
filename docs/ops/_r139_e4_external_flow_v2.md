# r139（E4）外部流 v2：全量账单 JSONL＋水位回放＋日对账 SLA

日期：2026-12-09 ｜ 状态：**已实施未装载**（装载体等用户签字）｜ 提交：见台账 r139 行

依据：`_r135_b4_risk_treasury.md` §2 E4 落地接口、`_r133_ledger_metrics_matrix.md` §2 口径。
用户当批指令原文口径：「全量账单 JSONL＋bill_id 去重＋watermark＋flows_since＋60s＋
日对账 SLA max(1 USDT,0.5%×equity)＋3 日 EXTERNAL_FLOW_GAP＋10min 断流告警」。

## §1 交付物

| # | 文件 | 性质 | 内容 |
|---|------|------|------|
| 1 | `kernel/external_flow.py` | 扩展 | `ExternalFlowLedger`（JSONL 账本/单调 watermark/flows_since/断流告警）；`PeriodBaselineReanchor` 消费切换；`load_ledger_rows`/`net_flow_between`/`append_flow_alarm` 纯函数 |
| 2 | `core/account_manager.py` | 接线 | 账本装配（`risk.external_flow.dir_path` 可选，默认 `data/external_flows`；legacy 种子取 r122 `state_path`）；账户 tick 内 60s 节流轮询；`get_external_flow_ledger()` |
| 3 | `scripts/ops/external_flow_reconcile.py` | 新增 | 日对账（只读 DB/JSONL）：residual、SLA、3 连破约 → `EXTERNAL_FLOW_GAP`；写 `data/external_flows/reconcile_state.json`＋`alarms.jsonl`；exit 1 on GAP |
| 4 | `tests/unit/test_r139_external_flow_v2.py` | 新增 | 20 例红证（去重/水位/回放/新鲜度/断流/reanchor 切换/SLA/破约） |
| 5 | `tests/unit/test_external_transfer_bills.py` | 加固 | tmp cwd 沙箱 fixture（防账本向实盘 data/ 写水位，见 §4 装载面加固） |
| 6 | `docs/ops/_r139_red_proof.txt` | 证据 | 红→绿全文＋邻居数字＋live 冒烟 |

## §2 实现规则（与 r135 §2 E4 逐条对应）

1. **单一账单源、只读 API**：沿用 `/api/v5/asset/bills?limit=100`（r122 同源），
   不下单/撤单/划转；失败返回 None（≠空结果），失败不推进水位、不置基线。
2. **全量 JSONL 留痕**：`external_flows_YYYYMM.jsonl`（按账单 ts 月度分片），逐笔
   `{bill_id, ts, type, subType, ccy, amount(=balChg), direction, class, source}`。
   class 枚举：`internal_transfer_out(130) | internal_transfer_in(131) | other`；
   仅 130/131 计入权益净流（`delta=−balChg`），其余留痕不记账。
3. **bill_id 去重**：内存 seen ∪ watermark.recent_ids[-500]，跨重启零重复行。
4. **watermark 单调**：`last_ts` 只增；旧于水位的流水只留痕不入账；原子写
   （mkstemp→dump+fsync→os.replace）。零水位（last_ts=0）让位 r122 legacy 种子，
   保证装载后首次轮询仍回放停机期间流水（12-06 语义，见 §4）。
5. **60s 采集**：随 AccountManager 账户 tick 驱动＋内部 60s 节流（与 r122 tracker
   同通道）；不新增共享 scheduler 线程——装载面最小化，装载后如需独立 loop 再单列。
6. **flows_since(ts)**：从 JSONL 重放净流（跨月、坏行跳过、幂等）；日对账与
   E5 提案共用此纯函数口径。
7. **reanchor 消费切换（唯一行为面改动，装载后生效）**：ledger 新鲜（≤120s）→
   消费 ledger 净流并**清空 legacy tracker 待消费增量**（同源防双计）；
   过期 → `EXTERNAL_FLOW_STALE`(warning, 300s 去重) 并回退旧账单通道＋启发式；
   无 ledger 接口（旧装配/测试）→ r122 行为原样。tracker 仍独立供 EquityMonitor
   外部流 feed，不受切换影响。
8. **断流告警**：成功拉取间隔 >10min（含停机恢复首拉）→ `EXTERNAL_FLOW_STALE`
   (critical, 每 episode 一次)；告警落 `data/external_flows/alarms.jsonl`＋logger。
9. **日对账**：`residual = ledger_net − (Δequity − trading_pnl)`，SLA
   `max(1 USDT, 0.5%×当日末权益)`；窗口=截至昨日的最近 N 日（今日未完成不计）；
   ledger 起始日之前标 `uncovered` 不计入连续破约（避免装载前历史缺口制造假 GAP）；
   连续 3 个覆盖日破约 → `EXTERNAL_FLOW_GAP`(critical)＋exit 1。trading_pnl 取
   `trades.pnl_usdt`（含费用口径，缺失回退 pnl）；funding/fee 级残差由 SLA 兜住。

## §3 验收对照（r135 §2 E4 四指标）

| # | 指标 | 状态 | 证据 |
|---|------|------|------|
| ① | bill_id 重复入账=0 | 单测通过；运行期待装载后 7 日观测 | 重复轮询零重复行/重启回放不双计（2 例） |
| ② | watermark 单调 且 断流>10min 出告警 | 单测通过 | 水位不倒退＋旧流水不入账；fetch_gap critical 恰一次/episode |
| ③ | 7 日 SLA 达标率 100% | **脚本就绪，运行期指标装载后观测** | 三连破约/两日不告警/未覆盖日排除/今日排除 4 例；live 冒烟 7 日全 uncovered→rc0 零假警 |
| ④ | JSONL 重放重建同一净流序列（幂等） | 单测通过 | flows_since 跨月分片＋坏行容错；内存 delta 与重放口径同函数 |

诚实标注：③ 的「100%」只能在装载并积累 7 个覆盖日后判定；当前 live 冒烟证明
「未装载期不产生假 EXTERNAL_FLOW_GAP」。历史 12-06 窗口残差 +16.70（r133 一次性
账单脚本口径）属装载前 uncovered 期，不计入 streak。

## §4 红证与装载面加固

红证全文：`docs/ops/_r139_red_proof.txt`（red#1 ImportError 0.84s；red#2 17F/2P；
green 19P＋24P；邻居 28P/122P；live 冒烟 rc0）。

**装载面加固（live 发现，实施后追加，登记在案）**：既有邻居测试经
`AccountManager._update_account_status` 驱动账本按默认目录轮询，向实盘
`data/external_flows/watermark.json` 写入 `last_ts=0` 水位。若该文件存活到装载：
ledger 走「首次安装只建基线」不回放停机流水，reanchor 又因新鲜消费 ledger(0) 并
清空 tracker 增量 → 提现丢失（12-06 事故类）。修复三件套：零水位让位 legacy 种子
（新增测试钉，修复前必然红）＋删除误写文件＋测试 tmp cwd 沙箱。

## §5 边界 / 装载 / 回滚

- 本批**未装载**：不重启引擎/看板/watchdog，不改 config.yaml（外来 r118 WIP 未触碰；
  `dir_path` 为可选键，默认值生效，无需改配置）。
- 装载后行为差异仅两点：①账户 tick 多一次 60s 只读账单拉取；②reanchor 账单源从
  tracker 切到 ledger（同源同口径，fresh 时 tracker 增量被清空防双计）。
  风险/权益/暂停决策面无其他改动。
- 回滚：还原 `kernel/external_flow.py`＋`core/account_manager.py` 两文件即可；
  `data/external_flows/` 为审计留痕可保留（loader 不读不报错）。
- 日对账建议以外部计划任务每日跑一次
  `python scripts/ops/external_flow_reconcile.py --days 7`（只读，exit 1 时按
  `alarms.jsonl` 处置）；如需挂引擎内 scheduler，装载后单列一轮。

## §6 台账注

LOC（工作树 numstat，r138 末 → r139）：`kernel/external_flow.py` +397/−3、
`core/account_manager.py` +15/−1、新脚本 260 行、新测试 462 行、
`test_external_transfer_bills.py` +8；docs 另计。scripts/tests 不计入 [A] 生产 LOC。
