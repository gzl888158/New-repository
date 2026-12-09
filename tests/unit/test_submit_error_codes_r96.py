"""第 96 轮 #420：OKX 提交错误码按官方语义重分类＋价格带取证。

= 缺陷 =
`execution/order_executor/_executor.py` 的可重试表把三个**确定性业务拒绝**当成限频：

  "51000": RATE_LIMIT,  # 官方：Parameter {param0} error          —— 参数错，重投必同果
  "51001": RATE_LIMIT,  # 官方：Instrument ID ... doesn't exist    —— 标的都不存在
  "51006": RATE_LIMIT,  # 官方：Order price is not within the price limit
                        #        (max buy price: {p0}, min sell price: {p1})

而**真的**限频码 `50011`（"Rate limit reached…"）与 `50013`（HTTP 429，"Systems are busy.
Please try again later."）不在表里 ⇒ `_classify_error` 落到"3 位 5xx／超时词"之外的兜底，
返回 None＝**把节流当硬失败**（平仓单遇到它就一次都不重试）。
2026-11-27 实测：今日 11 次 `place_order` 失败体里 2×`fail_51006`＋2×`retry_scheduled`
＝同一价位被原样重投，纯烧 REST 配额并拖长 `execute_order`（#423 的分母）。

= 判据（官方原文见 docs/ops/_r96_okx_error_codes.md） =
51000/51001/51006/51121/51169 等确定性拒绝＝同参数必同果 ⇒ 不得重投；
50011/50013＝限频 ⇒ 必须按 RATE_LIMIT 退避重试；
51006 的 sMsg 自带交易所价格带 ⇒ 解析并缓存（纯取证，**不得**被任何定价/下单路径消费）。

= 刻意不动 =
未知错误码仍走"默认退避重投"（收紧须另签）；平仓 51169 的 `_handle_close_failure` 清理链顺序不动。
"""
from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path

import execution.order_executor._idempotency as idem
from execution.order_executor._enums import RetryableError
from execution.order_executor._executor import OrderExecutor

ROOT = Path(__file__).resolve().parents[2]
_EXECUTOR = ROOT / "execution" / "order_executor" / "_executor.py"
_IDEMPOTENCY = ROOT / "execution" / "order_executor" / "_idempotency.py"

# 共享表在修前不存在：延迟取值⇒单条失败而不是整文件 collection error
_TABLE = getattr(idem, "RETRYABLE_ERROR_CODES", None)
_DET = getattr(idem, "DETERMINISTIC_REJECT_CODES", None)

# 官方 sMsg 模板（51006），ARB-USDT-SWAP 2026-11-27 00:05:28 实录
BAND_MSG = ("Order price is not within the price limit "
            "(max buy price: 0.11397 , min sell price: 0.11058 )")


def _require_tables():
    assert _TABLE is not None, "共享可重试表尚未落地（仍在 _executor.py 内联）"
    assert _DET is not None, "确定性拒绝码集合尚未落地"


# ───────────────────────── 表内容 ─────────────────────────

def test_real_rate_limits_are_now_retryable():
    _require_tables()
    assert _TABLE.get("50011") is RetryableError.RATE_LIMIT
    assert _TABLE.get("50013") is RetryableError.RATE_LIMIT


def test_http_status_codes_keep_working():
    _require_tables()
    assert _TABLE.get("429") is RetryableError.RATE_LIMIT
    for code in ("500", "502", "503", "504"):
        assert _TABLE.get(code) is RetryableError.SERVER_ERROR


def test_deterministic_business_rejects_are_not_rate_limits():
    _require_tables()
    for code in ("51000", "51001", "51006"):
        assert code not in _TABLE, f"{code} 被当成限频＝同参数重投必再拒"
        assert code in _DET


def test_existing_non_retryable_family_survives():
    # 原内联集合里的码一个都不能少（少＝新增重投＝资金风险）
    _require_tables()
    for code in ("51008", "51121", "51100", "51101", "51102", "51103",
                 "51104", "51105", "51106", "51169"):
        assert code in _DET


# ───────────────────────── 纯函数判据 ─────────────────────────

def test_classify_deterministic_returns_none():
    _require_tables()
    assert idem.classify_submit_error("51006", BAND_MSG) is None
    assert idem.classify_submit_error("51000", "Parameter px error") is None
    assert idem.classify_submit_error("51169", "no positions to reduce or close") is None


def test_classify_rate_limit_and_transport():
    _require_tables()
    assert idem.classify_submit_error("50011", "Rate limit reached.") is RetryableError.RATE_LIMIT
    assert idem.classify_submit_error("50013", "Systems are busy.") is RetryableError.RATE_LIMIT
    assert idem.classify_submit_error("429", "too many requests") is RetryableError.RATE_LIMIT
    assert idem.classify_submit_error("503", "Service Unavailable") is RetryableError.SERVER_ERROR
    assert idem.classify_submit_error("", "connection reset by peer") is RetryableError.NETWORK_ERROR
    assert idem.classify_submit_error("", "Read timed out") is RetryableError.NETWORK_ERROR


def test_classify_unknown_code_stays_unknown():
    _require_tables()
    assert idem.classify_submit_error("59999", "brand new business reject") is None


def test_parse_price_band_reads_official_template():
    band = idem.parse_price_band("51006", BAND_MSG)
    assert band == {"buy_max": 0.11397, "sell_min": 0.11058}


def test_parse_price_band_needs_a_51006():
    assert idem.parse_price_band("51000", BAND_MSG) is None
    assert idem.parse_price_band("51006", "some other message") is None


# ───────────────────────── 行为面（mixin 壳） ─────────────────────────

class _Shim(idem.IdempotencyMixin):
    """只带 _handle_submit_failure 需要的协作者，跳过 OrderExecutor.__init__。"""

    def __init__(self):
        self.calls = []
        self.retry_kwargs = []
        self._retryable_error_codes = dict(_TABLE or {})
        self._stats_lock = threading.Lock()
        self._execution_stats = {"retry_count": 0}
        self._lifecycle_manager = self
        self._order_queue = self
        self._price_band_cache = {}
        self._price_band_warned = {}

    async def record_error(self, *a, **kw):
        self.calls.append(("record_error", a))

    async def update_status(self, *a, **kw):
        self.calls.append(("update_status", a))

    async def update_order_status(self, *a, **kw):
        self.calls.append(("update_order_status", a))

    async def get_order_attempts(self, *a, **kw):
        return 1

    async def _retry_order(self, order_data, attempt, error_type=None):
        self.retry_kwargs.append((attempt, error_type))

    def _record_symbol_fail(self, symbol, reason, strategy_name):
        self.calls.append(("symbol_fail", (symbol, reason, strategy_name)))

    def _persist_order_rejected(self, order_data, reject_reason=""):
        self.calls.append(("persist_rejected", (order_data, reject_reason)))

    async def _persist_order_rejected_async(self, order_data, reject_reason=""):
        # r152/L3：生产实现为串行落盘链的 async 包装；shim 直连同步桩
        self._persist_order_rejected(order_data, reject_reason)

    async def _handle_submit_failure(self, order_data, symbol, strategy_name,
                                     error_code, error_msg, order_id, retryable):
        return await OrderExecutor._handle_submit_failure(
            self, order_data, symbol, strategy_name, error_code, error_msg, order_id, retryable)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_51006_is_not_retried_and_is_recorded_failed():
    _require_tables()
    sh = _Shim()
    _run(sh._handle_submit_failure({"trace_id": "t1"}, "ARB-USDT-SWAP", "grid",
                                  "51006", BAND_MSG, "oid-1", None))
    assert sh.retry_kwargs == [], "确定性拒绝仍在重投"
    fails = [c for c in sh.calls if c[0] == "symbol_fail"]
    assert fails and fails[0][1][1] == "error_51006", fails
    assert any(c[0] == "update_status" for c in sh.calls)
    assert any(c[0] == "persist_rejected" for c in sh.calls)


def test_51006_caches_band_and_throttles_the_warning():
    _require_tables()
    sh = _Shim()
    _run(sh._handle_submit_failure({"trace_id": "t2"}, "ARB-USDT-SWAP", "grid",
                                  "51006", BAND_MSG, "oid-2", None))
    band = sh._price_band_cache.get("ARB-USDT-SWAP")
    assert band and band["buy_max"] == 0.11397 and band["sell_min"] == 0.11058, band
    assert band["seen"] == 1
    assert "ARB-USDT-SWAP" in sh._price_band_warned, "首见必须告警，否则价格带永远看不见"
    _run(sh._handle_submit_failure({"trace_id": "t3"}, "ARB-USDT-SWAP", "grid",
                                  "51006", BAND_MSG, "oid-3", None))
    assert sh._price_band_cache["ARB-USDT-SWAP"]["seen"] == 2
    assert sh.retry_kwargs == []


def test_rate_limit_50011_retries_with_rate_limit_backoff():
    _require_tables()
    sh = _Shim()
    _run(sh._handle_submit_failure({"trace_id": "t4"}, "SUI-USDT-SWAP", "scalping",
                                  "50011", "Rate limit reached.", "oid-4",
                                  RetryableError.RATE_LIMIT))
    assert sh.retry_kwargs and sh.retry_kwargs[0][1] is RetryableError.RATE_LIMIT
    assert sh._execution_stats["retry_count"] == 1
    assert not sh._price_band_cache


def test_unknown_code_still_falls_back_to_retry():
    """锚：未知码的"默认重投"本轮不收紧（收紧＝削弱保障，须另签）。"""
    sh = _Shim()
    _run(sh._handle_submit_failure({"trace_id": "t5"}, "ETH-USDT-SWAP", "trend",
                                  "59999", "brand new", "oid-5", None))
    assert sh.retry_kwargs and sh.retry_kwargs[0][1] is None


# ───────────────────────── 源码门禁 ─────────────────────────

def test_executor_no_longer_marks_business_codes_retryable():
    src = _EXECUTOR.read_text(encoding="utf-8")
    for code in ("51000", "51001", "51006"):
        assert not re.search(r'["\']%s["\']\s*:\s*RetryableError\.' % code, src), (
            f"_executor.py 仍把 {code} 写成可重试")


def test_non_retryable_set_is_a_single_source():
    src = _EXECUTOR.read_text(encoding="utf-8")
    assert "non_retryable_codes = {" not in src, "内联集合＝第二把尺，须引用共享常量"
    assert "DETERMINISTIC_REJECT_CODES" in src


def test_mixin_classify_delegates_to_shared_table():
    src = _IDEMPOTENCY.read_text(encoding="utf-8")
    assert "def classify_submit_error(" in src
    assert "def parse_price_band(" in src
    body = src[src.index("def _classify_error"):]
    assert "classify_submit_error" in body[:600], "_classify_error 未走共享表"


def test_price_band_is_not_consumed_by_any_pricing_path():
    """价格带只做取证：除本模块与执行器外，任何代码不得读它。"""
    allowed = {Path("execution/order_executor/_idempotency.py"),
               Path("execution/order_executor/_executor.py"),
               Path(__file__).relative_to(ROOT)}
    offenders = []
    for py in sorted(ROOT.rglob("*.py")):
        if ".venv" in py.parts or "__pycache__" in py.parts or "node_modules" in py.parts:
            continue
        try:
            rel = py.relative_to(ROOT)
        except ValueError:
            continue
        if rel in allowed:
            continue
        try:
            text = py.read_text(encoding="utf-8")
        except Exception:
            continue
        if "_price_band_cache" in text or "parse_price_band(" in text:
            offenders.append(str(rel))
    assert offenders == [], f"价格带进了下单/定价路径＝动了资金面：{offenders[:6]}"


def test_official_meanings_are_recorded_in_evidence():
    """判据必须留在取证面，免得下轮又照注释猜。"""
    f = ROOT / "docs" / "ops" / "_r96_okx_error_codes.md"
    assert f.exists(), "缺官方错误码取证件"
    text = f.read_text(encoding="utf-8")
    for token in ("50011", "50013", "51000", "51001", "51006", "51121", "51169"):
        assert token in text, f"取证件缺少 {token} 的官方原文"
