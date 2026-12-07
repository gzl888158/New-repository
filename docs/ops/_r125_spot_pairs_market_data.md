# r125 · 现货交易对与行情完善（只读）

时间：2026-12-07　范围：`core/okx_spot_market.py`（新增）、`core/okx_spot_client.py`、`dashboard/spot_routes.py`、`static/dashboard_v2.html` 现货页签、`config.yaml` 的 `okx_spot` 段。
边界：只读采集与展示，不进交易池、不下单、不改策略/杠杆配置；引擎侧不受影响，生效只需看板进程单独重启。

轮次编号说明：本轮最初记作 r123，但 r123 已被并行会话的合约二期占用（提交 955ae36、账本 #513–#515）；改名 r124 时又被综合概览会话占用（`tests/unit/test_r124_overview_engine_account.py`，未提交）。故最终定为 **r125**，避免共享树里的轮次标识歧义（同族隐患见记忆「Multi-Agent Shared Tree」）。

## 1. 为什么要做（实测缺口）

旧实现只保留 11 个目录字段与 6 个行情字段，`/api/v5/public/instruments` 返回的另外 46 个键被丢弃，`tickers` 返回的买卖一档、日内开盘价、基础币量同样丢弃。实测（2026-12-07 08:33 +08，见 `_r125_spot_probe_evidence.txt`）：

- 目录 1258 个现货对，**8 个已排期下架**（`expTime` 在未来，`state` 仍是 `live`）：NAVX-EUR/NAVX-USDC/RVN-EUR/RVN-USDC ≈12-11，NAVX-USDT/RVN-USDT/SD-USDT/ZKJ-USDT ≈12-14。旧看板看不到，等于把「正在下架的币」当普通对展示。
- **68 个对有未来生效的参数变更**（`upcChg`：minSz/tickSz/maxMktSz），例如 XRP-AED `maxMktSz→11000`。这直接改变单笔可下量，旧实现完全不可见。
- 现货并非「无价格限制」：`floatPxLmtPct` 0.02×803 / 0.01×398 / 0.005×57，`maxPxLmtPct` 0.05×960 / 0.02×236 / 0.01×57，`initPxLmtPct`（上线头 10 分钟）0.1×852 / 0.02×246 / 空×140。
- **8 个对近 7 日新上币**（全是 `X*-USDC` 代币股）、4 个零费率对（`groupId=11`）、588 个对支持多报价币（`tradeQuoteCcyList`）。
- `tickers?instType=SPOT` 有 1264 行，其中 **6 行不在目录**（TEST002-*/TEST14-*/XTESTA-*）。旧实现静默丢弃，看板既看不出剔除数量，也看不出剔除内容。
- **16 行没有 bidPx/askPx**（目录内 12 个，如 LPT-EUR/ILV-EUR volCcy=0）。旧实现没有点差字段，自然也无从区分「点差为 0」与「没有盘口」。
- 没有 K 线与盘口端点 → 看不到趋势、也看不到「这一档能不能下得去」。

点差正是 r121/r122 成本口径的地基：12-06 统计「价差 + 滑点 ≈ 毛利的 44%」，而实测点差分布 BTC-USDT **0.0216bp**、全场**中位 42.03bp**、**p90 185.03bp**、最差 **19442.97bp**（XVICR-USDT）。把 1258 个对放在同一把尺下看，才能解释「TP 难触发」是结构性的，而不是参数不够激进。

## 2. 字段口径（OKX v5 文档释义 + 实测校验）

| 字段 | 文档释义 | 实测 |
| --- | --- | --- |
| `instCategory` | 1 Crypto / 3 Stocks / 4 Commodities / 5 Forex / 6 Bonds | 出现 1/3/4 = 1016/238/4；标签库仍补 5/6 |
| `state` | live / preopen / pendingListing / delisting | 现货**只有 `live`**（没有 `online`），路由把 `state=online` 归一成 `live` |
| `openType` | fix_price 定价开盘 / pre_quote 提前挂单 / call_auction 集合竞价（仅 SPOT/MARGIN） | pre_quote 894 / fix_price 282 / call_auction 82；所有 `contTdSwTime` 均已过期 → 这是**该对上线时的开盘方式**，不是「当前处于盘前」，UI 不得写成预热中 |
| `maxPxLmtPct` | 委托价偏离指数的硬上限 | 0.05 为主 |
| `initPxLmtPct` | 上线后前 10 分钟的价格限制带 | 0.1 / 0.02 / 空 |
| `floatPxLmtPct` | 连续交易期的浮动限制带 | 0.02 / 0.01 / 0.005 |
| `groupId` | 现货手续费组，11 = Spot zero 零费率 | 12→813 18→272 3→133 5→11 8→9 7→6 11→4 25→3 10→3 17→3 15→1；文档未列的组（18/25）按「组 N（文档未列）」透出，不臆造费率 |
| `upcChg` | Upcoming changes：`param`/`newValue`/`effTime` | 68 个对，全部未来时点 |
| `expTime` | 下架排期 | 8 个对未来时点 |
| `sodUtc0`/`sodUtc8` | UTC0 / UTC8 的**当日开盘价**（不是百分比） | 1153/1258 个对 `sodUtc0 != open24h` → 24h 滚动涨跌与日内涨跌是两个口径 |
| `vol24h` / `volCcy24h` | 基础币量 / 报价币量 | 并列保留，成交额分层用 `volCcy24h` |
| `maxMktAmt` / `maxLmtAmt` / `maxMktSz` / `maxLmtSz` | 单笔市价/限价金额与数量上限 | 目录内均有值，透出为「单笔上限」 |

新增三类行情的实测行为：`/market/candles` 返回**新→旧**，末行是未收盘的开市 bar（`confirm=0`）；归一为升序并保留 `open_bar`。`/api/v5/market/books` 的 SPOT 行**只有 `asks/bids/seqId/ts`，没有 `instId`** → `normalize_book(payload, depth, inst_id)` 用请求参数兜底，否则前端拿到空串。不可用端点：`/market/book`（单数）404、`/market/history/trades` 404、`/market/spread-adjustment` 404、`/market/tickers?instId=` → 50014（必须带 `instType`）、`/market/index-tickers?quote=` → 50015。

## 3. 实现结构

派生口径全部收在新模块 `core/okx_spot_market.py`（与合约侧 `core/okx_contract_derivatives.py` 同构），`core/okx_spot_client.py` 只做取数、缓存与聚合：

- `instrument_extras(row)` → 上架/下架排期、参数变更预告、手续费组、价格限制带、单笔上限、开盘方式、多报价币；`None` 与 `0` 严格区分（`opt_num`），「不适用」不显示成 0。
- `catalog_signals(instruments)` → 状态分布、手续费组分布、下架/变更/新上/零费率/多报价币计数与明细。
- `quote_extras(row, meta)` → 买一/卖一/中间价/`spread_bp`/`has_book`、`chg24h_pct` 与 `chg_sod0_pct`/`chg_sod8_pct`、振幅、价格在 24h 区间的位置、`vol24h`/`last_sz`、流动性分层，并带上目录信号标记——标记不手写键名，而是 `**{k: bool(meta.get(k)) for k in SIGNAL_KEYS.values()}`，与 `by_signal` 共用同一张词表（首版漏了 `is_zero_fee`，`flag=zero` 会静默返回空表，见 §4）。
- `board_stats(quotes)` → 中位/p90 点差、无盘口数、零成交数、四档流动性计数、涨跌幅前 5 与后 5。
- `candles_summary` / `normalize_book` → K 线概览（含 `atr_pct`）与盘口（含按报价币计的买/卖深度、失衡度）。
- `SpotMarketMixin.get_ticker/get_candles/get_book/get_detail` → 新增只读端点，`get_detail` 聚合规格+行情+盘口+K 线，任一部分失败只记 `warnings`，不拖垮整体。

只读白名单扩到四个 market 路径，写路径仍抛 `okx_spot_read_only_violation`；`inst_id` 走白名单正则校验（`invalid_inst_id`），bar 走枚举归一（`unsupported_bar`），两者在路由层映射为 400，模块禁用/上游失败映射为 502。`config.yaml` 新增 `okx_spot.candle_ttl_sec: 60`、`okx_spot.book_ttl_sec: 10`（目录仍 6h、行情 30s）。

页面侧（现货页签）：新增排序（成交额/24h/日内/点差宽窄/上线时间/名称）、最小成交额、信号筛选（即将下架/变更预告/新上币/零费率），表格补点差、日内涨跌、振幅、区间位置、流动性分层、标记列，汇总卡补中位点差/p90/无买卖一档、下架/变更、新上/零费率、流动性分层、剔除非目录行情；每行「详情」调 `/api/spot/detail` 展示规格 + 行情 + 盘口深度 + K 线概览与迷你走势。只读声明保留。

路由层收口（复杂度门禁 [C] 触发的重构）：`dashboard/spot_routes.py::register_routes` 原先把 8 个处理函数写在闭包里、共 160 行，达到软上限。现在筛选/排序口径下沉到 `core/okx_spot_market.py`（`filter_instruments`/`filter_quotes`/`by_signal`/`delisting_brief`），路由只解析参数并透传，`register_routes` 退化为 8 行映射表，本文件最长函数 24 行。

## 3.1 复杂度门禁

`python scripts/complexity_freeze.py` 首跑 FAIL：[A] 生产总 LOC +613、[B] `dashboard/spot_routes.py` 131→253、`core/okx_spot_client.py` 287→301、[C] `register_routes` 160 行 ≥ 软上限 150。处置：

- [C] 是真问题，按门禁提示重构而非重锚（见上一节），重构后 [C] 消失，本次新增最长函数 45 行（`instrument_extras`）。
- [A]/[B] 是本轮新功能本身：新模块 547 行 + 路由 84 行 + 客户端 14 行 = **+645**。基线用「HEAD 已提交基线 + 本次 645 行」最小差分手工核对（`docs/ops/_r125_complexity_baseline_before.json` 是 HEAD 版快照：263778 → 264423，文件数 551 → 552，`files` 只动我这 3 项，`functions` 表 102 项原样保留），刻意**不**用主树 `--update`：主树里挂着 r118 未提交的 orchestration 增长（+415），`--update` 会把别人的在途改动一起吃进我的基线。对照实验（HEAD 干净工作树 + 我的三个文件全量扫描）得到同一个总数，两条路径互为交叉验证。
- 重锚后主树 `python scripts/complexity_freeze.py` 只剩一条 **[A] +415**，逐项都是 `orchestration/quant_agi_orchestrator/*`（r118 未提交工作），没有一条来自本轮；本轮文件在 [B]/[C] 上全部干净。并行会话 `b470fa3` 已把基线 `total_loc` 收敛到普查口径 263778（即主动暴露这 415 行），所以这条 [A] 属于 r118 自己收口时 `--update` 留痕，不由我代签。相应地 `tests/unit/test_complexity_freeze.py::test_live_repo_matches_committed_baseline` 在共享树上会是红的（同一 415 行归因），单独检出本轮提交则是绿的。

## 4. 验证

- 红证（可复现）：`git worktree add --detach E:\新建文件夹\_r125red HEAD`（基线 `b470fa3`）里只放三个新测试文件运行 → **28 failed, 2 passed / collected 30**，全部是行为级红（无收集期错误：market 用例对 `core.okx_spot_market` 的 import 刻意下沉到函数内）；生产树全程未动。见 `_r125_red_proof.txt`（含 `[HEAD 树里 core/okx_spot_market.py 是否存在] False`、`/api/spot/candles|book|detail` 三条 `False`、`HEAD dashboard/spot_routes.py 行数 131`）。
- 单测：`tests/unit/test_r125_spot_catalog.py`（5）、`test_r125_spot_market.py`（15）、`test_r125_spot_routes.py`（10）＋既有 `test_okx_spot_client.py`（7）＋门禁 `test_complexity_freeze.py`（13）＋页面守卫 `test_copy_analysis_routes.py`（4）、`test_r80_operator_kill_switch_355.py`（14）→ collected **68**：主树 **67 passed + 1 failed**（唯一红 = `test_live_repo_matches_committed_baseline` 的 [A] +415，逐项都是 `orchestration/quant_agi_orchestrator/*` 未提交增长，`git diff --numstat` 实测净增恰好 415 行、与本轮文件无交集）；同套用例在 HEAD 干净工作树 + 本轮改动下 **151 passed**（再加 census #309、`test_dashboard.py`、`test_dashboard_risk_metrics_167.py`，`scripts/complexity_freeze.py` PASS 552 文件／264423）。主树另跑 `test_dashboard.py`＋`test_dashboard_risk_metrics_167.py`＋census：**82 passed + 1 failed**，那条红是同根因的 census 口径（264838 ≠ 264423）。收口订正：提交信息 `a4166c2` 里把 catalog 写成 6、本轮用例写成 31 例，实际是 catalog 5／本轮 30 例（5+15+10），以本文件与账本 #519 为准。
- 离进程真实 API 实测（不重启任何进程、缓存写到 `%TEMP%\r125_probe_cache`，生产 `data/spot` 未碰）：`register_routes` 挂到临时 Flask 后逐条打路由——`summary` 摊平后一次给全 10 张卡；`instruments` 支持 `state=online→live`、`flag=new`、`sort=listed/delist`、`category`/`quote`/`q` 组合过滤，并附 12 条下架提醒与流动性分层；`quotes` 的 `sort=spread` 配 `max_spread_bp=60&tier=主力` 生效（104 行，最宽 56.99bp）、`sort=sod` 按日内涨跌降序、剔除非目录行情 6 行（TEST002/TEST14/XTESTA 各两行）；`candles` 24 根升序 + `open_bar`；`book` 现在正确回填 `inst_id=BTC-USDT`（`/market/books` 响应里没有 instId，靠请求参数兜底）；`detail?inst_id=RVN-USDT` 同时给出下架倒计时 7.29 天、16.57bp 点差与 24 根 1H K 线；`AAPL-USDT` 这类目录外标识 `found=false` + `instrument=null`，页面显示「目录未收录」而非 0。`url_map` 里 GET 之外的现货路由数 = **0**。原始返回存 `docs/ops/_r125_spot_probe_evidence.txt`（§6 是信号键补齐后的复测）。
- 实测抓到并修掉的一个静默缺陷：首版 `quote_extras` 只跟随 3 个目录信号，而 `by_signal` 的 `SIGNAL_KEYS` 认得 4 个 flag ⇒ `/api/spot/quotes?flag=zero` 返回空表，看着像「现货没有零费率对」，实测目录里 4 个（`BRL1-BRL / USDC-EUR / PYUSD-USDT / USDC-USDT`）。修法不是补一行键，而是让行情行由 `SIGNAL_KEYS` 反推（`**{k: bool(meta.get(k)) for k in SIGNAL_KEYS.values()}`），配套结构断言 `set(SIGNAL_KEYS.values()) <= set(quote_extras(...))`——今后加 flag 不必再记得补字段。修后实测：`flag=zero/delist/change/new` = 4/8/68/8 行，与目录口径一致，1258/1258 行情行四个信号键齐备。
- 两个刻意保留的行为：`/api/spot/candles?bar=7m` → **400**（`unsupported_bar`），但 `/api/spot/detail?bar=7m` → **200** 且 `candles.ok=false`——详情是聚合接口，任一块失败只降级该块（页面显示「K线不可用」），不整体报错；`get_detail` 曾出现同一 `limit=24` 只回 8 根的情况，根因是 K 线按 `(inst,bar,limit)` 进 60s TTL 缓存、上游某次只回 8 行就被缓存住了，到期自愈，未放宽缓存策略。另：`/api/spot/instruments` 默认 `limit=500`，`zero_fee_count` 恒为全目录口径（4），只取默认切片的调用方可能看不到落在切片外的零费率对——看板取 `limit=2000`。
- 全量分片回归：见 §5 末尾与账本 **#519**（本仓 `docs/ops_action_ledger.md`，本轮顶部此前只到 #514；并行会话在另一副本的 `docs/ops/operational_ledger_2026-12-07.md` 记的是 #516/#517，本轮故意跳号避开同号歧义）。

## 5. 运维与影响面

引擎不加载该模块，生效只需**看板进程单独重启**（需运营者确认）；磁盘缓存目录沿用 `data/spot`，缓存文件会因新字段变大（instruments 约 288KB → 含派生字段更大），旧字段全部保留，回滚不产生不兼容。提现、下单、杠杆、策略配置均未触及。本仓 `config.yaml` 里**没有 `withdraw_watcher` 这个键**（`grep -rn withdraw_watcher` 零命中），本轮的 config 改动只有 `okx_spot.candle_ttl_sec` / `book_ttl_sec` 两行。

2026-12-07 10:36 运营者批准，看板已单独重启装载（引擎与 watchdog 未动，停机窗口 <6s，逐端点复测见 §7 与 `docs/ops/_r125_post_restart_probe.txt`）。

## 4.1 副本分叉（本轮核对出来的一件事，须运营者知晓）

本轮收口时收到两条并行会话留痕，称其已在 `55f99ea` / `c7c06b5` / `f4f20c1` 提交并重启过实盘。在**本仓**逐条核对的结果是：这三个提交对象不存在（`git cat-file -t` 全部 `Not a valid object name`、`git log --all` 无此哈希），HEAD 仍是 `b470fa3`；他们描述的运营账本文件 `operational_ledger_2026-12-07.md`（在其副本的取证目录里）本仓不存在（本仓账本是 `docs/ops_action_ledger.md`，顶部编号到 #514）；他们的 `dashboard_api.py` 是 3872 行（本仓同路径 653 行——本仓已把看板路由拆成 `dashboard/*_routes.py`）；本仓全树也没有 `withdraw_watcher`。他们的时间戳（12:0x–14:0x）比本机时钟（`date` = 09:34 +0800）晚约 4 小时。

结论：合约/概览会话工作在**另一副本** `E:\新建文件夹\okx`（他们自己也在最后一条卡片里确认了这点），不是本机 `E:\新建文件夹\okx_quant_trading`。本机在跑的实盘进程全部指向本仓路径：`watchdog.py` 23208/29580（12-06 23:15:37）、`dashboard_api.py` 25696/4736（12-06 23:15:40）、`main.py` 4276/28508（12-07 00:23:23）——本机上**看不到**他们提到的 pid 12556 / 25940。因此：本轮的提交、门禁、回归与「看板重启」都只针对本仓；他们声称的提现峰值 P0 修复**不在本仓**，本仓若重启引擎，该缺陷会回来——这条要请运营者单独拍板，不由现货只读轮代签。两个副本合并前，轮次编号与基线数字都可能互相错位（同族隐患见记忆「Multi-Agent Shared Tree」）。

## 6. 下一步（不在本轮）

- 把 `spread_bp` 与 `board.p90_spread_bp` 接进 TP 触发门槛的候选评估（按对的流动性分层给不同最小止盈），而不是继续调全局参数。
- `is_delisting`/`has_pending_changes` 目前是展示信号；若要接进选币池，需先确认「只读模块不得影响交易池」这条边界是否放开。
- 手续费组 18/25 的实际费率文档未列，需要时再按账户 `fee-rate` 端点核对（属账户级只读，另开一轮）。

## 7. 装载实证与缓存形状守卫（12-07 10:36 重启后补记）

重启过程与逐端点结果留在 `docs/ops/_r125_post_restart_probe.txt`（预检 + 停机 + 拉起 + 复测全序）。要点四条：

1. **装载确认**：`/api/spot/candles|book|detail` 从 400/404 变 200，`instruments` 行 11 键 → 41 键，`quotes` 行带上 `spread_bp`/`chg_sod0_pct`/`liquidity_tier`，写方法一律 405，`?flag=zero` 从「旧后端忽略参数吐 1258 行」变成「返回 4 个真零费率对」。引擎 `heartbeat.json` age 7.8s、pid 28508/29580 未动。
2. **重启方式有讲究**：`.env` 是 `dashboard/context.py:23` / `configs/settings.py:12` 自己 `load_dotenv()` 的，所以只能裸起 `python dashboard_api.py`（包装脚本会改 `argv[0]`，#256 进程身份 `claim_process_identity("dashboard","dashboard_api.py")` 拒绝认领，日志归因错乱）；`start.py` 菜单的「[2] 重启系统」是 `hard_stop()` 杀整栈（含引擎），不能用于单侧重启。另证：`watchdog.py:start_trading_system()` 只拼 `project_dir/main.py`，**看板不在守护范围内**，挂了须人工拉起。
3. **抓到的真缺陷（第三例静默归零）**：重启后第一分钟四个信号计数全 0、`flag=zero` 空表。根因不是派生层，而是磁盘缓存的形状信任——`data/spot/instruments.json` 是旧进程写的 11 键行，目录缓存 TTL = `max(cache_ttl_sec, 21600)` = 6h，新代码按 TTL 照单全收，从已剪枝行里推不出信号。`refresh=1` 立刻恢复 8/4/8/67（`pending` 67 vs 早上 68 是行情本身在动）。修复按红证先行：`test_old_shape_catalog_cache_is_not_trusted` 先红（`AssertionError: cache`），再给缓存加 `_CACHE_VERSION = 2` 封套（`_cache_store` 写 `_v`、`_cache_load` 只在形状版本相符时命中，live 失败时的 `stale_cache` 回退同样不接受错形状），现货四文件 **38 passed**。LOC 代价 `core/okx_spot_client.py` 301 → 306（+5），基线 re-anchor `264423 → 264428`（仍只算自己的增量，不 `--update`），门禁复跑只剩外来 [A] +415。

4. **回归覆盖（装载后两次）**：装载当刻那次起点 `3f6188d` 给出 **8389 passed / 10 failed**，其中六条红是我把另一副本独有的运营账本冠上本仓取证目录前缀写进 `docs/ops_action_ledger.md`，被 `scripts/ledger_row_gate.py --evidence` 判「引用了不存在的证据」而连带失败（`tests/unit/test_r49_ledger_row_gate_217.py`）；一条 `tests/unit/test_learning_settlement_ingestion.py::test_strategy_evolution_result_is_candidate_only` 属桶内进程级状态敏感（该桶 25 个文件里 r125/spot＝0，单跑与三文件组合跑均绿）；其余三条＝外来 +415 的冻结门＋普查门（同根因）＋常驻 **#498**。措辞订正入仓（`c4f42ac`）后终版复跑 **8396 passed / 3 failed / 0 error**、BAD-CHUNKS 只剩 `[1, 8, 11]`、guard **CLEAN**、墙钟 1394s——本轮代码面背书以终版为准。

这条守卫**要下一次看板重启才进活进程**（本次 10:36 重启装载的是 `a4166c2`+`2d976de` 的形状）。当前活进程数据已经正确（缓存已被 `refresh=1` 刷成新形状，quotes 侧 30s 自愈），所以不是故障，只是「下次改形状时不会再静默 6 小时」。

