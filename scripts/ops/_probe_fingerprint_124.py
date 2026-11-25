"""用行号指纹证明 95c32f5(#124) 是否真在实盘进程里：
把 HEAD 与 95c32f5^ 的 logger 调用行号做成映射，再拿启动后的日志行比对。
"""
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CUT = "2026-11-17 18:33:11"
FILES = {
    "execution.order_executor._executor": "execution/order_executor/_executor.py",
    "execution.order_executor._reconciliation": "execution/order_executor/_reconciliation.py",
    "core.global_risk": "core/global_risk.py",
    "kernel.manual_override_scope": "kernel/manual_override_scope.py",
}
LOG = "logs/trading_2026-11-17.log"
CALL = re.compile(r"^\s*(?:logger|log)\.\w+\(\s*(f?[\"'])")
DEF = re.compile(r"^\s*(?:async\s+)?def\s+(\w+)")


def blob(rev, path):
    r = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return r.stdout.splitlines() if r.returncode == 0 else []


def line_index(lines):
    """返回 {行号: (函数名, 是否 logger 调用)}。"""
    cur, out = "", {}
    for i, ln in enumerate(lines, 1):
        m = DEF.match(ln)
        if m:
            cur = m.group(1)
        if CALL.match(ln):
            out[i] = cur
    return out


def main():
    for mod, path in FILES.items():
        new, old = line_index(blob("HEAD", path)), line_index(blob("95c32f5^", path))
        hits = []
        pat = re.compile(r"\| (\S*%s:\w+:(\d+)) " % re.escape(mod))
        for line in open(os.path.join(ROOT, LOG), encoding="utf-8", errors="replace"):
            if line[:19] < CUT:
                continue
            m = pat.search(line)
            if m:
                hits.append((m.group(1), int(m.group(2))))
        if not hits:
            print(f"[{mod}] 启动后无 logger 行，指纹不可判")
            continue
        print(f"\n[{mod}] 启动后出现 {len(hits)} 个不同 logger 行号")
        for label, n in hits[:6]:
            in_new, in_old = n in new, n in old
            fn_new = new.get(n, "?")
            verdict = "新代码(HEAD)" if in_new and not in_old else ("旧代码(95c32f5^)" if in_old and not in_new else
                                                                    ("两版同号" if in_new and in_old else "对不上任何版本"))
            print(f"   {label:70s} -> {verdict}  函数={fn_new}")
            if in_new and in_old and new.get(n) == old.get(n):
                # 同号行在两版里是同一语句，说明该位置未被 95c32f5 位移影响
                pass
        shifted = [n for _l, n in hits if n in new and n not in old]
        if shifted:
            print(f"   >>> 只有 HEAD 才存在的行号: {sorted(set(shifted))[:10]} => 新代码已加载")
        only_old = [n for _l, n in hits if n in old and n not in new]
        if only_old:
            print(f"   >>> 只有旧版才存在的行号: {sorted(set(only_old))[:10]} => 仍在跑旧代码")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
