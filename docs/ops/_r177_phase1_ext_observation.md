# r177 Phase 1 续观方案与基线（10fa1b1＋shadow，12h/24h 期满复评）

- 日期：2026-12-15 12:50（只读；不写任何 `data/` 文件）
- **用户拍板**：按当前 `10fa1b1`＋shadow 续观 12–24h 的 `allow_pool` 产出，期满出复评再定（不立即切换 Phase 2 实盘）。
- 观测对象（不变式）：运行引擎 `10fa1b1`（r177.1+r177.2+r179 P0/P1）／pid 11028／tree_clean=true／boot 10:50:52、ready 10:50:57；全链 `OKXQT_SHADOW_MIRROR=shadow`（进程 env 注入，`.env` 仍 off、config 未改）；续观期内不重启、不改配置、不装载 P2（`2660bd0`），除非用户另行发令。
- 续观窗口：**起点 2026-12-15 10:50:57**（与截断窗无缝衔接，本窗口全程运行 `10fa1b1`）
  - **+12h 检查点：2026-12-15 22:50:57**（先到，首个期满复评点）
  - +24h 检查点：2026-12-16 10:50:57
- 期满交付：复评报告（`docs/ops/` 下 `_r177_phase1_ext_report.md`）＋统计原文（同名 `.out`，同一只读脚本 `ext_snapshot.py` 输出），随后请用户拍板 Phase 2 与否。
- 基线证据：`docs/ops/_r177_phase1_ext_baseline.out`（2026-12-15 10:50:57 → 12:50:38，1.99h，占 12h 检查点 16.6%）。

## 一、复评指标（沿用 `_r177_t22_candidate_pool_plan.md` §四，重点补 allow_pool 样本）

1. **allow_pool 产出与分布（本续观核心）**
   - 行数、按策略、按币种、按小时；`allow_pool` 占 focused 决策行比例。
   - 方向一致性：与重放反事实池基线同向——{XRP,SUI,ARB} 可放行 1508/3019＝50.0%，增量上界 +609（grid 243为主、trend 26）；实盘策略注册现状（当前活跃 grid/ema_trend/trend，scalping 未注册）下按实际策略解释。
   - 池内三币覆盖 XRP/SUI/ARB；XRP 若未以 `allow_pool` 出现，需核对是否经 focused-symbol 正常门放行（`allow`）或其他分支，并给出计数。
   - 一致性：池内 opens（shadow_intents）− 池内 allowed 应≈池内 `strategy_not_focused`/`single_position_limit` 等拒绝数；orders 行逐币＝allowed 逐币。
2. **名义合规**：opens 名义严格 in[5,6] 与含 6.0 帽浮点容差（≤6.0005）两口径；**>8U 必须 0 笔**；closes 不适用开仓口径。
3. **安全**：orders 全 rejected、`exchange_order_id` 非空 0、filled/cancelled 相对启动基线 1994/572 零增量、`shadow_mode`↔日志 `[shadow] suppressed` 一致、Traceback 0、paused=False、kill_switch enabled=False、L0 off、回撤口径（engine_denominator=effective_peak）不变、白名单 0 条、allocation reason 无新增码、CRITICAL/ERROR 无池相关新族、只读探针 positions/pending/conditional 0/0/0。
4. **留痕项（单列，不阻断）**：shadow 下 prelude `set_leverage` 调用次数（非委托）、`transfer_to_trading TIMEOUT`/`Skip transfer` 次数（无实际划转）。

## 二、中期中止条件（任一触发 → 立即停手报用户，不擅自动配置）

- 出现任何真实委托：`exchange_order_id` 非空 / filled 或 cancelled 增量 / 交易所只读探针出现委托或持仓变化（手动仓除外）。
- paused=True、L0 触发、kill_switch enabled=True，或条件单保护丢失。
- 单笔 shadow intent 名义 >8U。
- 池相关连续 ERROR/CRITICAL 或其他未解释的池相关异常。

## 三、基线快照（10:50:57 → 12:50:38，1.99h；原文见 `.out`）

- **allocation_decisions**：234 行（allowed 12 / denied 222）；`open_position_count` 全为 0（手动 XRP 已平，单仓门不再挡）。
  - reason：`symbol_not_focused` 202（BTC 102 / ETH 100）、`strategy_not_focused` 20（XRP 17 / SUI 3）、`allow_pool` **11**、`allow` 1。
  - allowed 12 笔**全为池内**（SUI 9 / ARB 2 / XRP 1），非池 0 → r177.1 旁路只放池内已生效。
  - `allow_pool` 11 行：SUI 9（全 grid）、ARB 2（grid 1 / trend 1）；首个 10:53:10.270 SUI grid；按小时 10 时 2 / 11 时 5 / 12 时 4；覆盖 **SUI/ARB＝2/3**。
  - XRP：1 笔 `allow`（10:58:43 grid，`pool_pass=False` → 当时为 focused symbol 正常门放行，非 `allow_pool`）；另 XRP grid 17 笔因 `strategy_not_focused` 被拒（聚焦策略轮换所致）。
- **shadow_intents**：235 intent/verdict（全 `mode=shadow`；passed 234 / blocked 1＝`risk_gate_blocked:L2_in_trade`）；opens 235 / closes 0。
  - opens 名义：min 5.4079 / p50 5.9573 / max **5.990198**；严格 in[5,6] **235（100.00%）**、≤6.0005 235（100.00%）、>6.0＝0、>8U＝**0**。
  - opens 按币：BTC 102 / ETH 101 / XRP 18 / SUI 12 / ARB 2；池内 32 vs 非池 203；按策略：ema_trend 203 / grid 30 / trend 2。池内 opens 32 − 池内 `strategy_not_focused` 20 ＝ 池内 allowed 12，逐项对上。
- **orders.db**：窗口 12 行全 rejected、`exchange_order_id` 非空 **0**；`shadow_mode` 7（SUI 7）↔ 日志 `[shadow] suppressed` 7（SUI 7）；余 `rejected_by_cost` 2 / `failed` 2 / `rejected_by_agent` 1（提交前拒）。总状态 rejected 15326 / filled 1994 / cancelled 572，filled/cancelled 相对启动基线 **零增量**（总行数 17892）。
- **日志**（trading_2026-12-15.log 窗口段）：INFO 5956 / DEBUG 13672 / WARNING 1984 / CRITICAL 2 / ERROR 78；Traceback **0**。
  - CRITICAL 2：#486 权益未可信种子瞬态 1（10:51:03）、`[ALERT-CRITICAL] account_unreachable` 1（网络）；无池相关。
  - ERROR 78：TimeoutError/ServerTimeoutError 37、HTTPS/Proxy 17、WebSocket 重连族 ~9、order_persistence patrol I/O 3、Leverage set degraded 2、`transfer_to_trading TIMEOUT` 1（10:53:24 仅告警跳过）、其余零星；无池相关。
  - 留痕：`Leverage set` 确认 8 次（SUI 5 / ARB 2 / XRP 1）＋degraded 2；`transfer_to_trading` 尝试 1（TIMEOUT 后 skip，无划转）。
- **运行态**：health 200 healthy、heartbeat_age 8s、restart_count 0；is_paused=False；kill_switch enabled=False / triggered_at None；current_equity 30.052103、effective_peak 30.052113、engine_denominator=effective_peak；manual_protection count 0；白名单 0 条；boot commit `10fa1b1`、tree_clean=true。

## 四、工具与口径

- 只读快照脚本（仓库外 `ext_snapshot.py`）：`python ext_snapshot.py [START_ISO] [END_ISO]`，默认 START=2026-12-15T10:50:57、END=now；输出 [A] 窗口/[B] decisions/[C] shadow_intents/[D] orders.db/[E] logs/[F] 运行态；全程只读、不写 `data/`。
- 12h/24h 期满复评：固定 END=2026-12-15T22:50:57 或 2026-12-16T10:50:57 运行同一脚本，落 `docs/ops/` 下 `_r177_phase1_ext_report.md`＋同名 `.out`，走台账/证据门禁后提交（到期才生成，届时随复评同提交入库）。
- 边界：续观纯只读；任何装载、重启、改 `.env`/config、Phase 2 实盘放开均需用户明确发令；`.env` 只能由用户本人编辑；不碰手动仓/白名单登记；不碰 r118 WIP。
