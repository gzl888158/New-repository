#384 取证 —— 聚焦策略被「全局 regime 覆盖」否决，而非被自己的行情否决
生成：2026-11-26 01:5x（第 85 轮，只读，未改任何判据）

## 结论（一句话）
`spot_grid × SUI-USDT` 的开仓被 `_check_strategy_priority` 末尾的 regime 尾检否决
（`adjustment=0.50 < 0.7`），而这个 0.50 来自 **symbol=None 的全局融合 regime=reversal**；
主引擎同期自报 `range_bound`，SUI 自己的仲裁结果是 `resolved=range_bound`。

## 证据链（全部来自本机原件，可复核）
1. 否决时刻与归因（`logs/trading_2026-11-26.log`，engine pid 69984，boot 00:41:13/00:41:17）：
   - 01:17:19.734 / 01:20:01.608 / 01:37:04.371 / 01:39:27.871
     `[FUNNEL] reject symbol=SUI-USDT strategy=spot_grid gate=strategy_priority reason=strategy_priority_blocked`
   - 同批 INFO（`services.signal_processor:_check_strategy_priority:2009`）：
     `Signal deferred: spot_grid incompatible with current market regime (adjustment=0.50)`
2. 主引擎同期自报（`services.market_regime_engine:_update_regime:307`）：
   `01:35:19 / 01:36:38 / 01:38:02 / 01:39:16 / 01:40:26 / 01:41:39 [REGIME] range_bound | moderate | strength=0.31 | confidence=0.51 | stable=True`
   ⇒ 门用的 regime 与日志渲染的 regime 不是同一个来源（渲染的永远是主引擎自己的）。
3. 融合来源（`services/regime_arbiter.py:285` 分支 A：`mapped==reversal and det_reversal_prob>=_reversal_threshold`
   → 强制接管，注释自称「止损 fail-closed」）。`config.yaml: regime_arbiter.reversal_threshold = 0.55`（代码默认 0.45）。
   `data/regime_arbiter/conflicts.jsonl` 自 boot 起 symbol=None 共 66 行：
   - 47 行 `main=range_bound det=reversal → resolved=reversal (detector_reversal_override)`，`det_conf` 恒为 **0.42**
   - 19 行 `main=range_bound det=reversal → resolved=range_bound (weighted)`，`det_conf` 恒为 0.3733
   - 四个否决分钟（01:17/01:20/01:37/01:39）逐分钟核对，symbol=None 的 resolved 均为 **reversal**
4. SUI 自己的仲裁结果（同日同窗，14 行）：
   `('SUI-USDT-SWAP','range_bound','trending_down','range_bound','weighted')` ×14
   ⇒ 按标的看 SUI 是 range_bound（网格策略最该交易的档），被否决的原因是用的是全局档。
5. 全局分歧率（`GET /api/regime_gate/arbiter`，200）：
   `arbitrations_total=6463 conflicts_total=4087 conflict_rate_since_boot=0.6324`
   worst_repeat_key = `symbol=None range_bound/detector_reversal_override→det=reversal/resolved=reversal`
   ⇒ **63% 的仲裁里两个 regime 源互相矛盾**，而否决开仓的正是矛盾时的覆盖分支。
6. 门本身的口径缺陷：
   - `get_strategy_recommendation(strategy_name)` 不接受 symbol（`services/market_regime_engine.py:1437`），
     所以每个标的的开仓都按 symbol=None 的融合档判；
   - `RANGE_BOUND` 分支（`:1410-1415`）未写 `spot_grid`/`spot_martingale`，只能回落 `overall=1.0`；
     `REVERSAL`/`BREAKDOWN`/`BREAKOUT` 分支写了 `spot_grid=0.5/0.5/0.6` ⇒ 聚焦策略的命运完全由「是不是被
     判成 reversal」决定，与它自己的行情无关。
   - `market_regime.watched_symbols` 只含 7 个 **SWAP** 标的，无 spot 对 ⇒ 即便改成按标的取档，
     `SUI-USDT`（现货）也没有自己的 regime，会落进 `regime in ("", "unknown") → 全 1.0` 的
     **无数据即放行**（fail-open）——这正是 #369/#378 一路在防的形状。

## 可选动作与代价（我不自行选择）
A. 不动判据（本轮默认）：`#382` 已把归因拆开，重启后漏斗会显式记
   `regime_gate:spot_grid@reversal<0.50|main=range_bound`。代价：现货聚焦策略在 det 覆盖期间继续零开仓。
B. 让尾检按标的取档，且 **未知不回落到 1.0**（未知时退回全局档，保持 fail-closed）：
   语义更正，但对 SUI-USDT 现货无效（它不在 watched_symbols 里）⇒ 还需把现货对加入采集面，
   属新增行情负载（稳定性面），且需要一轮实测命中率才谈得上签字。
C. 把 `regime_arbiter.reversal_threshold` 从 0.55 提高（让覆盖更难触发）或给覆盖分支加
   「det_conf >= main_conf」条件（当前 det_conf=0.42 < main_conf=0.50 也能覆盖）：
   **这是直接放宽风控门**，须运营者明示并配改前红证＋六道门禁＋回归，我不自造。

## 与「开始交易」的关系
装载本轮改动后，聚焦开仓链的剩余闸门依次为：
① regime 尾检（=本条 #384，唯一实质阻断）；② L0 仍武装（磁盘凭证不可验证 → 重启即回武装，
   须走带令牌的授权路径解除，回执/ pid / request_id 落档）；③ #378 已解决 `rule_risk_min_margin`；
④ #361（IP 拒绝换出口）需装载后行为面核对。
⇒ 在 ①② 未获得运营者处置前，我保持 L0 armed、不下开仓令。
