"""OKX 跟单只读客户端单测（不触网，注入假 OKXClient）。"""

import pytest

from core.okx_copy_client import OkxCopyClient

LEADERS = "/api/v5/copytrading/public-lead-traders"
CURRENT_SUBPOS = "/api/v5/copytrading/public-current-subpositions"
HISTORY = "/api/v5/copytrading/public-subpositions-history"
WEEKLY = "/api/v5/copytrading/public-weekly-pnl"
MY_LEADS = "/api/v5/copytrading/current-lead-traders"
MY_SUBPOS = "/api/v5/copytrading/current-subpositions"


class _FakeOkx:
    def __init__(self, responses):
        self._responses = responses
        self.calls = []

    def _make_request(self, method, path):
        self.calls.append((method, path))
        base = path.split("?", 1)[0]
        value = self._responses.get(base, {"code": "0", "data": []})
        if isinstance(value, Exception):
            raise value
        return value


def _cfg(tmp_path, ttl=120):
    return {"okx_copy": {"enabled": True, "cache_ttl_sec": ttl,
                         "cache_dir": str(tmp_path / "copy_cache"),
                         "history_limit": 50}}


def test_leaders_normalized_and_cached(tmp_path):
    fake = _FakeOkx({
        LEADERS: {"code": "0", "data": [{"ranks": [{
            "nickName": "Alice", "pnl": "1234.5", "pnlRatio": "0.5",
            "pnlRatios": [{"beginTs": "2", "pnlRatio": "1.0"},
                          {"beginTs": "1", "pnlRatio": "0.2"}],
            "aum": "9999", "copyTraderNum": "12", "accCopyTraderNum": "30",
            "maxCopyTraderNum": "300", "leadDays": "47", "copyState": "0",
            "tradFiTrader": True, "traderInsts": ["BTC-USDT-SWAP"],
            "portLink": "https://img/1.png",
        }]}]},
    })
    client = OkxCopyClient(_cfg(tmp_path), okx_client=fake)

    first = client.get_leaders(limit=10)
    assert first["ok"] and first["source"] == "live"
    leader = first["leaders"][0]
    assert leader["nickname"] == "Alice"
    assert leader["pnl_ratio_pct"] == 50.0
    assert leader["peak_pnl_ratio_pct"] == 100.0
    assert leader["drawdown_from_peak_pct"] == 25.0
    assert leader["copy_trader_count"] == 12
    assert leader["trader_insts"] == ["BTC-USDT-SWAP"]

    second = client.get_leaders(limit=10)
    assert second["source"] == "cache"
    assert len(fake.calls) == 1  # 第二次命中缓存，不再请求


def test_leader_aggregates_metrics_and_flags(tmp_path):
    fake = _FakeOkx({
        CURRENT_SUBPOS: {"code": "0", "data": [{
            "instId": "BTC-USDT-SWAP", "instType": "SWAP", "posSide": "long",
            "subPos": "5", "margin": "100", "openAvgPx": "60000",
            "markPx": "61000", "upl": "2.5", "uplRatio": "0.025",
            "lever": "20", "mgnMode": "cross", "openTime": "1",
            "subPosId": "p1",
        }]},
        HISTORY: {"code": "0", "data": [
            {"instId": "BTC-USDT-SWAP", "posSide": "long", "pnl": "10",
             "pnlRatio": "0.2", "margin": "50", "lever": "10"},
            {"instId": "ETH-USDT-SWAP", "posSide": "short", "pnl": "-5",
             "pnlRatio": "-0.1", "margin": "50", "lever": "10"},
        ]},
        WEEKLY: {"code": "0", "data": [
            {"beginTs": "3000", "pnlRatio": "0.2"},
            {"beginTs": "2000", "pnlRatio": "-0.5"},
            {"beginTs": "1000", "pnlRatio": "0.1"},
        ]},
    })
    client = OkxCopyClient(_cfg(tmp_path), okx_client=fake)

    result = client.get_leader("886933533615552724")
    assert result["ok"] and result["unique_code"] == "886933533615552724"

    summary = result["position_summary"]
    assert summary["count"] == 1 and summary["long_count"] == 1
    assert summary["total_margin_usdt"] == 100.0
    assert summary["max_leverage"] == 20.0

    hist = result["history_metrics"]
    assert hist["closed_trades"] == 2
    assert hist["win_rate_pct"] == 50.0

    weekly = result["weekly_metrics"]
    # 时间升序：+10% -> -50% -> +20% = 0.66，峰值 1.1，回撤 50%
    assert weekly["weeks"] == 3
    assert weekly["total_return_pct"] == -34.0
    assert weekly["max_drawdown_pct"] == 50.0

    flags = result["risk_flags"]
    assert "weekly_sample_below_4_weeks" in flags
    assert "max_drawdown_over_30pct" in flags
    assert "closed_trades_below_20" in flags
    assert "leverage_at_least_20x" in flags


def test_my_follows_and_positions(tmp_path):
    fake = _FakeOkx({
        MY_LEADS: {"code": "0", "data": [{
            "uniqueCode": "886933533615552724", "nickName": "想挣300W",
            "leadMode": "public", "copyTotalAmt": "0", "copyTotalPnl": "-0.62",
            "todayPnl": "-2.06", "upl": "-3.49", "margin": "0",
            "profitSharingRatio": "0.08", "beginCopyTime": "1796036890068",
        }]},
        MY_SUBPOS: {"code": "0", "data": []},
    })
    client = OkxCopyClient(_cfg(tmp_path), okx_client=fake)

    result = client.get_my()
    assert result["ok"] and result["source"] == "live"
    assert result["follows"][0]["nickname"] == "想挣300W"
    assert result["follows"][0]["copy_total_amt"] == 0.0
    assert result["position_summary"]["count"] == 0


def test_failure_falls_back_to_stale_cache(tmp_path):
    fake = _FakeOkx({
        MY_LEADS: {"code": "0", "data": [{"uniqueCode": "1", "nickName": "A"}]},
        MY_SUBPOS: {"code": "0", "data": []},
    })
    client = OkxCopyClient(_cfg(tmp_path, ttl=0), okx_client=fake)
    assert client.get_my()["source"] == "live"

    fake._responses[MY_LEADS] = RuntimeError("network down")
    stale = client.get_my()
    assert stale["ok"] is True
    assert stale["source"] == "stale_cache"
    assert "network down" in stale["warning"]
    assert stale["follows"][0]["nickname"] == "A"


def test_failure_without_cache_returns_ok_false(tmp_path):
    fake = _FakeOkx({MY_LEADS: RuntimeError("boom")})
    client = OkxCopyClient(_cfg(tmp_path), okx_client=fake)
    result = client.get_my()
    assert result["ok"] is False
    assert "boom" in result["error"]


def test_winner_only_closure_bias_and_directional_flags(tmp_path):
    """已平仓全胜 + 未平仓整体浮亏 ⇒ 展示偏差标记（自动跟单的核心风险信号）。"""
    positions = [{
        "instId": f"ALT{i}-USDT-SWAP", "instType": "SWAP", "posSide": "long",
        "subPos": "1", "margin": "10", "openAvgPx": "1", "markPx": "1",
        "upl": "-2", "uplRatio": "-0.2", "lever": "20", "mgnMode": "cross",
        "openTime": "1", "subPosId": f"s{i}",
    } for i in range(10)]
    history = [{"instId": "ALT-USDT-SWAP", "posSide": "long", "pnl": "1",
                "pnlRatio": "0.1", "margin": "10", "lever": "20"}
               for _ in range(20)]
    fake = _FakeOkx({
        CURRENT_SUBPOS: {"code": "0", "data": positions},
        HISTORY: {"code": "0", "data": history},
        WEEKLY: {"code": "0", "data": [{"beginTs": "1", "pnlRatio": "0.05"}]},
    })
    client = OkxCopyClient(_cfg(tmp_path), okx_client=fake)
    result = client.get_leader("886933533615552724")

    summary = result["position_summary"]
    assert summary["total_margin_usdt"] == 100.0
    assert summary["total_upl"] == -20.0
    assert summary["upl_to_margin_pct"] == -20.0
    assert summary["gross_notional_usdt"] == 2000.0

    flags = result["risk_flags"]
    assert "open_book_loss_over_10pct_of_margin" in flags
    assert "winner_only_closure_bias" in flags
    assert "directional_concentration_long" in flags


def test_shared_get_call_is_rejected(tmp_path):
    client = OkxCopyClient(_cfg(tmp_path), okx_client=_FakeOkx({}))
    with pytest.raises(ValueError, match="read_only_violation"):
        client._request("/api/v5/copytrading/close-subposition")


def test_disabled_and_invalid_code(tmp_path):
    disabled = OkxCopyClient({"okx_copy": {"enabled": False}}, okx_client=_FakeOkx({}))
    assert disabled.get_leaders() == {"ok": False, "error": "disabled"}

    client = OkxCopyClient(_cfg(tmp_path), okx_client=_FakeOkx({}))
    assert client.get_leader("not-a-number")["error"] == "invalid_unique_code"
    # 字母+数字形态的 uniqueCode 实际存在（如 CEB867A1A00B6682），必须放行
    alnum = client.get_leader("CEB867A1A00B6682")
    assert alnum["ok"] is True and alnum["unique_code"] == "CEB867A1A00B6682"
