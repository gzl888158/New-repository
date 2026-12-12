# r136 装载验收 + r118 冻结记录（2026-12-09 23:05–23:08）

> 授权：操作者五项拍板（load_mode=A、签现有提案、shadow 同开、keep_all、L8→L1…周排期）。
> 本批只做「冻结 r118 → 签 peak → 启动 → 核验」；未解除暂停、未恢复交易、未下单/撤单/划转。
> 启动后 L0 保持武装，`is_paused=true` 由引擎按 35.62% 回撤重新落定。

## §1 r118 WIP 冻结与备份

- 备份目录：`E:/新建文件夹/_r118_freeze_20261209_230208/`
  - `files/`：9 个 tracked WIP 原件（config.yaml + 8 py）
  - `docs/`：4 个 `_r118_*` 文档原件
  - `tests/unit/test_r118_agi_giveback_arbitrage.py`：r118 未跟踪测试（冻结时补收）
  - `patches/all_tracked.diff`（29,784B）、`config.diff`（904B）、`r118_py.diff`（28,878B）
  - `stash_create_sha.txt` = `5469a17c5cb8c76528f12dae5df2cefa020a30ad`（commit 对象，不在 stash 列表）
  - `status.txt`、`head_commit.txt`、`RESTORE.txt`
  - `ops_untracked/`：5 个本线未跟踪探针/回归脚本（为 `dirty_py=[]` 临时移出，非 r118）
- 冻结动作：`git checkout --` 还原 9 个 tracked 文件；移出 4 个 `_r118_*` 文档与 r118 测试；
  工作树 `git diff --stat` 为空、无 r118 残留；`config.yaml` YAML 解析通过。
- 恢复方式：
  - 整包 WIP：`git stash apply 5469a17c5cb8c76528f12dae5df2cefa020a30ad`
  - 补丁：`git apply --3way E:/新建文件夹/_r118_freeze_20261209_230208/patches/all_tracked.diff`
  - 文件副本：按 `files/`、`docs/` 路径拷回；r118 测试与 5 个 ops 脚本分别在
    `tests/unit/`、`ops_untracked/scripts/ops/` 下拷回即可。
- 冻结前核查：无 python 进程；8 个 py 最后修改 12-05 20:44–20:48；config 仅 r118
  `give_back`＋`arbitrage_opportunity` 两段（22 行）。未发现活跃写入/占用。

## §2 E5 签字与消费

- 签字文件：`data/peak_repair.json`（提案原样＋`signature={signed_by:"operator",
  signed_at:"2026-12-09T23:04:48"}`）；五字段未改。
- 校验：`validate_signed_repair` → `(True,"ok")`；core sha =
  `605a9d5a9a4ea38d7158b919aeaf97bcf6739dbfe7ead34875e3b0fcf79c3629`（与公告一致）。
- boot 消费（23:06:01，pid 28688）：
  - 日志：`r136 PEAK REPAIR APPLIED id=pr-605a9d5a9a4e peak=21.9721 effective=21.9721 engine_peak=21.9721`
  - 归档：`data/peak_repair_applied/peak_repair_pr-605a9d5a9a4e.json`（含 applied 块）
  - journal：`data/peak_repair_journal.jsonl` 1 行；源文件已删除
  - `risk_status.repair_id = pr-605a9d5a9a4e`，`peak_repair` 溯源块在

## §3 启动与验收

- 命令：`OKXQT_SHADOW_MIRROR=shadow .venv/Scripts/python.exe -X utf8 start.py`
- 启动：23:05:41 预检；23:05:47 engine（28688）；watchdog 32008；dashboard 32608；
  dashboard `/api/health` = healthy，heartbeat 2s，watchdog running。
- 指纹（`data/boot_fingerprint.json`）：`commit=b296747`、`role=engine`、`pid=28688`、
  `dirty_py=[]`、`config_dirty=[]`、`tree_gaps=[]`；`tree_clean=false` 仅因 966 个
  未跟踪非 py 回归产物（日志/输出），属预期。
- 风控终态（23:08:05）：`is_paused=true`、`pause_reason="Max drawdown exceeded"`、
  `pause_owner=engine:risk_drawdown`、`pause_time=23:06:21.764946`；
  peak/effective/engine_peak 均 = 21.9721；current=14.14495；DD=**35.62%**；
  `repair_id=pr-605a9d5a9a4e`。
- L0：`kill_switch_state.json` 仍 `enabled=true`（reason=dashboard_web）；boot 日志
  `KillSwitch restored as ENABLED from disk (fail-closed)`。23:06:30 后 opening 信号
  在 `risk_gate` 被 `trading_paused:global_risk:Max drawdown exceeded` 拒绝（BTC/ETH）。
- 委托面：`orders.db` 总数 16550 不变，23:05 后新增 0 行，无 placed/filled；
  交易所只读探针：positions/pending/algo 全空，totalEq=14.1391。
- 影子：引擎/watchdog/dashboard 进程环境均确认 `OKXQT_SHADOW_MIRROR=shadow`；
  但 `data/shadow_mirror.jsonl` 不存在（0 行）。原因：暂停＋L0 使所有 opening 信号
  止于 risk_gate，未到 `_submit_and_finalize`，属零样本而非未启用。`shadow_mirror_report`
  输出 `rows=0 (empty ledger)`。影子验收需等首批可提交委托。

## §4 需要知情的两个时序事实

1. boot 先按旧峰值 909.50 算出启动回撤 98.44%，按内置防死螺旋把 effective peak 重置到
   当前 14.14；随后 E5 签名文件才把峰值族统一设为 21.9721。最终以 E5 值为准（日志
   23:06:01.014 的 98.44% 是 E5 消费前的中间态）。
2. `#372` 不跨 boot 承接上一进程暂停态，因此 23:06 初 `is_paused` 短暂为 false；随后
   35.62% ≥ tier3/max drawdown 触发引擎自暂停（23:06:21.764），并执行
   `_handle_max_drawdown`（无持仓，零委托）。终态暂停成立。

## §5 证据与遗留

- 证据：`docs/ops/_load_20261209_boot.out`、`logs/trading_2026-12-09.log`
  （56415–56417、56646、57273–57276 行）、`data/pause_journal.jsonl` 末行、
  `data/peak_repair_applied/`、`data/peak_repair_journal.jsonl`。
- 遗留：`tree_clean=false`（966 个未跟踪回归产物，非代码）；影子 0 行；
  `equity_monitor` 峰值已按 14.14 外部流动重锚（E5 只管 risk_status 峰值族，见 r136 §6）。
- 下一步：按周启动 L8（instrumentation，红证先行＋全量回归＋不装载）；之后
  L1→L2→L3→L4。装载窗口与签字另议。
