# 运营日报 2026-11-25

## 一〇〇、第 78 轮·工具批（#325 口径诚实化 ＋ #333 发布段归属 ＋ #330 装载指纹落盘 ＋ #326 时钟偏移可见 ＋ #338 探针自捕）：**开工第一件事不是改代码——交易所已连不上 9 小时，而系统唯一的通知方式是有人主动去看板**

### 1. 本轮的取向仍然是接线，但本轮的读者是运营者

队列里排的是 r77 收口时定下的工具批。开工前置巡检（只读、零动作）先给出了两件与代码无关、
却直接决定本轮所有读数怎么读的事：OKX 出口自凌晨起不通，以及引擎在 04:38:59 自己武装了 L0
KillSwitch。所以本轮的产出有两半：一半是把「读数不可归因」这几处接上出口，另一半是把外部事件
在盘上留下可复核的痕迹，并把需要运营者决策的部分单独列出来（第 6、7 节）。我没有解除暂停、
没有动 KillSwitch、没有重启、没有代配代理或告警通道。

### 2. 出口断连：两把尺给出两个起点，我没有挑一个当结论

| 源 | 总行数 | 连接失败行 | 首条 | 末条 |
|---|---|---|---|---|
| `logs/trading_2026-11-25.log`（明文，扫描 08:22:48） | 232,575（带时间戳 221,853） | 57,107 | 2026-11-25 00:12:40 | 08:22:48 |
| `logs/trading_2026-11-24.log.zip`（对照基线） | 237,790 | 105 | 03:34:47 | 18:49:56 |
| `data/logs/system_2026-11-25.log`（另一 sink，00:23:56 起） | — | 74,882 | 04:33:57 | 09:02:31（未结束） |

失败密度从 0.073 次/小时变成 7,002 次/小时（约 9.6 万倍），形态从「零星抖动」变成「连续满屏」。
**两个 sink 的首条时间不一致（00:12:40 与 04:33:57）**，按 r73 起在用的规则（多源字面量计数必须声明
歧义，不许默认取一个），我把它写成歧义而不是结论：能确定的是「到 09:0x 仍未结束」，以及
**04:33:57 这个点和漏斗最后落盘 04:33:36 只差 21 秒**——第 4 节的归因只用这一对同 sink 的时间。

当前时刻的三路独立复测（inline `python -X utf8`，GET `https://www.okx.com/api/v5/public/time`，timeout 8 s）：

- `.env` 代理 → `URLError SSL: UNEXPECTED_EOF_WHILE_READING`；`.env` 里 `HTTPS_PROXY` **为空**
  ⇒ 引擎用的代理配置不来自 `.env`，这条与 7897 不同源，仍失败。
- `127.0.0.1:7897` → 同一 SSL EOF；TCP `connect_ex` 却是 0（端口活着）。
- 直连（无代理） → 同一 SSL EOF。
- 监听 7897 的进程：08:2x 是 pid 84276 `com.vortex.helper`（StartTime 08:21:10），09:02 复测已是
  pid **88536** ⇒ 40 分钟内代理换过一代，端口一直活着、隧道一直被上游重置。

派生后果全部可复核：行情类调用整族失败（`Error getting positions` / `Error getting account info` /
`Failed to get ticker for XRP|SUI-USDT-SWAP` / `Async request exhausted retries`），04:34 起日志密度从
约 190 行/分钟跳到约 700 行/分钟（04:34–05:00 共 19,046 行，多出来的几乎全是重试失败噪声），
WebSocket 断线字面量窗内 345 条。**交易所侧本轮无法验证**：`scripts/ops/exchange_drift_check.py` 在
PROXY_DOWN 时直接返回，所以「交易所侧有没有外部挂单/成交」测不了，只能测本地（第 8 节）。
判读不变：这是运营者侧 VPN/代理出口问题，不属本仓库代码路径，我不代改、不代重启第三方进程。

### 3. 引擎自武装 L0：方向我支持，归因面缺失

`data/kill_switch_state.json`（mtime 11-25 04:38:59）：

```
enabled      = True
reason       = "realtime_risk risk_margin value=1.0000 threshold=0.7000 level=emergency"
enabled_by   = risk_monitor:margin
triggered_at = 2026-11-25T04:38:59.464826
```

与上轮收口时的差别只有一行 mtime（11-23 14:25:37 → 11-25 04:38:59），而**这个变化来自主进程自己的
`risk_monitor`，不是人为改动**。时序与断连窗吻合：取不到 account/margin → 饱和度量为 1.0000 → emergency。

别把这条读成好消息。`value=1.0000` 正是 台账#243/#145 一族「不可证伪的饱和度量」在实盘的又一次现形：
「取不到数据」与「保证金率真的很差」在这一个数字上无法区分，回执里也读不到「因为取不到账户数据」这一层。
保护动作方向是 fail-closed（禁止开仓），资金面安全，这条我不反对；**解除需要运营者下令**，属安全削弱类
改动，按既定授权我不动它。登记 **台账#336（P1，登记不修）**。现在同时是 `is_paused=true` ＋ KillSwitch
armed 双保险，恢复交易前需运营者明确指令。

### 4. #325 与 #337：把「存量」与「窗口」拆开，再把上界替成实测

交付（`kernel/signal_funnel.py`）：口径不再写死字面量，而是导出模块常量——

```
SCOPE_LABEL_REPLAYED = "cumulative_replayed_from_disk"   # 带 persist_path：跨重启累积
SCOPE_LABEL_PROCESS  = "current_process"                 # 纯内存：真的只算本进程
```

落盘实例从此自称 `cumulative_replayed_from_disk`；快照新增 `since_boot`（本进程窗口增量，含
`replayed_from_disk` 标注是否回放过）、`writer_pid`、`persist_path`、`flush_threshold`。
同批修掉一个真实的数据丢失形状：**只读进程的 flush 会把盘盖回旧存量**（看板侧 flush 丢掉 5 笔增量，
红证 `test_reader_process_flush_does_not_clobber_newer_data`）。爆炸半径 +1 个文件：
`data/observability_stats.json` 的 `signal_flow` 段同样自称 `current_process` 而实为回放存量
（`started_at`=11-24T17:57:13 却累计 32,480 笔 ⇒ ≈36 笔/分钟，明显不是本次启动的量），而
`core/signal_flow_stats.py:4-6` 只是 `kernel.signal_flow_stats` 的 `sys.modules` 别名 shim——
**两文件同源同对象**，所以装载后一处修覆盖两处，也正是「两源相减可以作差」的前提。

**#337（本轮实测得出的新判据）：盘上 mtime 停更 ≠ 进程停了。** 落盘条件是 `dirty >= _FLUSH_EVERY(25)`
且间隔 ≥10 s（`kernel/signal_funnel.py:60,150-152`），所以「自 04:33:36 起」只给得出「少于 25 笔」的上界。
用第二个源（`data/observability_stats.json`，由 `orchestration/scheduler/_monitoring.py:263` 每 60 s 写，
节拍本身就是存活信号，与 `data/heartbeat.json` mtime 09:01:32 互相独立）把上界替成实测：

| 计数器 | 04:33:36（落盘源 mtime） | 08:59:54（60 s 源 `updated_at`） | DELTA / 266.3 min |
|---|---|---|---|
| candidate | 32,479 | 32,480 | **+1** |
| published | 32,365 | 32,366 | **+1** |
| publish_failed | 108 | 108 | **+0** |
| received | 33,894 | 33,895 | +1 |
| signal_rejected | 31,932 | 31,933 | +1 |
| source_rejected | 160,788 | 160,806 | +18 |
| executor_queued / order_rejected / exchange_open_accepted | — | — | **+0** |

本窗 ≈0.23 笔/小时；同进程前一窗（11-24 20:29:39 → 11-25 04:33:36，8.07 h）实测 ≈3.5 笔/小时
（对 20:08–20:29 的 ≈183 笔/小时已是 52× 衰减）⇒ **再降 15×**。

替代解释已否掉：整段两窗 `is_paused=true` 连续成立（运营者 11-24 17:57:35 下的暂停从未解除，
`data/risk_status.json` mtime 09:04:43 仍 `is_paused=True`），而前一窗在同样暂停态下仍有 3.5 笔/小时
⇒ **「暂停导致静默」不成立，暂停压住的是下单、不是候选生成**。结论：断连是因、漏斗静默是果，
两者此前在磁盘上不可区分——这就是 #325 要接的那根线。

### 5. #333／#330／#326：三处「读不出来」接成只读出口

- **#333**（`data/redis_cache.py:16 resolve_signal_strategy()`）：策略键解析原先只认两个键，
  实盘载荷形状不在其中，使发布三段的 `strategy` 恒为空串、`by_strategy` 永远进不去。补齐解析后
  装载起才有归属面；**装载前盘上 `by_strategy` 仍恒空，勿读成未修**。
- **#330**（新 `utils/boot_fingerprint.py`，139 行，走 r75 的原子门；写点在 `start.py`/`main.py`；
  新只读端点 `GET /api/system/boot_fingerprint`）：`start.py` 印的 `Git 提交` 过去只活在控制台缓冲里，
  boot 之后 `get_git_commit()` 比的是此刻的工作树 ⇒ 装载证明不可事后复核（r76 三类证明里唯一不能
  重查的那一类）。此端点把「盘上指纹 == 当前 HEAD」变成随时可问的判据，契约与 #272/#318 同形：
  读不到也回 200，并把「读不到」写进 `state`/`gaps`。
- **#326**（新 `utils/clock_skew.py`，174 行；`scripts/ops/exchange_drift_check.py` 改为共用同一把尺
  `SKEW_TOLERANCE_MS`/`skew_ms_from_roundtrip`；新只读端点 `GET /api/system/clock_skew`）：本机比交易所
  快 10.34 s 是跨源时间窗判据的隐含前提，此前只在一次性工具输出里存在。读侧**不联网**（看板每次刷新
  不该打交易所 API），`missing`/`stale`/`failed` 是三种不同 `state`，不塌成同一个 0。

### 6. #338 自捕：「本轮只读」这句承诺骗过了我自己

把「算完即落盘」接进 drift 工具之后，**只读探针的既有单测在实盘 `data/` 里造出了一个真文件，
而且没有任何一条断言因此变红**。这是 台账#211/#301/#304 一族（路径不可注入 ⇒ 测试会话写实盘）的
**第 4 次复发**，区别只在于这次是我自己这一轮写进去的。两点取样：08:2x `data/` 内无
`clock_skew_status.json`，08:38（邻居批跑完）出现 321 字节同名文件；物证自报

```
{"skew_ms": 10, "source": "exchange_drift_check", "pid": 83840, "sign_convention": "local_minus_server", ...}
```

`pid=83840` 不在交易栈里（栈＝66360 真身 / 63544 venv 桩 / watchdog / 看板），是一次 pytest 进程；
`skew_ms=10` 与测试替身 `FakeOkx.public_time_ms()` 的构造逐字一致（往返中点比「交易所」快 10 ms）
⇒ **这个数不是测出来的，是夹具喂出来的，却被当成一次「交易所读数」写进了实盘目录**。conftest 守护同刻
出声，判据形态是 `created_not_removed`（凭空多一个文件），与 #301 的 `polluted_not_restored`（改坏状态）
是两种不同形态。

修法：`utils/status_file.py::default_data_path()`——**任何默认落盘路径解析器，在测试会话里必须退让
（返回 `None`），写侧退让时必须出声并退 `False`**；且退让的两半都要测（`status_path() is None` 是谓词，
「跑完 `check()` 盘上仍无文件」是结果），只测前者会漏掉「返回 False 但写到别处」这种形态。
删除那个文件之前先证「零消费者」（`git grep clock_skew_status HEAD` 命中 **0**，本轮改动尚未提交），
再删、并在 `docs/ops/_r78_338_live_write_evidence.txt` 留痕——判据是「删实盘目录里的文件之前先证明它没被
任何链路读」，而不是「文件看着眼熟、像是本轮造的」。同一把尺的第二处（`utils/boot_fingerprint.py` 的默认路径，
写点在 `start.py`/`main.py`、不在单测里跑）本轮不构成事故但构成实例，一并按 `default_data_path()` 处理。

两处退让谓词（`utils/status_file.default_data_path` 与 `kernel/signal_funnel._default_persist_path`）
判据逐字相同但**刻意不合并**：`utils → kernel` 的边已由 `utils/helpers.py:20` 立着，kernel 反向 import
utils 会新增包级环（架构门禁 [A]）⇒ 登记 **台账#339（P3，登记不修）** 为待解环债务。

### 7. 送达面：留痕 463 条、外部送达 0 条（#340），以及本轮才暴露的可达性出口缺失（#341）

`data/alert_delivery.jsonl`（全文件 6,509 行）中 ts ≥ 11-25T04:33 的 463 行，按 `monitoring/alert_delivery.py:47`
的 DELIVERY_VOCAB 对齐的 `delivery` 键统计：

- `no_channel_configured` **408**（首条 04:33:57，alert_manager 正门）
- `logged_only` **55**（首条 04:34:06，裸 `logger.critical` 经日志桥进投递面，`error="external_delivery_not_attempted"`）
- severity：WARNING 288 / **CRITICAL 112** / ERROR 58 / INFO 5；pid：66360（引擎）456 / 79240（看板）7

`logged_only` 那 55 条的原文是 `[ALERT-CRITICAL] account_unreachable: 无法获取账户信息`——系统在 **04:34:06**
就**知道**账户不可达，并以 CRITICAL 记了 55 次，唯一动作是写日志。04:38:59 的 `⛔ Global KillSwitch ENABLED`
同刻还有一行 `[alert-delivery] CRITICAL 告警无投递通道（provider 未配置）`。`data/notification_log.jsonl`
0 字节、mtime 11-24 17:56（boot）⇒ 约 11 小时零投递，与 #148 结案一致。**#241 建的「无通道也必须留痕」
这次真用上了**（能数出 463/0 这个对比），缺的是通道本身，而通道是外部依赖（webhook/邮件 provider），
属运营者决策 ⇒ 登记 **台账#340（P1）**。

**台账#341（P2）**：本轮能分清「进程活着」与「交易所可用」，靠的是我手写 `python -X utf8` 探针，
而不是系统里有一个可读出口——`exchange_drift_check.py` 在 PROXY_DOWN 时直接返回，看板上读不到可达性。
建议下一批补一个只读可达性出口（`utils` 探针 ＋ `GET /api/system/reachability` ＋ 与 #330 同款的落盘指纹，
按 #325 的口径标 scope）。这类「必须有人知道」的事件，目前唯一的知会方式是人主动开看板。

探针自捕（并入 #327 那一族的第 4 个形态）：第一次按 `status` 键取投递结果得到 454 个 `None`，
而**看不出是键名错还是值真为空**——与「静默空返回＝与正确谓词同形」同源。改用真实键名重测，
并把分母（全文件 6,509 行／窗内 463 行）一并写出。

### 8. 断连之后的恢复链：只读核实「隧道回来那一刻不会动您的手动单」

`core/okx_client.py:476/492-494` 在网络失败时置 `_disconnect_cancel_needed=True`，恢复后调用
`_cancel_all_orders_after_disconnect()`（`:496-539`）：它逐条走 `is_own_order(order["clOrdId"], self._cl_ord_id_prefix)`，
非自有单进 `foreign_orders` 计数不动，算法单/TP-SL 一律不撤，日志字面量 `[DISCONNECT-CANCEL]`。
⇒ 本仓库这条路径按 #80/#84/#91 的归属口径是安全的；交易所侧实际状态因断连本轮测不了（第 2 节），
恢复连通后应按 #341 的出口或 `exchange_drift_check.py` 复测。

### 9. 改前红证、背书与门禁

改前红证（`docs/ops/_r78_pre_fix_red.txt`）：**19 failed / 19 collected**——两条新测试文件全红，
其中 12 个是 `ModuleNotFoundError: utils.clock_skew / utils.boot_fingerprint`，正是「尚未实现」而非
「测不到」的形态（#245 家族要求红证可归因）。

第一次全量回归（`docs/ops/_regression_20261125_085203.txt`）：**1 failed, 7124 passed, 45 warnings in 702.83s**。
唯一那条红是 **#223 门禁抓到本轮我自己的新测试文件**：`tests/unit/test_r78_load_proof_330_326.py:313` 的
`git rev-parse` 探针用 `text=True` 而未声明 `encoding=`（runner stdout 是 cp936）。已补
`encoding="utf-8", errors="replace"` 并提交 `a4b9233`——**红的是新测试代码的门禁违规，不是行为回归**，
这一点在结论里单独说，因为「回归第一次是红的」这句话本身不带归因。

背书（`docs/ops/_regression_20261125_090642.txt`，`.err` **0 字节**）：

```
7125 passed, 69 warnings in 590.03s (0:09:50)
```

- 算术自洽：7124 ＋ 1（修好的那条）＝ **7125**。
- STAMP 09:06:43，marker `commit=a4b9233`／`file_count=1044`（＝1043 个跟踪 `.py` ＋ `complexity_baseline.json`）。
- `scripts/ops/py_mutation_guard.py --marker … check`：**CLEAN rc=0**；独立 mtime 反查：**1043 个跟踪 `.py` 中 0 个晚于 STAMP**。
- `exit=` 仍从不作判据（#137/#146）。

四道门禁全 PASS、基线未被本轮之后改动：复杂度 **497 文件／250,836 LOC**（基线在 `13fd09e` 内于
**08:48:55** 重锚，早于 STAMP ⇒ 未违 #236；r77 为 494／250,313，增量是本轮 3 个新 `utils` 模块）、
超长函数 **101 个不变**（无一越过 150 行线）、包 **21／环 1** 不变、blocking-rest 存量 **8/8**、反向依赖 **0**。
`ledger_row_gate.py`：**结构行 106 条，列结构全部规范**。备份 `backup/pre_regression_r78b_20261125_090636`
**VERIFY OK**（`trading.db` 94,470,144 B integrity ok；`orders.db` 10,756,096 B／orders 13,392；json 45 个）。

### 10. 资金面（只读、零动作）

引擎 pid **66360**（真身，created 11-24 17:57:03）＋ venv 桩 **63544** —— 与上轮同一批，**未发生非计划重启**；
装载栈仍是 r67–r75，**r77 的 `5a2ce68`/`f286807` 与 r78 的 `13fd09e`/`a4b9233` 均未装载**。进程普查已按 #313
自匹配防护执行（探针自身 cmdline 不含 `main.py`，命中 2 条）。`data/risk_status.json`：`is_paused=true`
（mtime 09:04:43，引擎周期写＝存活信号），`current_drawdown=0.007797388714021966`，三分母可读
（`effective_peak=29.65605802231273`／`peak_equity=156.97316417947096`／`initial_capital=29.654723533112616`）。
订单：`data/orders.db` 今日 **0 笔**（谓词 `cast(create_time as real) >= 1795536000`，即本地 11-25 00:00 的
epoch；测得 `now=1795566258.80`），全表 13,392 行、`max(create_time)`=1795229768.32 ⇒ 11-21 10:56:08；
`data/trading.db.active_orders` **0 行**。KillSwitch 与暂停态全程未动。

### 11. 队列与给运营者的三条待决

1. **队列①（激活重启）我建议延后到 OKX 可达之后**：boot 期取不到账户数据会让 #336 的饱和自武装与
   「装载证明」撞在同一时间窗里，判读会被污染；而 #286 已证 boot **不恢复** `is_paused`，重启后必须像
   r76（17:57:35.054）那样立即重申暂停。待装载批次：r76 遗留 ＋ r77（`5a2ce68`/`f286807`）＋ r78
   （`13fd09e`/`a4b9233`）。装载后要量的两件事：#322 的文案在审计出口处是否翻转，
   以及进程内 `signal_drop_stats()` 的归因（装载前盘上 `publish_failed` 不能归到任何一次 boot）。
2. **待运营者决策（我不代做）**：#340 告警通道 provider（外部依赖）、#336 的 KillSwitch 解除时机、
   以及出口本身恢复。当前是暂停＋L0 双保险，交易不会自动恢复。
3. 下一批候选：r78 常驻化批（`test_258_adaptive_audit.py:41` 的遗留 `NOW` ＋ #313/#327 探针自证门禁）
   ＋ #341 可达性出口；B1 余量 #257/#259/#282；已签字待办 #275、#148/#241、#139、legacy ③⑤⑦、#286 结案、
   #312（须签字，动的是保护阈值）、#321 拆分债务；运营者开口项 #296（本地领先 origin ⇒ `ci.yml` 六道门禁从未执行）。
   B2/B3 仍未签字；**#332/#334 修批成对**。

### 12. 本轮新增编号与谓词规则

编号：**#336**（P1 登记不修，risk_margin 不可达时饱和 1.0000 触发自武装——方向正确、归因缺失）、
**#337**（P2 已修待激活，mtime 停更不等于进程停止，落盘阈值未随行 ⇒ 读数无分母）、
**#338**（P1 已修，「只读」探针的新落盘步骤在 pytest 会话里写实盘 `data/`，且无断言可变红）、
**#339**（P3 登记不修，退让谓词两份拷贝，合并会造成 `utils↔kernel` 新环）、
**#340**（P1，断连约 4.5 h 期间零外部投递：留痕已成立、送达面不存在）、
**#341**（P2，缺「交易所可达性」只读出口：存活≠可用）。

谓词规则新增两条并入库：**累计存量不是窗口速率**（#325 的实操版——任何「A → B」的比值都要先问这两个数是
存量还是窗口读数）；**「本轮只读」这句自我承诺不覆盖「顺手记一条状态」，接线时必须把只读工具当写主来审查**
（#338，`exchange_drift_check` 原本就以「只读」为卖点，正是这个词骗过了判据）。

运维陷阱补一条：`.env` 的 `HTTPS_PROXY` 为空而引擎仍在用某个代理 ⇒ 代理配置不来自 `.env`，
按 `.env` 判「引擎走哪个出口」会得出错误的可达性结论（本轮复测第一条就是这么废的）。

## 一〇一、第 79 轮·「长期无开单」复核：不是策略保守，是 **OKX 私有接口 HTTP 401（出口 IP 不在 API Key 白名单）**

### 1. 结论
- 今日订单 **0 笔**，全表最后一笔为 **11-21 10:56:08**（且状态为 `rejected`）。系统不是「信号不够激进」，而是**根本读不到账户**。
- `GET /api/v5/account/balance`、`/api/v5/account/positions` 等私有接口持续返回
  `HTTP 401: "Your IP 144.48.80.226 is not included in your API key whitelist"`。
- 今日日志内该 401 共 **16,902 行**（首 11:18:18，末 13:15:07 仍在发生）；引擎因此取不到权益/持仓，
  `risk_status.json` 为 `current_equity=0.0 / is_paused=true / pause_reason="Equity baseline unavailable; trading remains paused"`。

### 2. 出口实测（只读）
- 直连出口 IP：**144.48.80.226**；经 `127.0.0.1:7897` 代理出口 IP：**144.48.80.226**（两者相同 ⇒ 代理当前未改变 OKX 出口）。
- `config.yaml:305` 的代理配置为 `http://127.0.0.1:7897`，端口在听，但出口仍是不在白名单的 IP。
- 公网连通性本身正常（`/api/v5/public/time` 返回 `code:0`，1.35s），**只有签名私有接口被 401 拒绝**。

### 3. 状态链
- 04:38:59 引擎因 `risk_margin value=1.0000`（权益不可读时饱和值）自动武装 L0 KillSwitch；
  13:09:15 由看板执行 `disable`（`kill_switch_state.json` 现 `enabled=false`）。
- 但 `is_paused=true` 仍在：该暂停由引擎自持，`risk/global_risk.py:196-199` 在权益初始化成功后会自动解除 ⇒ **API 恢复即可自愈，无需人工解除**。

### 4. 本轮动作
- 仅只读诊断：未改配置、未改风险阈值、未重启、未下单、未解除任何门禁。
- 未把「信号生成/拦截变化」写成成交；当前真实成交仍为 0。

### 5. 需要运营者完成的一步（外部依赖，我无权限代做）
1. 在 OKX → API 管理里把 **144.48.80.226** 加入该 API Key 的 IP 白名单；或
2. 把代理切到出口 IP 已在白名单内的节点（切换后用 `api.ipify.org` 经代理复核出口 IP）。

### 6. 激进交易方案（待出口恢复后执行，暂不落地）
- 先确认可读权益（风控基准当前为 ≈**29.65 USDT**，与 11-22 的 121.83 差异较大，须以交易所实读为准）。
- 建议「增加成交频次、不放大单笔」：① `market_regime.extreme_vol_threshold` 0.6→0.75（属保护阈值，按 #312 须运营者签字）；
  ② `regime_gate.range_bound_min_volatility` 0.005→0.003；③ `focused_allocation.focus_switch_unproductive_sec` 900→300 加快轮换。
- `spot_grid.max_order_usdt=8` 与统一开仓 `max_order_usdt=10` 暂不放大：在 ≈29.65 USDT 权益下已属高占比。
- 任何上述改动仍走：备份 → 红证 → 语法/门禁 → 全量回归 → 重启确认 → 观察真实首单。

### 7. 附带风险
- `logs/trading_2026-11-25.log` 已达 **101,838,182 字节 / 463,501 行**，其中 401 重复刷屏占主导；出口不修复时磁盘与日志可读性会继续恶化。

### 8. 附：SakuraCat 节点出口 IP 实测（2026-11-25 13:2x，只读/可恢复）
- 控制口 `127.0.0.1:39797`（`com.vortex.helper`），`mixed-port=7897`，`mode=rule`（API 改 global 被客户端强制回 rule）。
- 订阅 106 个节点名 → 仅 **5 个中转服务器 IP**：54.169.199.230(46 节点)、182.255.60.74(33)、114.37.221.216(14)、1.161.62.63(7)、16.106.11.184(6) ⇒ 节点名不同 ≠ 出口不同。
- 实际出口（OKX 看到的）：IPv4 **206.237.119.244**（香港 Radish，3 次采样稳定）、IPv6 **2a13:a5c6:1ff1:280f:c1:11ff:fe8d:956d**；今日历史另有 144.48.80.226、89.36.162.39。
- 逐个切换 5 个代表节点后出口不变 ⇒ rule 模式下业务流量走「自动节点」，`节点选择` 不决定出口；因此建议客户端切全局模式并固定节点后再定稿白名单。
- 清单文件：`docs/ops/sakuracat_whitelist_2026-11-25.txt`；代理已在测试后恢复为 `香港-进阶IEPL 01` + rule。
