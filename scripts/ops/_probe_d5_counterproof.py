"""D5 反证（一次性核查，不提交）：把豁免表打成空集，必须复刻修复前的越界行为。

这等价于「在旧代码上跑同一份测试」：若两条 改前必红 断言在空豁免表下变红，说明测试真的
对归属判据敏感，而不是被别的接线细节碰巧带绿。
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import risk._adaptive_health_monitor as hm
from risk._adaptive_orphan_positions import AdaptiveOrphanPositionMixin

MANUAL = "XRP-USDT-SWAP"


class Pos:
    symbol = MANUAL
    side = "long"
    quantity = 1.54
    avg_cost = 0.95
    leverage = 5
    margin = 29.6


class Client:
    def get_positions(self):
        return [Pos()]

    def _parse_position(self, data):
        return data

    def contracts_to_coins(self, symbol, qty):
        return 154.0


class Storage:
    def __init__(self):
        self.saved = []
        self.updates = []

    def get_trade_records_by_status(self, status, limit=100):
        return [] if status == "open" else []

    def save_trade_record(self, record):
        self.saved.append(record)
        return True

    def update_trade_record(self, record_id, updates):
        self.updates.append((record_id, updates))
        return True


class Host(AdaptiveOrphanPositionMixin, hm.AdaptiveHealthMonitorMixin):
    def __init__(self):
        self.okx_client = Client()
        self.sqlite_storage = Storage()
        self.config = {"execution": {"orphan_stop_loss_enabled": True}}
        self.stop_calls = []

    async def _place_orphan_stop_loss(self, pos, position_token="", position_created_at=None):
        self.stop_calls.append(pos.symbol)


def run_once():
    host = Host()
    asyncio.run(host._check_position_consistency())
    return host


hm.protected_symbols = lambda: set()
pre = run_once()
hm.protected_symbols = lambda: {MANUAL}
post = run_once()

print(f"empty-protection (pre-fix replica): saved_rows={len(pre.sqlite_storage.saved)} "
      f"stop_calls={pre.stop_calls}")
print(f"registered-manual (fixed)         : saved_rows={len(post.sqlite_storage.saved)} "
      f"stop_calls={post.stop_calls}")

ok = (len(pre.sqlite_storage.saved) == 1 and pre.sqlite_storage.saved[0]["strategy_name"] == "sync"
      and pre.stop_calls == [MANUAL] and post.sqlite_storage.saved == [] and post.stop_calls == [])
print("COUNTER-PROOF", "OK" if ok else "FAILED")
sys.exit(0 if ok else 1)
