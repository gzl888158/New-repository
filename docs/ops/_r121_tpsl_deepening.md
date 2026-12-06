# r121 TP/SL 深化：盘点、量化、最小实施与重启记录

日期：2026-12-06（夜）。会话：TP/SL 深化 + 用户指令重启。
状态：分析完成；最小实施已落盘并绿测（未入库）；全量回归进行中（结果见文末）。

## 1. TP/SL 链路盘点（结论）

链路：策略信号 TP/SL → AdaptiveTpSlEngine（ATR/波动/regime/绩效/盈亏保护合成 + 平滑）
→ P1-4 只收紧止损钳制（long: max(adaptive, signal)；short: min；TP 不限）
→ ConditionalOrderManager 阶梯止盈（near=entry+0.6×range 40%，mid=base 50%，far=1.5×range 10%）
→ OKX 条件单（reduceOnly）；本地监控：ProfitLockEngine（保本/分批/移动）、
trailing_take_profit、reversal_take_profit、stop_loss_manager、tp_sl_monitor。

各启用策略参数（当前 config.yaml）：
- ema_trend：ATR SL 2.0× / TP 3.5×，SL 上限 2%，TP 上限 4%
- donchian：ATR SL 3.0× / TP 8.0×，SL 上限 2%，TP 上限 4%
- trend：固定 SL 2%，TP 6%（tp1 2% / tp2 4% 分批）
- scalping：SL 0.2%，TP1 0.3% / TP2 0.6%，移动 1.2%/0.5%，保本 1.2%
- grid：SL 1.5%，TP 4%，移动 1.0%，保本 1.2%，tp1 50%→0.5×、tp2 40%→0.85×
- adaptive_tp_sl：base SL 3.5% / TP 6%，ATR mult SL 1.5 / TP 3.0，cap SL 1–8% / TP 1–30%，
  保本缓冲 max(2×taker×1.5, 0.1%)，移动激活 1.5% / 回撤 0.8%，阶梯 0.6/1.0/1.5
- profit_lock：保本 0.5%，分批 1.2%/50%，移动 0.4%

今日 BTC 实例（entry fill 46298.7）：
- SL 挂 45114.5 = −2.56%（adaptive 44334.27 被信号 SL 收紧到 45114.5）
- near TP 48074.3（+3.83%）→ **0.02 张=2 张合约，40% 档=0.008→向下取整 0 张，整档跳过**
- mid TP 49258.11（+6.39%）挂 50%，far 50737.815（+9.59%）吃剩余量实际 50%
- 即用户看到的 −1.92% / +7.09% / +10.31% 是对 ~46000 市价的距离；相对入场为 −2.56% / +6.39% / +9.59%

## 2. 量化证据（trades 265 笔，2026-10-14 → 12-06）

exit_reason 分布（n / 合计 PnL USDT / 胜）：
tp_tp1 66/+32.48/61；grid_layer_exit 44/−6.16/12；unknown 40/+0.90/18；
stop_loss 33/−6.58/6；dynamic_tp1_breakeven_stop 26/+0.44/14；profit_lock_partial 18/−1.44/16；
profit_lock_trailing 12/+0.19/8；take_profit 11/+2.51/11；risk_reduce 6/−2.17/0；
profit_lock_breakeven 4/−0.02/2；tp_tp2 3/−0.39/0；reversal 1/−0.03；dynamic_tp2_sl_uplift 1/−0.002。

按策略：grid 187/59.4%/+21.52；ema_trend 33/54.5%/+0.18；trend 31/51.6%/+0.09；
scalping 5/20%/+0.24；spot_grid 5/40%/−0.39；sync 4/0%/−1.94。

MFE（position_history 逐笔采样，最近 60 笔覆盖 55）：p25 0.13% / p50 0.366% / p75 1.145% / p90 2.518%；
到达率：≥0.3% 53%，≥0.5% 42%，≥1% 29%，≥2% 18%，≥3% 2%，≥4% 2%，≥6% 0%。

成本（同期合计）：净 +19.72；费用 6.445 + 滑点 4.899 + 价差 2.939 + 资金费 1.168 = 15.45 USDT ≈ 毛利的 44%。
成交滑点 552 笔：均值 0.079%，p50 0.041%，p90 0.174%，p99 0.545%（各策略均值 0.073–0.094%）。
持仓时长 p50 1.93h / p90 11.56h。

stop_loss_audit：92 笔止损合计 −63.11（!）；8 笔保本上移止损 0。
profit_lock_audit：partial 63 笔均值 +0.733%；trailing 23 笔 +0.432%；breakeven 12 笔 +0.127%。
复盘：partial 18 笔“胜但亏”（费用吃掉）——小档落袋在成本面前是负期望。

今日阶梯 TP 日志计数：near_skip 3、near_placed 5、mid 8、far 7、SL 21。

结论：
- TP 不是“太远”——p50 MFE 仅 0.37%，≥2% 只有 18%，mid/far 档（+6.4%/+9.6%）绝大多数单摸不到；
  结构性问题在于：TP 体系按“趋势大波段”设计，而实际成交以网格/短波段为主（grid 占 71%）。
- “难触发”的三层来源：① 档位距离 vs 真实 MFE 分布错配（费率+滑点再砍 0.1–0.2%）；
  ② 提前退出过多：保本/移动/分批合计 23% 的退出发生在 TP 之前（其中 partial 净亏）；
  ③ 小资金 0.02 张下阶梯 TP 被最小张数取整结构性降档（今日实例）。

## 3. 问题清单（按影响排序）

P0（已致损/已在实盘出现）
1. 提现被计入回撤：出金 298.95 USDT 后 engine_peak 727.667 未下移，重启即触发 15.98% tier2
   → 强平（12-06 23:03，实际平掉 BTC 0.02 @ 46298.7，实现 −0.0403 USDT）。运行时已用手工修复
   （engine_peak→611.364271 + peak_repair 标注），**代码级修复未实施**。
2. 小资金阶梯 TP 最小张数降档：0.02 张时 near 档整档消失，2 张合约全押在 100%/150% 距离。

P1（结构性拖累期望）
3. 止损独大：92 笔 −63.11，而 TP 侧总盈利仅 ~+35；SL 距离被信号层收紧（2–2.56%）但入场质量不足。
4. 提前退出网络过密：profit_lock 保本 0.5% + trailing 0.4% + partial 1.2% 与 scalping/网格参数叠加，
   MFE p50 仅 0.37% 的行情里频繁“保本出/小赚出”，费用转负。
5. 成本占比 44%：滑点 p90 0.174%/p99 0.545%，对 0.3–0.6% 级别的 TP 是致命折扣。

P2（参数微调即可）
6. trend/ema_trend 的 TP（4–6%）与实际 MFE（p90 2.5%）错配；donchian TP 8×ATR 基本不可达。
7. adaptive TP cap 30% 形同虚设；staged ratios 0.6/1.0/1.5 未随波动率/regime 调整。

## 4. 已实施（最小可行版本，未入库）

r121：`core/conditional_order_manager.py::allocate_staged_quantities`
- 当 0 < 总张数 < 档位数 时：由近到远每档 1 张，优先保证最近档可挂出（其余档 0）。
- 张数 ≥ 档数时行为完全不变（标准 40/50/10 剩余量兜底）。
- 红证先行：tests/unit/test_r121_staged_tp_min_lot.py 先红（2 failed: two_lots/one_lot）后绿（5 passed）。
- 相邻面 190 项单测全绿；复杂度闸门经 sanctioned --update 后 PASS（LOC 263417，基线已快照
  %TEMP%/r121_complexity_baseline_pre.json）。

r122（提现不计入，决定 3）：`kernel/external_flow.py` + `risk/global_risk.py` + 配置
- 水位落盘：`data/external_flow_state.json` 保存 last_bill_ts + recent_ids（≤200）。重启后
  首次轮询回放 `ts > 水位` 的 130/131 流水（按 billId 去重），不再“只建基线、跳过停机期”。
  仅首次安装（无水位）才只建基线。
- 峰值下移：`PeriodBaselineReanchor` 对净流出 transfer_flow<0，把 `_peak_equity /
  _effective_peak / _engine_peak_equity` 按额下移并 floor 到当前权益（净流入不动峰值，
  只平移周期基线）。12-06 的 298.95 提现造成的假回撤从此在源头消除。
- 启动宽限：`risk.external_flow.boot_grace_seconds=90`。回放基线未就绪且回撤 ≥ tier1 时，
  暂缓回撤类处置（只推迟动作，判定口径不变；回放完成/超时/低回撤立即恢复；异常 fail-open）。
- 配置接线修复：`configs/settings.py::RiskConfig` 显式声明 `external_flow`
  （与 #499/#158 同族的 model_dump 丢键缺陷；不声明则 state_path 永远为 None）。
- 费用门槛（决定 2 配套）：`adaptive_tp_sl.min_tp_cost_mult: 3.0` → 单档 TP 距离
  < 3×taker 往返费（≈0.3%）跳过不发；默认 0=关闭。
- 拉取失败守卫：账单拉取失败返回 None（区别于“成功但无流水”的 []），不得置
  baseline_ready。否则首次安装（无水位）时拉取失败，下一次成功会把 50 条历史
  流水全部当新划转回放——首个部署日必踩。红证先行（红→绿）。
- 启动 sanity：宽限结束/回放完成后的首个 tick，若回撤仍 ≥ tier1 则 CRITICAL 明示
  “按真实回撤处置、峰值不自动改写”（只告警，不掩盖真实亏损）。
- 红证先行：先红（10 failed / 1 passed）→ 修复类名导入后 11 passed；补 schema 防回归
  与拉取失败守卫后本文件 9 passed，本组合计 18 passed；相邻面 217 passed。

参数重调（决定 2，已落地 config.yaml）：breakeven 0.5%→0.9%、trailing 0.4%→0.7%；
adaptive base_tp 6%→4.8%、atr_tp_ratio 3.0→2.4、max_tp 30%→15%；
trend tp1 2%→1.5%/tp2 4%→3%/final 6%→3%；ema atr_tp_mult 3.5→2.8/final 4%→3%；
donchian 8×ATR→4.5×ATR。

## 5. 建议方案（未实施）

参数级（短期，可直接调 config）：
- profit_lock.breakeven 0.5%→0.8–1.0%；trailing 激活 1.5% 保持但回撤 0.4%→0.6–0.8%
  （减少 MFE 0.3–0.5% 区间的“保本洗出”）。
- trend/ema_trend TP 目标与 MFE p90 对齐：tp1 2%→1.2–1.5%，tp2 4%→2.5–3%；
  donchian TP 8×ATR→4–5×ATR 或直接禁用其>4% 目标。
- scalping/网格：把 taker 往返成本（~0.1–0.15%）写进最小 TP 校验，TP<3×成本不发单。

结构级（中期）：
- 阶梯 TP 的比例随「距入场距离 / ATR」动态化，并在总张数不足时退化为“单档近 TP + 移动止盈”。
- ProfitLock 与策略层 TP 去重合并（当前两套并行，语义重叠）。
- 成本模型前置：下单前用 fill_quality 的 p90 滑点做期望值门槛。
- 提现不计入（防止封控）代码修复：external_flow 首次轮询账单落盘 → PeriodBaselineReanchor
  下移三峰值（floor 到当前权益）→ 启动时峰值 sanity 复位。

验收指标：TP 触发率、MFE 捕获率（落袋/最大浮盈）、平均捕获 R、每笔净期望（扣全成本）。

## 6. 重启与事故时间线（2026-12-06）

- 23:02:26 最小重启拉起（kill 引擎 → watchdog respawn，PID=24248）。
  首启触发“提现计入回撤”已知 bug：stale engine_peak 727.667 → TIER 2 15.98% → max drawdown
  → EMERGENCY LIQUIDATION；trading_recovery 减仓 50% 后平掉原 BTC 0.02 @ 46298.7（实现 −0.0403），
  原 3 笔条件单随之消失。
- 23:04:54 修复后二次重启：risk_status.engine_peak_equity 727.667→611.364271（附 peak_repair 注记），
  PID=2716（shim）/ 20176（engine）。核验：无 tier2、心跳/闸门/AGI 正常；新开 BTC 0.02 @ 45919，
  SL 44653.6（0.02）+ TP 48865.7（0.01）+ TP 50333.6（0.01）三笔 live。
- 23:07:03 全栈健康（supervisor/ops_watchdog 均报 healthy）。
- 23:08:44 **外部受控停栈**：data/stop_inflight.json（pid 21264，inflight=0）落盘，
  trading.db 23:08:52 检查点后引擎/watchdog/dashboard 全部退出（非崩溃；日志无异常尾部）。
  自动拉起路径随 watchdog 一起消失 → 触发用户剧本“拉起失败则全栈 stop/start”。
- 23:15:37 全栈启动（start.py）：watchdog 23208、引擎 1352（shim 16268）、dashboard 25696。
  本次启动装载了当前工作树（含 r118 与 r121 未入库改动，boot fingerprint #368 dirty=151 为已知 CRITICAL）。
- 23:15–23:17 核验：心跳 running；23:15:54 “启动同步通过，下单闸门已开放”；#486 权益未可信仅首 tick
  跳过 1 次后确认（current_equity 611.41）；tier 全 false、dd≈0、peak 611.364271 稳定；
  持仓对账：BTC long 0.02 @ 45919（mark ~46170，upl +0.05），三笔条件单均 live；TopAGI/QuantAGI 循环已注册。
- 23:36:24 **r122 引擎级重启部署**（kill 引擎 1352 → watchdog 拉起 shim 14316/child 6912；
  watchdog/dashboard 不动）。启动前快照：BTC long 0.02 @ 45919、3 笔条件单 live、
  totalEq 610.90、engDD≈0。
- 23:36–23:38 部署核验：dirty=203（r122 未入库 + r118 遗留，已知 #368）；#486 仅首 tick；
  23:36:44 “启动同步通过，下单闸门已开放”；**r122 运行时代码实证**：
  data/external_flow_state.json 由新引擎落盘（watermark=22:37:20 提现单时间戳，
  首次安装按设计只建基线、不追账历史）；风险循环 dd≈0、tier 全 false、未暂停；
  交易所侧持仓 0.02 @ 45919 与三笔条件单（TP 48865.7/50333.6、SL 44653.6）原样 live；
  error 日志仅既有 #368/#486/manual-override/extreme_volatility 模式，无新增异常。
- 00:23 第二次引擎重启（装载含 c11/c16 修复的最终工件）：shim 4276/child 28508；
  00:23:41 闸门开放；跨重启水位保持 1796567840000、**无重复回放入账**；
  dd≈0、tier false；期间条件单已由引擎自适应更新（SL 45289.4、TP 47971.8/48920.2），持仓 0.02 不变。

## 7. 测试与回归

- 单测：tests/unit/test_r121_staged_tp_min_lot.py 5 passed（先红后绿）；
  test_r122_withdrawal_exclusion.py 9 passed、test_r122_tp_min_edge.py 4 passed（先红后绿，
  含 schema 防回归与账单拉取失败守卫）。
- 相邻面：adaptive_tp_sl / conditional_order_manager / global_risk / external_transfer /
  r116 隔离 等 14 个文件 217 passed。
- 复杂度：PASS（基线刷新至 LOC 263632；更新前快照 %TEMP%/r122_complexity_baseline_pre.json）。
- 配置接线验证：load_config() 后 c['risk']['external_flow'] =
  {'state_path': 'data/external_flow_state.json', 'boot_grace_seconds': 90}。
- 全量分块回归（证据链）：
  · 23:17 / 23:31 两次作废（运行中改代码，不作为证据）。
  · 23:34:43 第一次完整跑：8350P/4F，BAD=[4,11,16,18]。逐项归因：
    - c04：已知 #498（qbot second kill-switch writer），预期单红。
    - c11：r122 真回归——启动 sanity 对非 __init__ 构造的 GlobalRisk 实例
      AttributeError('_boot_sanity_logged')；已改 getattr 兜底，并对「无划转代理」
      的账管 fail-open（不暂缓）。test_r486_equity_verified 18 passed 复绿。
    - c16：环境串扰——测试构造器直接回载实盘 data/conditional_orders.json，
      实盘 3 笔活动条件单使断言 2!=1（测试自身污染实盘状态文件的同族问题）。
      已在构造期 patch _load_active_orders（仅测试隔离），test_core_modules 42 passed。
    - c18：非确定性串扰——单文件 5 passed、按原块文件清单精确复跑 399 passed；
      12-05 16:25 亦出现过同项。不修，持续观察。
  · 00:00:19 第二次完整跑（修复后）：8352P/2F，BAD=[4,5]。c11/c16/c18 全绿（修复确认）；
    c04=#498；c05=test_338（漂移检查拒绝写实盘）与实盘引擎写竞态——失败断言内容是
    data/clock_skew_status.json 被 pid=6912 的 scheduler.clock_skew_refresh 在测试窗口
    改写（时间戳 00:06:59），单独复跑 1 passed，判定环境串扰、非代码回归。
  · 00:24:20 第三次完整跑（最终工件 + 第二轮重启后）：**8353P/1F，BAD=[4]——唯一红为
    已知 #498**；c05/c11/c16/c18 全绿；mutation-guard CLEAN，总耗时 1430s。验收通过。

## 8. 拍板记录

12-06 用户已全部批准：① r121 入库；② 参数级重调；③ 提现不计入代码修复；
④ 部署窗口（下次引擎重启一并带上）。当前状态：实现+单测+复杂度全绿，
全量回归运行中 → 随后入库（排除 r118/外部改动）→ 引擎重启部署 → 观察。
