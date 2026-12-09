# r147 影子信号镜 Step 1：risk_gate 之前落信号→意图（含将被拒的单，零委托）

- 背景：r133 `ShadowMirror` 挂在 `_submit_and_finalize`（全门禁之后），暂停期信号在 risk_gate 即被拦，影子 0 样本（r146 收口实测 `data/shadow_mirror.jsonl` 不存在）。本步把“影子入口”前移到风控裁决之前，为 Step 2 虚拟撮合供数。
- 原则：纯观测、fail-open、零交易所委托、不触达执行器；同 `OKXQT_SHADOW_MIRROR` 开关（off 默认零开销）。

## 1 实现（提交 b88d0c3，3 文件 +420）

1. 新模块 `execution/shadow_intent.py`：`ShadowIntentRecorder(path=data/shadow_intents.jsonl, mode)`；`record_intent()` 每信号一行 intent（ts/seq/intent_id=SIxxxxxxxx/phase=pre_risk_gate/trace_id/signal_id/symbol/strategy/signal_type/direction/order_type/price/quantity/leverage/confidence/is_close）；`record_verdict(intent_id, verdict, reason)` 一行 verdict（passed/blocked/exception，reason≤300 字）；追加写、锁内自增、异常全吞；`load_shadow_intent(config)` 与 `load_shadow_mirror` 同语义（env 优先、`intent_path` 可覆写）。
2. `services/signal_processor.py`：
   - `_run_risk_check` 变为观测包装：先 `record_intent`，再调原函数体（原样保留为 `_run_risk_check_inner`）；异常路径落 `exception` 裁决后重抛；未捕获拒绝时（`_push_dead_letter` 先命中）由列 context 回填 `blocked` 裁决，保证每个 intent 恰一条 verdict；
   - `_push_dead_letter` 顶部挂钩：当前信号与 context 同一对象且未写裁决 → `record_verdict(blocked, reject_reason)`（trace_id 复用；缺失时由原逻辑生成并回写 signal）。
3. 开关：`OKXQT_SHADOW_MIRROR`（off/shadow/mirror，也可 `execution.shadow_mirror.mode`），与 r133 影子同一开关；默认 off。

## 2 红证（先行）

- 新用例 `tests/unit/test_r147_shadow_intent_capture.py` 11 条：recorder（off 零写/字段/裁决/目录异常 fail-open/env 覆盖）＋风险检查挂钩（intent 先于暂停检查、blocked 恰一次且 reason 以 `trading_paused:global_risk:` 开头、passed 裁决、平仓信号暂停下放行、坏 recorder 不破坏风控、无 recorder 保持旧死信行为）。
- 父提交 c4ae3e4 上 **9F/2P**（2 绿＝坏 recorder 容错＋无 recorder 向后兼容，属设计内的 legacy 守卫），证据 `docs/ops/_r147_red_proof.txt`；b88d0c3 上定向 **11P**，相邻拒单溯源/暂停门套件 **72P**。

## 3 回归与验收

- 全量回归（起点 b88d0c3，隔离 worktree `_r147_verify`，生产 `.env` 注入＋两份运行期数据文件只读复制）：**8,714P/10F/3S/881.23s**（收集 8,727），输出 `docs/ops/_r147_regression_full.out`。10F 全归因，本批新增不可归因红 = 0：
  - 4 条＝已知红（与 r146 基线同集）：复杂度冻结（[A] 264,597→268,328＝累计 +3,731，本批 numstat 精确 **+183**＝shadow_intent +127／signal_processor +56，测试 +237 不计；违规集与基线同集、零新增，不 `--update`）／r74 普查 564≠553／r77 普查 564≠553／r85 `qbot/live_runner.py` 写方；
  - 6 条＝r49 取证面门禁：ledger（c4ae3e4 行）引用的 `docs/ops/_r146_base_known_reds.txt`、`_r146_env_parity_rerun.txt` 此前**未入库**（该门禁按 git 入库状态判定，主树在盘可绿、隔离 worktree 必红）。**修复＝本批 docs 提交将两份证据入库**；`git add` 后主树 r49 单文件复跑 **28P 全绿**（2026-12-10 01:1x 实测）。属证据面遗留，非本批代码回归。
- 装载后验收：`data/shadow_intents.jsonl` 出现 intent/verdict 成对行（暂停期每分钟级产生，无需解暂停）；intent 行 `phase=pre_risk_gate`；每 intent_id 恰一条 verdict；交易所零委托（orders.db 无新 placed）；Step 2 报告 `would_trade` >0 且 `skipped_not_eligible` 仅统计非暂停拒绝。

## 4 边界与回滚

- 边界：不改任何风控判定/顺序；不改死信原有逻辑（仅加观测钩子）；`.env`/密钥不打印不提交；scratch 探针脚本不提交。
- 回滚：`git revert b88d0c3`（删除 recorder 接线与挂钩；账本文件独立于代码，可留存/删除均无副作用）。
