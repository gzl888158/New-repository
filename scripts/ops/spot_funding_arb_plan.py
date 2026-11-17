"""现货长持资金费率套保计划：把手上现货 × 真实费率 × 真账本成本算成一份建议（只读）。

只读工具：不下单、不撤单、不改配置，默认不写任何文件（`--out` 显式指定才落盘，
且不建议写 `data/`——实盘在跑时 `data/*.json` 由引擎独占，见任务 #61/#99 的教训）。

口径说明：
- 现货来自 `/account/balance` 的 `details`（`/account/positions` 只返回衍生品）；
- 短腿成本取 `core.roundtrip_cost` 的**真账本**往返成本率（样本不足回退先验 0.14%），
  缺失时按 fail-closed 处理成不对冲；
- 趋势修正项需要 `MarketRegimeEngine`，本脚本离线跑不到 → 固定 None（满比例建议，
  不因趋势放行涨幅），输出里会标注；
- `--symbols` 用于「不在手也先试算」：这些标的按 `--probe-notional` 记为试算名义，
  不是真实持仓，输出单独列出，避免被读成「我们有这个仓」。

用法：
    python scripts/ops/spot_funding_arb_plan.py                  # 人类可读
    python scripts/ops/spot_funding_arb_plan.py --json
    python scripts/ops/spot_funding_arb_plan.py --symbols XRP-USDT-SWAP SOL-USDT-SWAP
    python scripts/ops/spot_funding_arb_plan.py --out backup/funding_arb_plan.json

退出码：0 正常（含「一条建议都没有」）/ 2 交易所或代理不可达。
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except Exception:  # pragma: no cover - 无 .env 时走环境变量
    pass

from core.okx_client import OKXClient                      # noqa: E402
from core.roundtrip_cost import get_roundtrip_cost_model   # noqa: E402
from services.spot_funding_arb import build_hedge_plan     # noqa: E402

# 与看板现货口径一致：现金/稳定币不是「长持现货」，套保无从谈起
CASH_CCYS = {"USDT", "USDC", "DAI", "USDK", "USDD", "USDJ"}
MIN_SPOT_NOTIONAL_USD = 1.0


def spot_notional_by_symbol(details: List[Dict[str, Any]],
                            total_equity: float = 0.0) -> Dict[str, float]:
    """balance.details → {合约 instId: 现货名义 USDT}，按权益 0.5% 过滤尘埃币。"""
    floor = max(MIN_SPOT_NOTIONAL_USD, (total_equity or 0.0) * 0.005)
    out: Dict[str, float] = {}
    for detail in details or []:
        ccy = str(detail.get("ccy", "") or "")
        if not ccy or ccy in CASH_CCYS:
            continue
        try:
            usd = float(detail.get("eqUsd") or 0)
            qty = float(detail.get("cashBal") or 0)
        except (TypeError, ValueError):
            continue
        if qty <= 0 or usd < floor:
            continue
        out[f"{ccy}-USDT-SWAP"] = usd
    return out


async def _collect(client: OKXClient, symbols: List[str]) -> Dict[str, Tuple[Optional[float], List[float]]]:
    funding: Dict[str, Tuple[Optional[float], List[float]]] = {}
    for symbol in symbols:
        current: Optional[float] = None
        try:
            rate = await client.get_funding_rate_async(symbol)
            if isinstance(rate, dict) and rate.get("fundingRate") is not None:
                current = float(rate["fundingRate"])
        except Exception as exc:
            print(f"  [warn] {symbol} 当期费率取不到: {exc}", file=sys.stderr)
        try:
            rows = await client.get_funding_rate_history_async(symbol, limit=30)
            history = [float(row["fundingRate"]) for row in rows
                       if isinstance(row, dict) and row.get("fundingRate") is not None]
        except Exception as exc:
            print(f"  [warn] {symbol} 历史费率取不到: {exc}", file=sys.stderr)
            history = []
        funding[symbol] = (current, history)
    return funding


def format_plan(plan: Dict[str, Any], hypothetical: Optional[List[str]] = None) -> str:
    items = plan.get("items") or []
    summary = plan.get("summary") or {}
    lines = [
        f"套保计划 生成于 {plan.get('generated_at')} "
        f"(config_enabled={plan.get('config_enabled')} 执行接线=无)",
        f"  考察 {summary.get('symbols_considered', 0)} 个标的 → "
        f"建议套保 {summary.get('symbols_to_hedge', 0)} 个 | "
        f"对冲名义 {summary.get('hedge_notional', 0)} USDT | "
        f"{plan.get('horizon_days')} 天净 carry {summary.get('expected_net_carry_usdt', 0)} USDT",
    ]
    if not items:
        lines.append("  无套保建议（当前费率/成本下不划算或无现货），逐标的拒因：")
        for rej in plan.get("rejects") or []:
            lines.append(
                f"    - {rej['symbol']:20} {rej['reason']:28} "
                f"均值费率 {rej['avg_funding_rate']:+.6f} ({rej['annualized_yield']:+.1%} 年化) "
                f"样本 {rej['samples']} 期"
            )
        for reason, count in sorted((summary.get("rejected_by_reason") or {}).items()):
            lines.append(f"      合计 {reason}: {count}")
    for item in items:
        breakeven = item.get("breakeven_days")
        lines.append(
            f"  {item['symbol']:20} 现货 {item['spot_notional']:>9.2f} → 空头 "
            f"{item['hedge_notional']:>9.2f} USDT ({item['hedge_ratio']:.0%}) | "
            f"均值费率 {item['avg_funding_rate']:.6f} ({item['annualized_yield']:.1%} 年化) | "
            f"正结算占比 {item['positive_share']:.0%} | 回本 {breakeven if breakeven is not None else 'never'} 天 | "
            f"净 carry {item['expected_net_carry_usdt']:.4f} USDT | {item['reason']}"
        )
    if hypothetical:
        lines.append(f"  [试算口径] 以下标的非在手现货，名义按 --probe-notional 记：{', '.join(hypothetical)}")
    lines.append("  趋势修正未参与（离线无 MarketRegimeEngine），建议比例为满趋势中性值。")
    return "\n".join(lines)


async def _close_async_session(client: OKXClient) -> None:
    """在**当前**事件循环里关掉 aiohttp 会话，否则退出时刷一屏 Unclosed client session。"""
    session = getattr(client, "_async_session", None)
    if session is not None and not session.closed:
        await session.close()


async def _run(client: OKXClient, extra_symbols: List[str], probe_notional: float,
               config: Dict[str, Any]) -> Tuple[float, List[str], Optional[Dict[str, Any]]]:
    """账户→费率→成本→计划在**同一个**事件循环里跑完。

    分次 `asyncio.run` 会让第二次调用落在已关闭的循环上（11-17 实跑即报
    `Event loop is closed`，3 个标的全数 no_funding_data）。
    """
    try:
        account = await client.get_account_info_async() or {}
        total_equity = float(account.get("totalEq") or 0)
        holdings = spot_notional_by_symbol(account.get("details") or [], total_equity)
        hypothetical: List[str] = []
        for symbol in extra_symbols:
            if symbol not in holdings:
                holdings[symbol] = max(0.0, probe_notional)
                hypothetical.append(symbol)
        if not holdings:
            return total_equity, hypothetical, None
        cost_model = get_roundtrip_cost_model(config)
        costs = {symbol: cost_model.cost_rate(symbol) for symbol in holdings}
        funding = await _collect(client, list(holdings))
        plan = build_hedge_plan(holdings, funding, costs, config=config)
        return total_equity, hypothetical, plan
    finally:
        await _close_async_session(client)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="现货长持资金费率套保计划（只读）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--symbols", nargs="*", default=None,
                        help="额外试算的合约 instId（非在手现货，按 --probe-notional 计名义）")
    parser.add_argument("--probe-notional", type=float, default=100.0,
                        help="试算标的的名义（USDT），默认 100")
    parser.add_argument("--out", default=None, help="把计划写到指定路径（默认不写文件）")
    args = parser.parse_args(argv)

    from configs.settings import load_config

    config = load_config()
    client = OKXClient(config)

    try:
        total_equity, hypothetical, plan = asyncio.run(
            _run(client, args.symbols or [], args.probe_notional, config))
    except Exception as exc:
        print(f"[FATAL] 账户余额不可达（代理/交易所）: {exc}", file=sys.stderr)
        return 2

    if plan is None:
        print(f"账户权益 {total_equity:.4f} USDT：无≥{MIN_SPOT_NOTIONAL_USD} USDT 的非现金现货持仓，"
              f"没有可套保的长持底仓。用 --symbols 可试算假想持仓。")
        return 0

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    if args.json:
        print(json.dumps(plan, ensure_ascii=False))
    else:
        print(format_plan(plan, hypothetical))
    return 0


if __name__ == "__main__":
    sys.exit(main())
