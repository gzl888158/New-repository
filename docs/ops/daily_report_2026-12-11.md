# 日报 2026-12-11

- 窗口主题：r160 sizing 方案 A（用户签字）——统一仓位器聚焦层回退＋风险地板/单笔帽收口 5.55–6.00U；全量回归后最小停机装载，进入首单观察窗。

## 一、r160 sizing 单点口径（签字方案 A，d20ea47，09:12 装载）

- 背景：12-10 22:03 后长期无交易的四节归因结论——统一仓位器（AdaptivePositionSizer）对 5 个非聚焦策略恒 fail-open：`focused_allocation` 层给非 focus 策略 allocation=0.0，`risk_fraction=kelly×乘数×0` 恒零名义 → `below_min_notional: 0.0000 < 5.00` → 实际下单数量来自策略内部 sizing，幸存单 2.9~3.2U 全部死在执行器 5U 微单门（近 24h 307 次）。
- 单点性判定：配置面无可覆盖三策略的单一系数——`trading_capital_ratio` 已 0.95（至多 ×1.05）；allocation 由运行时 DynamicAllocator 决定（grid/scalping 0.201、ema/donchian 0.100，config 的 `*_allocation` 仅回退）；scalping 唯一倍增键 `position_sizing_mode=aggressive`（×2→6.18U 略超上限且 grid 不覆盖）；grid 的 min_notional 兜底代码在 capping 分支内、正常路径不可达。⇒ 需 1 处小代码＋2 配置键（用户签字方案 A；B/C 弃）。
- 红证先行：`tests/unit/test_r160_unified_allocation_fallback.py` 4 用例（聚焦 0.0 回退 config / 聚焦 1.0 透传 / 组合层 0.201 透传 / config 两键钉死）。父提交 650a72e 上 **2F/2P**（`docs/ops/_r160_red_proof.txt`）；d20ea47 上 **4P**（`docs/ops/_r160_green_proof.txt`）；r140 resolver 17P 无回归。
- 实施（d20ea47，6 文件 +285/−2）：`_risk_monitor._compute_unified_position_size` 在解析层=focused_allocation 且 allocation≤0 时回退 `allocation=None`（走 config `trading.{strategy}_allocation`），聚焦门/EV/冲突门零改动；`config.yaml` `adaptive_position_sizing.min_risk_fraction 0.15→0.18`、`max_order_usdt 10.0→6.0`、`min_notional_usd 5.0` 不动。diff 留存 `docs/ops/_r160_diff.patch`。
- 口径推演：无止损信号 notional=余额×0.18（30.85U 权益 ≈5.55U）；有止损信号按 `余额×0.02×0.18/止损距` 换算后受 `max_order_usdt=6.0` 帽；ProfitOptimizer 对 `position_sizing=unified` 信号自动跳过，不再二次缩小。
- 全量回归（d20ea47，隔离 worktree env 对齐，`_r160verify`）：**8,812P/4F/3S/655.77s**（收集 8,819；`docs/ops/_r160_regression_full.out`）。4F＝基线已知红逐条对应（`_r146_base_known_reds.txt`：复杂度冻结／r74／r77／r85），零新增零环境红；r49 取证面 6 项因本批证据已入库而闭合；worktree `git status --porcelain`=0 意外变更。
- 装载（09:11–09:12，最小停机）：备份 `backup_state.py --label r160_sizing_unified_20261211_085823`（VERIFY OK，trading.db/orders.db integrity ok）；stop.py 全停（8080 释放）；start.py 16s 就绪。boot fingerprint **09:12:15 commit=f0c3693 tree_digest=sha256:ca5f42… dirty=988 dirty_py=[] config_dirty=[]**（脏面=未跟踪 docs 证据；代码≡HEAD）。gate OPENED 09:12:51、startup sync local=0 exchange=0 ok=True、OrderPatrolService started；`AdaptivePositionSizer initialized: default_risk=15.0%, max_risk=30.0%, min_notional=5.00`、unified sizing wired 日志在案。
- 四态核对：`risk_status.is_paused=False`（equity 30.9119）；KillSwitch `enabled=False`（12-10 11:33 dashboard:sha256:306ca828 签名后未变）；L0 未武装；worker env `OKXQT_SHADOW_MIRROR=off`；交易所探针 positions/pending/algo=0、local non-terminal=0、totalEq=30.89。
- 首单观察窗 09:13 起（监视器盯 `Unified sizing OK/allocation fallback` 与 orders.db）：目标首笔名义 **5.55–6.00U**；若仍被拦，按层记录门名（聚焦名额／EV/冲突／regime／risk_gate／其他）。（观察结论随窗口结束补记于下节。）

## 二、首单观察（r160 装载后，09:13:07 首证）

- 方法：监视器 b1szb80tw 实时盯 `logs/trading_2026-12-11.log`（pid=27824）的 `Unified sizing OK|allocation fallback` 行；辅以 `trading.db.order_attempts` 事件流与 `[FUNNEL]` 拒绝行。sizing 阶段位于五层风控/聚焦门之前（signal_processor.apply_signal_sizing :1072 → capital_focus :1137），故 sized 行可先于真实委托出现用于口径验证。
- **sizing 层验收达成**：09:13:07–09:15:59 共 **7 条** live 正证，每条均为「fallback debug 行（focused alloc=0.0 → config trading.{strategy}_allocation）紧邻 Unified sizing OK」，名义全部 **5.56U**——ema_trend×5（ETH 09:13:07 qty 0.003809／BTC 09:14:18 0.000118／ETH 09:14:22 0.003806／BTC 09:15:47 0.000118／ETH 09:15:59 0.003808）、grid ARB 09:15:36 qty 56.932394、scalping SUI 09:15:36 qty 23.453569→9.632969。=30.91×0.18 地板命中，落 5.55–6.00U 目标带。对照 boot 前（pid 25756）同策略同符号行全部 `below_min_notional: 0.0000 < 5.00 alloc=0.0 alloc_layer=focused_allocation` → 修复前后口径差即回退生效实证。
- **拦截归因（首个委托前唯一一道门）**：7 条 sized 信号全部止步 **capital_focus**（用户批示保持不动之门，属设计内），与 signal_rejected 7 条一一对应——ema_trend×5＋grid×1 为 `capital_focus_symbol_not_focused`（非聚焦符号），scalping SUI 为 `capital_focus_strategy_not_focused`（符号合焦但策略非 spot_grid）。微单门（min_notional）自装机后**零拦截**。
- **首笔真实委托前置（09:16 时点口径）**：spot_grid（聚焦策略）× SUI（聚焦符号）入场信号且通过 decision_validation——其 24h 残留门为 HIGH_CHURN_RATE（`NOTIONAL_TOO_SMALL` 已由本批 5.56U 口径解决）。SUI spot_grid 网格 09:13:01 重建（5 层 [0.5583, 0.5975] spacing 0.0170），挂单需价格触层级，30min 短窗内尚未触发；HIGH_CHURN 残留归入用户既定 **24h 成本/毛利观察**口径，不属本批授权改动范围。（收官实际首单为饥饿旁路窗口内 grid/scalping 三笔，见 §三。）
- boot 后错误面：error 日志 4 行、零 traceback（#368 指纹提示 1／#486 1／TimeoutError 2 既有族）；REGIME_SWITCH 5 条（range_bound）为常态切换审计。观察窗（至 09:43）内无异常，无停手项（收官复查见 §三）。

## 三、观察窗收官补记（09:43–09:46，窗口事实以本节为准）

- **sizing 面最终**：至 09:43:59 pid=27824 共 **98 条** `Unified sizing OK`（83×5.56U＋15×5.57U，权益微漂），与 98 条 fallback debug 一一成对；微单门（<5U）窗口内**零拦截**；名义恒落 5.55–6.00U 带。
- **聚焦门语义修正**：`evaluate_open` 出厂带饥饿旁路 `FocusStarvationBreaker`（kernel/focus_starvation.py：idle 900s→bypass 300s，限流而非绝对否决）。boot 后 #1 09:27:37.95–09:32:37.95、#2 09:43:22.40 起（`[FOCUS-STARVE]` 行在案）；旁路窗口内全部 `allowed=true`（data/allocation_decisions.jsonl 09:30:06–09:32:14 连续放行）。§二「7 条全止步 capital_focus」为 09:16 时点常态口径，仍成立但不覆盖旁路窗口。
- **三笔真实交易所委托（实盘首单正证，全部落 5–6U 带）**：
  1) 09:30:44 ARB-USDT-SWAP grid short，sz 5.0 张（50 ARB）×0.1000 掩码挂价，名义 **5.00U**、margin 1.25@4x，exchange id `4175857258767036417`；09:35:24/28 cancel_remaining→exchange_state_cancelled，未成交。
  2) 09:32:21 XRP-USDT-SWAP grid long 7×0.7831，名义 **5.48U**、margin 1.10@5x，exchange id `4175860506399846401`；09:32:31 成交 @0.7827，实仓开多 7（保证金 1.10、fee 0.0027），SL 0.7588（algo 4175861241577451521）＋分批 TP 0.7874/40%（4175861878272798727）、0.7933/50%（4175862202073067521）挂出并 2s 验证。
  3) 09:32:22 SUI-USDT-SWAP scalping short 9×0.5800，名义 **5.22U**、margin 1.04，exchange id `4175860560388927489`；09:36:38 cancel_remaining（pending-entry 清理），未成交。
- **口径链**：5.56U sizing → IntelligentAgent 中风险时段降 70%（56.9057→39.8340／9.6461→6.7523／7.2093→5.0465）→ 执行器 5U 微单下限回抬数量（50 ARB／9 SUI／7 XRP）→ 终值 5.00/5.22/5.48U；门链正证 TradeCostAnalyzer PASSED（0.14/0.09/0.14%）、P30 min profit ok（5.54/5.56/5.64）、FingerprintMasker 掩码、成交回执与仓位核对闭环。
- **归因修正**：首笔真实委托并非 spot_grid×SUI（其网格价格未触层级、窗口内无 spot_grid 信号），而是旁路窗口内的 grid（ARB/XRP）与 scalping（SUI）。
- **窗口内 attempts 全量（09:12:40–09:43:59）**：capital_focus symbol 51＋strategy 16、REGIME_SWITCH 35、insufficient_volatility 9、signal_conflict 8、agent_rejected 5、ev_cost_gate 3、strategy_priority 2、order_placed 3／cancelled 4／filled 1；微单门 0。
- **四态与错误面（09:45）**：is_paused=False、equity 30.8866、effective_peak 30.9142（dd≈0.09%）；pause_journal 138 行自 boot 零新增；L0/shadow/KillSwitch 未动；开仓 1（XRP long 7 持 SL/TP）；error pid=27824 49 行零 traceback（manual_override_liveness 24 设计发布＋REST 慢段/超时 23＋#368 1＋#486 1）。
- **结论**：sizing 单点修复验收达标——实盘单笔名义重新落 5–6U 带且真实委托恢复；旁路 #2 窗口内后续信号由执行器门（agent/cost）裁决，至 09:46 无新交易所委托。24h 成本/毛利观察自 09:12 起计；出现异常按停手项上报。
