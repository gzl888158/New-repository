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
