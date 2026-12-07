"""r125 现货交易对目录完善（红证先行）。

现状（12-07 探针 docs/ops/_r125_spot_probe_evidence.txt）：
  · SPOT 目录 1258 个，instCategory 实际出现 1/3/4，文档另有 5=Forex、6=Bonds → 现标签落到「其他」；
  · state 实际值只有 "live"（非合约线的 "online"）→ UI 直显英文、路由 state 过滤按 "online" 传必空；
  · 丢弃了 OKX 已返回的交易对要素：openType/contTdSwTime（开盘方式）、groupId（现货手续费组，
    11=Spot zero 零费率组 4 个对）、floatPxLmtPct/maxPxLmtPct（限价单偏离指数的价格带）、
    maxLmtAmt/maxMktSz/maxLmtSz（单笔上限）、expTime（8 个对已排下线日）、
    upcChg（68 个对有 minSz/tickSz/maxMktSz 变更预告）、tradeQuoteCcyList（588 个对可多报价币）。
验证：目录逐条补齐上述字段与中文口径，汇总给出「即将下架 / 变更预告 / 新上币 / 零费率」计数。
"""
import time

from core.okx_spot_client import OkxSpotClient

INSTRUMENTS = "/api/v5/public/instruments"

# 真实返回裁剪样本（字段名/取值来自 12-07 实盘探针）
_ROWS = [
    {"instId": "BTC-USDT", "instCategory": "1", "baseCcy": "BTC", "quoteCcy": "USDT",
     "state": "live", "minSz": "0.00001", "lotSz": "0.00000001", "tickSz": "0.1",
     "maxMktAmt": "1000000", "listTime": "1611907686000", "openType": "fix_price",
     "contTdSwTime": "", "expTime": "", "groupId": "12", "lever": "10",
     "maxPxLmtPct": "0.01", "initPxLmtPct": "", "floatPxLmtPct": "0.005",
     "maxLmtAmt": "20000000", "maxMktSz": "1000000", "maxLmtSz": "9999999999",
     "tradeQuoteCcyList": ["USDT"], "upcChg": [], "ruleType": "normal"},
    {"instId": "RVN-USDT", "instCategory": "1", "baseCcy": "RVN", "quoteCcy": "USDT",
     "state": "live", "minSz": "1", "lotSz": "1", "tickSz": "0.0001",
     "maxMktAmt": "1000000", "listTime": "1611907686000", "openType": "fix_price",
     "expTime": str(int(time.time() * 1000) + 5 * 86400000), "groupId": "12",
     "floatPxLmtPct": "0.02", "tradeQuoteCcyList": ["USDT", "USDC", "EUR"],
     "upcChg": [{"param": "minSz", "newValue": "10",
                 "effTime": str(int(time.time() * 1000) + 86400000)}]},
    {"instId": "XCSCO-USDC", "instCategory": "3", "baseCcy": "XCSCO", "quoteCcy": "USDC",
     "state": "live", "minSz": "0.01", "lotSz": "0.00001", "tickSz": "0.01",
     "maxMktAmt": "1000", "listTime": str(int(time.time() * 1000) - 3 * 86400000),
     "openType": "pre_quote", "contTdSwTime": str(int(time.time() * 1000) - 2 * 86400000),
     "groupId": "18", "lever": "", "maxPxLmtPct": "0.02", "initPxLmtPct": "0.02",
     "floatPxLmtPct": "0.01", "tradeQuoteCcyList": ["USDC"], "upcChg": []},
    {"instId": "USDC-USDT", "instCategory": "1", "baseCcy": "USDC", "quoteCcy": "USDT",
     "state": "live", "minSz": "1", "lotSz": "0.000001", "tickSz": "0.00001",
     "maxMktAmt": "1000000", "listTime": "1611907686000", "openType": "fix_price",
     "groupId": "11", "floatPxLmtPct": "0.005", "tradeQuoteCcyList": ["USDT"],
     "upcChg": []},
    {"instId": "EUR-USD", "instCategory": "5", "baseCcy": "EUR", "quoteCcy": "USD",
     "state": "delisting", "minSz": "1", "lotSz": "0.01", "tickSz": "0.00001",
     "maxMktAmt": "1000000", "listTime": "1611907686000", "openType": "call_auction",
     "groupId": "17", "floatPxLmtPct": "0.02", "tradeQuoteCcyList": ["USD"], "upcChg": []},
]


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


def _client(tmp_path):
    cfg = {"okx_spot": {"enabled": True, "cache_ttl_sec": 300, "quote_ttl_sec": 300,
                        "cache_dir": str(tmp_path / "spot")}}
    return OkxSpotClient(cfg, okx_client=_FakeOkx({INSTRUMENTS: {"code": "0", "data": _ROWS}}))


def _by_id(data):
    return {i["inst_id"]: i for i in data["instruments"]}


def test_catalog_keeps_trading_pair_rules(tmp_path):
    """交易对规格必须落到目录：开盘方式、价格带、单笔上限、手续费组。"""
    items = _by_id(_client(tmp_path).sync_instruments(refresh=True))
    btc = items["BTC-USDT"]
    assert btc["open_type"] == "fix_price"
    assert btc["open_type_label"] == "定价开盘"
    assert btc["float_px_lmt_pct"] == 0.005      # 连续交易期价格带（±0.5%）
    assert btc["max_px_lmt_pct"] == 0.01         # 价格限制硬上限
    assert btc["max_lmt_amt"] == 20000000.0
    assert btc["max_mkt_sz"] == 1000000.0
    assert btc["max_lmt_sz"] == 9999999999.0
    assert btc["fee_group"] == "12"
    assert btc["fee_group_label"] == "Spot group one"
    assert btc["trade_quote_ccys"] == ["USDT"]


def test_catalog_state_and_category_labels(tmp_path):
    """state=live（现货口径）与 instCategory=5/6 必须有中文口径，不得显示成"其他"。"""
    items = _by_id(_client(tmp_path).sync_instruments(refresh=True))
    assert items["BTC-USDT"]["state_label"] == "正常交易"
    assert items["EUR-USD"]["state_label"] == "下架中"
    assert items["EUR-USD"]["category_label"] == "外汇"
    assert items["XCSCO-USDC"]["category_label"] == "股票/ETF/指数"


def test_catalog_flags_delist_and_pending_change_and_new(tmp_path):
    """下架排期 / 参数变更预告 / 新上币必须成字段，供看板与后续门槛复用。"""
    items = _by_id(_client(tmp_path).sync_instruments(refresh=True))
    rvn = items["RVN-USDT"]
    assert rvn["is_delisting"] is True
    assert 4 < rvn["delist_in_days"] < 6
    assert rvn["pending_changes"] == [
        {"param": "minSz", "new_value": "10", "effective_at": rvn["pending_changes"][0]["effective_at"]}]
    assert rvn["has_pending_changes"] is True
    assert items["BTC-USDT"]["is_delisting"] is False
    assert items["BTC-USDT"]["pending_changes"] == []
    assert items["EUR-USD"]["is_delisting"] is True   # state=delisting 同样算下架中
    assert items["EUR-USD"]["delist_in_days"] is None  # 无 expTime 时不给剩余天数
    new = items["XCSCO-USDC"]
    assert new["is_new_listing"] is True
    assert 2 < new["listed_days"] < 4
    assert new["open_type_label"] == "提前挂单"
    assert new["cont_td_sw_at"]  # 连续交易切换时间已落地
    assert items["BTC-USDT"]["is_new_listing"] is False
    assert items["BTC-USDT"]["cont_td_sw_at"] == ""


def test_catalog_summary_counts(tmp_path):
    """汇总必须给出可核对的分层计数：类别 / 状态 / 手续费组 / 信号 / 报价币。"""
    data = _client(tmp_path).sync_instruments(refresh=True)
    assert data["count"] == 5
    assert data["counts"] == {"加密资产": 3, "股票/ETF/指数": 1, "外汇": 1}
    assert data["state_counts"] == {"正常交易": 4, "下架中": 1}
    assert data["delisting_count"] == 2
    assert data["pending_change_count"] == 1
    assert data["new_listing_count"] == 1
    assert data["zero_fee_count"] == 1          # groupId=11 Spot zero
    assert data["multi_quote_count"] == 1       # RVN-USDT 可多报价币
    assert [i["inst_id"] for i in data["delisting"]] == ["RVN-USDT", "EUR-USD"]
    assert [i["inst_id"] for i in data["pending_changes"]] == ["RVN-USDT"]
    assert data["fee_groups"]["11"] == "Spot zero（零费率）"
    assert data["fee_groups"]["18"] == "组 18（文档未列）"


def test_catalog_lists_newest_pair_by_list_time(tmp_path):
    """新上币排序按 listTime 倒序，供「刚上线」观察位使用。"""
    data = _client(tmp_path).sync_instruments(refresh=True)
    assert data["newest"][:2] == ["XCSCO-USDC", "BTC-USDT"]
