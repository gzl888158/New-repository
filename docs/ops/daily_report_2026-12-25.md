# okx_quant_trading 运维日报 2026-12-25

## 09:20 r254 XRP 反手账本隔离根因修复与权威恢复：旧多头 BUY 被误作新空头平仓；纠正空头生命周期并清零3条隔离

### 一、结论
2026-12-25 06:57–07:01发现的三条未解决账本隔离已定位并完成**根因修复+实盘DB恢复**。根因不是市场数据不足，也不是 r251/r252 变更：`data.fill_completeness.audit_recent_closing_fills` 在同一交易对刚由 LONG 反手为 SHORT 时，把上一生命周期（06:54:22）的 BUY 入场当作新 SHORT（06:56:52开）的平仓 BUY，生成错误的 `authoritative_fill_recovery` 全平、删除空头快照；真正的两腿平仓 BUY（2+5 XRP）随后找不到 snapshot 被隔离。r254已给 fills 增加“必须属于当前快照生命周期”的时间边界，并用独立OKX fills+bills白名单脚本恢复已污染的trade_records/trades/terminal snapshot/ledger/links/quarantine。恢复后目标短仓权威经济净利为**−0.00103515U**（不含入场费），总费用**0.0056712U**，全库未解决quarantine **0**。

### 二、事故时间线与根因（2026-12-25本地时间）
- **06:54:22.076** A多头开仓：BUY 0.07张*100=7 XRP @0.8112，ord`4216128985291796481`/trade`979441926`/bill`4216129885523652610`，入场费0.00113568。A在06:55:28.888 SELL3@0.8119(pnl+0.0021,fee0.00121785)及06:56:13.923 SELL4@0.8107(pnl−0.002,fee0.0016214)全平；A的账本/记录/快照此前已正确（gross+0.0001,exit fee0.00283925,realized−0.00273925）。
- **06:56:49.592** B空头开仓：SELL0.07张=7 XRP @0.8103，ord/trade record`4216134835305689089`/fill trade`979443073`/bill`4216134835339243522`，入场费0.00283605。journal 06:56:52.037正常创建SHORT snapshot。
- **06:56:57** r245 completeness sweep看到了06:54:22的旧多头BUY7（早于空头snapshot约150秒），仅按 `snapshot.direction=="short" && fill.side=="buy"` 就认定是空头平仓；实际 `fillPnl=0` 的旧入场被写为 closing，错误把B全平（gross−0.0063、exit fee0.00113568）并删snapshot。错误claim=`okx_fill:4216128985291796481:979441926`，错误terminal snapshot hash `d4229809…`、terminal_at06:56:57.346。
- **真实B退出**：06:57:04.953 BUY0.02张=2 XRP@0.8104，ord`4216135350768873473` trade`979443084`，gross−0.0002 fee0.0008104；07:01:05.173 BUY0.05张=5 XRP@0.8099，ord`4216143411214528513` trade`979445171`，gross+0.002 fee0.00202475，为algo stop_loss最终腿。因为snapshot已被删，06:57:09与07:01:16产生id5/id7 `no_journal_snapshot`；07:01:14 ghost补账又因相关claim已quarantine而id6 `bill_already_quarantined`，拒绝写金额未静默污染。
- 日志`_r254_event_timeline.out`及`_r254_overnight_health.out`保留该时间线；这与r253报告的3条未解决quarantine一致。

### 三、根因修复 `data/fill_completeness.py`（提交 fcec91b）
- 新增 `_is_post_snapshot_closing_fill(snapshot,fact)`：只有方向相反且 fill时间≥snapshot.timestamp（允许5秒交易所/本地时钟及即时平仓容差）的fill才是该快照的closing；旧生命周期 fill不再命中。snapshot无有效timestamp时fail-closed不合成closing。
- 这保留正常快速止盈/止损：入场fill可能在journal生成snapshot前1–2秒，合法紧邻退出5秒内仍可被识别；时间明显更早的BUY是旧仓入场，不再误用。
- 新`tests/unit/test_r254_fill_completeness_direction_reversal.py`3例：旧BUY不再关闭新SHORT（真实2腿之一才apply）；snapshot前2秒的真实快速平仓仍在容忍内；无timestamp不得被sweep平仓。旧代worktree HEAD9329300复现 **2failed/1passed**（旧BUY与真实退出均被apply、无timestamp也apply）；新代码 **3passed**。
- 兼容原fill completeness/ARB recovery/ledger/ghost回归：目标集 **39 passed**。
- 全量回归 **9642 passed,1failed仅既有r85,1skipped,113warnings,646.14s**；mutation **CLEAN**；静态门禁全RC0（complexity 604files/279880LOC已显式接受刷新，architecture/resting/dependency/init/order-mutation均PASS）。r254证据JSON从实际OKX `get_fills`+`get_bills`只读抓取6 fills+6 bills并逐腿校验billId/ordId/tradeId/px/sz/pnl/fee；SHA256=`4da5628d7d76deba296878b2601f653fa8fcacc052f429cf8df251835ecca542`。

### 四、恢复真值与操作（白名单脚本 r254_recover_xrp_4216134835305689089.py）
- 权威真值（Decimal）：B SELL入场7XRP@0.8103 fee0.00283605；退出BUY2@0.8104 gross−0.0002 fee0.0008104 + BUY5@0.8099 gross+0.002 fee0.00202475；sum qty7，gross**+0.0018**，exit fees**0.00283515**，**realized(gross−exit fees)=−0.00103515**，entry fee0.00283605，**total fees=0.0056712**；最终reason**stop_loss**，final price0.8099，terminal_at `2026-12-25T07:01:05.173000`。再计入场费的净经济结果=−0.0038712U（与trade_records.pnl语义区分：表内pnl仍按gross−exit fees为−0.00103515）。
- **恢复前**：2026-12-25 09:19:12完整备份trading138350592 bytes quick_check ok/orders28327936 bytes/state/config；09:19:19 stop rc0，端口8080释放。恢复脚本自身再以SQLite backup生成`backups/trading_pre_r254_recovery_20261225_091927.db` 138350592 bytes。恢复前dry-run `ready_for_apply`，目标B仅错误claim有效、2条quarantine ledger未归属；全库unresolved3；随着其他正常交易增加，apply前records_synced33（最初dump时31），仅按相对变化验证，不依赖旧全库计数。
- **白名单事务**（09:19:27–28，一条BEGIN IMMEDIATE，内部失败会rollback；只有6张相关表允许变化，其他表指纹必须不变）：
  1. 将误用旧LONG入场claim `okx_fill:4216128985291796481:979441926`在ledger置`status=reversed`、清空applied_trade_id/trade_record_id、标注`reversed_pre_snapshot_entry_fill`；对应ledger_trade_links置reversed（保留原金额作审计，不删除事实）。
  2. 将真实B退出两条quarantined ledger `okx_fill:4216135350768873473:979443084`、`okx_fill:4216143411214528513:979445171`提升`records_synced`，归属B，清错误/隔离原因；各补一条records_synced link：qty2+gross−.0002+fee.0008104+pnl−.0010104；qty5+gross+.002+fee.00202475+pnl−.00002475。
  3. trades B：quantity7、gross+.0018、pnl_usdt−.00103515、pnl ratio−0.0001824985、exit fees.00283515、exit_price.8099、exit_time07:01:05.173000、exit_reasonstop_loss、win0（扣退出费后为亏）、direction_realized1。
  4. trade_records B：closed、qty7、pnl−.00103515、pnl_percent−0.03651323%、fees.total **.0056712**、filled_price.8099、exit_reasonstop_loss、close_time07:01:05.173000；保留原price.81/margin2.835静态字段。
  5. terminal snapshot B修订为revision2：entry_fee.00283605、exit_fees.00283515、gross.0018、realized−.00103515、last price.8099/reasonstop_loss、terminal_at07:01:05.173000，hash**`cdd838066647054db8e5f7a7382c8a57bba6c15a9e367f0fe01652024fb9da76`**；替代错误rev1。
  6. 解除id5 `R254_AUTHORITATIVE_RECOVERY`、id7 `R254_AUTHORITATIVE_RECOVERY`、id6 `R254_SUPERSEDED_BY_AUTHORITATIVE_RECOVERY`，保存truth证据、ref=`docs/ops/_r254_recovery_apply.out`；不修改其它历史资产/隔离id1/id2。
- **恢复结果**：脚本APPLY_RC0 `status=recovered changed=true`，records_synced33→34、quarantined2→0、reversed0→1；目标B有效ledger恰2条，qty合计7、gross+.0018、fee.00283515、net−.00103515；active links2。全库 `ledger_quarantine unresolved=0`；quick_check ok；重放dry `already_recovered changed=false`，只读不改DB。此前复制整套live DB的候选双跑也通过：apply recovered，第二次replay整库SHA256不变；证据`_r254_selftest.out`、`_r254_state_after.out`、`_r254_recovery_apply.out`。
- **启动/装载**：恢复+报告提交后进行正常start与观察；结果追加在本文件末尾（最终boot/健康/保护/无新quarantine）。恢复前交易所probe09:19:06显示三笔持仓：BTC cross4.32（外部/非本地managed）、BTC isolated0.02（engine EMA）、CRML isolated192（engine趋势）；实际交易所保护包括该BTC isolated的SL/TP和CRML SL以及CRML pending限价单。恢复期间保持引擎停机，未人工撤单/下单/平仓；start后核对本地持仓与交易所保护。注意新发现两笔本地管理仓及一笔外部cross BTC是恢复前新交易，不属于XRP账本恢复写操作。
- **后续防复发**：r254只修正所有将来 completeness sweep 的生命周期边界；已有隔离恢复是一次性证据白名单。后续仍需观察是否由同根因产生新quarantine，重点看反手后第一轮审计。未人工动仓/阈值/密钥/代理，未push。代码提交fcec91b；证据与文档随后提交。

---

## 09:47 r254首次装载暴露并处置r255高危保护竞态；最终feb3553观察10分钟通过。原XRP隔离保持清零，但**新发现独立CRML账本P1三条隔离尚未恢复**

### 一、首次r254装载（0bd27d4/pid5468）发现混合保证金模式保护单竞态（P0）
- r254账本恢复事务已在09:19:28完成，随后09:20:37启动0bd27d4，boot显示pid5468、recorded_at09:20:45、tree_clean=true。约09:22健康恢复ok。独立probe09:22:09显示实际交易所多出一笔**不在本地仓state的手动/external BTC cross long 4.32张 avg49441.7**（约09:18起存在，另有外部pending sell限价4.32@49590及CRML外部pending192@3.147）；本地引擎管理的是BTC isolated long0.02张与CRML isolated192（另见账本恢复边界）。
- 旧r231按symbol+side工作，两份BTC long被循环各自right-size同一条件的单只bot SL：**09:21:57.687** pid5468先挂bot SL `4216427012904693761`，**09:21:58.221** 随后cancel原`4216421582790963201`（qty4.32合约，实际保护cross仓），最终probe09:22:09只剩bot SL0.02与TP0.02；cross仓只有限价止盈pending、**没有止损算法单**。同时观察原pid20252日志09:17:23、09:17:31、09:18:31、09:18:59、09:19:18已经反复在0.0432↔0.0002间替换，证明该竞态在本次部署前已由外部cross与engine isolated同symbol共存触发，并非r254 fill时间修复引入；本次重启再次命中。
- **P0保护性处置（不是交易/平仓）**：09:22:56执行stop.py停止新引擎（后续boot指纹记录stopped_at09:22:56）；从09:21:58最后一个cross SL被撤到恢复约88秒，期间价格未触及原止损、未发生错误平仓。09:23:25–26用只读先验证、随后OKX `POST /api/v5/trade/order-algo` **只新增一张reduceOnly** SELL conditional `sz=4.32`档、tdMode=cross、lever50、triggerType=last、slTriggerPx=**48881.1**（与前stop一致）、slOrdPx=-1、algoClOrdId `r254p0BTCcrossSL48881`。交易所回报algoId **`4216430006731780097`** 并poll为live，09:24:21 dry verify `ALREADY_PROTECTED`。未改手动仓位数量/杠杆/入场，未撤任何TP或bot单，未人工下单/平仓；仅补回被误撤的P0保护。证据`_r254_post_start_probe.out`、`_r254_p0_restore_apply.out`、`_r255_final_probe.out`。

### 二、r255防复发修复（feb3553）
- 新`core/heartbeat_position_scope.py::ambiguous_position_buckets`按(instId,归一化long/short)统计全部非零交易所持仓，同一bucket>1即ambiguous；`heartbeat_check`在所有权闸门后、任何r231 right-size/补挂前跳过该bucket并WARNING，**不撤不改任何现存SL/TP**。CRML等唯一持仓继续正常处理；待未来把归属细化到mgnMode/positionId前保持fail-closed，避免再次把外部cross止损当bot冗余撤掉。
- 新回归`test_r255_duplicate_exchange_positions_for_symbol_side_are_left_untouched`：同一BTC long同时cross0.0432币与isolated0.0002币，heartbeat不得调用reconcile/place；与r231/r185相关目标 **35 passed**。全量最终 **9643 passed、1 failed仅既有r85、1 skipped、112 warnings、714.74s**；mutation CLEAN；complexity605files/279922LOC PASS，其它静态门禁全RC0。提交feb3553。
- 09:36:25 start r255，最终boot **feb3553/pid9320/recorded_at09:36:32/tree_clean=true dirty0 config_dirty[]**；09:36:39人工ready。新日志09:37:47起记录`[r255] heartbeat skip BTC-USDT-SWAP long: multiple exchange positions share symbol+side ... fail-closed`；至09:46共**28**次跳过，新pid无r231 right-sized保护日志。10分钟观察60样本，其中引擎ready后52次均ok/healthy/readytrue/pausedfalse/killfalse/freshtrue，restart_count0、dirty=0、new_orders=0；前8样本为正常启动预热尚未ready。09:46:46最终health仍ok。
- **最终实盘保护09:46:47独立probe**：USDT eq240.88972499460434/avail193.2307709946043/frozen47.658954/upl−.13776；两仓实际BTC long：cross4.32 avg49441.7 upl−.13392（外部），isolated0.02 avg49436.1 upl+.0005（engine）；PENDING1 `4216424841194745857` sell4.32@49590（外部限价）。ALGO3均live：**cross SL `4216430006731780097` sell4.32 trigger48881.1（P0恢复）**、bot SL`4216427012904693761` sell0.02 trigger48881.1、bot TP`4216410694679769089` sell0.02 trigger49732.7。PRIVATE_AUTH_BLOCKEDfalse。先前CRML于停机窗口被交易所侧平掉，恢复后最终仓已无CRML。

### 三、恢复账本保持结果与新发现独立P1：CRML三条新隔离（**未解决**）
- **原r253 XRP三条隔离（id5/6/7）已解决且重启后未被重放/回退**：目标trade_records/trades/terminal snapshot rev2 cdd838…、wrong claim reversed、真实两腿records_synced/links2均保持；全库ledger仍有 reversed1、records_synced34（含后来交易），原3条resolved仍1，证明r254恢复在feb3553运行下稳定。
- **新P1 id8/9/10全部CRML-USDT-SWAP，非r254 XRP恢复回退/非同一根因**：停机窗口09:34:07.869（ts1798162447869）外部/交易所侧一笔sell市价平仓以**同一order `4216451531329482755`、execTypeT、subType2、clOrdId空**分成三笔fill：trade375906 qty4@3.1316 gross+.0272 fee.0062632；trade375907 qty9@3.1316 gross+.0612 fee.0140922；trade375908 qty179@3.1316 gross+1.2172 fee.2802782。三腿共192张，gross合计+1.3056，exit fees合计.3006336；这是只读OKX fills证据`_r256_crml_evidence.out`（未做账单二次核验/未写恢复）。本地engine down期间没有snapshot/fill处理；09:36:51重启后ghost/orphan cleanup先把UUID record`0c7cdea0-3e7b-4bc6-b0f4-e5669d3afaa1`标closed qty13、filled_price0、exit_reason orphaned_cleanup、pnl仍0.9369218；fill completeness把最大fill179写到record/trade（trade qty179 gross1.2172 fee.2802782 realized.9369218），随后post-apply校验发现record已经closed orphaned_cleanup与原open期望不一致产生id8 `post_apply_state_mismatch`并quarantine ledger；另外9和4两个fill因已无live snapshot/无覆盖产生id9/id10 `uncovered_closing_fill_without_snapshot`。结果CRML实际已平但本地投影仍缺9+4两腿经济值、trade/record数量/状态不一致。**全库unresolved恢复后0，现为3（id8/9/10 CRML）；ledger状态 quarantined1（id8 claim179）、records_synced34、reversed1。**
- **影响/未完成边界**：这是新出现的独立账本完整性P1，必须专项对账恢复与修复“停机窗口真实成交+启动orphaned_cleanup+fill恢复”竞态；本轮未改CRML任何金额/投影，不宣称全库无隔离。资金/持仓方面当前CRML交易所实际无仓，无已证未保护仓；BTC两仓保护经P0恢复+r255观察live，不因新账本P1而隐瞒。建议下一步r256按授权只读取证CRML全部fills/bills/进入腿费用，明确192张真实生命周期与UUID record/trade/ledger关系后白名单恢复并补回归。未人工交易/改阈值/密钥/代理，未push。

---

## 12:24 r256外部手动成交归属修复与权威恢复：CRML完整11腿还原、BTC/INIT外部fill不写账，隔离14→0（装载观察追加）

### 一、12:01复核与只读取证
- 12:01:06引擎仍feb3553/pid9320健康ok，原r253 XRP稳定。全库未解决隔离从日报先前的3增至**14**：原CRML id8/9/10 + 新BTC id75 + INIT id546–555十条。r256只读取证，无人工交易。
- **CRML是完整外部/手动回合，不是bot策略成交**：只读OKX fills/bills抓到同一账户全部11腿（`_r256_authoritative_fills_bills.json`，SHA256最终`31aa3f2cf272cf3eccacad684f4ba3d91cd43699233f96ce5b34b88c19093954`）：
  - 8腿BUY入场均@3.1248、ord`4216409853705039873`，trade375024–375031；量[32,24,32,32,32,4,4,32]=**192**，入场费合计**0.2999808**；首腿ts1798161205778→本地**09:13:25.778**。
  - 3腿SELL退出均@3.1316、ord`4216451531329482755`，trade375906 qty4 gross+.0272 fee.0062632；375907 qty9 gross+.0612 fee.0140922；375908 qty179 gross+1.2172 fee.2802782；合计退出**192**、gross**+1.3056**、exit fees**0.3006336**；末腿本地**09:34:07.869**。
  - **全部11腿原始clOrdId显式为空字符串**（OKX UI/手动外部订单）；bills逐腿billId/ordId/tradeId/sz/px/pnl/fee与fills吻合。CRML于09:13:43登记`manual_override_positions`（操作者框架外，自动平仓已关闭）；r254 pre-backup显示原record为sync镜像open192、无trade/snapshot/ledger。09:34:07操作者外部平仓发生在引擎停机窗口。
- **启动竞态复现链**：09:36:51.512重启fill completeness不看manual override/外部clOrdId，把最大SELL179当bot平仓，journal部分减仓remaining13；09:36:51.779 position sync判定交易所已无CRML并移除；09:36:51.886 orphaned cleanup把record错标closed qty13/filled0/reason orphaned_cleanup；同时mark_position_closed写`closed_unsettled` snapshot rev1 hashf899c014…（closed179/remaining13/exits仅179）；09:36:52.771 fill runtime post-apply发现closed+orphaned_cleanup≠expected open产生id8 post_apply_state_mismatch并quarantine179 claim；其余9和4两腿09:36:52.878/.888因live snapshot已被移除报id9/id10 uncovered gap。实际经济并非只剩179/13，而是完整外部手动回合192。
- **BTC id75**：原始fill ord`4216490469737869313` trade`3349785699` side SELL、fillSz4.32合约→0.0432BTC、fillPx49520.9、gross+3.42144、fee原始**-0.427860576**（quarantine detail log四舍五入.427861），ts1798163618809=本地09:53:38.809，clOrdId显式空字符串；bill同腿吻合。它对应已被r255保护观察的外部/manual BTC cross long4.32，09:53由操作者平仓，不是engine isolated0.02仓位，且本地无相应trade/snapshot/ledger claim。r245仅凭正fillPnl+无snapshot报gap，是外部手动成交的**误报隔离**，不得写入bot金额。
- **INIT id546–555**：同一外部order`4216750360759087105`的10腿SELL（trade107887192–107887201），OKX原始clOrdId全部为空，bills逐腿匹配；raw fillSz协议张数经ctVal得quarantine detail coin qty，全部是外部手动成交的同样误报；本地无INIT record/ledger claim。另有外部ETH/SOL/GPRO等fills在证据索引中但当前无对应隔离，不擅自写账。

### 二、防复发修复与测试（提交2c21d27）
- `data/fill_completeness.py`新增 `_explicitly_external_fill(raw)`：只有原始raw**明确包含`clOrdId`字段且值为空**才判定外部/手动，在计入checked/任何snapshot归属/enqueue/quarantine前直接skipped。引擎订单/条件子单始终有client id（XRP实际algo child为`O…`）；历史fixtures缺少key按unknown不误判。这样外部CRML append/payments、外部BTC/INIT都不得被bot completeness认领、也不得产生假隔离；no snapshot/positive PnL本身不再是bot ownership证明。
- 新`tests/unit/test_r256_external_fill_ownership.py`3例：CRML实际179腿即使有bot snapshot也不partial close；无snapshot外部腿不报gap；非空algo child id仍须按覆盖规则处理。新`test_r256_recovery_evidence.py`2例：11腿CRML精确费用/净额、BTC及INIT外部身份；改BTC fee则RecoveryRefused。
- 定向（r256证据/归属 + r245 + r254 + r228 ledger）**18 passed**；全量最终**9648 passed、1 failed仅既有r85、1 skipped、89 warnings、806.95s**；mutation **CLEAN**；complexity605files/279936LOC PASS，其它静态gates全RC0；compile通过。证据最终SHA以apply报告`31aa3…`为准。

### 三、白名单恢复（r256_recover_manual_external_quarantines.py）
- 12:22:48完整备份`backups/trading_pre_r256_apply_20261225_122248.db`138633216B quick_checkok、orders28336128B及state/config；12:22:5x stop成功 ENGINEZERO端口8080释放。停机后再次抓取11 CRML +1 BTC +10 INIT fills/bills和外部索引，dry `ready_for_apply`。
- **原状强校验**：recordclosed qty13/orphaned_cleanup/filled0、trade partial179、closed_unsettled snapshot f899…、partial link applying179、ledger q179quarantined/post_apply_state_mismatch；q9/q4无ledger；无active ledger claims；目标隔离keys精确；BTC fill/账单值绑定且无engine ledger/本地同期平仓记录。任何变动拒绝。隔离副本双跑先selftest：apply recovered、第二次already_recovered且副本SHA256不变、unresolved0。
- **单事务apply生产成功**，12:24前后`status=recovered changed=true`，报告`docs/ops/_r256_recovery_apply.out`：
  1. 保留/修正已存在179 claim为records_synced并归属UUID record，原applying link修成records_synced真实值；新增375906(4)/375907(9)两条records_synced claims及links；最终目标3 claims、3 links，合计qty192/gross1.3056/exitfee.3006336/realized**1.0049664**。
  2. trades/trade_records/closed_unsettled snapshot修正为完整外部手动回合：qty**192**、entry_price3.1248、exit_price3.1316、gross**+1.3056**、exit fees**0.3006336**、entry fee**0.2999808**、total fees**0.6006144**、realized(gross−exit fees)**+1.0049664**、再扣入场费经济净额**+0.7049856**。record/trades.pnl=1.0049664、pnl_percent=1.6750512%、trade.pnl ratio=.0016750512、win1/direction_realized1、exit_reason**manual**、entry_time09:13:25.778000、exit_time09:34:07.869000；terminal snapshot rev1 hash**`5bd0666283bb36bd753a653f24d1e6257ceb2f134e357fbac111cf0e372e42ea`**、state terminal、remaining0、last reason manual。明确按外部操作者回合记录、非bot策略胜率贡献需报表口径区分。
  3. 原id8/9/10解`R256_AUTHORITATIVE_RECOVERY`，绑定truth/11fills证据；id75解`R256_EXTERNAL_FILL_NOT_ENGINE_OWNED`且**不写金额**；额外INIT id546–555按原始(ordId,tradeId)+空clOrdId逐一解`R256_EXTERNAL_FILL_NOT_ENGINE_OWNED`，同样不写账。共影响目标4+INIT10=14隔离。
  4. 仅允许6张相关表（ledger/links/snapshot/trades/records/quarantine）变化，其他表行指纹必须不变；ledger总数+2、links总数+2、snapshot总数不变，status counts恢复前quarantined1/records_synced35/reversed1→后recordssynced38/reversed1、quarantined0。其它历史资产/设置/阈值未改。
- **恢复后生产实查**：quick_check ok、`ledger_quarantine unresolved=0`（14→0）、ledger records_synced38/reversed1、目标CRML三腿/合计/记录/snapshot逐项由报告post-check验证；重放只读`already_recovered changed=false`。备份/状态输出见`_r256_state_after.out`、`_r256_recovery_apply.console.txt`、`_r256_recovery_replay.out`。

### 四、装载与观察
- 恢复报告/文档提交后以新提交干净start，追加最终boot/health/保护/新隔离检查结果到本文件末尾。安装新代码后真实外部fill应skipped，不再产生隔离；最终是否清零以追加实测为准。未人工下单/平仓、未改阈值/密钥/代理，未push；提交2c21d27及随后docs。

### 五、r256装载后最终观察（12:24:39–12:35，已如实结束）
- 12:24:39 start，最终boot **`98d1103 / engine pid21768 / recorded_at 2026-12-25T12:24:47 / tree_clean=true / dirty0 / dirty_py[] / config_dirty[] / restart_count0`**；文档提交98d1103包含代码2c21d27。startup READY_AFTER12s。10分钟observer取得60样本。
- 前段正常启动预热后，**17个样本http=ok / enginehealthy / readytrue / pausedfalse / risk_statefresh / killfalse**；**没有新ledger row（created_at>boot epoch为空）、unresolved始终0、ledger records_synced38/reversed1、quick_checkok**；CRML DB修复在重启后保持：trade qty192/pnl_usdt1.0049664/fees.3006336/exit manual，terminal关闭192/hash5bd066…完整一致。原XRP恢复、r255保护也保持。观察期间new_orders0（orders_total18640、max_create09:58:22）、restart0、dirty0、killfalse。日志无新r245 FILL GAP/LEDGER QUARANTINE；真实外部成交在修复后无新隔离，修复后的归属过滤与证据由测试及最终0验证。
- **后段degraded/paused为操作者在观察内新开的另一笔外部手动BTC cross，并非r256恢复导致**：12:27:03 probe账户只有bot BTC isolated0.02；12:32:19 probe实际已有**新外部manual BTC cross long5.96张 avg49247、upl+6.5858**及外部pending sell限价5.96@49445，bot仓仍只有BTC isolated0.02。12:30日志保证金对账失败：account used约63.7 vs strategy ledger4.9535、framework external0、delta约−58.7；总杠杆仓含pending约28x，以及order reconciliation orders0/positions2（实际2仓、本地managed仅1），故自动risk pause（trading_pausedtrue/risk_pausedtrue/readyfalse，kill_switch仍false、engine仍healthy、fresh true、restart0）。最终12:35:01 probe：USDT eq249.2195/avail185.52394/frozen63.69558/upl+4.0197；实际两仓仍为上述external cross5.96（avg49247,upl+4.0528）与bot isolated0.02（avg49510.4,upl−0.03908）；PENDING1 external sell5.96@49445；ALGO仅2张bot保护均live：SL`4216501071159996417` sell0.02 trigger49008.3、TP`4216500991568883713` sell0.02 trigger49807.4；PRIVATE_AUTH_BLOCKEDfalse。该新cross并非由之前r254 P0保护的那笔4.32张（已在09:53被操作者平仓），本轮没有误撤的止损，r255正确未替新外部仓挂单、未动其仓位/限价；按框架外/operator风险边界未再人工给新仓加SL，也未绕过自动pause。全10分钟样本ok17、其余为启动预热或上述外部仓导致paused/degraded（paused_true35、killtrue0、dirty_nonzero0）。**因此最终状态不是全绿ready，而是账本完整清零、engine健康但被新外部敞口自动暂停新增交易；需操作者处理新external cross或其保护/使对账恢复，不能把此暂停归因于CRML账本或声称持续ready。**
- 证据：`_r256_load_observation.console.txt`、`_r256_post_start_probe.out`、`_r256_final_probe_1240.out`、`_r256_final_probe.out`、`_r256_start.out`；12:35最终health/degraded实测与文档记录一致。未人工交易/平仓/新挂保护外部仓、未改阈值/密钥/代理，未push。r256任务账本目标完成；新的外部实盘风险按操作者边界如实告警。

---

【每日巡检日报】2026-12-25（r257 交易核心及全链路深化）

一、结论摘要
系统运行安全、健康、可交易（health=ok / ready=true / paused=false / kill_switch=false / restart_count=0）；本轮完成全链路只读取证并修复「完整性补扫认领平仓腿丢失真实出场原因」缺口（提交 c771c88，未重启装载）。待人工决策：是否重启引擎装载 r257；另有执行链延迟（p95 15.5s，代理超时）与 profit_lock 保本早退（MFE 捕获 14.5%）两项待专项。

二、运行状态（20:41 只读快照）
- 进程/就绪：引擎 pid 24300/29716 运行中，boot 00ebd11、dirty=0；/api/health status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、watchdog_phase=running。
- 心跳/数据新鲜度：heartbeat_age=4s；risk_state_age=7.69s、risk_state_fresh=true。
- 持仓：trade_records open=1（ETH-USDT-SWAP ema_trend long 0.004 @1617.41，18:43 开）；另有 3 条 2026-10/11 历史 pending_fill（grid ARB/SUI）长期未收口（待清理评审，未改 DB）。
- 成交/绩效（近 14 天，排除 sync）：grid 34 笔 +0.2171、ema_trend 17 笔 -0.0162、trend 39 笔 -0.1694、high_leverage_scalp 27 笔 -0.6257（已禁用）；30 天 grid 221 笔 +21.7392、trend 70 笔 -0.0772、ema_trend 53 笔 -0.0172。

三、风控与资金
- current_equity=247.1185、effective_peak=247.1629、current_drawdown=0.018%、daily_pnl=-0.0332、consecutive_losses=0、is_paused=false、kill_switch_enabled=false。
- 账本：authoritative_fill_ledger records_synced=49 / reversed=1 / excluded_external=1；ledger_quarantine 未解决 0（resolved=0 计数）；无新增 FILL GAP/隔离。

四、异常与问题清单
- P1（既有，r211 已登记）执行链延迟：今日 56 条 LATENCY 样本 total p50=6.3s/p95=15.5s/max=38s；ema_trend pretrade p95=20.9s；profit_lock submit max=31s；E2E 超 500ms 告警 39 次。根因证据为代理 127.0.0.1:7897 抖动/超时（TimeoutError、fetch_open_orders 7.2s/15.1s、ClientConnectorError）。建议 r212 网络/轮询专项，本轮未改超时/重试。
- P2（本轮修复）出场归因丢失：近 14 天 117 笔中 recovered_close=45（38.5%）+ authoritative_fill_recovery=7（6.0%）为通用恢复标签；今日 completeness 补扫认领 10 次平仓腿，实证 SUI 13:35 completeness 13:35:49 先认领写 generic，algo 路径 13:35:51 到达时 duplicate skipped reason=sl。修复：新增 data/exit_reason_attribution.py，按 ordId/ordIdList 匹配 get_algo_order_history(state=effective) 的 actualSide（tp→take_profit、sl→stop_loss），查询失败 fail-closed 保留通用标签。
- P2（观察，未改参数）profit_lock 保本早退：14 天 profit_lock_breakeven 11 笔 +0.0422，avg_mfe=0.0304、avg_cap=14.5%；profit_lock_audit 实例 BTC peak +0.41% → close +0.15%。属参数/结构取舍，待 B3 回放后决策。
- P3（观察）fill completeness get_fills 返回 None 23/332（6.9%）fail-closed 跳过；3 条历史 pending_fill 僵尸记录；recovered_close 45 笔真实原因还原需账单 ordId→algo 历史链（后续项）。

五、本轮改动与验证结果
- 提交 c771c88：fix(r257) 出场归因修复 + 测试 tests/unit/test_r257_recovered_exit_reason.py（4 例）；复杂度基线刷新 280143→280200（+57 LOC：新模块 51 行 + fill_completeness 6 行钩子，607 文件不变）。
- 定向：r257+r254+r256 共 10 passed；静态门禁全部 PASS（complexity/blocking_rest/dependency/architecture/init_residue）。
- 全量回归（_r257_full_regression.txt）：3 failed / 9663 passed / 1 skipped / 808.82s。3 红均与 r257 无关：①r85 既有红（qbot/live_runner.py 第二写点）；②test_338 全量期实盘引擎并发重写 clock_skew_status.json 导致 mtime 对比失败，单独复跑 PASS；③test_223 本机 Python 3.12.4 下 `-X utf-8` 实际生效（utf8_mode=1），测试前提不成立。
- 未重启（按 AGENTS.md 重启须用户确认）；未改策略阈值/网格参数/风控阈值/资金/杠杆/密钥/DB；未 push。

六、今日计划
- 待确认项：是否重启装载 r257（重启后观察 completeness 恢复腿 exit_reason 是否落为 take_profit/stop_loss）。
- 自主闭环项：r212 网络/轮询专项（代理超时与慢 fetch_open_orders 的缓存/节流/超时收敛）；B3 出场结构回放（profit_lock 保本触发 vs MFE 捕获）；recovered_close 归因链补齐。

七、重启装载与观察（用户确认后执行，21:40–21:47）
- 停机：`stop.py` 优雅退出 8 进程；独立复核 `okx_quant_trading` 相关 python 进程 = 0，8080 无 LISTENING（仅 TIME_WAIT）。
- 启动：首轮 Start-Process 未驻留（进程 0），改用 WMI `Win32_Process.Create` 脱离会话启动 `start.py`；startup_status phase=running、main_ready/dashboard_ready=true、elapsed=10s、launcher_pid=25232。
- 装载校验：boot_fingerprint.json commit=1a9729e（含 c771c88）、tree_clean=true、dirty_count=0、pid=20300；heartbeat.json pid=20300 status=running。
- 健康实测（21:46:58）：status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、kill_switch_enabled=false、risk_state_fresh=true、heartbeat_age=2s、watchdog_phase=running。
- 日志观察（21:44:00 起，约 3 分钟）：Traceback=0；ERROR/CRITICAL 均为已知噪音/外部风险：启动前权益种子守卫（1 次）、框架外手动 BTC-USDT-SWAP long 0.04 持仓与 manual_override 白名单所有权冲突告警（告警不自动处置）、#129 豁免无持仓放开 12 symbol、order_synchronizer full sync TimeoutError（代理超时 1 次）、manual_override 条件单认领跳过。未出现新代码相关错误。
- 待观察：后续 completeness 恢复腿的 exit_reason 是否落为 take_profit/stop_loss；外部手动 BTC 仓位风险由操作者自担（系统仅告警）。


---

【每日巡检日报】2026-12-25（r258 链路合理化深化）

一、结论摘要
系统运行安全健康（21:47 装载 r257 后 pid=20300，22:38 实测 health=ok/ready=true/kill_switch=false）。本轮只读审计全链路出场归因，定位并修复「ghost/账单恢复路径统一写死 recovered_close」缺口（提交 987f97c，未重启装载）：近 14 天 117 笔（除 sync）中 45 笔（38.5%）为通用 recovered_close，现按账单 ordId 匹配 algo 历史还原 take_profit/stop_loss；混合/未知/异常保持 recovered_close。

二、运行状态
- 引擎 pid=20300（boot 1a9729e，tree_clean）；22:38 /api/health status=ok、trading_engine=healthy、trading_ready=true、risk_state_fresh=true、heartbeat_age=0s。
- 21:44 重启后至 23:00 无新成交（无 LATENCY 样本）；最近两笔平仓为 21:01 ETH、21:25 BTC（旧代码，authoritative_fill_recovery），r257 映射待自然事件触发观察。

三、风控与资金
- 14 天（除 sync）exit_reason：recovered_close 45（+0.4205）、stop_loss 35（-1.3332）、profit_lock_breakeven 11（+0.0422）、authoritative_fill_recovery 9（-0.1354）、take_profit 7（+0.1589）、dynamic_tp2_sl_uplift_stop 6、ghost_close 3、其余 4；通用恢复标签合计 46.2%。
- 未改风控阈值/资金/杠杆/密钥/DB；未重启；未 push。

四、异常与问题清单
- P2（本轮修复）ghost/账单恢复路径 recovered_close 归因缺失：三入口（_ghost_bill_accumulation、ghost_bill_ledger、pnl_reconciler）全部硬编码 recovered_close；已统一改为按 raw bill ordId → get_algo_order_history(state=effective) actualSide 映射，失败 fail-closed。
- P1（既有）执行链延迟：22:38 前仍为代理超时/慢 fetch_open_orders 问题，r257 装载后暂无新订单样本，待 r212 专项。
- P2（观察）profit_lock 保本早退（11 笔 avg_cap 14.5%）待 B3 回放；get_fills None 6.9%；3 条历史 pending_fill。

五、本轮改动与验证结果
- 提交 987f97c：归因模块迁至 kernel（避免 risk→data 新耦合）并新增 resolve_bill_exit_reason；ghost 回填/ledger/pnl_reconciler 透传 exit_reason；修复非 ledger 路径 updates 被 bill_updates 覆盖的问题。
- 测试：tests/unit/test_r258_recovered_close_exit_reason.py 8 例；r258+r257+r174+r228+pnl_bill_size_cap 47 passed；扩展定向（ghost/reconcil/recovored/bill/exit_reason）312 passed。
- 门禁：complexity PASS（607 文件/280281 LOC，基线显式刷新 +81）；architecture PASS（risk 不新增 data 依赖）；blocking_rest/dependency/init_residue PASS。
- 全量回归（_r258_full_regression.txt）：2 failed / 9672 passed / 1 skipped / 962.81s；2 红均为既有环境问题（r85 既有；test_223 本机 Py3.12.4 -X utf-8 生效），与 r258 无关。

六、今日计划
- 待确认：是否重启装载 r258（与 r257 一并观察恢复腿与 ghost 回填的真实 exit_reason）。
- 自主闭环：r212 执行链延迟专项；B3 出场结构回放；get_fills None 重试/告警；历史 pending_fill 清理评审。


---

【每日巡检日报】2026-12-25（r259 执行链路优化：热路径线程池隔离）

一、结论摘要
系统运行安全健康（pid=20300，r257 代码运行中）。本轮针对执行链路尾延迟做合理化优化：实证 13:40 SUI 订单 post_risk 段 15.3s 停顿源于默认 ThreadPoolExecutor 被后台慢 REST（fetch_open_orders 7.2s）占满，订单热路径 to_thread 排队；已提交 3fdca9a 为订单热路径建立专用 4 线程池（order-crit），66 处 to_thread 卸载迁入专用池，可选指纹上下文查询加 1s 超时上限。未重启装载。

二、运行状态
- 引擎 pid=20300（boot 1a9729e，运行 r257）；本轮未重启；health 保持 ok/ready=true。
- 本轮为代码+测试+门禁+全量回归，不改实盘阈值/参数/资金/密钥/DB。

三、风控与资金
- 未触及风控阈值/资金/杠杆/DB；账本口径不变。

四、异常与问题清单
- P1（本轮修复）执行链尾延迟：今日 56 条 LATENCY total p50=6.3s/p95=15.5s/max=38s；最慢 evt-my2kazt2-00024（SUI）post_risk 13:40:56.479→13:41:11.796 15.3s，同窗口 fetch_open_orders 7.203s、position sync/account pending TimeoutError；该段唯一 to_thread 为本地 SQLite 持久化 ⇒ 默认线程池饱和。修复：新增 execution/order_executor/_critical_io.py 专用池（max_workers=4, order-crit），热路径 66 处迁入（校验/Agent审计/RiskGate/下单/成交解析/预检/TP-SL/信号处理/资金检查/平仓守卫），后台长轮询保留默认池；stop() 关闭专用池；非执行器测试替身回退 asyncio.to_thread。
- P2（本轮修复）可选指纹上下文无超时：_load_mask_context 的 instrument_info/price_band 查询加 asyncio.wait_for(timeout=1.0)，超时 fail-open 跳过，不再拖住下单。
- P1（残留，网络侧）submit 段 OKX place_order 代理延迟 30s 级（profit_lock 平仓）；属网络/代理，非本轮线程池问题。
- 其余观察项：profit_lock 保本早退 B3；get_fills None 6.9%；3 条历史 pending_fill；r258（recovered_close 归因）待装载。

五、本轮改动与验证结果
- 提交 3fdca9a：_critical_io.py 新模块 + 10 个执行器文件 66 处卸载迁移 + _load_mask_context 1s 超时 + 门禁测试同步（r97/r102 AST 谓词识别 critical_to_thread、r153 接受新写法）。
- 测试：新增 test_r259_critical_io_isolation.py 4 例（专用池线程名/替身回退/默认池占满时专用池 2s 内完成/慢客户端下 mask context 1s 超时）；r259+r97+r102+r153 105 passed；执行器定向 235 passed；涉及 to_thread 静态断言的 23 个测试文件全通过。
- 门禁：complexity PASS（608 文件/280345 LOC，基线显式刷新 +64）；architecture/blocking_rest/dependency/init_residue PASS。
- 全量回归（_r259_full_regression.txt）：2 failed / 9676 passed / 1 skipped / 982.91s；2 红均为既有环境问题（r85 既有；test_223 Py3.12.4 -X utf-8 生效），与 r259 无关。

六、今日计划
- 待确认：是否重启装载 r258+r259（重启后观察 LATENCY post_risk/pretrade 尾延迟是否收敛、是否出现 Agent/RiskGate TIMEOUT、专用池 stop 后无泄漏）。
- 自主闭环：submit 段网络延迟专项；B3 出场结构回放；get_fills None 告警；历史 pending_fill 清理。


八、r258+r259 重启装载与观察（用户确认后执行，2026-12-26 00:22–00:25）
- 停机：stop.py 优雅退出（launcher 壳 [21144,25232] 清理，在途单普查 0 笔，6 进程退出）；独立复核相关 python=0、8080 无 LISTENING（仅 TIME_WAIT）。
- 启动：WMI Win32_Process.Create 脱离会话启动 start.py；startup phase=running、main_ready/dashboard_ready=true、elapsed=10s、launcher_pid=28480、parent_pid=7368。
- 指纹：boot commit=4b49624（含 r258 987f97c + r259 3fdca9a）、pid=7592；boot 时 tree_clean=false dirty_count=1，唯一脏文件 docs/ops/_r259_full_regression.txt（行尾差异、无代码/配置差异），启动后已 checkout 还原，工作树现干净。
- 健康实测：00:24:56 status=ok、trading_engine=healthy、trading_ready=true、trading_paused=false、kill_switch_enabled=false、risk_state_fresh=true、risk_state_age=3.46s、heartbeat_age=9s、watchdog_phase=running；heartbeat pid=7592。
- 日志观察（00:22:55 起约 2 分钟）：Traceback=0；ERROR/CRITICAL 均为已知噪音/外部风险：boot 脏树指纹告警（上述 docs 文件，已清理）、#486 启动权益种子守卫、手动白名单 BTC-USDT-SWAP 跳过与 r179 所有权冲突告警（仅告警不自动处置）、#129 豁免无持仓放开 12 symbol、position sync TimeoutError 1 次（代理超时）。无 LATENCY 样本、无 Agent/RiskGate TIMEOUT、无新代码错误。
- 待观察：首笔订单的 LATENCY breakdown（post_risk/pretrade 尾延迟是否收敛）、completeness 恢复腿 exit_reason（r257）、ghost 回填 exit_reason（r258）、专用池 stop 无泄漏（r259）。
