"""r218：TP/SL 条件单真实fill走TradeJournal权威同步，成功后legacy不得再覆写records。"""
import pytest
from unittest.mock import MagicMock
from core.conditional_order_manager import ConditionalOrderManager


def _mgr(journal):
    m = ConditionalOrderManager.__new__(ConditionalOrderManager)
    m._trade_journal = journal
    m._writeback_algo_fill_to_trade_record = MagicMock(return_value=True)
    return m


@pytest.mark.asyncio
async def test_r218_authoritative_algo_sync_skips_legacy_overwrite():
    class J:
        async def record_fill(self, fd):
            self.fd = fd
            fd["authoritative_record_synced"] = True
    j = J()
    m = _mgr(j)
    fd = {"authoritative_fill": True, "price": 0.10143, "fees": 0.0010143}
    await m._journal_and_writeback_algo_fill(fd, "ARB-USDT-SWAP", "trend", 0.10143, 20.0, 0.0010143, 0.0112, "take_profit", "4208908299091554305")
    assert j.fd is fd and fd["authoritative_fill"] is True
    m._writeback_algo_fill_to_trade_record.assert_not_called()


@pytest.mark.asyncio
async def test_r218_unsynced_or_failed_journal_keeps_legacy_fallback():
    class J:
        async def record_fill(self, fd):
            pass
    m = _mgr(J())
    await m._journal_and_writeback_algo_fill({"authoritative_fill": True}, "ARB-USDT-SWAP", "trend", 0.10143, 20.0, 0.0010143, 0.0112, "take_profit", "id")
    m._writeback_algo_fill_to_trade_record.assert_called_once()

    class Bad:
        async def record_fill(self, fd):
            raise RuntimeError("db down")
    m2 = _mgr(Bad())
    await m2._journal_and_writeback_algo_fill({"authoritative_fill": True}, "ARB-USDT-SWAP", "trend", 0.10143, 20.0, 0.0010143, 0.0112, "take_profit", "id")
    m2._writeback_algo_fill_to_trade_record.assert_called_once()


def test_r218_algo_fill_data_marks_authoritative_source_contract():
    import inspect
    src = inspect.getsource(ConditionalOrderManager._persist_algo_fill)
    assert '"authoritative_fill": True' in src
    assert '"is_close": True' in src
