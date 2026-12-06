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
import json
import os
import time
from typing import Any, Dict, List, Optional

from loguru import logger

TRANSFER_BILL_TYPES = ("130", "131")

# r122：划转水位持久化（跨停机回放）。
# 12-06 事故：22:37 提现 298.95 发生在引擎重启前，旧实现首次轮询只建基线、
# 不回放停机期间流水 → stale 峰值 727.667 触发 15.98% 假回撤 TIER2 强平。
DEFAULT_FLOW_STATE_PATH = "data/external_flow_state.json"


def _load_flow_state(state_path: Optional[str]) -> Optional[Dict[str, Any]]:
    if not state_path:
        return None
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _save_flow_state(state_path: Optional[str], last_bill_ts: int,
                     recent_ids: List[str]) -> None:
    if not state_path:
        return
    try:
        os.makedirs(os.path.dirname(state_path) or ".", exist_ok=True)
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump({
                "last_bill_ts": int(last_bill_ts),
                "recent_ids": recent_ids[-200:],
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }, f, ensure_ascii=False, indent=1)
    except OSError as e:
        logger.debug(f"Save external flow state failed: {e}")


def fetch_asset_transfer_bills(client, limit: int = 50) -> Optional[List[Dict[str, Any]]]:
    """读取资金账户账单（充值/提现/账户间划转）。

    r122：失败返回 None（与“成功但无流水”的 [] 区分）。首次安装时若把失败
    当成空结果置 baseline_ready，下一次成功会把全部历史流水误当新划转回放。
    """
    try:
        path = f"/api/v5/asset/bills?limit={min(limit, 100)}"
        data = client._make_request("GET", path)
        if data and data["code"] == "0":
            return data["data"]
        logger.error(f"Failed to get asset bills: {data}")
        return None
    except Exception as e:
        logger.error(f"Error getting asset bills: {e}")
        return None


class ExternalTransferTracker:
    """账户间划转流水追踪：增量分发给 EquityMonitor 与 GlobalRisk。

    r122：水位（last_bill_ts + 最近 billId）落盘。重启后首次轮询不再无条件
    跳过全部历史流水，而是回放「水位之后」的流水 —— 覆盖停机期间发生的提现。
    无水位（首次安装）时保持旧行为：只建基线。
    """

    def __init__(self, okx_client, poll_interval: float = 60.0,
                 state_path: Optional[str] = None):
        self._okx_client = okx_client
        self._poll_interval = poll_interval
        self._state_path = state_path
        self._seen_bill_ids: set = set()
        self._last_fetch_ts = 0.0
        self._baseline_ready = False  # 首次轮询后置 True（回放/建基线完成）
        self._last_bill_ts_ms = 0     # 跨 boot 水位（billTs 毫秒）
        self._state_loaded = False
        self._risk_delta = 0.0        # 待 GlobalRisk 消费（平移周期起始权益）
        self._equity_delta = 0.0      # 待 EquityMonitor 消费（重锚回撤基准）

    @property
    def baseline_ready(self) -> bool:
        """首次轮询（含跨停机回放）是否已完成。GlobalRisk 启动宽限据此解除。"""
        return self._baseline_ready

    def _ensure_state_loaded(self) -> None:
        if self._state_loaded:
            return
        self._state_loaded = True
        state = _load_flow_state(self._state_path)
        if not state:
            return
        try:
            self._last_bill_ts_ms = int(state.get("last_bill_ts") or 0)
        except (TypeError, ValueError):
            self._last_bill_ts_ms = 0
        recent = state.get("recent_ids")
        if isinstance(recent, list):
            self._seen_bill_ids.update(str(x) for x in recent if x)

    async def poll(self) -> None:
        now = time.time()
        if now - self._last_fetch_ts < self._poll_interval:
            return
        self._last_fetch_ts = now
        self._ensure_state_loaded()
        try:
            bills = await asyncio.to_thread(
                fetch_asset_transfer_bills, self._okx_client, 50)
        except Exception as e:
            logger.debug(f"External transfer bill poll failed: {e}")
            return
        if not isinstance(bills, list):
            return
        max_ts = self._last_bill_ts_ms
        for bill in bills:
            try:
                bill_ts = int(float(bill.get("ts") or 0))
            except (TypeError, ValueError):
                bill_ts = 0
            max_ts = max(max_ts, bill_ts)
            bill_id = str(bill.get("billId") or "")
            if not bill_id or bill_id in self._seen_bill_ids:
                continue
            self._seen_bill_ids.add(bill_id)
            # 首次安装（无水位）只建基线：历史流水不回放。
            if not self._baseline_ready and self._last_bill_ts_ms <= 0:
                continue
            # r122：水位之前的流水已入账/不在本窗口语义内，跳过防重复。
            if self._last_bill_ts_ms > 0 and bill_ts and bill_ts <= self._last_bill_ts_ms:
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
                f"balChg={bal_chg:+.4f} → trading equity delta={delta:+.4f} USDT "
                f"(billTs={bill_ts}, replayed={self._last_bill_ts_ms > 0 and not self._baseline_ready})"
            )
        self._baseline_ready = True
        self._last_bill_ts_ms = max_ts
        _save_flow_state(self._state_path, self._last_bill_ts_ms,
                         sorted(self._seen_bill_ids))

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
        # r122：净流出必须同步下移三处峰值，否则提现会被记成回撤。
        # 12-06 事故：出金 298.95 后引擎峰值仍停在 727.667，重启即 15.98% 假回撤。
        # floor 到当前权益：下移幅度再大也不把峰值压到权益以下（避免制造负回撤）。
        if transfer_flow < 0:
            shifted = {}
            for attr in ("_peak_equity", "_effective_peak", "_engine_peak_equity"):
                cur = getattr(risk, attr, None)
                if (isinstance(cur, (int, float)) and not isinstance(cur, bool)
                        and cur > 0):
                    new = max(float(cur) + transfer_flow, float(equity))
                    if abs(new - float(cur)) > 1e-9:
                        setattr(risk, attr, new)
                        shifted[attr] = (round(float(cur), 4), round(new, 4))
            if shifted:
                logger.critical(
                    f"[r122] 外部净流出 {transfer_flow:+.2f} USDT：峰值按额下移 "
                    f"{shifted}（floor=当前权益 {equity:.2f}）——提现不计入回撤")
        for attr in ("_daily_start_equity", "_hourly_start_equity", "_weekly_start_equity"):
            cur = getattr(risk, attr)
            if cur is not None:
                setattr(risk, attr, cur + transfer_flow)
