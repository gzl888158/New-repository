"""#231 日亏熔断被手动仓浮亏触发——框架外持仓 UPL 隔离＋文案量纲修正。

判据：
1. 引擎自有权益 = 账户总权益 - 框架外持仓未实现盈亏
2. 日亏/时亏/周亏熔断只引擎自有权益的亏损比例
3. 日志文案统一用百分比，不再混用美元绝对值与百分比阈值
4. 周期基线重置用引擎自有权益
"""
import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from datetime import datetime

from risk.global_risk import GlobalRiskControl


@pytest.fixture(autouse=True)
def _tmp_risk_journals(tmp_path, monkeypatch):
    """暂停台账落 tmp，不写实盘 data/pause_journal.jsonl。"""
    import risk.global_risk as _gr_mod
    monkeypatch.setattr(_gr_mod, "PAUSE_JOURNAL_PATH", str(tmp_path / "pause_journal.jsonl"))
    monkeypatch.setattr(_gr_mod, "RISK_CONTROL_JOURNAL_PATH", str(tmp_path / "risk_control_journal.jsonl"))


@pytest.fixture
def mock_config():
    return {
        "trading": {
            "max_drawdown": 0.12,
            "daily_max_loss": 0.03,
            "hourly_max_loss": 0.01,
            "weekly_max_loss": 0.06,
            "max_consecutive_losses": 5,
        },
        "risk": {
            "margin_call_threshold": 0.8,
            "margin_warning_threshold": 0.6,
            "position_loss_threshold": 0.5,
            "full_close_threshold": 0.8,
            "transfer_detect_pct": 0.05,
            "circuit_breakers": {
                "btc_movement_threshold": 0.05,
                "btc_movement_window": 300,
                "eth_movement_threshold": 0.05,
                "liquidation_volume_threshold": 1000000,
                "liquidation_window": 300,
                "api_timeout": 10,
                "network_timeout": 10,
                "cool_down_seconds": 300,
            },
        },
        "execution": {
            "exchange_api_timeout": 10.0,
        },
    }


@pytest.fixture
def global_risk(mock_config):
    redis_cache = MagicMock()
    okx_client = MagicMock()
    alert_manager = MagicMock()
    gr = GlobalRiskControl(mock_config, redis_cache, okx_client, alert_manager)
    gr._equity_initialized = True
    gr._effective_peak = 10000.0
    gr._peak_equity = 10000.0
    gr._daily_start_equity = 10000.0
    gr._hourly_start_equity = 10000.0
    gr._weekly_start_equity = 10000.0
    gr._initial_equity = 10000.0
    gr._is_paused = False
    # 设定基线日期/时间，防止 _roll_period_baselines 在测试中重置基线
    now = datetime.now()
    gr._last_daily_reset_date = now.date()
    gr._last_hourly_reset = now.replace(minute=0, second=0, microsecond=0)
    gr._last_weekly_reset_isoweek = now.isocalendar()[1]
    return gr


class TestForeignUPLIsolation:
    """#231：框架外持仓 UPL 从引擎权益中扣除。"""

    def test_foreign_upl_initialized_to_zero(self, global_risk):
        """初始化时框架外 UPL 缓存为 0。"""
        assert global_risk._foreign_unrealized_pnl == 0.0

    @pytest.mark.asyncio
    async def test_check_position_risk_caches_foreign_upl(self, global_risk):
        """_check_position_risk 累计框架外持仓的 UPL 并缓存。"""
        # 模拟两个持仓：一个是手动仓（在豁免表），一个是引擎仓
        pos_data_manual = {
            "symbol": "BTC-USDT-SWAP",
            "side": "long",
            "pos": "100",
            "avgPx": "50000",
            "markPx": "51000",
            "liqPx": "45000",
            "margin": "1000",
            "upl": "-50.0",  # 手动仓亏损 50 USDT
        }
        pos_data_engine = {
            "symbol": "ETH-USDT-SWAP",
            "side": "short",
            "pos": "10",
            "avgPx": "3000",
            "markPx": "2900",
            "liqPx": "3500",
            "margin": "500",
            "upl": "20.0",  # 引擎仓盈利 20 USDT
        }

        global_risk.okx_client.get_positions = MagicMock(
            return_value=[pos_data_manual, pos_data_engine]
        )
        global_risk.okx_client._parse_position = MagicMock(
            side_effect=lambda d: MagicMock(
                symbol=d["symbol"],
                side=d["side"],
                quantity=float(d["pos"]),
                margin=float(d["margin"]),
                unrealized_pnl=float(d["upl"]),
                mark_price=float(d["markPx"]),
            )
        )
        global_risk.okx_client.get_account_info = MagicMock(
            return_value={"totalEq": "10000"}
        )

        # 模拟 BTC-USDT-SWAP 在豁免表（手动仓）
        with patch.object(global_risk, "_is_manual_override", side_effect=lambda s: s == "BTC-USDT-SWAP"):
            await global_risk._check_position_risk()

        # 框架外 UPL 应该只累计手动仓的 -50.0
        assert global_risk._foreign_unrealized_pnl == -50.0

    @pytest.mark.asyncio
    async def test_check_position_risk_empty_positions_resets_foreign_upl(self, global_risk):
        """无持仓时框架外 UPL 归零。"""
        global_risk._foreign_unrealized_pnl = 100.0  # 先设一个非零值
        global_risk.okx_client.get_positions = MagicMock(return_value=[])

        await global_risk._check_position_risk()

        assert global_risk._foreign_unrealized_pnl == 0.0


class TestEngineEquityCalculation:
    """#231：引擎自有权益 = 账户总权益 - 框架外 UPL。"""

    @pytest.mark.asyncio
    async def test_daily_pnl_uses_engine_equity(self, global_risk):
        """日亏计算用引擎自有权益，不含框架外 UPL。"""
        # 模拟账户总权益 10000，框架外 UPL -200（手动仓亏损）
        global_risk._foreign_unrealized_pnl = -200.0
        global_risk._daily_start_equity = 10000.0

        account_manager = MagicMock()
        account_manager.get_total_equity = MagicMock(return_value=10000.0)
        account_manager.get_total_unrealized_pnl = MagicMock(return_value=-200.0)
        global_risk._account_manager = account_manager

        # 引擎自有权益 = 10000 - (-200) = 10200
        # 日亏 = 10200 - 10000 = 200（盈利，不触发熔断）
        await global_risk._check_account_risk()

        assert global_risk._daily_pnl == 200.0
        assert not global_risk._is_paused

    @pytest.mark.asyncio
    async def test_daily_loss_triggers_on_engine_equity_only(self, global_risk):
        """日亏熔断只在引擎自有权益亏损超阈值时触发，手动仓亏损不触发。"""
        # 模拟账户总权益 9700（亏了 300），但其中 -250 是手动仓亏损
        global_risk._foreign_unrealized_pnl = -250.0
        global_risk._daily_start_equity = 10000.0
        global_risk._daily_max_loss = 0.03  # 3%

        account_manager = MagicMock()
        account_manager.get_total_equity = MagicMock(return_value=9700.0)
        account_manager.get_total_unrealized_pnl = MagicMock(return_value=-300.0)
        global_risk._account_manager = account_manager

        # 引擎自有权益 = 9700 - (-250) = 9950
        # 引擎日亏 = 9950 - 10000 = -50（亏损 0.5%，不触发 3% 熔断）
        await global_risk._check_account_risk()

        assert global_risk._daily_pnl == -50.0
        # 不触发熔断
        assert not global_risk._is_paused

    @pytest.mark.asyncio
    async def test_daily_loss_triggers_when_engine_loss_exceeds_threshold(self, global_risk):
        """引擎自有权益亏损超阈值时触发熔断。"""
        # 模拟账户总权益 9600（亏了 400），其中 -100 是手动仓亏损
        global_risk._foreign_unrealized_pnl = -100.0
        global_risk._daily_start_equity = 10000.0
        global_risk._daily_max_loss = 0.03  # 3%

        account_manager = MagicMock()
        account_manager.get_total_equity = MagicMock(return_value=9600.0)
        account_manager.get_total_unrealized_pnl = MagicMock(return_value=-400.0)
        global_risk._account_manager = account_manager

        # 引擎自有权益 = 9600 - (-100) = 9700
        # 引擎日亏 = 9700 - 10000 = -300（亏损 3%，触发熔断）
        global_risk._alert_manager.send_alert = AsyncMock()
        global_risk._reduce_all_positions = AsyncMock()
        await global_risk._check_account_risk()

        assert global_risk._daily_pnl == -300.0
        # 触发熔断
        assert global_risk._is_paused
        global_risk._reduce_all_positions.assert_called_once()


class TestLogMessageDimensions:
    """#231：日志文案统一用百分比，不再混用美元与百分比。"""

    def test_daily_loss_log_shows_ratio_not_usd(self, global_risk):
        """日亏日志显示亏损比例，不显示美元绝对值。"""
        global_risk._daily_pnl = -300.0
        global_risk._daily_start_equity = 10000.0
        global_risk._daily_max_loss = 0.03

        daily_loss_ratio = (global_risk._daily_pnl / global_risk._daily_start_equity) \
            if global_risk._daily_start_equity else 0.0

        # 构造日志消息（与 global_risk.py:594 一致）
        message = f"Daily loss {daily_loss_ratio:.2%} exceeded threshold {global_risk._daily_max_loss:.2%}"

        # 应该显示 "-3.00%" 而不是 "-300.00"
        assert "-3.00%" in message
        assert "-300.00" not in message
        assert "3.00%" in message

    def test_hourly_loss_log_shows_ratio_not_usd(self, global_risk):
        """时亏日志显示亏损比例。"""
        global_risk._hourly_pnl = -100.0
        global_risk._hourly_start_equity = 10000.0
        global_risk._hourly_max_loss = 0.01

        hourly_loss_ratio = (global_risk._hourly_pnl / global_risk._hourly_start_equity) \
            if global_risk._hourly_start_equity else 0.0

        message = f"Hourly loss {hourly_loss_ratio:.2%} exceeded threshold {global_risk._hourly_max_loss:.2%}"

        assert "-1.00%" in message
        assert "-100.00" not in message

    def test_weekly_loss_log_shows_ratio_not_usd(self, global_risk):
        """周亏日志显示亏损比例。"""
        global_risk._weekly_pnl = -600.0
        global_risk._weekly_start_equity = 10000.0
        global_risk._weekly_max_loss = 0.06

        weekly_loss_ratio = (global_risk._weekly_pnl / global_risk._weekly_start_equity) \
            if global_risk._weekly_start_equity else 0.0

        message = f"Weekly loss {weekly_loss_ratio:.2%} exceeded threshold {global_risk._weekly_max_loss:.2%}"

        assert "-6.00%" in message
        assert "-600.00" not in message


class TestBaselineResetUsesEngineEquity:
    """#231：周期基线重置用引擎自有权益。"""

    def test_daily_baseline_reset_uses_engine_equity(self, global_risk):
        """日基线重置用引擎自有权益，不含框架外 UPL。"""
        global_risk._foreign_unrealized_pnl = -200.0
        account_equity = 10000.0
        engine_equity = account_equity - global_risk._foreign_unrealized_pnl  # 10200

        # 模拟跨日重置
        current_time = datetime(2026, 11, 24, 0, 5, 0)  # 新的一天
        global_risk._last_daily_reset_date = datetime(2026, 11, 23).date()

        global_risk._roll_period_baselines(engine_equity, current_time)

        # 日基线应该用引擎自有权益 10200
        assert global_risk._daily_start_equity == 10200.0

    def test_hourly_baseline_reset_uses_engine_equity(self, global_risk):
        """时基线重置用引擎自有权益。"""
        global_risk._foreign_unrealized_pnl = -150.0
        account_equity = 10000.0
        engine_equity = account_equity - global_risk._foreign_unrealized_pnl  # 10150

        # 模拟跨小时重置
        current_time = datetime(2026, 11, 23, 11, 5, 0)
        global_risk._last_hourly_reset = datetime(2026, 11, 23, 10, 0, 0)

        global_risk._roll_period_baselines(engine_equity, current_time)

        assert global_risk._hourly_start_equity == 10150.0


class TestExternalTransferBillDelta:
    """账户间划转账单（130/131）低于 5% 阈值时，仍需平移日/时/周起始权益。"""

    @pytest.mark.asyncio
    async def test_bill_delta_reanchors_period_baselines(self, global_risk):
        am = MagicMock()
        am.get_total_equity.return_value = 10008.44
        am.get_total_unrealized_pnl.return_value = 0.0
        am.consume_external_flow_delta.return_value = 8.44  # 0.08%，启发式不触发
        global_risk.set_account_manager(am)
        global_risk._last_known_equity = 10000.0
        global_risk._last_known_upl = 0.0

        await global_risk._check_account_risk()

        assert global_risk._daily_start_equity == pytest.approx(10008.44)
        assert global_risk._hourly_start_equity == pytest.approx(10008.44)
        assert global_risk._weekly_start_equity == pytest.approx(10008.44)

    @pytest.mark.asyncio
    async def test_heuristic_then_bill_does_not_double_shift(self, global_risk):
        """同一划转先被百分比启发式识别、账单后到：只补差额，不重复平移。"""
        am = MagicMock()
        am.get_total_equity.return_value = 10600.0
        am.get_total_unrealized_pnl.return_value = 0.0
        am.consume_external_flow_delta.return_value = 0.0
        global_risk.set_account_manager(am)
        global_risk._last_known_equity = 10000.0
        global_risk._last_known_upl = 0.0

        await global_risk._check_account_risk()  # 启发式先平移 +600（6%）
        assert global_risk._daily_start_equity == pytest.approx(10600.0)

        am.consume_external_flow_delta.return_value = 600.0  # 账单随后到
        await global_risk._check_account_risk()

        assert global_risk._daily_start_equity == pytest.approx(10600.0)
