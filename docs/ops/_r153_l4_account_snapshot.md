# r153 L4 延迟批次：风控/账户单次快照（r133 §B2 L4）

- 口径（r133 §2.3 原文）：`_run_risk_adjudication`、`_ensure_trading_balance`、`get_account_info`——650s 尾部的账户 REST→≤0.3s；每笔订单只取一次 account/positions 快照（TTL 5s，fail-closed 上限 60s 已有）；裁决器输入全部来自快照。
- 原则：不改阈值、判据与 fail-closed 语义（`_validate_quantity_and_notional` 判据源码钉不动、60s 宽限超龄 None 原样、裁决链零改动）；只改取数路径——谁在什么时候打 REST。本批**不装载**。

## 1 实现（提交 7db55d1，生产 6 文件 numstat 净 0；测试 1 文件 +205；设计稿 `_r153_l4_design.md`）

1. `_position_eviction.py`（+18/−8，净 +10）：`_get_account_info_cached` 升级为账户快照唯一入口——getattr 化（partial host/鸭子类型兼容）＋**失败负缓存**（`_account_info_last_fail_ts`：失败后 1 个 TTL 窗内不再重试，否则同一笔订单 sizing/margin/名义额三个消费点各付一次 15s 超时）；TTL 5s 与 60s 宽限语义原样。
2. `_capital_checks.py`（+4/−4，**行数中性 374**）：`_check_margin_sufficient` 改读快照（异常 → 快照内宽限/None，判据与 fail-closed 分支原样）；`_ensure_trading_balance` 首单划转的 to_thread 目标改为快照读取（8s `wait_for` 超时保护原样）；`_get_positions_checked` getattr 兜底 2.0→5.0。
3. `_dependency_setup.py`（+4/−10，净 −6）：`_get_min_notional` 删除私有 `_account_equity_cache`（2s TTL、常态 miss、与别处不共享）改读共享快照；删 `import time`。
4. `_signal_handling.py`（+2/−2，±0）：`handle_signal` sizing 的 to_thread 目标改为快照（异常兜底分支原样）。
5. `_order_persistence_mixin.py`（+2/−2，**行数中性 156**）：`_log_account_diag` 改读共享快照（取消 `get_account_info_async` 直查）。
6. `_executor.py`（+1/−5，净 −4）：删 `_account_equity_cache/_account_equity_cache_ttl` 字段；`_positions_cache_ttl` 默认 2.0→5.0（与账户快照同频）。

## 2 红证（先行）

- 新用例 `tests/unit/test_r153_l4_account_snapshot.py` 10 条：
  - ① 三站共用一次 REST（min_notional→margin）；新鲜快照 0 REST 且同对象复用；
  - ② 断网降级 3 条：30s 旧快照宽限放行（父提交此处误杀）、失败负缓存 1 次/窗（父提交 3 次）、61s 超龄 fail-closed 不变；
  - ③ 首单划转与 margin 共用一个快照；
  - ④ positions 快照 TTL=5s（`__init__` 默认值源码钉＋3s 内复用行为）；
  - ⑤ 五类消费者源码签名：`_capital_checks`/`_dependency_setup`/`_signal_handling`/`_order_persistence_mixin` 不得再出现裸 `okx_client.get_account_info`；
  - ⑥ 裁决链零 REST 静态见证：`risk_adjudicator` 无 `okx_client`、`RiskGate.validate` 无 account REST / 无 `get_active_position_count`。
- 父提交 1a8e941 上 **6F/4P**，证据 `docs/ops/_r153_red_proof.txt`（红因：margin 断网误杀 False、三站 3 次 REST、首单 2 次、私有缓存绕过快照、TTL 默认 2.0、四文件源码签名）；7db55d1 上定向 **10P**。

## 3 回归与验收

- 定向相邻（主树）：13 文件（blocking_rest_guard／position_query_fail_closed／r102/r97 站点表／r396／r91／order_executor 四件／executor_contract／capital 两件）＝**172P＋7F**；7F 全为 `executor_contract` 环境红（主树生产 `.env` 的 `OKXQT_SHADOW_MIRROR` 全局抑制 fake exchange 落单，与 L2/L3 已归因一致，隔离 worktree 全绿）。
- 全量回归（起点 7db55d1，隔离 worktree `_r153_verify`，生产 `.env` 注入排除 `OKXQT_SHADOW_MIRROR`＋运行期数据只读复制；单进程 pytest；mutation guard CLEAN＝worktree 除 `_full.out/_full.err` 外零变化）：**4F/8,786P/3S/786.90s**（收集 8,793＝8,786+4+3；`docs/ops/_r153_regression_full.out`，untracked 惯例）。4F 全为已知红：复杂度冻结 [A]／r74 普查 566≠553／r77 普查 566≠553／r85 `qbot/live_runner.py` 写方；**零新增可归因红**。用例数闭合：r152 树 8,783＋本批 10＝8,793。
- 复杂度冻结（不 `--update`）：[A] 264,597→**268,932**＝累计 +4,335 **与 r152 持平（本批生产净增 0）**，numstat 精确闭合＝_position_eviction +10／_dependency_setup −6／_executor −4／其余 ±0；**违规集 53=53 零新增**（脚本实测 1A+38B+14C；B/C 条目集合差分一致，`_position_eviction`/`_dependency_setup`/`_executor` 数字平移）。evidence：`docs/ops/_r153_cf_before.out` / `_r153_cf_after.out`（untracked 惯例）。
- 不变式验收（代码面）：快照新鲜 → 订单热路径 0 次 account REST；断网且快照 ≤60s → 旧快照放行（各判据原样）；快照 >60s → None → 各消费者既有 fail-closed 不变；失败窗内每单 ≤1 次 REST 尝试；`_validate_quantity_and_notional` 判据源码钉（r396 同尺门禁）与 `_risk_gate.py`/`risk_adjudicator.py`/`signal_processor.py` 零改动。
- 装载后验收（下批装载后观测）：`[LATENCY]` breakdown 的 pretrade/post_risk 静默段（账户取数）归 ≈0.3s 内；同一 trace 至多 1 次 account＋1 次 positions REST；无新增 `position_capacity_unknown` 类死信。
- 范围外观察（另签）：`RiskGate.get_active_position_count` 的 L1 缓存分支引用全仓不存在的 `get_cached_positions`（死代码）⇒ 每个开仓信号的容量预检仍打一次 positions REST（信号阶段，非执行器 650s 尾巴）；修复需动冻结文件或重排 fail-closed 语义，本批如实取证不修。

## 4 回滚

- `git revert 7db55d1`（含新测试文件）：纯取数路径替换，无 schema/配置/状态机变更；`_r153_l4_design.md`/`_r153_red_proof.txt`/本文档为证据，可不回退。
