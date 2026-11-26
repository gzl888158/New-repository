"""#411 签字件：指纹掩盖只可混淆，不得放大已过风控的数量。

实盘因果（2026-11-26 12:08）：
  12:08:05 IntelligentAgent REDUCED ETH-USDT 0.0038 -> 0.0015（高风险时段降至 40%）
  12:08:07 FingerprintMasker: ETH-USDT qty 0.001505->0.010000
  12:08:15 place_order request sz=0.01 → 12:08:19 成交 17.02（放大 6.64×）
机制：ETH-USDT（现货）不在 SYMBOL_PRECISION（表内全是 -SWAP 合约步长），落
DEFAULT_PRECISION{step=0.01, min_qty=0.01}：round(0.001505/0.01)*0.01=0 →
max(min_qty, 0)=0.01。掩盖层在全部风控之后，放大即绕过上游额度（策略帽/智能体缩减）。

修复语义：任何路径返回的数量都 ≤ 传入数量；对齐会把数量压到最小量以下时退回原量，
绝不补到 min_qty（原量已过风控与交易所 lot 校验）。
"""
from kernel.order_fingerprint_masker import OrderFingerprintMasker

CFG = {
    "anti_targeting": {
        "order_fingerprint_masker": {
            "enabled": True,
            "mode": "standard",
            "quantity_jitter_enabled": True,
            "quantity_jitter_min_pct": 0.03,
            "quantity_jitter_max_pct": 0.08,
            "price_jitter_enabled": True,
            "split_enabled": True,
            "split_min_notional": 500.0,
            "split_min_parts": 3,
            "split_max_parts": 3,
            "type_rotation_enabled": False,
        }
    }
}


def _masker():
    return OrderFingerprintMasker(CFG)


def test_spot_qty_below_default_min_must_not_inflate():
    """实盘同参复现：现货对（无精度表条目）0.001505 不得被补到 0.01。"""
    m = _masker()
    for _ in range(200):
        out = m.mask_order(symbol="ETH-USDT", side="buy", order_type="limit",
                           price=1702.18, quantity=0.001505)
        assert len(out) == 1
        assert out[0].quantity <= 0.001505 + 1e-12, f"掩盖放大: {out[0].quantity}"
        assert out[0].quantity > 0


def test_jitter_never_exceeds_approved_quantity():
    """非拆分路径：无论随机抖动抽到正负，返回量都不得超过传入量。"""
    m = _masker()
    for qty in (0.0015, 0.005, 0.0123, 0.5):
        for _ in range(100):
            out = m.mask_order(symbol="BTC-USDT-SWAP", side="buy", order_type="limit",
                               price=100.0, quantity=qty)
            total = sum(o.quantity for o in out)
            assert total <= qty + 1e-9, f"{qty} -> {total}"


def test_split_total_never_exceeds_original():
    """拆分路径（名义 ≥500）总量也不得放大；现货步长 0.01 时旧实现三片必放大 50%。"""
    m = _masker()
    for _ in range(50):
        out = m.mask_order(symbol="SOL-USDT", side="buy", order_type="limit",
                           price=30000.0, quantity=0.02)
        total = sum(o.quantity for o in out)
        assert total <= 0.02 + 1e-9, f"拆分放大: {total}"
        assert all(o.quantity > 0 for o in out), "拆分不得产出零量/负量子单"


def test_disabled_masker_returns_original():
    m = OrderFingerprintMasker({"anti_targeting": {"order_fingerprint_masker": {"enabled": False}}})
    out = m.mask_order(symbol="ETH-USDT", side="buy", order_type="limit",
                       price=1700.0, quantity=0.0015)
    assert out[0].quantity == 0.0015