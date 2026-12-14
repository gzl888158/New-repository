# -*- coding: utf-8 -*-
"""#506/#507（r119）——资金利用率 0% 的两条自锁环：L0 误武装与恢复环。

只读取证（2026-12-05）：`data/capital_utilization_state.json` 利用率 0.0%，根因不是
策略不下单，而是两条把引擎自己钉死的环：

1. **22:33:26 L0 误武装**：跟单 ETH 空单 9,455 USDT（clOrdId 空串、15 张量级）被交易所
   按 instId 聚合，`position_manager` 把整本署名 `ema_trend`（22:01 引擎确有 0.007 币
   空单、22:36:55 才平）。#229 归属门禁的旧 AND 口径（protected AND 非引擎署名）因此
   不成立 ⇒ 整本算自有 ⇒ concentration 100% emergency ⇒ `enable_kill_switch`。
   修复：豁免表内 symbol 一律判外部（与 `foreign_upl` 的 OR 同尺，r117d）。

2. **trading_recovery 自噬**：`risk_status.current_drawdown` 用 `effective_peak`
   883.48 遗留分母 = 10.73%（引擎口径实为 1.87%），`_verify_recovery` 的 6% 门永不过；
   `_last_recovery_time` 旧代码只在 RECOVERED 分支写 ⇒ 冷却永不生效 ⇒ 今日 197 次
   recovery、68 次 50% 市价减仓、每 60s 一拍。修复：①回撤优先读引擎归属快照；
   ②进入 RECOVERING 即写冷却（无论验证结果）。

   r175（T1.1）修正分母方向：r119 当时 `effective_peak` 是未重置的遗留值（883.48），
   `engine_peak` 才新鲜；r175 起 `effective_peak` 在 boot 按 tier2 重置、外部净流会
   自动重锚，`engine_peak_equity` 反而会残留旧规模（12-14 现场 55.31 vs 权益 30.61）。
   恢复服务的分母必须与引擎处置同口径（effective_peak），否则会拿假回撤真下单。
   下方测试保留原意图（不得用 10.73% 遗留值触发恢复），断言随口径更新。
"""
import json
import pytest
from types import SimpleNamespace

from core import risk_exposure_ownership as owner
from kernel import manual_override_scope as mos
from services.trading_recovery import RecoveryStatus, TradingRecoveryService

ETH = "ETH-USDT-SWAP"
SOL = "SOL-USDT-SWAP"


@pytest.fixture(autouse=True)
def _clean_override_scope():
    """进程级豁免表与限频表进出清零（同 test_r51 的既有约定）。"""
    mos.set_protected_symbols(set())
    owner._notice_ts.clear()
    yield
    mos.set_protected_symbols(set())
    owner._notice_ts.clear()


def _pos(symbol, notional_usd, *, strategy_name="", side_value="short"):
    return SimpleNamespace(
        symbol=symbol,
        side=SimpleNamespace(value=side_value),
        quantity=15.0,
        mark_price=0.0,
        leverage=10.0,
        margin=notional_usd / 10.0,
        notional_usd=notional_usd,
        strategy_name=strategy_name,
    )


def _split(book):
    return owner.classify_exposure_ownership(
        book, notional_of=lambda p: p.notional_usd, protected=mos.protected_symbols())


# ═══════════════ 22:33 重放：聚合名义不得因台账署名而整本算自有 ═══════════════

def test_2233_replay_aggregated_short_on_registered_symbol_is_foreign():
    """跟单 9,455.49 名义 + 台账 ema_trend 记录：豁免内一律外部 ⇒ 不得武装 L0。"""
    mos.set_protected_symbols({ETH})
    own = _split([_pos(ETH, 9455.49, strategy_name="ema_trend")])

    allow, detail = own.allow_emergency_stop_arm()

    assert allow is False, "22:33 的 L0 就是把整本跟单名义署名成 ema_trend 触发的"
    assert "9455.49" in detail, "取证说明必须带绝对数才可证伪"
    assert own.foreign_notional == pytest.approx(9455.49)
    assert own.own_notional == 0.0


def test_unregistered_position_without_engine_evidence_is_foreign():
    """未登记 + 空署名：收编的孤儿行与引擎仓结构上不可区分 ⇒ 判外部（r117d 与 foreign_upl 同尺）。

    反方向（未登记 + 真实策略署名 → 自有）由 test_r51 的
    `test_unregistered_engine_book_arms_exactly_as_before` 钉住。
    """
    own = _split([_pos(SOL, 400.0, strategy_name="")])

    assert own.own_notional == 0.0
    assert own.allow_emergency_stop_arm()[0] is False


def test_manual_override_ledger_rows_are_never_engine_evidence():
    """白名单保护仓的台账条目（strategy=manual_override）与空署名同义：一律外部。"""
    own = _split([_pos(SOL, 300.0, strategy_name="manual_override")])

    assert own.own_notional == 0.0
    assert own.foreign_notional == pytest.approx(300.0)


def test_unregistered_real_strategy_still_counts_as_engine():
    """未登记品种 + 真实策略署名仍按自有（fail-open 到保护侧）：不得顺手扩大豁免面。"""
    own = _split([_pos(ETH, 200.0, strategy_name="grid")])

    assert own.own_notional == pytest.approx(200.0)
    assert own.allow_emergency_stop_arm()[0] is True, "自有簿饱和时该武装的仍然要武装"


# ═══════════════ 恢复环：回撤口径与冷却 ═══════════════

def _write_risk_status(tmp_path, payload):
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "risk_status.json").write_text(json.dumps(payload), encoding="utf-8")


async def test_drawdown_reads_engine_caliber_when_snapshot_is_available(tmp_path, monkeypatch):
    """遗留的 10.73% 不得进入恢复判据（r119 意图不变，r175 换分母）。

    r175 现场：`current_drawdown` 与 `effective_peak` 已是 boot 重置后的引擎口径，
    `engine_peak_equity` 才是旧规模残留。恢复服务应按 effective_peak 重算：
    引擎权益 ≈ 峰值 ⇒ 回撤 0，必须过 6% 验证门。
    """
    monkeypatch.chdir(tmp_path)
    _write_risk_status(tmp_path, {
        "current_drawdown": 0.1073022146,
        "effective_peak": 774.934708,
        "external_pnl_exclusion": {
            "enabled": True,
            "engine_peak_equity": 789.673124,
            "engine_equity": 774.934708,
        },
    })
    service = TradingRecoveryService({"trading": {"max_drawdown": 0.12}})

    drawdown = await service._get_current_drawdown()

    assert drawdown == pytest.approx(0.0), \
        "effective_peak 已重置为引擎口径，不得再用遗留 current_drawdown/engine_peak 造回撤"
    assert drawdown < service._recovery_drawdown_threshold


async def test_drawdown_falls_back_when_exclusion_is_disabled(tmp_path, monkeypatch):
    """隔离关闭 ⇒ 与改前逐字一致：读原始 current_drawdown，不凭空造新口径。"""
    monkeypatch.chdir(tmp_path)
    _write_risk_status(tmp_path, {
        "current_drawdown": 0.1073,
        "external_pnl_exclusion": {
            "enabled": False,
            "engine_peak_equity": 789.673124,
            "engine_equity": 500.0,
        },
    })
    service = TradingRecoveryService({"trading": {"max_drawdown": 0.12}})

    assert await service._get_current_drawdown() == pytest.approx(0.1073)


async def test_drawdown_never_negative_when_engine_equity_is_above_peak(tmp_path, monkeypatch):
    """engine 权益高于峰值（新资金注入后）⇒ 回撤 0，不得给出负值把阈值比较带偏。"""
    monkeypatch.chdir(tmp_path)
    _write_risk_status(tmp_path, {
        "current_drawdown": 0.5,
        "effective_peak": 700.0,
        "external_pnl_exclusion": {
            "enabled": True,
            "engine_peak_equity": 700.0,
            "engine_equity": 774.934708,
        },
    })
    service = TradingRecoveryService({"trading": {"max_drawdown": 0.12}})

    assert await service._get_current_drawdown() == 0.0


async def test_recovery_cooldown_is_written_even_when_verification_never_passes(monkeypatch):
    """#506 现场：6% 验证门永不过 ⇒ 旧代码从不写冷却 ⇒ 每 60s 全批执行。

    冷却必须写在「进入 RECOVERING」时（动作已发生，账要记），而不是验证成功时。
    """
    service = TradingRecoveryService({"trading": {"max_drawdown": 0.12}})
    handled = []

    async def fake_handle(problem):
        handled.append(problem["type"])

    async def fake_execute():
        pass

    async def fake_verify():
        service._status = RecoveryStatus.FAILED  # 永不过（10.73% >= 6% 的线上实况）

    monkeypatch.setattr(service, "_handle_problem", fake_handle)
    monkeypatch.setattr(service, "_execute_recovery_actions", fake_execute)
    monkeypatch.setattr(service, "_verify_recovery", fake_verify)

    problems = [{"type": "no_trade_activity", "value": 30}]
    await service._trigger_recovery(problems)
    await service._trigger_recovery(problems)

    assert handled == ["no_trade_activity"], "冷却窗内第二拍不得重新执行恢复动作"
    assert service._last_recovery_time is not None, "验证失败也必须留下冷却时间戳"
