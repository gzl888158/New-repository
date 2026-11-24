"""第76轮 裸奔窗内两条开仓信号的处置追踪（只读日志窗）。

问：17:57:39 的 ema_trend BTC/ETH 开仓信号在「暂停尚未被消费」的窗内走到哪一步、被谁拦下？
答只能来自同一窗内的后续行，故这里把 [boot, boot+180] 内所有含该两标的或处置字样的行全部列出。
"""
import os
import re
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOG = os.path.join(ROOT, "logs", "trading_2026-11-24.log")
LO = datetime(2026, 11, 24, 17, 57, 3).timestamp()
HI = datetime(2026, 11, 24, 17, 59, 30).timestamp()
LINE_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})")
KEYS = ("BTC-USDT-SWAP", "ETH-USDT-SWAP", "ema_trend")


def main():
    n_tot = n_win = n_hit = 0
    with open(LOG, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            n_tot += 1
            m = LINE_TS.match(line)
            if not m:
                continue
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S.%f").timestamp()
            except Exception:
                continue
            if not (LO <= ts <= HI):
                continue
            n_win += 1
            if not any(k in line for k in KEYS):
                continue
            n_hit += 1
            print(line.rstrip()[:300], flush=True)
    print(f"[SELF] 总行={n_tot} 窗内行={n_win} 含标的键行={n_hit} "
          f"窗=[{datetime.fromtimestamp(LO):%H:%M:%S},{datetime.fromtimestamp(HI):%H:%M:%S}]",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
