# r158 装载轮 12:39 boot 指纹交叉核对（只读存证）

- 触发：运营者粘贴 `2026-12-10 12:39:17.792 | CRITICAL | utils.boot_fingerprint:write_boot_fingerprint:117 - [#368] launcher 装载的是**脏工作树** commit=4816ae2 tree_digest=sha256:b44a8f64c9a9cb2bb15998fa09f923cb dirty=991 config_dirty=[]（这份指纹不能当「== HEAD 即已签字」用）`
- 性质：只读核对；除本证据文件外零写操作；未触碰引擎/暂停/L0/shadow/订单；不替代 r158 装载轮（另一会话，12:26–13:0x）自身验收（CK3 13:00 收官）。
- 核对时点：2026-12-10 12:40–12:46（+08:00）。

## 1 指纹断言核对

- `commit=4816ae2` ≡ 当前 HEAD（r157 peak_repair 签章提交）；`config_dirty=[]`。
- `dirty=991` 构成（`git status --porcelain` 实测）：
  - **989 × `??`（untracked）**：历批证据产物（`docs/ops/_r1xx_*.txt/.out/.md` 等，非代码）；
  - **2 × ` M`（已跟踪修改）**：`docs/ops/daily_report_2026-12-10.md`（新增 §八 r158 装载轮）、`docs/ops_action_ledger.md`（r158 台账行）——均为 r158 会话正在书写的文档；
  - tracked 代码/配置差异 = **0**（无 .py/.yaml/.json 配置改动）。
- 结论：该 CRITICAL 为 #368「脏树指纹不能当 == HEAD 即已签字」的防呆宣告，**非故障、非代码漂移**。严格等价凭据不可用；本次可用替代证明：`config_dirty=[]` ＋ 脏项全为文档/证据面 ＋ tracked 代码零差异 ⇒ 装载内容 ≡ HEAD（4816ae2）。

## 2 二次 boot（未入档项）

- 12:27 装载链（`_r158_load_and_window.txt` 记录）：worker pid=**12460**（CK1 12:37 实测 uptime 600.8s running）。
- **12:39:17.792 launcher 再次写出 boot 指纹 → 12:39:22.428 新 worker pid=32892**（17 线程；12:39:55 scheduler 全量启动：Trading/Decision/AntiDebounce/OpsSelfHeal 等 loop 注册完成）。即本 CRITICAL 来自窗口内的**第二次 boot**，r158 证据文件 CK1 仍记 pid=12460，尚未入档。
- 12:38–12:39 日志无 crash/traceback/shutdown 显式痕迹；倾向为再次执行 `start.py`（来源待 r158 会话 CK3 交代）。
- 两轮 boot 指纹一致（commit=4816ae2、config_dirty=[]）；12:39 boot 错误面 = 预期两条：`#368`×1（本条）＋`#486`×1（12:39:30 权益种子守卫「25.23 是 config 种子，未经账户确认」——首同步前设计路径，r158 预期清单同款）。
- 当前心跳：pid=32892、status=running、start_time=2026-12-10T12:39:22.428035（12:41:52 实测 uptime 150.2s）。

## 3 状态快照（与 r158 记录吻合，无文档外异常）

- **暂停**：`is_paused=False`、`pause_owner=unknown:no_reason`（未暂停态正常值）、`pause_time=None`。语义＝#286 boot 丢弃磁盘暂停＋操作者签字「装载即恢复交易」（r158 拍板），非状态漂移。
- **L0**：`enabled=False`、`by=dashboard:sha256:306ca828`、killswitch history `disable @2026-12-10T11:33:43.643230`（操作者平手动 OKB 空仓时解除，r158 轮未再武装）。
- **orders.db**：最新行 = `trace evt-mxh157nb-00799`，OKB-USDT-SWAP `risk_l3` 保护性减仓（距强平 8.68% 触发），`status=rejected`、`reject_reason=shadow_mode`、`exchange_order_id=None`、未成交；`create_time` 12:01:15（**先于** 12:27 装载，属旧进程 pid 25612）。我此前基线 16,551→16,552 之差即该行，**非装载后新单**；12:27 后新单 0。
- **shadow**：`.env` 中 `OKXQT_SHADOW_MIRROR=shadow` 在位；`[shadow] suppressed live order` 末两条 = 07:46 SOL-USDT-SWAP（evt-mxgs1460-00011）／12:01 OKB-USDT-SWAP（evt-mxh157nb-00799），均旧进程；12:39 后零报单到达执行器（无新 suppressed 样本属正常）。
- **equity/peak**：`engine_equity≈25.2314`／`engine_peak=25.231464`／`effective_peak≈25.2314`。路径＝12:27:43.875 签章 APPLIED `pr-8b29d2195442`（三 peak→14.1447）→ 自动抬升规则（equity 25.2315＞14.1447）改写为 25.231464（r158 文档 §八 在案，设计路径非签章失效）。
- **repair 审计字段**：12:39 boot 后 `risk_status.json` 的 `repair_id`/`peak_repair` 为 **null**（数值 peak 未丢；凭据链 `data/peak_repair_applied/peak_repair_pr-8b29d2195442.json` ＋ `data/peak_repair_journal.jsonl` 第 2 行完整）⇒ 待 r158 会话 CK3 确认是否预期；若无字段保留要求则无害。
- **交易所面**：12:29 只读探针 totalEq=25.2176、POSITIONS/PENDING/ALGO 全空（r158 记录；本轮未重复联网探针）。
- **影子与 Stage 1**：`data/shadow_intents.jsonl` 2,108 行（SI00000027 @12:39:10，phase=pre_risk_gate、verdict=passed）；v2 Stage 1 窗口不受重启影响——`--since-ts 2026-12-10T10:57:13` 按 intent 时间戳过滤，计数与窗口不因 boot 重置。

## 4 边界与待办

- 本核对全程只读：零下单/撤单/划转；未改暂停/L0/shadow/config；不触碰引擎与手动仓（never_touch）。
- 移交 r158 会话 CK3（13:00）：①补记 12:39:17–22 二次 boot（时刻/原因/影响面）；②确认 `repair_id`/`peak_repair` 字段 null 是否预期。
- 引用证据：`docs/ops/_r158_load_and_window.txt`、`docs/ops/daily_report_2026-12-10.md` §八、`docs/ops_action_ledger.md`（r158 行）、`logs/trading_2026-12-10.log`、`logs/error_2026-12-10.log`（行 849–850）、`data/orders.db`、`data/risk_status.json`、`data/pause_journal.jsonl`、`data/kill_switch_state.json`、`data/heartbeat.json`、`data/shadow_intents.jsonl`。
