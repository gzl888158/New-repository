"""第 52 轮 #230 改前基线复测（只读，不导入 app 模块 ⇒ 不注册 sink，见 #209）。

口径要点（防历轮踩过的谓词坑）：
- 日志时间戳是 `T` 分隔，用空格谓词恒真（第 49 轮陷阱⑫）。
- 必须跳过续行/无级别行（约占 6–12%），否则级别计数虚高（第 46 轮陷阱）。
- 「承诺」谓词用 tests/unit/test_r52_disposition_receipt_230.py 里同一组 PROMISE_MARKS，
  测试面与取证面共用一把尺子，避免「代码里改了措辞、台账还在数旧句子」。
"""
from __future__ import annotations

import collections
import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DAY = datetime.date.today().strftime("%Y-%m-%d")
LOG = REPO / "data" / "logs" / f"system_{DAY}.log"

# 每条承诺必须**带上它自己的主语**：只写 "exceeds threshold" 会把
# `Alert [SYSTEM_HIGH_CPU]: CPU usage …% exceeds threshold 80%` 全数计入
# （实测 2026-11-21 23:51 一次回归期间虚增 192 行 ⇒ 718 vs 真值）。
# 过松谓词只会报多（第 48 轮纪律），取证面因此比单测面更严。
PROMISE_MARKS = (
    "exceeds threshold for",            # global_risk.py:642
    "exceeds full close threshold for",  # :646
    "Margin ratio critical for",        # :655
    ", reducing 50%",                   # :678 强平距离分支
    "due to single symbol limit",       # :713
    "Full close threshold reached for",  # :844
    "Reducing position by 50% for",     # :847
    "force closing",                    # :671 强平距离<3% ⇒ :673 _close_position
)
GUARD_MARKS = ("[manual-override-scope]", "跳过")


def main() -> int:
    import json
    import re

    # 权威豁免表是 **dict，键为 `SYMBOL:side`**（同 position_state 的形状）。
    # 先按 list/`positions` 取 ⇒ 恒空集 ⇒ 每行都被判成「非豁免」，
    # 这是「谓词坏掉时报告反而更像结论」的第 N 次复发（对照第 50 轮 491/287 教训）。
    wl_raw = json.loads((REPO / "data" / "manual_override_positions.json")
                        .read_text(encoding="utf-8"))
    if isinstance(wl_raw, dict):
        whitelist = set(wl_raw.keys())
    else:
        whitelist = {e.get("symbol", "") for e in wl_raw}
    sym_re = re.compile(r"([A-Z0-9]+-USDT-SWAP)")

    prom = collections.Counter()
    by_sym = collections.Counter()
    unique_promised = lines = cont = 0
    receipts = guard = 0
    with LOG.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            lines += 1
            parts = line.split(" | ")
            if len(parts) < 3:
                cont += 1
                continue
            body = parts[2]
            if "DISPOSITION[" in body:
                receipts += 1
            if "[manual-override-scope]" in body:
                guard += 1
            # 每个标记独立计数（一行可同属两族），承诺总行数按**去重后的行**计
            hit = False
            for mark in PROMISE_MARKS:
                if mark in body:
                    prom[mark] += 1
                    hit = True
            if hit:
                unique_promised += 1
                m = sym_re.search(body)
                by_sym[m.group(1) if m else "<无 symbol 串>"] += 1
    print(f"{LOG.name}  全日行数={lines}（续行 {cont}）  读取时刻 "
          f"{datetime.datetime.now().strftime('%H:%M:%S')}")
    print(f"  承诺动作行（去重）= {unique_promised}")
    for mark, n in prom.most_common():
        print(f"    {mark:34s} {n}")
    print("  按币种（判断这些承诺是否全部落在豁免表内；表键带 :side ⇒ 用前缀匹配）")
    print(f"    豁免表条目数 = {len(whitelist)}"
          + ("  ⇒ 0 条说明本脚本谓词坏了，下面的判定不可用" if not whitelist else ""))
    for sym, n in by_sym.most_common(8):
        prot = "豁免表内" if any(w.startswith(sym) for w in whitelist) else "非豁免"
        print(f"    {sym:26s} {n:5d}  {prot}")
    print(f"  处置回执行 DISPOSITION[ = {receipts}（#230 修复尚未装载 ⇒ 必须为 0，>0 说明读到了新栈）")
    print(f"  豁免守卫 [manual-override-scope] 行 = {guard}（300s 限频 ⇒ 无法与 {unique_promised} 行逐条对齐）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
