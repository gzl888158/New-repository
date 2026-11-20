# -*- coding: utf-8 -*-
r"""台账「摘要索引」列结构门禁（#217）。

= 缺陷 =
`docs/ops_action_ledger.md` 顶部索引表每行是 4 列（`时间 | 标题 | 问题 | 处理`），
分隔符是**裸竖线**，而「处理」列里大量使用 `S1|grid`、`AVAX|grid`、
`close_position_blacklisted|manual_override_check` 这类竖线，渲染时列数溢出，
整段内容从表格里掉出去＝读者看不到。

= 实盘 census（2026-11-20 20:5x 起用本文件谓词复算，第 49 轮定稿）=
摘要表 61 行。两个谓词都要注明，否则同一张表会得出两个「畸形率」：
  · 裸计数 `count('|') != 5`（第 48 轮日报 §62 用的就是它）⇒ **5 行**
    （13/14/16/30/45，竖线 10/7/7/6/6）＝ 8.2%。
  · 本门禁的**未转义**计数 `(?<!\\)\|`（`\\|` 在 GFM 里是字面竖线，不分列）⇒ **3 行**
    （13/14/45，未转义竖线 10/7/6）＝ 4.9%，即真正会掉内容的那几行。
第 16/30 行的竖线本就是 `\\|` 写法，是被裸计数冤枉的。混着引用＝要么高估要么低报
本轮修了什么，**每次引用必须带谓词**。

= 门禁 =
未转义的竖线数必须是 5（4 列 + 首尾），且首尾字符都是 `|`。
单元格里确实要写竖线时，写成 `\\|`。

= 用法 =
    ./.venv/Scripts/python.exe scripts/ledger_row_gate.py                 # 体检整本台账
    ./.venv/Scripts/python.exe scripts/ledger_row_gate.py --check-file F  # 新行写进台账前先过闸
"""
from __future__ import annotations

import argparse
import io
import re
import sys

LEDGER = "docs/ops_action_ledger.md"
EXPECTED_PIPES = 5           # 4 列 ⇒ 首 + 3 个分隔 + 尾
UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")
ROW_START = re.compile(r"^\|\s*2026-", re.M)


def audit_row(line: str) -> str | None:
    """返回畸形原因；规范行返回 None。"""
    pipes = len(UNESCAPED_PIPE.findall(line))
    if pipes != EXPECTED_PIPES:
        return f"未转义竖线 {pipes} 个（应为 {EXPECTED_PIPES} 个＝4 列）"
    if not (line.startswith("|") and line.rstrip().endswith("|")):
        return "行首/行尾不是 `|`"
    return None


def audit_ledger(text: str) -> list[tuple[int, str]]:
    bad = []
    for idx, line in enumerate(text.split("\n"), start=1):
        if not ROW_START.match(line):
            continue
        why = audit_row(line)
        if why:
            bad.append((idx, why))
    return bad


def _force_utf8_streams() -> None:
    """判词必须可被机器解码。

    本机控制台默认 cp936：同一句中文判词从命令行跑是 UTF-8、从 pytest 子进程跑是 GBK，
    调用方按 UTF-8 解码就抛 UnicodeDecodeError ⇒ `subprocess` 把那条流置成 None
    ⇒ 「门禁跑不起来」伪装成「门禁通过/失败未知」。诊断 CLI 自己定编码，不继承控制台。
    """
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")


def main(argv=None) -> int:
    _force_utf8_streams()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check-file", metavar="F", help="校验候选行文件（写进台账前先过闸）")
    ap.add_argument("--path", default=LEDGER, help="台账路径（默认 docs/ops_action_ledger.md）")
    args = ap.parse_args(argv)

    target = args.check_file or args.path
    try:
        with io.open(target, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        print(f"FAIL 读不到 {target}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.check_file:
        # 候选文件＝纯一行的新摘要行：整份都按行校验，不要求 2026- 前缀开头之外的格式
        bad = [(i, w) for i, line in enumerate(text.split("\n"), start=1)
                if line.strip().startswith("|") for w in [audit_row(line)] if w]
        rows = len([1 for line in text.split("\n") if line.strip().startswith("|")])
    else:
        bad = audit_ledger(text)
        rows = len(ROW_START.findall(text))

    if bad:
        print(f"FAIL {target}: {rows} 条行，{len(bad)} 条畸形", file=sys.stderr)
        for lineno, why in bad:
            print(f"  line {lineno}: {why}", file=sys.stderr)
        return 1

    print(f"OK   {target}: 结构行 {rows} 条，列结构全部规范（未转义竖线恒为 {EXPECTED_PIPES}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
