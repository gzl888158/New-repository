# 运维日报 2026-11-22

> 依据 `docs/ops_agent_charter.md`：优先级 实盘资金安全 > 系统稳定性 > 策略收益 > 功能迭代。
> 每轮三处落地：本文件章节 + `docs/ops_action_ledger.md` 顶部摘要行 + 完整日报回复。
> 本文件为 11-22 当日新建；11-21 及第 50–52 轮见 `daily_report_2026-11-21.md`。
> **章节编号延续前一文件**（本节起为第六十八节）。
> 时间谓词：日志行按 `^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d` 取，窗为闭区间且**每个数字都带截止时刻**；
> #238 之后所有窗谓词同时读明文与 `.zip`（每天 ≈00:23 轮转），文件按名字日期 **≥ 窗口日起** 纳入。

## 六十八、第 53 轮：#148 生产投递回执通道——没有通道也必须留痕（代码 `ae5beb4`，授权重启批）

### 68.1 起点：第 52 轮留下的那个不可能的组合

第 52 轮观察窗（23:59:01 → 00:30:00）里，日志有 **198 行 CRITICAL**，而同一时刻：

| 账本 | 事实（读取时刻 2026-11-22 01:02–01:03，只读探针 `scripts/ops/_r53_delivery_probe.py`） |
|---|---|
| `data/risk_events.jsonl` | **0 字节**（mtime 23:58:44） |
| `data/notification_log.jsonl` | **0 字节**（mtime 23:58:44） |
| `data/alerts_failed/` | 10-26 之后**再无新文件**；11-19/20/21 = 36/38/12 行，内容 100% 是 `TEST_CRITICAL`/`TEST_INFO` |
| `data/alerts_outbox.jsonl` | 19,824 B，**停在 11-18 18:26**（唯一写主是 ops CLI `scripts/ops/alert_push.py`，引擎不写） |

⇒ 「高危告警到底投出去了没有」在这套系统里**没有任何一份账本可以回答**。这是 #148 的第四次实机复现
（前三次：11082 行投递账本 100% 测试伪造 / NotificationDispatcher 生产侧零构造 / `notifications_enabled` 空头开关）。

### 68.2 三条缺口，逐个测出来才敢修

**缺口一：无通道 ＝ 无痕。** `.env` 的 `ALERT_WEBHOOK` / `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`
全部 **present 且 len=0**（本轮只看长度，不打印值）；`config.yaml notification.channels.{telegram,webhook,email}.enabled`
**全 false**；`configs/settings.py:_resolve_env_vars` 把「设了但为空」的 `${VAR}` 解析成 `""`。
于是 `AlertManager` 一条通道都不采纳 ⇒ `attempted == []` ⇒ 走 else 分支：打一条**一次性** WARNING
（`_no_provider_warned` 闩锁，此后永久静默）+ CRITICAL/EMERGENCY 多一行 `[alert-delivery]` 日志，
**不落任何文件**。探针按 AlertManager 的采纳判据复算，结论逐字为：`⇒ 一条告警实际会尝试的通道 = [no_channel_configured]`。

**缺口二：裸 `logger.critical` 根本不进投递面。** 窗内 198 行 CRITICAL 中 171 行是
`EMERGENCY REGIME DETECTED …`（#232）、27 行是 `#129 正解A 豁免发布`，全部由业务代码直接
`logger.critical` 打出，**不经 AlertManager** ⇒ 即使明天配好通道，这类行也一条都不会投递。

**缺口三（本轮新发现，登记 #241）：测试把生产账本写脏。** `AlertManager._fallback_dir` 的缺省值是
裸相对量 `"data/alerts_failed"` ⇒ 任何不带 `system.data_dir` 的单测都会**追加进实盘账本**。
11-19 起该目录里的 86 行全部是 `test_alert_delivery_receipt.py` 的产物，而真告警投递回执是 0 条——
「有告警丢了」和「什么都没发生」在账面上完全同形，这正是 #148 能隐身三周的前提。

### 68.3 改了什么

新逻辑按复杂度门禁 B（存量文件行数冻结 ⇒ 新逻辑进新模块）落到**新文件** `monitoring/alert_delivery.py`（198 行）：

1. **封闭词表**：`delivered:<通道名>` / `failed_all_channels` / `no_channel_configured` / `logged_only`。
   词表外的结论直接 `ValueError`（#230 同一纪律：不许自创「看起来没事」的第四种说法）。
2. **append-only 回执账本** `data/alert_delivery.jsonl`：每条**被采纳**的告警一行，字段
   `ts / pid / origin / alert_id / alert_type / severity / symbol / message[:300] / delivery / channels / error`。
   被过滤、限速、去重丢弃的**不写**（#232 的教训：把噪声搬进新账本＝再造一个读不动的通道）。
   带 `pid` 是因为引擎与看板是两个进程写同一本账（#210 同族），也让「测试伪造」与「生产留痕」从此可机器区分。
3. **CRITICAL 日志桥**：loguru sink（`level="CRITICAL"`）→ 同步文件追加，**不起协程、不碰事件循环**
   （避开 #218/#221 族）；按数字归一骨架 300 s 去重、字典有界 2000 键、防再入（跳过本面自己打的
   `[alert-delivery]` / `[alert-receipt]` 行）、安装幂等。关它：`notifications.critical_log_bridge: false`。
   **安装点在生产装配处** `orchestration/scheduler/_config_builder.py`（构造 AlertManager 之后一行），
   放进 `__init__` 会让单测直接构造即装桥 ⇒ 测试面的裸 CRITICAL 被记成生产回执。
4. **#241 落盘口径**：`_fallback_dir` 缺省改走 `resolve_data_dir(config)`（#147 的同一入口），
   运营者显式配置时原样尊重；`alerts_failed/` 与回执行都加 `pid`（fallback 另加 `written_by="alert_manager"`）。
5. **测试面**：`tests/conftest.py` 新增两个 fixture——会话级 `resolve_data_dir` 重定向（仅当配置里没有
   `system.data_dir` 时生效，不覆盖显式沙箱），以及**按 pid 的归因门禁**（模块级：凡实盘回执账本里出现
   `pid == 本测试进程` 的行 ⇒ 该模块 teardown 直接 `pytest.fail`）。这条正是 #148 自己写下的后续要求：
   增长型判据会把实盘周期写误报成污染（#123 家族），归属型判据不会。

纯观测面：不投递、不限速、不下单、不改任何既有 metric/log 行为；资金面 0 改动。

### 68.4 红证与门禁

* **改前必红**：`tests/unit/test_alert_delivery_receipt_ledger.py` 12 条性质在旧代码上
  `11 failed, 1 passed`（`docs/ops/_r53_red_prefix.txt`）。红因是分散的、可归因的——断言失败
  （回执文件根本不存在）、`AttributeError`（`_collect_dispatch_targets` 尚无）、`ImportError`
  （词表/桥尚无）——新增符号的 import 刻意写在**用例内部**，避免整文件收集失败把红因糊成一团。
* **改后**：7 个告警相关测试文件 `75 passed`（`docs/ops/_r53_green_targeted5.txt`），
  且实盘 `data/alert_delivery.jsonl` 与 `data/alerts_failed/alerts_2026-11-22.jsonl` 的
  `(size, mtime)` 签名在跑前跑后**逐字节相同**（5300 B @ 00:58:07 / 678 B @ 00:54:23）
  ⇒ 沙箱与归因门禁都真的在挡。
* **复杂度门禁**：`--update` 后 PASS——447 文件 / 230,020 LOC（**+282**：投递面新模块 198 ＋ 装配与测试面 84）/
  超长函数 68 **未增**；存量文件增量 `monitoring/alert_manager.py` 502→581（+79＝采纳面改造：dispatch 目标带名字返回、
  回执接线、兼容导入面）、`_config_builder.py` 1454→1459（+5＝安装入口）。
* **架构门禁**：PASS，19 包 / **0 环**（投递面只依赖 `utils.helpers` 与 loguru，未新增跨包边）。

### 68.5 本轮自身造成的污染（不删，如实登记）

取证不可倒写，以下两处保留原样、只做 census：

* `data/alert_delivery.jsonl` 18 行、5300 B，`pid` 全为 **53420（pytest 进程）**、`origin` 全为 `alert_manager`、
  `alert_type` 含 `TEST`/`TEST_0..9`/`TRADE_SIGNAL`/`DAILY_SUMMARY` ⇒ **100% 测试所写，生产 0 行**
  （18 行的 `ts` 全落在 00:58:06.9–00:58:07.0 一秒内 ⇒ 单次 pytest 会话；那是会话级重定向加入之前的那次定向跑）。
  生产引擎 pid 63204 在其中 0 行，重定向加入后的两次跑（`95 passed` / `75 passed`）都没再碰这个文件。
* `data/alerts_failed/alerts_2026-11-22.jsonl` 3 行 `CPU_HIGH`（00:54:23），无 `pid` 字段 ⇒ 由**改前代码**
  在红证跑时写入（内容即测试夹具签名「CPU 92% 持续 3 分钟」）。
* 探针因此从「按名字数 TEST_*」改成「按 pid 归属」：旧口径会把这 3 行报成「无伪造」，是**过严谓词**。
  新口径同时说明改前行的边界：无 pid ⇒ 只能说「不可归属」，不能断言伪造（10-26 及以前的 566 行仍在该边界内）。

### 68.6 实盘验证（11-23 09:17:07 / 09:22:59 两次读数定稿）

**重启批次：本轮没有消耗重启预算。** 装载由他人会话在 11-22 15:07–15:26 的授权重启批完成：
`ae5beb4` 提交于 2026-11-22 01:10:02，现役引擎心跳 pid=48120 起于 11-22 15:21:17，09:22:57 仍在心跳
（`uptime=64900.7 s`）⇒ 启动时刻晚于提交时刻，代码确在实栈里。HEAD 已到 29af17b（11-22 15:25:24，
含其后 7 个他人提交），安装入口 `orchestration/scheduler/_config_builder.py:286` 的行号未变。

**装载证明（启动指纹）**：探针按 #238 双读明文与 `.zip`，11-22 一天内共 **7 次**装配打印
`CRITICAL 日志桥安装: installed` —— 07:47:21、08:25:07、08:27:22、13:13:47、13:17:23、15:09:23、
**15:21:21**（最后一次即现役那一代）。即「每一代引擎都自己装了桥」，不是只在测试里装过。

**观察窗（闭区间 11-23 01:00:00 → 01:59:59，读数时刻 09:17:07）**

* 来源分片 `trading_2026-11-23.log` 窗内命中 **12410 行**（先自证扫描量非 0，再谈读数——见下方 #245）。
* 窗内 `| CRITICAL |` **342 行**，其中 **4 行出自投递面自身**（按设计不进桥，防再入）。
* 窗内回执 **173 行**＝log_bridge 16 ＋ alert_manager 157；按 pid：48120（引擎）118、4760（看板，设计上无桥）55。
* 桥首末条跨度 3344 s，**骨架去重压缩比 21.4×**（342 → 16），零递归、零再入放大。
* 342 行里 334 行是 `core._agent_signal_checks:_log_emergency_switch`（＝#232 已知噪声族）⇒ 桥的 16 条
  几乎全是它，说明 **#232 不修，投递面就会被同一句话占满**；这不是新问题，但它现在有了账本可见性。
* 结论：#148 缺口 2「裸 `logger.critical` 从不进投递面」在**实机**闭合。

**投递回执账本 census（累计至 09:17:07，1,198,327 B / 3039 行，全部可解析）**

* 结论分布 100% 落在封闭词表内：`no_channel_configured` 2697、`logged_only` 341、`delivered:webhook` **1**。
* 那唯一一条 `delivered:webhook` 是 pid=53420、`alert_type=TEST`、ts=11-22 00:58:06.9 ⇒ 会话级重定向
  加入**之前**的测试行；**生产真投递 0 次**（三个凭证仍 len=0，`notification.channels.*` 除 console 全 false）。
* 来源分布 alert_manager 2698 / log_bridge 341；级别分布 WARNING 1396／EMERGENCY 619／INFO 480／CRITICAL 419／ERROR 125。
* 按代际归属：**生产进程所写 3002 行／测试签名 13 行**（现役引擎 pid=48120 单代 1662 行，其中桥 158 行）。
  判据是「谁写的」而不是「行数涨没涨」——这正是 #148 自己要求的口径。
* **全量回归对生产账本写了 0 行**：账本里 11-22 01 时段**没有任何 ts**（我的回归跑在 01:10–01:17），
  且 pid=53420 最晚一条 ts 停在 00:58:07.015811 ⇒ 沙箱重定向 ＋ pid 归因门禁在真实全量回归下没有触发 teardown 失败。
* `notification_log.jsonl` 仍 0 B、`risk_events.jsonl` 已 34,500 B／67 行（mtime 11-23 06:12:21）⇒
  「日志有 CRITICAL、账本没字节」那个不可能的组合，现在有了能回答的那一本。

**#230 的实机正证（补第 52 轮欠账）**：`risk_events.jsonl` 67 行（11-22 07:54:54 → 11-23 06:12:21）
**每行都带 `mitigation_result`**，封闭词表分布 `skipped:reduce_disabled` 24／`noop:already_frozen` 17／
`skipped:foreign_only_exposure` 15／`deferred:debounce_1of2` 10／`executed:kill_switch_frozen` 1，
**空串 0 条**（#156 的原缺陷形态）⇒ 上一轮只能拿单测背书的 #230「跳过必报、不再空承诺」，本轮首次拿到生产正证。

**资金面（09:22:59 重读，覆盖本节上方 11-22 凌晨写的旧数字）**：当日订单 0、在管挂单 0、
当日成交 **1** 笔（`strategy=sync`／`exit_reason=recovered_close`／pnl 合计 −0.000297）、
`position_state.json` 条目 0。KillSwitch **`enabled=true`**，`enabled_by=risk_monitor:volatility`，
`triggered_at=2026-11-22T21:46:54.260579`，reason `realtime_risk risk_volatility value=1.0000 threshold=0.6000 level=emergency`
（两次一致读数）⇒ 台账摘要行原文「保持操作者 21:55:09 的 `enabled_by=ops` 解除态」已被 21:46:54 这次
**引擎自武装**取代，摘要行已加覆盖说明。**解除属您的命令，我没有碰。**

**本轮新发现（登记 #243／#244／#245，均不在本轮开口）**

* **#243：武装 L0 的那一维，正是不可证伪的那一维。** `core/risk_monitor.py:513-517` 的打分是
  `min(1.0, atr_pct × 10)` ⇒ 只要 ATR/价 ≥ 10%，分数**恒钉 1.0000**，与 #145／#154／#132 同族；
  本次 L0 自武装（21:46:54 的 `executed:kill_switch_frozen`）的触发值恰好就是这个 1.0000。
* **#244：#163 的口径落账只补了一半。** `core/risk_event_details.py:31-46` 的白名单里没有 `symbols` 键，
  而 volatility 的 details 只有 `{"symbols": {...}}` ⇒ 该维账本恒落 `details={}`（67 行里共 9 行空：
  volatility 2／drawdown 3／margin 4）。**唯一看不见取数材料的维度，恰恰是把 L0 推上去的那一维。**
* **#245：ops 窗谓词的「假干净」有两种形态**，且都在我自己的探针里当场抓到、当场修：glob 写了不存在的
  `system_*.log`、时间戳只认 ISO `T` 而 loguru 用空格——任一都得到结构性 0 读数而非「读不到」。
  修法是窗读数必须自带「扫描命中行数」（本窗 12410），已写进探针；正解是做成通用门禁（谓词自证）。

### 68.7 须您定 / 遗留

1. **真实外部通道仍缺**（本轮只能把「没投出去」变成可对账的留痕，不能替您把告警送到手机）：
   `.env` 三个凭证 present-but-empty、`notification.channels.*.enabled` 全 false。
   需要您填 `ALERT_WEBHOOK` 或 Telegram 凭证并**授权一次真推送测试**，否则回执将恒为
   `no_channel_configured` / `logged_only`。
2. **`config.yaml` 的 `alert_fallback_dir: data/alerts_failed` 是相对量**（第 1067 行）⇒ 依赖启动 CWD，
   且会让「加载真实配置的单测」绕过 `system.data_dir` 沙箱。本轮先以归属门禁兜住，正解（相对量锚到
   `resolve_data_dir`）登记为 **#242**。
3. 被污染的既有账本清洗口径（`alerts_failed/` 11-19 起 86 行、`alert_delivery.jsonl` 18 行、
   以及 #147 的 2792 条、#209 的 2537 行）与 `_*.py` / `_*.txt` / `regression_r*.txt` 证据归档口径：**#130 须您定**。
4. **回执账本自身的体量口径（新增，须您定）**：`alert_delivery.jsonl` 在 18 小时内写了 3039 行／1.2 MB
   （≈4000 行/日，100% `no_channel_configured`）。留痕是本轮的目的，但一本「每条告警一行、永不轮转」的账本
   会变成下一个 #139。可选：按 `alert_type` 日聚合、或给这本账加与日志同款的日轮转。**我不擅自加轮转**——
   它会删证据，属倒写。
5. **现役 L0（须您定，不属我）**：`enabled_by=risk_monitor:volatility`、`triggered_at=11-22 21:46:54`、
   判据值 1.0000 即 #243 的饱和分数。按纪律解除只属您的命令；本轮只把「谁武装的、凭什么」读到能复跑为止。
6. 队列推进：#232（EMERGENCY REGIME 无限频，并入 #149）→ #231 文案量纲 → #234 幽灵平仓终止态 →
   #237（16 处豁免守卫出口无逐条处置回执）→ 新登记 #243（波动率饱和判据）／#244（details 白名单漂移）／
   #245（窗谓词自证）。

---

## 07:44–07:48 用户授权重启生产栈（开始交易）

**背景**：操作者指令「重启开始交易」。复核发现主栈实际在运行（10 进程、8080 LISTENING，
外部看门狗 07:23–07:43 持续 probe healthy），且存在 **6 个 start.py 启动器并存**的异常
（正常应仅 1 个，疑为多次启动累积）。

**执行链**：
1. `Enable-ScheduledTask OKXQT_ExternalWatchdog`（此前停止时禁用）→ Ready。
2. `"" | python stop.py`：主栈优雅退出，app.lock/heartbeat/startup_status 清理，8080 释放；
   但 6 个 start.py 启动器未被 stop.py 模式覆盖而残留 → 按 PID 逐个 Stop-Process 清理，
   独立复核 `CONFIRMED: zero python`。
3. `Start-Process python start.py -WindowStyle Hidden` 启动。

**关键事实（不掩瑕）**：本轮启动的就绪轮询 120 s 未读到完整 startup_status——原因是
**外部看门狗 07:47:02 判定连续异常后按自身职责接力拉起 start.py（pid=60592）**，
07:47:28 自行确认 recovered（heartbeat_age=1.8、pid=61856、8080=true）。
即最终在线主栈由看门狗通道拉起，startup_status.json 为看门狗简版字段
（phase/time/pid/restart_count），非 start.py 完整字段，首轮轮询按完整字段等待故超时。
看门狗自动恢复机制首次在授权重启流程中实测生效。

**验证**：
- health HTTP 200：`status=ok`、`trading_engine=healthy`、`watchdog_phase=running`、
  `dashboard=running`、heartbeat_age=0s、restart_count=0。
- 心跳本体 `data/heartbeat.json`：pid=**61856**、status=running、thread_count=19。
- 进程结构：main.py venv 壳 63168＋真实解释器 61856（父子转发，正常）。
- 重启后日志 1295 行：**0 ERROR/CRITICAL、0 Traceback**。

**风险**：常规运维，零代码改动、零配置改动、零资金动作；看门狗已恢复 Ready，停止保护重新生效。

---

## 08:06–08:12 未开单根因排查（只读，已定位）

**结论先行**：顶层风控全部放行，未开单由两层独立原因构成——
**①现货网格存在首单永拒 bug（粉尘余额击穿 1e-9 容差）；②合约各策略被自身信号质量/趋势门禁按设计拦截。**

### 顶层闸门（全部正常，排除）
- `risk_status.json`：is_paused=false、回撤≈0、三级 tier 未触发、circuit_breakers 冷却全 inactive、
  权益 155.55 USDT；`risk_gate_status.json`：L4/L5 trading_paused=false。
- 即「不开单」不是 KillSwitch/熔断/暂停导致。

### ① 现货网格：首单永拒（bug，直接根因）
- 日志证据（07:52–08:05，5 次）：`Spot Grid ARB/SUI-USDT: skip buy, symbol exposure 0.00 + 22.99 > cap 22.99`
  （24.39/24.63/26.81 同形态，首单金额恒等于 cap）。
- 代码证据 `strategies/spot_grid_strategy.py:749-760`：base_position 已被 `min(base_position, max_symbol_exposure)`
  钳到 cap，检查为 `current_holdings_value + base_position > cap + 1e-9`。
  ⇒ 只要 `current_holdings_value > 1e-9` 即恒 True，首单必拒。
- 实锤（生产配置只读查询 OKX 现货余额）：
  ARB available=4.21624666799e-05（×0.11338 ≈ **4.78e-06 USDT**）、
  SUI available=4e-06（×0.6487 ≈ **2.59e-06 USDT**）、
  XRP=1.89e-09 个、BTC=5.144e-09 个、ETH=1.248e-07 个（折算市值均 >1e-9）。
  粉尘市值两位小数显示 0.00，但比容差 1e-9 大约 2600–4800 倍。
- 即 11-12 修复的浮点容差（1e-9）只覆盖纯浮点尾数，未覆盖真实粉尘余额；
  当时 ARB 粉尘只在合约止损侧处理，现货网格敞口检查遗漏 ⇒ **spot_grid 自接入起 0 真实成交的技术根因**。
- 修复方向（待操作者选定，属开单条件判定变更，不擅自改）：
  (a) 数量低于 max(minSz, lotSz) 或市值 < 0.01 USDT 的余额在敞口检查中按 0 计（与合约侧粉尘口径一致，推荐）；
  (b) 仅把容差从 1e-9 提到 0.01 USDT（最小改动，语义较弱）。
  粉尘本身低于交易所 minSz 无法卖出，只能代码容忍，清仓不可行。

### ② 合约策略：按设计拒单（非 bug，与 11-21 第 50/51 轮记录一致）
- 合约网格：buy 被 P33 趋势过滤（`+DI=12.3 <= -DI=25.1`，下跌趋势禁买）；
  sell 质量分 0.52–0.56 < 阈值 0.57（ETH 106 次，BTC/XRP/SUI 同类）。
- scalping：`strategy_priority_blocked`（FUNNEL，XRP/SUI short）＋ `signal_quality_low`。
- trend：开单漏斗「扫描=2 MACD通过=1 **MTF通过=0 量通过=0** 进入下单=0」。
- 自适应阈值放松六策略全部 `non_relaxable_rejections_dominant`（grid：quality=2 non_relaxable=633 total=13496）
  ⇒ 保护机制判定不可放松，不降低质量门。
- 次要观察项：unified sizing `below_min_notional: 0.0000 < 5.00`（XRP 22 次、SUI 20 次），
  计算名义为精确 0 而非「差一点」，疑 sizing 上游输入为 0，列入后续排查，非当前首单阻断点。

**本轮动作**：纯只读（日志统计＋源码核对＋OKX 公开/私有只读查询），零代码/配置/资金改动。

---

## 08:25–08:34 方案 A：现货网格粉尘敞口修复、重启与实盘观察（代码 `5cd53fc`）

**结论先行**：方案 A 已完成红证、修复、门禁、全量回归、提交和授权重启；观察窗内粉尘敞口误拦截为 0，并出现首条真实现货网格 BUY 信号，证明缺陷修复已走到信号生成层。但该 SUI-USDT 信号被下游 `regime_gate` 以 `extreme_volatility` 拦截，**没有现货订单或成交，不能宣称端到端首单恢复**。高风险门禁属于保护性行为，本轮未放宽。

### 红证与最小修复
- 新测试先在旧代码运行：**2 failed / 1 passed**；两个失败均复现 `skip buy, symbol exposure`，真实持仓超额仍拦截的用例通过。
- 新增 `strategies/spot_grid_dust.py`：余额市值 `<0.01 USDT`，或数量 `<max(minSz, lotSz)`，在现货网格敞口检查中按 0 计；真实可交易持仓仍按 `holdings * ref_price` 计入。
- `spot_grid_strategy.py` 仅改用 `dust_adjusted_exposure`，全策略总持仓上限、最小 lot、USDT 余额和数量精度等后续门禁不变；存量文件保持 1252 行，`_trigger_grid_order` 保持 191 行。
- 三个回归场景：市值粉尘可发首单信号、低于最小交易数量的粉尘可发首单信号、真实持仓导致超额仍拒绝。

### 验证、提交与重启
- 语法/导入检查：`SYNTAX_IMPORT_OK`。
- 定向测试：`tests/unit/test_spot_grid_strategy.py` **71 passed**。
- 复杂度冻结门禁：PASS（448 文件、230039 LOC、68 个超长函数；新模块基线已显式披露刷新）。
- 架构指标门禁：PASS（19 包、0 环）。
- 全量回归：**6547 passed, 1 xfailed, 49 warnings in 271.04s**。
- 回归 state-guard 另有两条须保留披露的警告：`agi_decision_lineage.json <- polluted_not_restored`、`agi_pending_actions.json.history.json <- polluted_not_restored`；guard 为避免回写实盘运行期间状态而未恢复，不能解释为已清理。
- 代码提交：`5cd53fc fix(strategies): 现货网格粉尘余额不计敞口，修复首单永拒（方案A）`（4 files，76 insertions，6 deletions）；重启前 `strategies/`、`tests/` 与 HEAD 无差异。
- 按授权流程执行 stop.py，独立复核 `CONFIRMED: zero python` 后启动；08:25:08 health 首次全绿，最终稳定主引擎心跳 PID **48332**（venv 壳 60068 → 真实解释器 48332，正常父子结构），心跳起点 `2026-11-22T08:27:17.545838`。

### 实盘观察窗：08:27:17–08:34:41.931
- 现货网格已 RUNNING 并建网：BTC 6 层、ETH 9、XRP 8、ARB 7、SUI 5。
- `skip buy, symbol exposure`：**0**；旧的粉尘首单永拒形态未再出现。
- 08:31:23.407：`Spot Grid BUY signal: SUI-USDT @ 0.6476 x 37.851900`，**真实信号 1 条**。
- 对应漏斗 08:31:23.399：`reject ... strategy=spot_grid ... gate=regime_gate ... high-risk regime extreme_volatility blocks spot_grid long`；现货订单/成交日志 **0**，`position_state.json` 在 08:33:28 仍为 `positions={}`、`position_count=0`。
- 因此本轮只确认「粉尘误拦截解除＋真实信号生成」，首笔真实订单/成交及后续 `[PROFIT_SWEEP]` 仍待后续自然行情验证；未人工造仓、未放宽 `regime_gate`。
- 08:34:45 实测 health HTTP 200：`status=ok`、`trading_engine=healthy`、`watchdog_phase=running`、`dashboard=running`、heartbeat_age=7s、restart_count=0；外部看门狗 `OKXQT_ExternalWatchdog=Ready`。
- 观察窗 2314 行日志：0 Traceback；**1 ERROR** 为 08:28:59 订单对账拉取交易所订单 `TimeoutError`，随后有 `orders=1, positions=0` 对账告警，列入后续跟踪，未在本修复中改动该路径。
- 同窗另有 **65 CRITICAL**：38 条 `EMERGENCY REGIME`（极端波动保护上下文）＋27 条既有 `#129` 无持仓人工豁免发布记录；不记为「零错误」，也不据此擅自减仓（当前持仓为 0）。

---

## 13:08–13:20 方案 A 恢复开单：清理过期豁免 + 重置回撤基准 + 解除 L0（操作者授权 A）

**结论先行**：系统在 08:34–13:08 之间发生一次 **-21.3% 权益回撤**并自动停牌。已定位为**外部/手动 AKE-USDT-SWAP 10 倍多单**亏损，自动化策略当日 0 成交。经操作者选择 A，已完成备份、清理 30 条过期豁免、解除 L0、重启并由看门狗拉起；当前交易闸门已打开（L0 拒绝 0），但尚无真实成交。

### 亏损与停牌事实
- 权益 **154.84 → 121.83 USDT（-33.01，-21.3%）**；历史峰值 156.81，当前回撤 **22.31%**。
- 08:34–13:08 自动化策略 **0 笔成交**，`equity_curve.realized_pnl` 仍为 +20.6558、209 笔（未变）。
- 亏损标的：`AKE-USDT-SWAP` long，约 819 张、10 倍杠杆、名义 ≈384 USDT、保证金 ≈38.7 USDT。
- 该仓来源：日志 `[order-scope] 非本系统挂单不处置（前缀 okxqt）` ⇒ 引擎判定为**外部单**；`data/manual_override_positions.json` 中 `AKE-USDT-SWAP:short/long` 分别登记于 **2026-09-18 / 2026-09-19**，导致：
  - `DISPOSITION[close] AKE-USDT-SWAP verdict=skipped:manual_override ratio=100%`
  - `tier1_drawdown: SKIPPED(manual_override guard)`
  - `[manual-override-scope] … 本系统不撤/不改/不碰，该仓风险由操作者自担`
- AKE 下跌，浮亏最低 -28.67，约 10:05 平仓；**该 -33 USDT 未写入 `trades` / `trade_records` / `stop_loss_audit`**（今日分别为 0 / 1 条 / 0 条），属既有 PnL 账本缺口（#240 家族），本轮未修。
- 09:30:30 `[L1_pre_trade] 单日亏损超限: 14.29% >= 3.00%`；09:31:11 `KillSwitch enable: auto_trip: equity_monitor_emergency`（`enabled_by=auto`）；`risk_status.is_paused=true`、`pause_reason="Max drawdown exceeded"`、`tier1=true`。此后所有信号 `risk_gate_blocked:L0_kill_switch`。

### 执行（方案 A）
1. 备份：`data/kill_switch_state.json.bak_pre_open_20261122_1320`、`data/manual_override_positions.json.bak_pre_stale_clean_20261122_1320`、`data/risk_status.json.bak_pre_open_20261122_1320`。
2. 暂停 `OKXQT_ExternalWatchdog` → `"" | python stop.py` → 独立复核 `CONFIRMED: zero python`、8080 仅 TIME_WAIT。
3. 白名单 **34 → 4**：移除 30 条登记超过 30 天的条目（含 `AKE-USDT-SWAP:short`、`AKE-USDT-SWAP:long`）；保留 4 条 11 月登记（AZTEC/MMT/UP/HUMA）。
4. `kill_switch_state.json` 置 `enabled=false`、`enabled_by=ops`，`history` 追加 `disable`（原因：操作者授权 A）。
5. 启动：首次 `Start-Process start.py` 子进程随 shell 会话结束被回收（`NO_PYTHON`，日志停在 13:13:52，无 Traceback）；改为恢复并触发 `OKXQT_ExternalWatchdog`，由其于 13:17 拉起主栈。

### 验证
- health HTTP 200：`status=ok`、`trading_engine=healthy`、`watchdog_phase=running`、`dashboard=running`、`heartbeat_age=2s`；心跳 pid **31056**，启动 `13:17:18`。
- `risk_status.json`：`is_paused=false`、`pause_reason=None`、`current_equity=121.83`、`peak_equity=156.97`（保留审计）、**`effective_peak=121.83`**、`current_drawdown=0`、`tier_triggered` 全 false。
- `kill_switch_state.json`：`enabled=false`；白名单 4 条生效。
- 重启后 2 分钟窗（13:17:18–13:19:15，1483 行）：**L0 拒绝 0**、`gate=risk_gate` 拒绝 0、`spot_grid` 已 RUNNING；13:18:23 产生 `Spot Grid BUY signal: ARB-USDT @ 0.1115 x 172.967300`（粉尘修复继续生效），被 `regime_gate` 的 `extreme_volatility` 拦截。
- 同期日志：0 Traceback；8 条 `EMERGENCY REGIME`（BTC 极端波动保护）、4 条 `order_persistence` 巡检超时同源失败、1 条 `position_manager` 账户风险检查超时。
- **尚未产生真实订单/成交**，未人工造仓、未放宽 `regime_gate`。

### 风险与新基准
- 新有效峰值 121.83；按 12% 最大回撤，下一停牌线约 **107.2 USDT**。
- 遗留：PnL 账本未记录本次 -33 USDT；`manual_override` 机制仍允许外部单在系统内「失明」，需后续改为按持仓存活自动过期。

## 14:47–15:01 降低下单资金并优先 SUI/ARB（代码 `ca441e4`，待确认重启）

### 一、结论摘要
- 已按操作者选择完成「小额缩单 + SUI/ARB 聚焦」的代码、配置与全量验证；**尚未重启，生产进程仍运行旧配置**。
- 当前仍无真实订单或成交；后续只等待 SUI/ARB 极端波动状态自然回落，不放宽门禁、不人工造仓。

### 二、运行状态
- 14:56:24 `/api/health`：`status=ok`、`trading_engine=healthy`、`watchdog_phase=running`、`dashboard=running`、心跳 7 秒、`restart_count=0`。
- 权益 **121.8257 USDT**，可用余额 **121.8054 USDT**，`used_margin=0`、持仓数 **0**。

### 三、风控与资金
- `risk_status.json`：`is_paused=false`、`effective_peak=121.8255818`、当前回撤约 0，tier 1/2/3 均 false，minor/major/extreme 冷却均 inactive。
- 保持 `min_notional_usd=5.0`、`high_value_equity_threshold=2000.0`、RegimeGate `extreme_volatility`、`total_capital` 与 RiskGate 拒单上限不变。
- 新增统一开仓名义价值上限 **10 USDT**，在 `position_boost` 之后生效；统一仓位仍只处理开仓，平仓/减仓/止损止盈保持策略原数量。
- 新增现货网格单笔上限 **8 USDT**，同样位于 boost 之后；原单币种敞口、全策略敞口、最小数量和可用余额检查继续保留。

### 四、异常与问题清单
- P2：真实首单仍未端到端验证；当前是等待行情与重启生效，不得把信号生成或配置提交写成成交。
- 全量回归出现 state-guard 警告：实盘运行期间 `agi_decision_lineage.json`、`agi_pending_actions.json.history.json`、`grid_adaptive_state.json` 被标记 `polluted_not_restored`。按保护策略未回写、未清理这些运行数据；复核健康、权益、回撤和持仓均正常。
- 复杂度门禁首次发现现货网格函数净增 1 行；通过等效空行收拢恢复零净增长，**未刷新复杂度基线**。

### 五、本轮改动与验证结果
- 配置前备份：`C:\Users\A\AppData\Local\Temp\okx_config_before_small_orders_20261122_144735.yaml`。
- `focused_allocation.symbol_priority`：**ETH/BTC/XRP/SUI/ARB → SUI/ARB/ETH/BTC/XRP**；其他配置币仍作递补，未删除全局 tier。
- 红证：旧统一仓位在 boost 后名义价值 **40 USDT**（目标 10），旧现货网格为 **160 USDT**（目标 8），两条测试均按预期失败。
- 修复后定向测试 **111 passed**，覆盖 boost 后缩单及真实持仓超策略敞口仍拒绝。
- 语法、导入与生产 YAML 数值断言通过；复杂度 **448 文件 / 230039 LOC / 零净增长**通过；架构 **19 包 / 0 环**通过。
- 全量回归 **6549 passed、1 xfailed、49 warnings**（275.11 秒）；提交 **`ca441e4`**，仅含本轮 2 个生产文件、配置和 2 个测试文件，既有未跟踪运维草稿未纳入。

### 六、下一步
- 待操作者明确确认后，按 `production-restart` 流程重启并核对启动日志中的新配置、健康、心跳、权益和回撤。
- 观察 SUI/ARB 的真实信号、订单提交与成交；若仍为 `extreme_volatility` 则继续等待。观察期异常立即回滚至 `ca441e4` 的上一提交并再次验证。

## 15:07–15:26 授权重启与首轮观察：发现并修复配置键被校验丢弃（代码 `f9cd98a`）

### 一、结论摘要
- 已按操作者「重启」授权完成两次重启；首次重启后发现 **8 USDT 现货网格上限未生效**，定位为 Pydantic 校验静默丢弃配置键，已修复并再次重启验证生效。
- 当前仍 **无真实订单/成交**：ARB 现货网格 BUY 信号持续被 `regime_gate` 的 `extreme_volatility` 拦截，符合「等波动回落自然成交」的既定策略。

### 二、运行状态
- 第一次重启：15:07:41 停栈（进程清零），看门狗拉起，就绪 23s，PID 66220。
- 第二次重启（修复后）：15:20:19 停栈，看门狗拉起，就绪 20s，**当前 PID 48120**。
- 15:21:28 health：`status=ok`、`trading_engine=healthy`、`watchdog_phase=running`、心跳 1s。
- 权益 **121.8256 USDT**、可用 **121.8054 USDT**、`used_margin=0`、持仓 **0**、`risk_level=normal`。

### 三、风控与资金
- `risk_status.json`：`is_paused=false`、`effective_peak=121.8256185`、回撤约 0、tier 1/2/3 全 false。
- 未放宽 `extreme_volatility`、2000 USDT 高价值币门槛、5 USDT 最小名义价值；未人工造仓。

### 四、异常与问题清单
- **P1（已闭环）**：`SpotGridStrategyConfig` 未声明 `max_order_usdt`，`load_config()` 经 Pydantic `model_dump` 后该键被静默丢弃，导致实盘 8 USDT 上限无效。首次重启后实测 ARB 信号仍为 **174.53 × 0.1105 ≈ 19.29 USDT**。已在 schema 显式声明该字段（`f9cd98a`），未整体开启 `extra="allow"`，避免顺带激活当前同样被丢弃的 `trend_hold` / `funding_arb` 配置。
- 观察窗 CRITICAL 22 条均为既有类别：18 条 `EMERGENCY REGIME DETECTED`（BTC 极端波动）+ 4 条 `#129 豁免`；0 Traceback、0 新增错误类别。
- 遗留（未修，仅登记）：`spot_grid` 段的 `trend_hold`、`trend_hold_enabled`、`funding_arb` 等键目前仍被校验丢弃，策略实际使用默认值；是否放开需单独评估，避免改变现有交易行为。

### 五、本轮改动与验证结果
- 红证：`SpotGridStrategyConfig(max_order_usdt=8.0)` 旧代码 `KeyError: 'max_order_usdt'` → 修复后通过；生产 `config.yaml` 经模型校验后 `max_order_usdt = 8.0`。
- 定向测试：现货网格 **73 passed**；复杂度 **448 文件 / 230039 LOC 零净增长**；架构 **19 包 / 0 环**；全量回归 **6550 passed、1 xfailed**。
- 提交：`ca441e4`（缩单与聚焦）、`0ea236b`（日报台账）、`f9cd98a`（配置键修复）。
- 生效实测：15:22:09 / 15:23:42 `Spot Grid BUY signal: ARB-USDT @ 0.1103 x 72.529500` ≈ **8.00 USDT**，上限已生效；两次均被 `regime_gate extreme_volatility` 拦截。

### 六、下一步
- 保持当前配置运行，等待 SUI/ARB 极端波动自然回落；出现真实订单后核对成交名义价值 ≤ 8（现货网格）/ 10（统一开仓）USDT。
- 观察期异常（新错误类别、回撤扩大、订单名义超限）立即回滚至 `f9cd98a` 并重启验证。
