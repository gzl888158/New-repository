# r137（E2）暂停/恢复拆权：risk_drawdown owner＋pause_journal＋CB 自动恢复收紧＋#523 只读对账

批次：E2（E5→**E2**→E1→E4→E3）。范围：只拆暂停「所有权词表」与「处置账本」，
**不开新解除通道**；风险类暂停仍是硬暂停（operator 干预/reset_pause 之外无人能解）。
对应 r135 设计 `docs/ops/_r135_b4_risk_treasury.md` §2 E2 与 §6 验收表第 2/3 项。

## 1. 交付物

| 文件 | 性质 | 说明 |
|---|---|---|
| `utils/pause_ownership.py` | 修改 | owner 四值→五值：新增 `OWNER_ENGINE_RISK="engine:risk_drawdown"`；`RISK_PAUSE_SUBCODES` 六子码封闭表；`risk_pause_subcode()` 前缀分类；`pause_owner` 在 self-lock 之后、other 之前插入 risk 判定 |
| `risk/global_risk.py` | 修改 | `PAUSE_JOURNAL_PATH="./data/pause_journal.jsonl"`＋`_journal_pause_event()` 唯一写侧；全处置点补 `_pause_time`＋落账；CB 60s 自动恢复改用谓词挡板（fail-closed 收紧）；`reset()`/`pause_trading()`/手动控制/干预信号/周期翻篇全部进账本 |
| `tests/unit/test_r137_pause_ownership_risk.py` | 新增 | 14 项：词表 3＋处置记账 7＋CB 挡板 2＋（参数化 4 合并在内） |
| `scripts/ops/paused_strategies_reconcile.py` | 新增 | #523 alert-only 对账（AGI paused_strategies vs strategy_manager lifecycle_states；critical 时 exit 1，只读不写） |
| `tests/unit/test_r137_paused_strategies_reconcile.py` | 新增 | 6 项：一致/不一致/未知策略/管理层停跑/状态文件缺失/JSON 形状 |
| `tests/unit/test_r80_explicit_resume_354.py` | 修改 | 封闭集 4→5（有意扩词表）＋risk owner 断言＋文档措辞 |
| `docs/ops/_r137_red_proof.txt` | 新增 | 红证两段（ImportError→11F/3P→35P）＋定向相邻 163P/61P |

## 2. 实现规则（判据）

1. **词表封闭**：`PAUSE_OWNERS` 五值（equity_baseline／risk_drawdown／operator／other／unknown），
   子码六值（max_drawdown／daily_loss／hourly_loss／weekly_loss／consecutive_losses／emergency_drawdown）；
   前缀匹配，词表外理由归 other/unknown，**不许临时发明子码**。
2. **解除语义不动**：`classify_resume`/`classify_pause_claim` 未改——风险类 resume 仍
   `rejected:pause_not_operator_resumable`、claim 仍 `skipped:protected_by_hard_pause`。
3. **账本 schema `pause_journal.v1`**：每行 `{schema, ts, event(pause/resume/escalate), owner,
   subcode, reason, pid, equity{current,engine,peak,effective_peak,engine_peak}}`＋按事件附加
   `site/release/receipt/source/breaker/severity/drawdown/by/request_id`。只追加、best-effort
   （写失败 logger.debug，绝不影响风控主路径）；**恢复行必须传被解除的原理由**（清零后的
   `self._pause_reason` 不是事实）。
4. **重复 tick 幂等**：`_check_account_risk` 自锁分支只在「本 tick 首次按停」落 1 行，
   后续每 5s 的重复 tick 只补 `_pause_time` 不刷账本；破产分支同型。
5. **CB 自动恢复挡板（行为收紧）**：旧条件只排除 `[干预·`/Daily/Hourly/Weekly 前缀，
   于是 **Max drawdown、Consecutive losses、Emergency drawdown、权益自锁四类暂停会被 60s
   确认机制自动复活**（r135 §2 E2 点名的安全洞）。新条件
   `not is_equity_self_lock(reason) and risk_pause_subcode(reason) is None`，恢复面只减不增；
   CB 自家暂停（"Circuit breaker: …"）保持 60s/300s 自动恢复并落 resume 行。
6. **补齐 `_pause_time`**：`start()` 自锁、`_check_account_risk` 自锁、破产、`_handle_max_drawdown`、
   `_handle_hourly_loss`、`_handle_consecutive_losses` 原缺暂停时刻（审计 `pause_time_missing`
   告警源），本轮全部补写；daily/weekly 原有。

## 3. 验收对照（r135 §6 第 2/3 项）

| 验收指标 | 本轮状态 | 证据 |
|---|---|---|
| `pause_time` 缺失 0 | **通过（代码面）**：全部暂停处置点均写 `_pause_time`；装载后由 `equity_caliber_audit.py` 的 `pause_time_missing` finding 实测复核 | `test_max_drawdown_pause_writes_time_and_journal` 等 7 项 |
| pause_journal 100% 覆盖 | **通过（代码面）**：暂停 10 类入口（start/self-lock/bankruptcy/emergency/6 风险 handler/CB/CB-extreme/pause_trading/operator+manual reset/周期翻篇/reset）全部落账 | 14 项行为测试＋journal 行断言 |
| 词表封闭（risk 专属 owner） | **通过**：5 owner／6 子码封闭集，词表外拒绝吞并 | `test_risk_subcodes_are_closed_and_classified` 等 3 项 |
| 风险类 resume/claim 语义不变 | **通过**：仍 hard-pause 回执，无新解除通道 | `test_risk_pauses_keep_hard_pause_resume_semantics` |
| CB 自动恢复不得清风险类/自锁 | **通过（行为收紧）**：4 轮迭代零解除；自家 CB 暂停照旧恢复 | `test_cb_recovery_must_not_clear_risk_or_self_lock_pauses` ×2 |
| #523 对账出口 | **通过（alert-only）**：脚本输出 findings＋exit 1 iff critical；AGI paused 但策略 running＝critical、未知策略/管理层停跑＝warning | reconciler 6 项测试 |

## 4. 红证与回归

- 红证 `docs/ops/_r137_red_proof.txt`：red#1 ImportError（词表未立）→ red#2 仅落词表 11F/3P
  （行为面全红：无 pause_time／无 journal／CB 挡板缺失）→ green 35P；定向相邻 12 文件 163P＋
  5 文件 61P。
- 全量分片回归：见台账 r137 行（提交后另起 run，mutation guard 绑本提交）。

## 5. 边界、装载与回滚

- **行为变化面**：①CB 60s 自动恢复不再清风险类/自锁暂停（收紧，安全方向）；②暂停处置补写
  `_pause_time`（纯账本字段，无行为消费方）；③新增 `data/pause_journal.jsonl` 只追加写
  （best-effort，**无任何裁决消费**，删除文件不影响交易）；④`risk_status` 导出不加新字段。
- 未动：解除通道语义、`can_trade` 判据、下单/减仓/告警路径、暂停/L0/交易所手动仓。
- 装载：需随下次签字重启生效（引擎在跑，本批未重启）；journal 文件在首次暂停/恢复事件时创建，
  装载前不存在＝零副作用。
- 回滚：还原 `utils/pause_ownership.py`＋`risk/global_risk.py` 两文件即可（journal 文件可留可删，
  无读取方）。
