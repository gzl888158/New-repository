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
    ./.venv/Scripts/python.exe scripts/ledger_row_gate.py --evidence      # 只查取证面闭合（#299）

= #299：台账引用的证据文件必须存在且入库 =
第 71 轮收口时发现「台账说证据在 `docs/ops/_r71_*.txt`，实际 5 个未入库、3 个根本不存在」。
索引表是这套系统的**唯一跨轮记忆**，引用一个不存在的文件＝下一轮按引用去复核会读成
「证据消失了 ⇒ 缺陷复现」，而真相只是没人 `git add`（#245/#263 假缺席同一课）。
所以引用面也是谓词：`docs/ops/<文件名>` 必须在磁盘上存在，并且被 git 跟踪。

第 72 轮把「核对不了」本身做成判据（而不是像 r71 那样"只计数不判红"），因为实盘查出两类：
  · **简写引用**（含 `*` 或 `{a,b}`）——读者无法逐条打开。台账里那一条
    `docs/ops/_r71_{262,263_264,285_287,288,289}_pre_fix.txt` 的第 4 个展开
    （`_r71_288_289_pre_fix.txt`）**磁盘上不存在**：真实证据是 `_r71_288_pre_fix.txt` 与
    `_r71_289_pre_fix.txt` 两份。⇒ 简写不只是"核对不了"，它还能凭空造出一个不存在的文件名
    而**看起来**是核对过的。已改成逐个全限定点名，并把 `unresolvable` 非空计入判红。
  · **裸文件名引用**（`` `_r70_regression.txt` `` 不带目录）——严格式看不见它。实测台账里
    15 条这种引用**唯一命中** `docs/ops/`，所以按「在 docs/ops 里存在且不在仓库根」解析。

已知盲区（如实记录，不假装闭合）：**磁盘上不存在的裸文件名无法与散文区分**
（`main.py`、`risk_status.json` 同样是不带目录的反引号 token），所以本门禁只能抓到
"能解析到 docs/ops 的裸引用"，抓不到"编造的裸文件名"。量它的探针：
`scripts/ops/_r72_evidence_ref_probe.py`。

= 第 72 轮：作用域为什么**不**扩到全仓（`scripts/ops` 只进"新增行"这一侧）=
普查探针 `scripts/ops/_r72_outside_citation_census_probe.py` 实测台账限定路径引用 238 条
（非 docs/ops）＋ 25 条（docs/ops），其中磁盘不存在 29 条、存在但未入库 23 条。逐条分类后：
  · **反例散文**——台账把路径当作"不存在的那个东西"来陈述，本身是真话。例：
    「`scripts/ops/stop.py` 在本树不存在——无前缀搜索命中的是另一…」(line 1048)、
    「本轮前段按 `scripts/order_mutation_audit.py` 找不到脚本」(line 779)。
    ⇒ 把存在性谓词套到它们上＝**把真话判红**（#245/#266 假缺席的镜像：假在场）。
  · **生成态与轮转态**——`data/*.json`、`data/*.db`、`logs/*.log`、`backup/**`：
    实盘运行物，gitignore 是有意的，且会随轮转消失。要求"存在∧入库"既做不到也不该做。
  · **真过期**——归档改名后未校正的引用，实测 1 条（`_fix_125_cancel_manual_algos.py`
    现在 `scripts/ops/archive/`）。
所以整本台账的**棘轮**仍限 `docs/ops`（取证目录，rc=0 已被证），而 `scripts/ops` 的
全限定引用只在**新增行**这一侧判（`--check-file` 只看得到本行，看不到史实与反例）。
两侧之差由 `--evidence` 每次运行打成**只报不判**的一行，边界由机器复述而不是由我记着。
"""
from __future__ import annotations

import argparse
import io
import os
import re
import sys

LEDGER = "docs/ops_action_ledger.md"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXPECTED_PIPES = 5           # 4 列 ⇒ 首 + 3 个分隔 + 尾
UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")
ROW_START = re.compile(r"^\|\s*2026-", re.M)


def _citation_root(target: str) -> str:
    """相对引用（`docs/ops/…`）的解析根＝从目标文件往上第一个含 `docs/` 的目录，兜底仓库根。

    #442：谓词一直按 **CWD** 解析相对引用（in-process 测试靠这个换沙箱根，那侧不改），
    于是「从哪个目录调用 CLI」会改变门禁的答案而不是改变事实。实盘现场：
    `tests/unit/test_process_scope.py` 收集期 `from start import BASE_DIR` 被
    `scripts/start.py` 同名抢走（本文件把 `scripts/ops` 放进 sys.path，命中谁取决于收集顺序），
    那个 launcher 的 import 期 `os.chdir` 把整个 pytest 进程搬进 `…/okx_quant_trading/scripts`，
    随后 `--evidence` 把 **99 条磁盘上真实存在**的引用全报成 `missing`＝假红，
    而 `--check-file` 那一侧同根，同样会答非所问。
    """
    cur = os.path.dirname(os.path.abspath(target))
    while True:
        if os.path.isdir(os.path.join(cur, "docs")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return REPO_ROOT
        cur = parent


def audit_row(line: str) -> str | None:
    """返回畸形原因；规范行返回 None。"""
    pipes = len(UNESCAPED_PIPE.findall(line))
    if pipes != EXPECTED_PIPES:
        return f"未转义竖线 {pipes} 个（应为 {EXPECTED_PIPES} 个＝4 列）"
    if not (line.startswith("|") and line.rstrip().endswith("|")):
        return "行首/行尾不是 `|`"
    return None


# ── #299：取证面闭合（引用存在 ∧ 已入库 ∧ 可逐条核对）───────────────────
# 后缀**长的排前面**（jsonl 先于 json）＋ 每个引用式都带右边界 `(?![A-Za-z0-9_.])`：
# 缺右边界时 `docs/ops/_x.jsonl` 会被 `json` 分支提前收下、读成 `_x.json`⇒ 按一个不存在的
# 文件名判红（第 72 轮自查出的自造缺陷，与 #289「谓词比事实宽/窄」同族；散文里跑 findall
# 没有闭合反引号来逼出回溯，所以边界必须显式）。
EXT = r"(?:jsonl|txt|md|json|log|err|ps1|py|csv|html|db|toml)"
REF_TAIL = r"(?![A-Za-z0-9_.])"
EVIDENCE_REF = re.compile(
    r"docs[/\\]ops[/\\][A-Za-z0-9_.\-]+\." + EXT + REF_TAIL
)
# 宽松口径：任何以 `docs/ops` 开头的 token（读者会照着去找的那些）。
# 门禁只认严格式，所以**两者之差**必须能被探针量出来（`scripts/ops/_r72_evidence_ref_probe.py`）：
# 差值非空＝门禁有看不见的引用，那句「全部闭合」就不能引用（#245 假缺席同一课）。
LOOSE_REF = re.compile(r"docs[/\\]ops[/\\][^\s|)\]`，。；:]*")
# 简写引用：读者（和门禁）都无法逐条打开 ⇒ 判红，不再"只计数不判红"（r71 的口径已被
# `_r71_288_289_pre_fix.txt` 这个不存在的展开证伪）。
SHORTHAND_REF = re.compile(r"docs[/\\]ops[/\\][^\s|)\]`，。；]*[*{][^\s|)\]`，。；]*")
# 裸文件名（不带目录）唯一命中 docs/ops 时也算一条引用——严格式原本看不见这 15 条。
BARE_REF = re.compile(r"`([A-Za-z0-9_.\-]+\." + EXT + r")`")
EVIDENCE_DIR = "docs/ops"
# 本轮探针/脚本的全限定引用：只在**新增行**这一侧判存在性（理由见模块头）。
SCRIPT_REF = re.compile(r"scripts[/\\]ops[/\\][A-Za-z0-9_.\-]+\." + EXT + REF_TAIL)


def _bare_citations(text: str) -> set[str]:
    """去掉全限定引用后，把反引号里的裸文件名按「只在 docs/ops 里存在」解析。

    解析条件是**唯一命中**：仓库根同名存在（`main.py`、`config.yaml` 这类）就不算证据引用，
    否则整本台账会被散文误判（已知盲区：不存在的裸文件名无法与散文区分）。
    """
    try:
        listing = set(os.listdir(EVIDENCE_DIR))
    except OSError:
        return set()
    out = set()
    for name in BARE_REF.findall(EVIDENCE_REF.sub(" ", text)):
        if name in listing and not os.path.exists(name):
            out.add(f"{EVIDENCE_DIR}/{name}")
    return out


def referenced_evidence(text: str, *, row_scope: bool = False) -> tuple[set[str], set[str]]:
    """台账/候选行里点名的证据文件，以及**无法逐条核对**的简写引用原文。

    `row_scope=True`（写新行前的闸）把 `scripts/ops/…` 的探针引用一并纳入存在性检查；
    整本台账的棘轮（`row_scope=False`）只看 `docs/ops`——史实行里既有"生成态文件"也有
    "把不存在当结论"的反例散文，对它们判红＝奖励不写（模块头第 72 轮那节）。
    """
    names = set(EVIDENCE_REF.findall(text))
    if row_scope:
        names |= set(SCRIPT_REF.findall(text))
    shorthands = {s.rstrip("、,，。") for s in SHORTHAND_REF.findall(text)}
    return names | _bare_citations(text), shorthands


def outside_scope_inventory(text: str) -> dict:
    """门禁**看不见**的那一侧有多少条：只报不判，让边界每次运行都被机器复述。"""
    names = {n.replace("\\", "/") for n in SCRIPT_REF.findall(text)}
    return {"scripts_ops": len(names),
            "missing": sorted(n for n in names if not os.path.exists(n))}


def tracked_paths(paths: list[str]) -> tuple[set[str] | None, str | None]:
    """一次 `git ls-files` 问完全部候选。

    不逐条 `--error-unmatch`：那是 N 次进程创建，且 git 的错误文案按平台语言变（#223
    「判词必须可被机器解码」）。git 问不成时返回 `None`＝**无法核对**，不得折成「全没入库」。
    """
    if not paths:
        return set(), None
    try:
        import subprocess

        out = subprocess.run(
            ["git", "ls-files", "--", *sorted(paths)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 - git 不可用属环境缺失，必须与「未入库」分开报
        return None, f"{type(exc).__name__}: {exc}"
    if out.returncode != 0:
        return None, f"git ls-files rc={out.returncode}: {(out.stderr or '').strip()[:200]}"
    return {ln.strip().replace("\\", "/") for ln in out.stdout.splitlines() if ln.strip()}, None


def committed_paths(paths: list[str]) -> tuple[set[str] | None, str | None]:
    """`git ls-tree -r HEAD`——**已在历史里**的集合（与 index 的「已跟踪」是两个答案）。

    第 72 轮自我更正的起因：`tracked_paths` 走 `git ls-files`＝**index**，所以 `git add`
    就足以让门禁说"已入库"。我据此把台账写成「66 份证据已提交」，实测它们只是**暂存**
    （HEAD 里 76 个、index 里 142 个）。⇒ 「能找到」有两个时刻，必须分开量（#263 折叠口径
    同一课）。暂存未提交**不判红**：本仓库的次序是「提交→门禁→全量回归→台账行→再提交」，
    对刚写的行判红会造出"必须先提交才能测"的循环，而带循环的门禁一定会被绕（#222/#132 同族）。
    """
    if not paths:
        return set(), None
    try:
        import subprocess

        out = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 - 与「未提交」分开报
        return None, f"{type(exc).__name__}: {exc}"
    if out.returncode != 0:
        return None, f"git ls-tree rc={out.returncode}: {(out.stderr or '').strip()[:200]}"
    listing = {ln.strip().replace("\\", "/") for ln in out.stdout.splitlines() if ln.strip()}
    return {p for p in paths if p in listing}, None


def audit_evidence(text: str, *, row_scope: bool = False) -> dict:
    """引用面谓词：每条证据点名都要 ①磁盘存在 ②被 git 跟踪 ③可逐条核对（非简写）。"""
    names, shorthands = referenced_evidence(text, row_scope=row_scope)
    missing = sorted(n for n in names if not os.path.exists(n))
    tracked, git_error = tracked_paths(sorted(names))
    # 「不存在」已经由 missing 解释，不再重复计入 untracked：两个桶必须互斥，
    # 否则同一份引用报两次，读起来像两条独立缺陷（#263 折叠口径同一课）。
    untracked = sorted(n for n in names
                       if tracked is not None and n not in tracked and os.path.exists(n))
    in_head, head_error = committed_paths(sorted(n for n in names if n in tracked)) \
        if tracked is not None else (None, None)
    staged_only = sorted(n for n in names if tracked is not None and in_head is not None
                         and n in tracked and n not in in_head and os.path.exists(n))
    unresolvable = sorted(shorthands)
    return {
        "referenced": len(names),
        "unresolvable": unresolvable,
        "missing": missing,
        "untracked": untracked,
        "staged_only": staged_only,
        "git_error": git_error or head_error,
        "outside": outside_scope_inventory(text),
        "ok": (not missing and not untracked and not unresolvable and git_error is None),
    }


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
    ap.add_argument("--evidence", action="store_true",
                    help="只查 #299 取证面闭合（引用存在 ∧ 已入库），不查列结构")
    args = ap.parse_args(argv)

    # #442：先把根钉死再干活——CLI 不得回答「恰好从当前目录看」的那份事实。
    raw = args.check_file or args.path
    # 没传 `--path` 时那个默认值指的就是本仓库的台账，不该按调用方目录猜。
    target = os.path.join(REPO_ROOT, LEDGER) if raw == LEDGER else os.path.abspath(raw)
    target = os.path.normpath(target)   # 判词里印的是读者要照抄的路径，别留混合分隔符
    try:
        os.chdir(_citation_root(target))
    except OSError:
        pass          # 根目录都进不去＝后面的读取自己会报「读不到」，不在这里吞掉判据
    try:
        with io.open(target, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        print(f"FAIL 读不到 {target}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.evidence:
        ev = audit_evidence(text)
        print(f"取证面 {target}: 点名引用 {ev['referenced']} 条"
              f"（无法逐条核对的简写引用 {len(ev['unresolvable'])} 条）")
        if ev["staged_only"]:
            print(f"NOTE 已 `git add` 但**尚未提交**（HEAD 里找不到，下一轮从历史取不到）"
                  f" {len(ev['staged_only'])} 条——本仓库次序允许，收口提交前必须归零: "
                  f"{', '.join(ev['staged_only'][:5])}"
                  f"{' …' if len(ev['staged_only']) > 5 else ''}", file=sys.stderr)
        if ev["git_error"]:
            print(f"FAIL git 不可用 ⇒ 入库状态**无法核对**（不是「未入库」）: {ev['git_error']}",
                  file=sys.stderr)
            return 2
        if ev["unresolvable"]:
            print(f"FAIL 简写引用 {len(ev['unresolvable'])} 条：读者无法逐条打开，"
                  f"门禁也无法证明它存在（r71 的 brace 展开就凭空造过一个文件名）:", file=sys.stderr)
            for name in ev["unresolvable"]:
                print(f"  unresolvable {name}", file=sys.stderr)
        if ev["missing"]:
            print(f"FAIL 引用了不存在的证据 {len(ev['missing'])} 条:", file=sys.stderr)
            for name in ev["missing"]:
                print(f"  missing  {name}", file=sys.stderr)
        if ev["untracked"]:
            print(f"FAIL 引用了未入库的证据 {len(ev['untracked'])} 条:", file=sys.stderr)
            for name in ev["untracked"]:
                print(f"  untracked {name}", file=sys.stderr)
        if ev["missing"] or ev["untracked"] or ev["unresolvable"] or ev["git_error"]:
            return 1
        print(f"OK   {target}: {ev['referenced']} 条点名证据全部存在、已被 git 跟踪（index 口径）、"
              f"可逐条核对"
              + (f"——其中 {len(ev['staged_only'])} 条只在 index、不在 HEAD，收口提交前必须归零"
                 if ev["staged_only"] else "（且已在 HEAD 中的条数＝"
                 f"{ev['referenced'] - len(ev['staged_only'])}）"))
        out = ev["outside"]
        print(f"边界（只报不判，理由见本文件 docstring）：台账引用 `scripts/ops/` 探针 "
              f"{out['scripts_ops']} 条，其中磁盘不存在 {len(out['missing'])} 条"
              f"{'：' + ', '.join(out['missing']) if out['missing'] else ''}"
              f"——新增行会判红，史实行不判（反例散文与生成态文件无法与过期引用区分）")
        return 0

    if args.check_file:
        # 候选文件＝纯一行的新摘要行：整份都按行校验，不要求 2026- 前缀开头之外的格式
        bad = [(i, w) for i, line in enumerate(text.split("\n"), start=1)
                if line.strip().startswith("|") for w in [audit_row(line)] if w]
        rows = len([1 for line in text.split("\n") if line.strip().startswith("|")])
        # row_scope：新写的行必须把自己点名的 `scripts/ops/` 探针也带上，
        # 否则下一轮照引用去找＝又一条断链（r71 那 5 个未入库文件的形态）。
        ev = audit_evidence(text, row_scope=True)
        # 候选行**引用了磁盘上不存在的文件**＝当场判红：证据得先有，才谈得上引用。
        # 「还没入库」不判红——行与其证据文件本来就在同一个提交里落地。
        for name in ev["missing"]:
            bad.append((0, f"引用了不存在的证据文件 docs 路径 {name}"))
        for name in ev["unresolvable"]:
            bad.append((0, f"简写引用无法逐条核对（须逐个全限定点名）: {name}"))
        if ev["untracked"]:
            print(f"NOTE 候选行引用 {len(ev['untracked'])} 条尚未入库的证据"
                  f"（请与本行同一提交 `git add`，否则 #299 会在整本体检时判红）: "
                  f"{', '.join(ev['untracked'][:5])}", file=sys.stderr)
        if ev["git_error"]:
            print(f"NOTE 入库状态无法核对: {ev['git_error']}", file=sys.stderr)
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
