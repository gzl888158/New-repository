"""账户间划转识别与风险基准对齐（OKX asset/bills type 130/131）。

背景：小额划转（如 8.44/719≈1.17%）低于 5% 百分比阈值，会被引擎误计为交易盈亏，
污染 hourly_pnl 与 equity 峰值。账单流水是资金账户视角的 balChg：
  type=130 交易账户→资金账户（balChg 为正）→ 交易账户权益 -balChg
  type=131 资金账户→交易账户（balChg 为负）→ 交易账户权益 -balChg

职责：
  · fetch_asset_transfer_bills：`/api/v5/asset/bills` 只读拉取
  · ExternalTransferTracker：60s 节流轮询、billId 去重、首次只建基线、增量分发
  · PeriodBaselineReanchor：账单优先、百分比启发式兜底，平移 GlobalRisk 周期起始权益
"""
import asyncio
import time
from typing import Any, Dict, List

from loguru import logger

TRANSFER_BILL_TYPES = ("130", "131")


def fetch_asset_transfer_bills(client, limit: int = 50) -> List[Dict[str, Any]]:
    """读取资金账户账单（充值/提现/账户间划转）。"""
    try:
        path = f"/api/v5/asset/bills?limit={min(limit, 100)}"
        data = client._make_request("GET", path)
        if data and data["code"] == "0":
            return data["data"]
        logger.error(f"Failed to get asset bills: {data}")
        return []
    except Exception as e:
        logger.error(f"Error getting asset bills: {e}")
        return []


class ExternalTransferTracker:
    """账户间划转流水追踪：增量分发给 EquityMonitor 与 GlobalRisk。"""

    def __init__(self, okx_client, poll_interval: float = 60.0):
        self._okx_client = okx_client
        self._poll_interval = poll_interval
        self._seen_bill_ids: set = set()
        self._last_fetch_ts = 0.0
        self._baseline_ready = False  # 首次只建基线，不回放历史划转
        self._risk_delta = 0.0        # 待 GlobalRisk 消费（平移周期起始权益）
        self._equity_delta = 0.0      # 待 EquityMonitor 消费（重锚回撤基准）

    async def poll(self) -> None:
        now = time.time()
        if now - self._last_fetch_ts < self._poll_interval:
            return
        self._last_fetch_ts = now
        try:
            bills = await asyncio.to_thread(
                fetch_asset_transfer_bills, self._okx_client, 50)
        except Exception as e:
            logger.debug(f"External transfer bill poll failed: {e}")
            return
        if not isinstance(bills, list):
            return
        for bill in bills:
            bill_id = str(bill.get("billId") or "")
            if not bill_id or bill_id in self._seen_bill_ids:
                continue
            self._seen_bill_ids.add(bill_id)
            if not self._baseline_ready:
                continue
            # 对交易账户权益的变化统一为 -balChg（130 流出、131 流入）。
            if str(bill.get("type") or "") not in TRANSFER_BILL_TYPES:
                continue
            try:
                bal_chg = float(bill.get("balChg") or 0.0)
            except (TypeError, ValueError):
                continue
            delta = -bal_chg
            if delta == 0:
                continue
            self._risk_delta += delta
            self._equity_delta += delta
            logger.info(
                f"External transfer bill detected: type={bill.get('type')} "
                f"balChg={bal_chg:+.4f} → trading equity delta={delta:+.4f} USDT"
            )
        self._baseline_ready = True

    def consume_risk_delta(self) -> float:
        delta, self._risk_delta = self._risk_delta, 0.0
        return delta

    def consume_equity_delta(self) -> float:
        delta, self._equity_delta = self._equity_delta, 0.0
        return delta


class PeriodBaselineReanchor:
    """外部划转（充值/提现/账户间划转）后平移日/时/周起始权益。

    双通道：①账单流水精确认领小额划转；②百分比启发式兜底。
    同一笔划转两通道都识别到时只记一次（账单为准，启发式已平移的额度只补差额）。
    """

    def __init__(self, threshold: float, dedupe_window: float = 300.0):
        self._threshold = threshold
        self._dedupe_window = dedupe_window
        self._heuristic_flow = 0.0
        self._heuristic_ts = 0.0

    def apply(self, risk, equity: float, upl: float) -> None:
        bill_flow = 0.0
        try:
            am = getattr(risk, "_account_manager", None)
            if am is not None:
                delta = am.consume_external_flow_delta()
                if isinstance(delta, (int, float)) and not isinstance(delta, bool):
                    bill_flow = float(delta)
        except Exception as e:
            logger.debug(f"Consume external transfer delta failed: {e}")

        last_equity = risk._last_known_equity
        heuristic_flow = 0.0
        if last_equity > 0:
            non_pnl_change = (equity - last_equity) - (upl - risk._last_known_upl)
            if abs(non_pnl_change) / last_equity >= self._threshold:
                heuristic_flow = non_pnl_change

        if bill_flow != 0:
            already_applied = 0.0
            if time.time() - self._heuristic_ts <= self._dedupe_window:
                already_applied = self._heuristic_flow
                self._heuristic_flow = 0.0
                self._heuristic_ts = 0.0
            transfer_flow = bill_flow - already_applied
        else:
            transfer_flow = heuristic_flow
            if heuristic_flow != 0:
                self._heuristic_flow += heuristic_flow
                self._heuristic_ts = time.time()

        if transfer_flow == 0:
            return
        logger.warning(
            f"External transfer detected: equity {last_equity:.2f} -> {equity:.2f} "
            f"(flow {transfer_flow:+.2f} USDT), re-anchoring daily/hourly/weekly baseline"
        )
        for attr in ("_daily_start_equity", "_hourly_start_equity", "_weekly_start_equity"):
            cur = getattr(risk, attr)
            if cur is not None:
                setattr(risk, attr, cur + transfer_flow)
