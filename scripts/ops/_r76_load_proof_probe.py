"""第 76 轮 装载证明（只读）：把「r71–r75 已装载」这句话拆成两类证据。

A 类＝启动打印的 Git 指纹：`start.py:382` 只 `print`，历史落盘件全部过期 ⇒ 指纹是带日期的读数，不可事后复核（#330）。
B 类＝行为证明：新端点/新字段在实盘进程里存在，且已入库的取证文件里可逐行指认。

判据只读，不写任何 data/ 文件。
"""
import os
import subprocess
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(ROOT)

STDOUT_CANDIDATES = ["logs/start_run.log", "data/start_stdout.log", "data/_startout.txt"]
BOOT_EPOCH = 1795514223.876  # 2026-11-24 17:57:03.876，见 _r76_restart_forensics.txt:9

# 行为证明：证据文件 -> (必须可指认的装载标记, 该标记在 r72 之前的实盘读数)
BEHAVIOR_PROOFS = [
    ("docs/ops/_r76_post_load_http.txt", '/api/regime_gate/arbiter ⇒ ok',
     "#272 端点在 r72 之前不存在（404）"),
    ("docs/ops/_r76_post_load_http.txt", 'verdict = "repeat_inside_suppress_window"',
     "#272 fold.verdict 需要 r72 的 core/arbiter_audit.py 在装载"),
    ("docs/ops/_r76_post_load_http.txt", 'state = "ok"',
     "#318/B1 file_status 四态，未装载时读不到"),
    ("docs/ops/_r76_post_load_http.txt", "claimed = true",
     "#288 引擎身份认领，boot 后曾为 11/11 unknown/pid=0"),
    ("docs/ops/_r76_post_load_http.txt", "denominators = dict[3]",
     "#298 drawdown_basis.denominators，未装载时键缺失"),
    ("docs/ops/_r76_post_load_http.txt", 'regime_amplify_allowed = false',
     "#284 放大开关可读，未装载时整块缺失"),
]


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", cwd=ROOT, timeout=30)
    return (r.stdout or "").strip()


def main():
    print("PROBE _r76_load_proof  (READ-ONLY)  NOW=%s" % datetime.now().strftime("%F %T"))

    print("\n===== A 启动打印指纹的可复核性 =====")
    head = run(["git", "rev-parse", "--short", "HEAD"])
    try:
        sys.path.insert(0, ROOT)
        from utils.deploy_utils import get_git_commit
        helper = get_git_commit()
    except Exception as exc:
        helper = "IMPORT_FAILED: %r" % exc
    print("  start.py:380-382 用的同一个 helper get_git_commit() = %s" % helper)
    print("  git rev-parse --short HEAD                        = %s" % head)
    print("  [JUDGE] 两者比的是**此刻的工作树**，不是 17:57:03 那次 boot 装载进内存的版本")
    print("  [JUDGE] boot 时刻的读数 `Git 提交: 2cff46a` 只存在于我当时看到的 start.py 控制台输出")
    stale = 0
    for rel in STDOUT_CANDIDATES:
        p = os.path.join(ROOT, rel)
        if not os.path.exists(p):
            print("    %-28s 不存在" % rel)
            stale += 1
            continue
        m = os.path.getmtime(p)
        fresh = m >= BOOT_EPOCH
        if not fresh:
            stale += 1
        print("    %-28s mtime=%s 晚于本次 boot=%s" % (
            rel, time.strftime("%m-%d %H:%M:%S", time.localtime(m)), fresh))
    print("  [SELF] 候选 stdout 落盘件=%d 其中不来自本次 boot=%d" % (len(STDOUT_CANDIDATES), stale))
    print("  [#330] 装载指纹不落盘 ⇒ 代码装载证明只能靠 B 类行为证据或当时的控制台读数")

    print("\n===== B 行为证明（已在库证据内逐行指认）=====")
    hit = 0
    for rel, needle, why in BEHAVIOR_PROOFS:
        path = os.path.join(ROOT, rel)
        if not os.path.exists(path):
            print("    %-44s 文件缺失 ⇒ 判词作废" % rel)
            continue
        lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
        found = [i + 1 for i, l in enumerate(lines) if needle in l]
        if found:
            hit += 1
            print("    OK   L%-6s %-42s :: %s" % (found[0], needle, why))
        else:
            print("    MISS        %-42s :: %s ⇒ 该项装载未证实" % (needle, why))
    print("  [SELF] 行为标记=%d 命中=%d 未命中=%d" % (len(BEHAVIOR_PROOFS), hit,
                                                    len(BEHAVIOR_PROOFS) - hit))
    # 反证锚点：拿 r70 的入库取证文件同样搜一遍——但该文件是**另一个探针的紧凑渲染**，
    # 缺字段不能当反证（#327 族：字面量判据必须先量过渲染格式）。真正的装载证明走 C。
    old = os.path.join(ROOT, "docs/ops/_r70_probe_postboot.txt")
    if os.path.exists(old):
        t = open(old, encoding="utf-8", errors="replace").read()
        print("  [披露] docs/ops/_r70_probe_postboot.txt 内 6 个字面量命中=%d "
              "（该文件是 r70 另一探针的渲染，字段天然缺失 ⇒ 命中 0 **不可**当反证）"
              % sum(1 for _, n, _w in BEHAVIOR_PROOFS if n in t))

    print("\n===== C 路由存在性证明（比文本标记强：端点由哪个文件注册、该文件哪个提交引入）=====")
    ROUTES = [
        ("/api/regime_gate/arbiter", "dashboard/regime_arbiter_routes.py", "#272（r72 注册该路由）"),
        ("/api/config/file_status", "core/config_file_audit.py", "#318/B1（r75 新增聚合器，路由内 import）"),
    ]
    answered = open(os.path.join(ROOT, BEHAVIOR_PROOFS[0][0]),
                    encoding="utf-8", errors="replace").read()
    ok_cnt = 0
    for ep, mod, why in ROUTES:
        added = run(["git", "log", "--diff-filter=A", "--format=%h|%ad", "--date=iso-strict",
                     "--", mod]).splitlines()
        first = added[-1].split("|") if added else ["?", "?"]
        anc = subprocess.run(["git", "merge-base", "--is-ancestor", first[0], "HEAD"],
                             cwd=ROOT, capture_output=True)
        live = ("==== %s ⇒ ok" % ep) in answered
        if anc.returncode == 0 and live:
            ok_cnt += 1
        print("  %-30s 注册文件=%s 引入=%s(%s) 是 HEAD 祖先=%s 实盘应答 ok=%s :: %s" % (
            ep, mod, first[0], first[1][:10], anc.returncode == 0, live, why))
    print("  [SELF] 路由对=%d 双证齐全=%d（文件在树里只说明代码存在，实盘应答才说明它被装载）"
          % (len(ROUTES), ok_cnt))
    return 0 if (hit == len(BEHAVIOR_PROOFS) and ok_cnt == len(ROUTES)) else 1



if __name__ == "__main__":
    sys.exit(main())
