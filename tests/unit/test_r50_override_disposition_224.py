"""第50轮 #224/#170：豁免表内引擎自有仓的处置语义 = 按持仓身份放开（liveness 上膛）。

## 为什么要改

#224 的实盘链条（2026-11-20 观察窗取证）：

    22:01:25  place_order ARB-USDT-SWAP（引擎自有，strategy=trend，54.8 张）
    22:02:19  [manual-override-scope] 条件单心跳补挂止损/止盈 已跳过 ARB-USDT-SWAP
    23:24:41  同一句跳过 ETH-USDT-SWAP（引擎自有，ema_trend，0.19 张，保证金 6.59）
    23:30:33  同一句跳过 ETH-USDT-SWAP

豁免粒度是 symbol（`kernel/manual_override_scope` 模块 docstring 第 14 行，刻意设计：
保守侧「漏」而不「误伤」用户手动仓）。后果：一条 2026-09 登记、对应的仓早已平掉的陈旧豁免，
会让该 symbol 上**将来任何**持仓——包括引擎自己开的——永久对全部自动处置失明。
引擎自有仓于是既没有 SL/TP，也没有减仓/止损路径。

## 为什么不是「开仓路径查豁免表」

试算过并否决：config 的 12 个 SWAP 标的里 5 个（ARB/DOGE/ETH/SOL/XRP，42%）在豁免表内，
按 symbol 封禁开仓 = 永久砍掉近一半可交易域；而且它**只挡新开仓，不解除已存在的无保护状态**
——今天这两笔 ETH/XRP 空单的暴露一分不减。

## 为什么「按持仓身份放开」在这里是安全净增而非削弱

23:37:00 实测：`position_state.positions=[]`、`used_margin=0.0`、liveness 回执
`present=0 would_release=24 universe=24 cannot_ask=0`。⇒ 24 条豁免全部指向交易所确认
不存在的持仓。放开判据（#129 正解A）只在「连续确认无仓」时摘保护，而**无仓即无可触碰对象**；
任一持仓重新出现 ≤60s 内自动恢复保护（判据规则 4）。所以上膛的净效应是给引擎自有仓
恢复保护，只在「本来就无仓」的 symbol 上解除。

本文件把这条语义钉成可证伪断言，尤其是**上膛不许削弱任何一条既有 fail-closed**。

改前红证：`test_config_ships_armed_*`、端到端语义例、以及第 5 条 `#226` 去重例，共 **3 条**
在 HEAD `464d50d` 上为红（前两条＝config `enabled=false` ⇒ 陈旧豁免永不放开 ⇒ 心跳照旧跳过；
第三条＝`published_symbols` 每个 5s 轮次都重报同一条 CRITICAL，上膛后约 720 条/小时）。
"""

import os

import yaml

from kernel.manual_override_liveness import OverrideLiveness
from kernel.manual_override_scope import is_protected_symbol, protected_symbols, set_protected_symbols

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _row(inst_id, pos="1"):
    return {"instId": inst_id, "pos": str(pos), "posSide": "net", "instType": "SWAP"}


class _Host:
    """只给 `published_symbols` 需要的一个属性：它经 `tracker_for` 读这个字段。

    刻意不复用 r38 的 `_Host(RiskGateSyncMixin)`——本例只验「改道处把 released 摘掉」
    这一步，混进发布点会把两件事捆在一起，失败时归因不开。
    """

    def __init__(self, tracker):
        self._override_liveness_tracker = tracker


# ─────────────────────────────────────────────────────────────────────────
# 1. 配置真值：上膛，且其余安全参数不许同时被放松
# ─────────────────────────────────────────────────────────────────────────
def test_config_ships_armed_with_safety_parameters_intact():
    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8"))
    block = cfg["risk_monitor"]["manual_override_liveness"]
    # 第50轮：判据已由只读证据验过（universe=24 / would_release=24 / present=0），显式上膛
    assert block["enabled"] is True, "#224：陈旧豁免永不放开 ⇒ 引擎自有仓无 SL/TP"
    # 上膛不等于把别的油门一起松掉：去抖与限频必须保持第 38 轮的强度
    assert block["min_absent_hits"] >= 2, "单次确认就放开＝把一次接口漏返回读成「仓没了」"
    assert block["interval_sec"] >= 30, "低于 30s 问一次交易所＝给 5s 循环家族添负载"


# ─────────────────────────────────────────────────────────────────────────
# 2. 端到端语义：交易所确认无仓 ⇒ 该 symbol 不再豁免 ⇒ 心跳守卫不再跳过
#    （这是「引擎自有仓重新获得保护」的最小可证伪形式）
# ─────────────────────────────────────────────────────────────────────────
def test_confirmed_absent_exemption_stops_blocking_the_heartbeat_guard():
    """端到端： shipped config → liveness_from_config → 真实改道处 → is_protected_symbol。

    判据器**从 config.yaml 构造**而不是硬编码 `enabled=True`：硬编码版本在改前也真，
    它只证明模块能用，证明不了「本轮改动让实盘行为变了」。这条才是改前红、改后绿的那条。
    """
    from kernel.manual_override_liveness import liveness_from_config
    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8"))
    tracker = liveness_from_config(cfg)
    assert tracker.enabled is True, "config 未上膛，后面断言无意义"

    sym = "ETH-USDT-SWAP"
    tracker = OverrideLiveness(enabled=tracker.enabled, min_absent_hits=tracker.min_hits)
    set_protected_symbols({sym})
    try:
        # 连续两轮确认「交易所该 instId 无持仓」
        for _ in range(tracker.min_hits):
            tracker.observe(positions=[_row("SOL-USDT-SWAP", "0")], symbols=[sym])
        released = tracker.released_symbols()
        assert sym in released, "连续确认无仓却不放开＝判据白算，#224 的暴露一分不减"

        # 走真实改道处（不是手工减集合）：发布点必须把 released 摘掉，
        # 否则 released 只是纸面结论，`_protected` 照旧命中。
        host = _Host(tracker)
        from orchestration.scheduler._override_liveness import published_symbols
        assert published_symbols(host, {sym}) == set(), (
            "发布点没把 released 摘掉 ⇒ released 永远到不了 _protected")

        set_protected_symbols(published_symbols(host, {sym}))
        assert is_protected_symbol(sym, "条件单心跳补挂止损/止盈") is False, (
            "豁免仍命中 ⇒ 引擎自有 ETH 空单继续没有 SL/TP")
    finally:
        set_protected_symbols(set())


# ─────────────────────────────────────────────────────────────────────────
# 3. 上膛后的两条安全底线：在场不放开、问不到不放开
#    （这两条在 enabled=false 时是"反正都不放开"的平凡真；上膛后才是真判据）
# ─────────────────────────────────────────────────────────────────────────
def test_armed_liveness_still_never_releases_a_position_that_is_present():
    sym = "XRP-USDT-SWAP"
    tracker = OverrideLiveness(enabled=True, min_absent_hits=2)
    for _ in range(5):
        tracker.observe(positions=[_row(sym, "17")], symbols=[sym])
    assert tracker.released_symbols() == frozenset(), (
        "用户在场合一并发放豁免＝#115 族「替用户平仓」复活")


def test_armed_liveness_still_fails_closed_when_it_cannot_ask():
    sym = "ARB-USDT-SWAP"
    tracker = OverrideLiveness(enabled=True, min_absent_hits=2)
    for _ in range(5):
        tracker.observe(positions=None, symbols=[sym])          # 查询失败
    assert tracker.released_symbols() == frozenset(), "问不到就放开＝把网络抖动读成「仓没了」"

    tracker2 = OverrideLiveness(enabled=True, min_absent_hits=2)
    for _ in range(5):
        tracker2.observe(positions=[{"pos": "1"}] * 100, symbols=[sym])  # 疑似截断
    assert tracker2.released_symbols() == frozenset(), "回包可能被上限截断，不能当无仓证据"


# ─────────────────────────────────────────────────────────────────────────
# 4. 自愈：放开后用户重开手动仓 ⇒ 保护必须在下一个周期回来
#    （上膛把「永久豁免」换成「在场即豁免」，这条是换法的对价）
# ─────────────────────────────────────────────────────────────────────────
def test_release_is_self_healing_when_the_position_comes_back():
    sym = "ARB-USDT-SWAP"
    tracker = OverrideLiveness(enabled=True, min_absent_hits=2)
    for _ in range(3):
        tracker.observe(positions=[_row("SOL-USDT-SWAP", "0")], symbols=[sym])
    assert sym in tracker.released_symbols()

    tracker.observe(positions=[_row(sym, "317")], symbols=[sym])   # 用户重开手动仓
    assert sym not in tracker.released_symbols(), (
        "已放开的 symbol 不随持仓回来而恢复 ⇒ 上膛把铁律换成了裸奔")


# ─────────────────────────────────────────────────────────────────────────
# 5. #226：放开通告必须按「集合变化」去重——发布点挂在 ~5s 循环上
#    今天 `本次豁免发布摘除` 0 条不是因为它不必报，而是因为从没放开过（enabled=false）。
# ─────────────────────────────────────────────────────────────────────────
def test_release_notice_is_deduplicated_across_publish_cycles():
    """10 个发布轮次（≈50s）只许留 1 条 CRITICAL，但过滤每轮都必须真的生效。

    去重只作用于**日志**，不作用于结果：断言里 `== set()` 在每一轮都跑，
    所以「为了安静而只在第一轮过滤」这种改法会直接红。
    """
    from loguru import logger
    from orchestration.scheduler._override_liveness import published_symbols

    sym = "ETH-USDT-SWAP"
    tracker = OverrideLiveness(enabled=True, min_absent_hits=2)
    for _ in range(tracker.min_hits):
        tracker.observe(positions=[_row("SOL-USDT-SWAP", "0")], symbols=[sym])
    host = _Host(tracker)

    lines = []
    sink_id = logger.add(lambda m: lines.append(m.record["message"]), level="CRITICAL")
    try:
        for _ in range(10):
            assert published_symbols(host, {sym}) == set()
    finally:
        logger.remove(sink_id)

    hits = [l for l in lines if "本次豁免发布摘除" in l]
    assert len(hits) == 1, (
        f"10 轮发布留了 {len(hits)} 条同文 CRITICAL：24 个 symbol 上膛≈720 条/小时，"
        f"告警面饱和（#149）且重复行不可归属（#210）")
