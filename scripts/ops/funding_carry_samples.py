"""#119 只读读数器：把每天 09:00 `daily_check` 第 5 区块排成资金费率日频序列。

样本源是 `data/reports/daily_check_YYYY-MM-DD.md` 的 `## 5.` 区块（由既有计划任务
`OKX_DailyCheck` 产出），本脚本不再问交易所、不下单、不写任何库——它只回答一件事：
「连续几天费率环境过闸了」，这是接套保执行侧的前置条件。

用法：
    python scripts/ops/funding_carry_samples.py            # 表格 + 闸口状态
    python scripts/ops/funding_carry_samples.py --json     # 机器可读

退出码：0 有样本且无标的过闸 / 1 出现过建议套保（该向用户汇报）/ 2 一条样本都没有。
「问不到」不得报成「查到了空」，所以 2 与 0 严格分开。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
REPORT_DIR = ROOT / "data" / "reports"

DAY_RE = re.compile(r"daily_check_(\d{4}-\d{2}-\d{2})\.md$")
# 区块边界：## 5. 起到下一个 ## 或文件尾
BLOCK_RE = re.compile(r"^## 5\..*?(?=^## |\Z)", re.M | re.S)
SUMMARY_RE = re.compile(r"考察 (\d+) 个标的 → 建议套保 (\d+) 个 \| "
                        r"对冲名义 ([\d.]+) USDT \| ([\d.]+) 天净 carry ([-\d.]+) USDT")
GEN_RE = re.compile(r"套保计划 生成于 (\S+) \(config_enabled=(\S+) 执行接线=(\S+)\)")
REJECT_RE = re.compile(r"^\s+- (\S+)\s+(\S+)\s+均值费率 ([+-][\d.]+) "
                       r"\(([+-][\d.]+)% 年化\) 样本 (\d+) 期", re.M)
HEDGE_RE = re.compile(r"^\s{2}(\S+-USDT-SWAP)\s+现货\s+([\d.]+) → 空头\s+([\d.]+) USDT "
                      r"\((\d+)%\) \| 均值费率 (-?\d+\.\d+) \((-?\d+\.\d+)% 年化\)", re.M)


def parse_report(text: str) -> Optional[Dict[str, Any]]:
    """从一份日报文本里抽第 5 区块；没有该区块（11-17 之前的版本）返回 None。"""
    m = BLOCK_RE.search(text)
    if not m:
        return None
    block = m.group(0)
    gen = GEN_RE.search(block)
    summ = SUMMARY_RE.search(block)
    if not gen or not summ:
        return None
    rejects = [{"symbol": r[0], "reason": r[1], "avg_rate": float(r[2]),
                "annualized_pct": float(r[3]), "samples": int(r[4])}
               for r in REJECT_RE.findall(block)]
    hedges = [{"symbol": h[0], "spot_notional": float(h[1]), "hedge_notional": float(h[2]),
               "hedge_ratio_pct": int(h[3]), "avg_rate": float(h[4]),
               "annualized_pct": float(h[5]), "reason": "should_hedge"}
              for h in HEDGE_RE.findall(block)]
    return {
        "generated_at": gen.group(1),
        "config_enabled": gen.group(2),
        "considered": int(summ.group(1)),
        "to_hedge": int(summ.group(2)),
        "hedge_notional": float(summ.group(3)),
        "horizon_days": float(summ.group(4)),
        "net_carry_usdt": float(summ.group(5)),
        "rejects": rejects,
        "hedges": hedges,
    }


def collect(days: int = 0) -> List[Dict[str, Any]]:
    files = sorted(REPORT_DIR.glob("daily_check_*.md"))
    samples: List[Dict[str, Any]] = []
    for fp in files:
        d = DAY_RE.search(fp.name)
        if not d:
            continue
        try:
            parsed = parse_report(fp.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            parsed = None
        if parsed is None:
            continue
        parsed["date"] = d.group(1)
        samples.append(parsed)
    return samples[-days:] if days else samples


def symbols_of(samples: List[Dict[str, Any]]) -> List[str]:
    seen: List[str] = []
    for s in samples:
        for row in s["rejects"] + s["hedges"]:
            if row["symbol"] not in seen:
                seen.append(row["symbol"])
    return seen


def gate_view(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    """连续过闸天数：从最新一天往回，建议套保 ≥1 的连续计数，遇到 0 即断。"""
    streak = 0
    for s in reversed(samples):
        if s["to_hedge"] >= 1:
            streak += 1
        else:
            break
    return {"days_observed": len(samples),
            "days_with_hedge": sum(1 for s in samples if s["to_hedge"] >= 1),
            "hedge_streak_from_latest": streak,
            "first_date": samples[0]["date"] if samples else None,
            "last_date": samples[-1]["date"] if samples else None}


def render(samples: List[Dict[str, Any]]) -> str:
    if not samples:
        return ("未找到任何 daily_check 第 5 区块样本。"
                f"源目录={REPORT_DIR}，产出通道=计划任务 OKX_DailyCheck 每日 09:00。")
    syms = symbols_of(samples)
    ln = [f"资金费率日频序列（#119，只读，源=daily_check 第 5 区块）"
          f"  样本 {len(samples)} 天：{samples[0]['date']} → {samples[-1]['date']}"]
    head = "  " + "日期".ljust(2) + " " + " ".join(f"{s.split('-')[0]:>7}" for s in syms)
    ln.append(head + "   建议套保  净carry  config")
    for s in samples:
        rate = {r["symbol"]: r for r in s["rejects"] + s["hedges"]}
        cells = []
        for sym in syms:
            r = rate.get(sym)
            cells.append(f"{r['annualized_pct']:>+7.1f}" if r else f"{'-':>7}")
        ln.append("  " + s["date"] + " " + " ".join(cells)
                  + f"   {s['to_hedge']:>5}  {s['net_carry_usdt']:>7.2f}  {s['config_enabled']}")
    g = gate_view(samples)
    ln.append(f"闸口：连续过闸（自最新日回溯）= {g['hedge_streak_from_latest']} 天，"
              f"历史过闸天数 = {g['days_with_hedge']}/{g['days_observed']}")
    latest = samples[-1]
    if latest["to_hedge"] >= 1:
        for h in latest["hedges"]:
            ln.append(f"  最新过闸标的：{h['symbol']} 年化 {h['annualized_pct']:+.1f}% "
                      f"建议空头 {h['hedge_notional']} USDT（{h['hedge_ratio_pct']}%）")
    else:
        reasons = {}
        for r in latest["rejects"]:
            reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
        ln.append(f"  最新一日全部未过闸，拒因：{reasons or '（无逐标的行）'}")
    ln.append(f"逐日明细：{json.dumps([{'date': s['date'], 'to_hedge': s['to_hedge']} for s in samples], ensure_ascii=False)}")
    return "\n".join(ln)


def main() -> int:
    ap = argparse.ArgumentParser(description="#119 资金费率日频样本只读读数器")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--days", type=int, default=0, help="只看最近 N 天（默认全看）")
    args = ap.parse_args()
    samples = collect(args.days)
    if args.json:
        print(json.dumps({"gate": gate_view(samples), "samples": samples},
                         ensure_ascii=False, indent=1))
    else:
        print(render(samples))
    if not samples:
        return 2
    return 1 if samples[-1]["to_hedge"] >= 1 else 0


if __name__ == "__main__":
    sys.exit(main())
