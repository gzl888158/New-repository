# r148 影子信号镜 Step 2：虚拟撮合与纸面绩效（交付收口）

- 预注册口径：`docs/ops/_r148_shadow_paper_design.md`（v1，先于数据定版；Stage 1 窗口内不改口径）。
- 提交：`afd6fba`（模块+CLI+测试，+793）＋`92a8dcc`（口径对齐修正，+146/−22）＋`ac7d67c`（漂移口径—对真实成交 join，+25/−8）。本批**不装载**，纯离线工具。

## 1 交付物

1. `execution/paper_matcher.py`（纯函数、零网络、零执行器 import，AST 门禁锁定）：
   - `join_intents`：intent/verdict 行配对；同一 `signal_id` 只取首条；无裁决裸意图按 passed（兼容单元输入）。
   - `is_would_trade`：passed 或仅被暂停拦下（`trading_paused:*` / `risk_gate_timeout_trading_paused`）；`is_close` 意图 v1 排除；其余 blocked/exception 不计。
   - `PaperMatcher.simulate`：下一整分钟起撮合；限价 15 分钟内触价成交（成交价=委托价，maker 0.02%）；市价下一根 open＋3.6bp 不利滑点（taker 0.05%）；退出按策略括号（同根 K 线先 SL，悲观），SL 加 3.6bp＋taker、TP maker、scalping 30min 时间退出；SL 退出 K 线不计 MFE（“SL 从未先盈利”悲观口径）。
   - `atr_sl_pct`：Wilder ATR(14) on 15m，`min(2×ATR/price, 2%)`，数据不足回退上限。
   - 指标：filled/closed/open/unfilled/invalid/skipped、胜率、mean/Σnet、Σcost/Σgross、SL-MFE≤0 占比、以 14.1354U 为基准的最大回撤。
2. `scripts/ops/shadow_paper_report.py`（只读 CLI）：读 intent 账本＋K 线缓存 → `data/shadow_paper_report.json`；`--fetch` 可联网抓 OKX 公共 1m K 线（只读、零鉴权）并回写缓存；覆盖率按预注册口径 join `order_attempts`（layer=risk_gate 且 reason=trading_paused*，trace 或 ±2s+symbol+strategy）；漂移按 mirror 记录 vs 真实成交；输出 Stage 1 九项 flag（无样本项为 null）。
3. `tests/unit/test_r148_paper_matcher.py` 19 条（含 AST 门禁：模块无下单/撤单/网络调用）。

## 2 红证与冒烟

- 父提交 c4ae3e4（模块不存在）：**19F/0P**，证据 `docs/ops/_r148_red_proof.txt`；92a8dcc 上定向 **19P**。
- 口径修正红证：afd6fba（旧口径实现）上最终 19 用例 **5F/14P**（去重/is_close/缺价 invalid/委托价成交/Wilder 五项新口径断言），证据 `docs/ops/_r148_fix_red_proof.txt`；92a8dcc 上 19P 全绿。
- CLI 冒烟（合成 2 意图：暂停拦截限价单＋passed 市价单）：filled=2、closed=1（TP 净 0.85982U，成本/毛利 4.46%）、open=1；覆盖率 join 真实 `trading.db` 只读可跑（样本窗口 147 行 paused 拒绝正常命中 0——合成标的，机制验证通过）。

## 3 回归与验收

- 全量回归（起点 ac7d67c＝本批最终提交，隔离 worktree `_r148_verify`，生产 `.env` 注入＋运行期数据只读复制）：**8,748P/10F/3S/841.54s**（收集 8,761＝8748+10+3），输出 `docs/ops/_r148_regression_full.out`。10F 与 r147 同族、零新增不可归因红：已知红 4＝复杂度冻结（[A] 264,597→268,784＝累计 +4,187；本批 paper_matcher 净 +343＝332＋22−11，r149 净 +113；`scripts/` 不计入冻结算，数字精确闭合；不 `--update`）／r74 普查 565≠553／r77 普查 565≠553／r85 `qbot/live_runner.py` 写方；r49 取证面 6＝同 r147 根因（两份 r146 证据未入库，worktree 必红），本批 docs 入库后主树 28P 闭合。较 r147 树 **+34 用例全绿**（r148 19＋r149 15）。
- 装载后 Stage 1 操作序列：引擎装载（保持暂停＋shadow）→ `shadow_intents.jsonl` 积累 → 每日/按需 `python scripts/ops/shadow_paper_report.py --fetch` → 报告 flag 全 true（filled≥100、mean_net>0、成本/毛利≤30%、SL-MFE≤0≤40%、coverage≥99%、drift p50≤10bp/p90≤30bp、DD≤10%）方可进入 growth plan Stage 2 评审。

## 4 边界与回滚

- 边界：不改交易链路/执行器；不写回任何交易状态；纸面盈亏仅供评审；`data/paper_klines.json`/报告 JSON 均数据面（gitignored）。
- 回滚：`git revert 92a8dcc afd6fba`（纯新增模块与 CLI，删除即回退；intent 账本不受影响）。
