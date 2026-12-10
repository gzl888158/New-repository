# r154 影子纸面撮合 v2：容量/保证金＋权益路径回撤＋bps 指标＋ATR 归位＋双成交口径（预注册稿）

- 性质：**v2 预注册稿（非闸门）**。签字前 v1 仍是 Stage 1 唯一判据；v2 采纳需用户签字并触发 Stage 1 窗口重置（100 笔计数重起、≥4 周重计）。
- 提交：`05a5c44`（设计稿＋模块＋CLI＋测试＋红证，5 files，+1,352；其中生产净增 +375）。
- 对应 r153 红查归因（`docs/ops/_r153_stage1_red_analysis.md`）：P1 保证金/并发、P2 权益路径回撤、P3 bps 主指标、P4 ATR 括号归位、P5 双成交口径、P6 分组、P7 参考漂移观测——七项全部按稿落地。

## 1 交付物

1. `docs/ops/_r154_shadow_paper_design_v2.md`：v2 预注册稿（先于跑数定版；含采纳流程：签字→窗口重置→报告切换）。
2. `execution/paper_matcher_v2.py`（375 行，纯离线，继承 v1 原语）：
   - P1 容量/保证金：`max_open` 默认 12（= config `position_manager.max_total_positions`）；notional=qty×entry；margin=notional/leverage；悲观可用权益＝base＋已实现＋Σ_open min(0,uPnL)（浮盈不计、浮亏全额）；同分钟先出后进；拒因分类 slots/margin/bankrupt。
   - P2 逐分钟权益路径回撤：realized＋open MTM、peak 相对；eq≤0 判破产并钳制 100% 终止。
   - P3 主指标 net/notional bps：`mean_net_bps`、`weighted_bps`（USDT 数值保留为辅）。
   - P4 ema_trend/trend 共用 `min(2×ATR14(15m), 2%)` 括号（TP 3%）；15m 不足回退 2% 并计 `atr_fallback`。
   - P5 双口径：L=限价触价（闸门主口径）／M=次根 open 市价（对照，非闸门）。
   - P6 strategy/symbol 分组；P7 参考漂移（entry=|成交价−触发后首根 1m open|；exit(SL/time)=|成交价−退出根 close|，观测项非闸门）。
3. `scripts/ops/shadow_paper_report_v2.py`（332 行，只读 CLI）：读 intent 账本＋1m/15m 缓存 → 双口径输出 `data/shadow_paper_report_v2.json`；`--fetch` 抓 OKX 公共 1m（≤40 页/symbol）＋15m（≤8 页/symbol）并回写缓存；覆盖/漂移 join 与 v1 同口径；stage1 九项 flag 取 L 口径，`stage1_ready = 全部非 null 为 true`。
4. `tests/unit/test_r154_paper_matcher_v2.py` 19 条（容量/margin/slots/同分钟先出后进/破产、权益路径回撤、ATR 括号与回退、L/M 双口径、bps、ref_drift、与 v1 对齐的 SL 优先/time exit/eligibility/invalid、含 AST 纯离线门禁）。
5. `docs/ops/_r154_red_proof.txt`：红证记录。

## 2 红证与定向绿

- 父提交 `e5deb70`（模块不存在）：**19F/0P，1.93s**，证据 `docs/ops/_r154_red_proof.txt`。
- 实现后定向：`test_r154_paper_matcher_v2.py`＋`test_r148_paper_matcher.py`（v1 回归）**38P**（1.81s）。
- 绿跑期修正 2 处测试夹具（非实现变更）：① A 提前在 bar3 触 TP 的 K 线 highs 调低，使保证金同分钟释放测试按预期在 bar5 止盈；② ema_trend ATR 测试仅 2 根 K 线时成交根与 SL 同根（v1 原语跳过 ts≤entry_ts 的根）——加第 3 根，成交不触 SL、次根触 SL。
- CLI 冒烟：合成样例两口径跑通；真实账本 `--fetch` 离线跑通（1m＋15m 缓存就位，atr_fallback=0）。

## 3 v2 离线对照结论（非判据；完整证据 `docs/ops/_r154_shadow_v2_offline.out`）

- 同窗对照（账本 818 intents，base 14.1354U，max_open 12）：
  - v1（闭仓累积口径）：filled 704、mean_net −0.40625U、sum_net −271.37U、dd **1919.8%**；
  - v2-L（新模型）：filled_raw 704 → accepted 78（margin 拒 626、slots 0、bankrupt 0）、closed 74、mean_net_bps **−33.70**、weighted −49.93、sum −3.82U、cost/gross 17.37%、SL-MFE≤0 占比 58.33%、dd **28.80%**（首破 10% @03:06，未破产）；
  - v2-M（对照）：accepted 69、mean −28.47bps、dd 23.22%。
- v2 九项 flag：filled_ge_100 F(78)、mean_net_bps_positive F、cost_gross≤30% T、sl_never≤40% F、zero_exchange_orders T（结构性）、coverage≥99% T(99.27%)、drift p50/p90 null×2、dd≤10% F ⇒ **stage1_ready=false**（v2 下 Stage 1 仍诚实为红）。
- 结论：v2 修正消除了 v1 的回撤模型失真（1919.8%→28.8%）与 USDT 单位缩放，但**红的方向未变**——核心否决是信号负期望（ema_trend/trend 小样本全 SL；grid 小样本为正）+ 限价逆向选择，与 r153 归因一致；同时 14U 本金下容量约束本身就是筛单器（626/704 因 margin 拒）。

## 4 回归与冻结

- 全量回归（起点 `05a5c44`，隔离 worktree `_r154_verify`，主树 venv 3.12.4）：**4F/8,805P/3S，449.48s**（收集 8,812＝4+8,805+3），输出 `docs/ops/_r154_regression_full.out`。
  - 4F 与 r153 基线同集合（零新增不可归因红）：复杂度冻结 live 与基线不一致（[A] 264,597→269,307＝累计 +4,710；本批 +375 全为新文件，不 `--update`）／r74 普查 566≠553／r77 普查 566≠553／r85 状态文件唯一写方。
  - 较 r153 基线（4F/8,786P/3S/786.90s）：**+19 用例全绿**（r154 新增 19 条），通过数 8,786→8,805。
- 双跑说明（归因留痕，证据 `docs/ops/_r154_regression_full_envleak.out`）：首跑按原样注入 `.env` 得 20F/8,788P/4S/471.62s，16 个新增红全部为**环境性、非代码回归**：① 12 项因 `.env`（今日 01:40 起）含 `OKXQT_SHADOW_MIRROR=shadow`，经 `configs/settings.py::load_dotenv()` 灌入测试进程，executor 日志实证 `[shadow] suppressed live order`（executor 契约 7、r133 terminal 3、r146 1、r133 shadow-config 1）；② 4 项因 worktree 未按 r153 规格复制运行期 `data/` 文件（manual_override 3、r72 1）。复跑前按 r153 规格补齐 `data/` 运行期文件复制，并以空值中和测试进程的 `OKXQT_SHADOW_MIRROR` 泄漏（`.env` 本体未改），即得上述 4F。
- 遗留观察项（建议下一小批处理）：12 个受影响用例对 `OKXQT_SHADOW_MIRROR` 非密闭（应加 conftest autouse fixture 清除或 monkeypatch），否则生产 `.env` 含该开关时隔离全量回归必现 12 红。
- 复杂度冻结：total_loc 264,597→269,307（r153 累计 +4,335；本批 +375 全部落新文件 `execution/paper_matcher_v2.py`；该文件最大函数 60 行，无新增 ≥150 行函数）；`scripts/`、`tests/` 不计入生产冻结。按惯例不 `--update`，门禁维持已知 FAIL（与 r148–r153 相同）。

## 5 边界与回滚

- 边界：纯离线模块＋只读 CLI；不改交易链路/执行器，不写回任何交易状态，零委托；报告/缓存 JSON 均数据面（gitignored）。v2 采纳前 v1 判据不变。
- 回滚：`git revert 05a5c44`（纯新增 5 文件，删除即回退；影子账本不受影响）。
- 待签项：v2 采纳＝Stage 1 窗口重置；不签字则 v1 判据维持。**2026-12-10 已获用户签字采纳**（提交 `4e8d59d`，r155）：判据已切 v2-L，窗口自 2026-12-10T10:57:13 重起，详见 `docs/ops/_r155_adoption_hermeticity.md` 与设计稿 §9。
