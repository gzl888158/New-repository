# -*- coding: utf-8 -*-
r"""#299 取证面普查（第72轮）——台账点名的证据文件，门禁正则**认得几条、漏了几条**。

= 为什么需要这个探针 =
第 71 轮的结论是「台账引用 5 未入库 / 3 不存在」，但那个数字本身是**人工扫的**。
本轮把谓词写进 `scripts/ledger_row_gate.py --evidence` 之后，第一件事必须是自证：
如果门禁的引用正则比台账里真实写法窄，那么「OK 14 条全部闭合」就是一句假话
（#245/#263/#266 假缺席同一课——门禁命中数 ≠ 普查候选数时，绿灯没有意义）。

= 判读口径 =
`EVIDENCE_REF`（严格：`docs/ops/<文件名>.<后缀>`）＋ `BARE_REF`（反引号裸文件名，
**唯一命中** `docs/ops/` 才算）＝门禁**会判红**的那批。
`LOOSE_REF`（任何以 `docs/ops` 开头的 token）＝台账里**读者会去找**的那批。
差值＝门禁看不见的引用 ⇒ 必须量化；`SHORTHAND`（含 `*`/`{}`）＝门禁判红但**无法核对内容**，
本轮已把台账里唯一一条 brace 简写拆成逐个全限定点名（它的一个展开根本不存在）。
不落在 docs/ops 的裸 token 数＝本门禁的已知盲区（编造的证据文件名与散文无法区分），只报不判。

必须用 `-X utf8` 跑，否则判词里的 `⇒` 在 cp936 控制台上抛 UnicodeEncodeError
（#223 家族），坏门禁伪装成「跑不起来」。
"""
from __future__ import annotations

import io
import os
import re
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(_REPO_ROOT, "scripts"))
os.chdir(_REPO_ROOT)   # 台账与证据路径都是相对仓库根的，#264「相对量换 CWD 就读到另一份文件」

# `scripts` 不是包（没有 __init__.py），所以按模块名直接 import 门禁本体
from ledger_row_gate import (  # noqa: E402
    BARE_REF, EVIDENCE_DIR, EVIDENCE_REF, LOOSE_REF, referenced_evidence, tracked_paths,
)

LEDGER = "docs/ops_action_ledger.md"
SUFFIX = re.compile(r"\.(?:txt|md|json|jsonl|log|err|ps1|py|csv|html|db)$")


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    text = io.open(LEDGER, encoding="utf-8").read()

    strict, shorthands = referenced_evidence(text)
    loose_tokens = set(LOOSE_REF.findall(text))
    # 只保留「看起来是一个文件名」的宽松 token：带后缀、且不是 `docs/ops/` 目录本身
    loose_files = {t for t in loose_tokens if SUFFIX.search(t)}
    invisible = sorted(loose_files - strict)

    # 反引号里的裸文件名：分「唯一命中 docs/ops ⇒ 门禁按 BARE_REF 计入」与
    # 「不命中 ⇒ 无法与散文区分」两桶。后者是本门禁**已知盲区**，必须量化而不是不提。
    bare_all = set(BARE_REF.findall(EVIDENCE_REF.sub(" ", text)))
    resolved, unresolved = _bare_split(bare_all)

    tracked, git_error = tracked_paths(sorted(loose_files))
    missing = sorted(t for t in loose_files if not os.path.exists(t))
    untracked = sorted(t for t in loose_files if tracked is not None and t not in tracked)
    disk_untracked = _disk_untracked_inventory()

    print(f"台账 {LEDGER}：docs/ops 引用 token（宽松）= {len(loose_files)} 条，"
          f"门禁识别 = {len(strict)} 条（含裸文件名 {len(resolved)} 条），"
          f"简写引用 {len(shorthands)} 条")
    print(f"简写引用（{len(shorthands)} 条，门禁判红）:")
    for tok in sorted(shorthands):
        print(f"  unresolvable {tok}")
    print(f"门禁看不见的 docs/ops 引用（{len(invisible)} 条）:")
    for tok in invisible:
        print(f"  invisible  {tok}")
    print(f"裸文件名唯一命中 docs/ops（{len(resolved)} 条，门禁已计入）:")
    for tok in sorted(resolved):
        print(f"  bare-ok    {tok}  存在={os.path.exists(tok)}")
    print(f"已知盲区：不落在 docs/ops 的裸反引号文件名 = {len(unresolved)} 个 token"
          f"（散文/源码名/编造的证据名三者无法区分 ⇒ 门禁抓不到编造的证据文件名）")
    print(f"磁盘不存在（{len(missing)} 条）:")
    for tok in missing:
        print(f"  missing    {tok}  被门禁识别={tok in strict}")
    print(f"存在但未入库（{len(untracked)} 条）:")
    for tok in untracked:
        print(f"  untracked  {tok}  被门禁识别={tok in strict}")
    print(f"docs/ops 磁盘 {disk_untracked['files']} 个文件，其中未入库 "
          f"{disk_untracked['untracked']} 个（未点名引用也要入库，否则下一轮同样考古）")
    if git_error:
        print(f"git 无法核对: {git_error}")
        return 2
    return 0


def _bare_split(bare: set[str]) -> tuple[set[str], set[str]]:
    """把裸文件名分成「唯一命中 docs/ops」和「无法归属」。"""
    try:
        listing = set(os.listdir(EVIDENCE_DIR))
    except OSError:
        listing = set()
    resolved = {f"{EVIDENCE_DIR}/{n}" for n in bare if n in listing and not os.path.exists(n)}
    return resolved, {n for n in bare if f"{EVIDENCE_DIR}/{n}" not in resolved}


def _disk_untracked_inventory() -> dict:
    try:
        listing = os.listdir(EVIDENCE_DIR)
    except OSError:
        return {"files": 0, "untracked": 0}
    tracked, err = tracked_paths([f"{EVIDENCE_DIR}/{f}" for f in listing])
    if err or tracked is None:
        return {"files": len(listing), "untracked": -1}
    return {"files": len(listing),
            "untracked": len([f for f in listing if f"{EVIDENCE_DIR}/{f}" not in tracked])}


if __name__ == "__main__":
    sys.exit(main())
