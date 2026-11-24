# -*- coding: utf-8 -*-
r"""台账里 **非 docs/ops** 的限定路径引用普查（第 72 轮，#299 作用域延伸的取证前提）。

= 为什么需要这个探针 =
`scripts/ledger_row_gate.py` 的引用谓词作用域是 `docs/ops/`。台账同时点名了大量
`scripts/…`、`core/…`、`services/…` 路径。#299 的原理（引用一个读者打不开的文件＝跨轮记忆
断链）对这些路径同样成立，所以「要不要将门禁扩到非 docs/ops」这一决策**不能拍脑袋**，
必须先量出：① 有几条 ② 其中几条磁盘不存在 ③ 其中几条存在但未入库。

= 本探针自身踩过的两个谓词坑（#289 第 9、10 项） =
1. 第一版用 `git ls-files -- scripts/ops` 取"已入库集合"，于是 `scripts/ledger_row_gate.py`
   这种**仓库根 scripts/ 下**的引用被算成"未入库"⇒ 假阳性。正确口径是**全仓** `git ls-files`：
   判据作用域必须与它查询的集合一致。
2. 第一版对整本文本直接跑「目录/文件.后缀」，于是
   · 「trading.db 76369920B/orders.db 10526720B」（备份大小夹在两个路径之间）被读成路径
     `76369920B/orders.db`；
   · 散文 `main.py/watchdog.py`（两个名字用斜线并列）被读成路径 `main.py/watchdog.py`。
   两类都是我自己的谓词造出来的"假过期"⇒ 改为只认台账的标记法：**反引号跨度内**的路径。

必须用 `-X utf8` 跑（#223 家族），否则 `⇒` 在 cp936 控制台上抛 UnicodeEncodeError。
"""
from __future__ import annotations

import io
import os
import re
import subprocess
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(_REPO_ROOT)

LEDGER = "docs/ops_action_ledger.md"
SUFFIX = r"(?:jsonl|py|ps1|txt|md|json|log|err|csv|html|yaml|yml|db|toml)"  # 长的排前面
GENERATED_TOP = ("data", "logs", "backup", "execution", ".venv", "tmp")

BACKTICK = re.compile(r"`([^`\n]+)`")
# 右边界 `(?![A-Za-z0-9_.])`：少了它，`x.jsonl` 会被 `json` 分支提前收下、读成 `x.json`，
# 于是按一个不存在的文件名判过期（第 72 轮自查出；`data/close_reject_events.jsonl` 即此例）。
PATH_IN_SPAN = re.compile(
    r"((?:[A-Za-z0-9_\-]+[/\\]){1,6}[A-Za-z0-9_.\-]+\." + SUFFIX + r")(?![A-Za-z0-9_.])"
)
NEGATORS = ("不存在", "找不到", "没有", "不在", "未创建", "无此前缀", "误写", "从未", "已删除")


def citations(text: str) -> set[str]:
    """台账里所有反引号跨度内、带目录前缀的路径点名。"""
    out = set()
    for span in BACKTICK.findall(text):
        for tok in PATH_IN_SPAN.findall(span):
            out.add(tok.replace("\\", "/").rstrip(":."))
    return out


def tracked_all() -> set[str]:
    out = subprocess.run(["git", "ls-files"], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=60)
    if out.returncode != 0:
        raise SystemExit(f"git ls-files rc={out.returncode}: {out.stderr[:200]}")
    return {ln.strip().replace("\\", "/") for ln in out.stdout.splitlines() if ln.strip()}


def classify_missing(refs: set[str], text: str) -> tuple[list[str], list[str]]:
    """把"磁盘不存在"分成**反例散文**与**真过期**两桶。

    台账会用一个路径来陈述"它不存在"（r71 那两条 `scripts/ops/stop.py`／
    `scripts/order_mutation_audit.py` 就是这种句子）。存在性谓词看字面，看不出这句话是
    真话——把这种句子判红＝**把真话判红**，正是 #245/#266 假缺席的镜像（假在场）。
    """
    lines = text.split("\n")
    counter, stale = [], []
    for r in sorted(x for x in refs if not os.path.exists(x)):
        hit = any(any(k in ln for k in NEGATORS) for ln in lines if r in ln)
        (counter if hit else stale).append(r)
    return counter, stale


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    text = io.open(LEDGER, encoding="utf-8").read()
    tracked = tracked_all()

    refs = citations(text)
    outside = sorted(r for r in refs if not r.startswith("docs/ops/"))
    missing = [r for r in outside if not os.path.exists(r)]
    untracked = [r for r in outside if os.path.exists(r) and r not in tracked]
    ok = [r for r in outside if os.path.exists(r) and r in tracked]

    print(f"台账反引号限定路径引用：{len(refs)} 条｜非 docs/ops {len(outside)} 条"
          f"｜存在且入库 {len(ok)} ｜存在未入库 {len(untracked)} ｜磁盘不存在 {len(missing)}")
    print(f"门禁作用域内（docs/ops）引用：{len(refs) - len(outside)} 条")

    generated = [r for r in untracked if r.split("/")[0] in GENERATED_TOP]
    followable = [r for r in untracked if r not in generated]
    print(f"存在未入库分类：生成态/轮转态/运行时目录 {len(generated)} 条（按设计不入库）｜"
          f"可提交而未提交的取证脚本 {len(followable)} 条")
    for r in followable:
        print(f"  untracked-citable {r}")

    counter, stale = classify_missing(set(outside), text)
    print("磁盘不存在分类（同一字符串有两种含义，存在性谓词无法区分 ⇒ 这就是不扩面的实证依据）:")
    print(f"  反例散文（句子本身就在说它不存在 ⇒ 判红＝把真话判红）: {len(counter)} 条")
    for r in counter:
        print(f"    counterexample {r}")
    print(f"  真过期/真编造（句子把它当可打开的指针）: {len(stale)} 条")
    for r in stale:
        print(f"    stale          {r}  ← 读者照引用去打会失败")

    print("\n判读：磁盘不存在的限定路径引用与 #299 同形（跨轮记忆断链），"
          "但其中含「史实引用」与「反例散文」两类真话。⇒ 扩面必须分桶："
          "新增行判红，整本台账只报不判（否则复现 r50 更正过的「台账必须脏」反模式）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
