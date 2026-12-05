# 日报 2026-12-06

## 一、r119 装载（07:14:11，commit 284ba83）

- 运营者签字：L0 解除＋重启装载＋35 分钟观察窗。
- 装载链：备份 `pre_restart_r119_20261206_071346`（两库 integrity ok）→ 停栈在途 0 笔 → rotate 2（`ledger_pre_rotate_20261206_071401`）→ start `Git 提交: 284ba83`，boot 07:14:11 / engine pid 29472。
- 指纹 commit=284ba83 dirty=60 config_dirty=['config.yaml']（r118 WIP 未碰）；`git merge-base --is-ancestor f19e02d 284ba83` = true。
- L0：boot 按磁盘 fail-closed 恢复 ENABLED；07:15:37 经令牌通道解除（rid `r119_l0_release_6d8f19af`，`applied:proof_verified`）。EXTREME 暂停按 #286 不跨 boot（provenance `boot_does_not_restore_pause_286`）。

## 二、35 分钟观察窗（70×30s，判据全过）

- paused 70/70=False；kill switch 70/70=False；零 L0/暂停/EMERGENCY/减仓动作。
- engine_equity 788.6668–788.6772（极差 0.0104）；engine_peak 789.673 恒定；pid 单值 29472 无重启。
- recovery 仅 1 次执行（07:14:37 boot 清理，`_verify_recovery` 0.13%＜6% 通过）；cooldown 自适应 15min→1h，后续 4 次尝试全被拦 ⇒ ≤1 次/h。
- 窗口成交：engine ETH ema_trend long 0.004（+0.0149，07:16:39→07:48:01）；外部 #497 新增 1 笔（+0.0149）；末态空仓。
- 噪声基线：巡逻超时关闸 1 次 22 s；ERROR 26 行全为已知族；CRITICAL 33 行全为设计内（#129 豁免 ×16、白名单收据 ×9 等）。

## 三、窗口发现（未修）

- 利用率对账口径：07:40:59–07:42:30 跟单外部保证金 197.95 混入账户 used（策略账 1.06），`reconciliation_failed` 状态约 90 s 后自愈；未计入资金计划（fail-closed）。归 #504/#505 同族。
- `risk_status.current_drawdown` 仍为 10.73%（effective_peak 883.48 分母，#502 候选）；recovery 已改用引擎口径（0.13%）。
- #507 OR 判据无决定性活体刺激（跟单 ETH 保证金峰值 25.1% 权益，低于 0.5 门限）⇒ 本窗只证未回归误武装。

## 四、待办

- 扩容：须等 r118 落地后改 config.yaml；A 不动（默认）／B 60/单（≈30%）／C 92/单（≈47%），B/C 放大负期望须运营者明示承担。
- 队列：#496（须签字）＞#493＞#498（P2 未签）＞#501＞#502 候选＞#505（须签字）＞#504 余部……

## 证据

- `docs/ops/_r119_load_observation.md`
- `docs/ops/_r119_observe_20261206.tsv`
