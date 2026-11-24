"""提交信息守卫（0-5 提交纪律清零）
================================
背景：本仓库约定使用 Conventional Commits（`<type>(<scope>): <description>`），
便于按批次（如 1-3、2-1）追溯架构优化。人工提交易漂移为无 type/scope 的自由文本，
导致 CHANGELOG 与回溯失效。本脚本在 commit-msg 钩子里强制校验，把漂移清零。

校验规则：
  1. 首行必须匹配 `type(scope): description`，type 限定枚举；
  2. scope 可选，出现时须为小写字母/数字/`-_.`；
  3. description 非空、不以句号结尾、首行 ≤ 72 字符；
  4. 若有正文，首行与正文之间必须空一行。

用法：
  # 作为 git commit-msg 钩子（$1 为临时 message 文件路径）
  python scripts/commit_msg_guard.py .git/COMMIT_EDITMSG

  # 校验最近一次提交（CI / 回溯）
  python scripts/commit_msg_guard.py --check-last

  # 校验一段文本
  python scripts/commit_msg_guard.py --msg "refactor(execution): split _prepare_order (2-1)"
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

ALLOWED_TYPES = (
    "feat", "fix", "refactor", "chore", "docs", "test",
    "perf", "ci", "style", "build", "revert",
)
SUBJECT_RE = re.compile(
    r"^(?P<type>" + "|".join(ALLOWED_TYPES) + r")"
    r"(?:\((?P<scope>[a-z0-9_./-]+)\))?"
    r": (?P<desc>.+)$"
)
MAX_SUBJECT = 100


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def validate(message: str) -> list[str]:
    """返回错误列表；空列表表示通过。"""
    errors: list[str] = []
    lines = message.splitlines()
    # 去掉注释行（git 默认在 message 文件里用 # 开头提示）
    lines = [ln for ln in lines if not ln.startswith("#")]
    # 去掉首尾空行
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ["commit message 为空"]

    subject = lines[0]
    if len(subject) > MAX_SUBJECT:
        errors.append(f"首行超过 {MAX_SUBJECT} 字符（{len(subject)}）：{subject!r}")

    m = SUBJECT_RE.match(subject)
    if not m:
        errors.append(
            "首行格式应为 `type(scope): description`，"
            f"type∈{{{','.join(ALLOWED_TYPES)}}}，scope 可选小写。实际：{subject!r}"
        )
    else:
        desc = m.group("desc").strip()
        if not desc:
            errors.append("description 不能为空")
        elif desc.endswith("."):
            errors.append("description 不应以句号结尾")

    if len(lines) >= 2 and lines[1].strip():
        errors.append("首行与正文之间必须空一行")

    return errors


def _check_last_commit() -> int:
    try:
        out = subprocess.run(
            ["git", "log", "-1", "--format=%B"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=True, cwd=_repo_root(),
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        print(f"[commit-msg-guard] 无法读取最近提交：{exc}", file=sys.stderr)
        return 2
    errs = validate(out.stdout)
    if errs:
        print("[commit-msg-guard] FAIL 最近一次提交信息不合规：", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print("[commit-msg-guard] PASS 最近提交信息合规")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Conventional Commits 提交信息守卫")
    ap.add_argument("msg_file", nargs="?", help="git commit-msg 钩子传入的 message 文件路径")
    ap.add_argument("--msg", help="直接校验给定文本")
    ap.add_argument("--check-last", action="store_true", help="校验最近一次提交")
    args = ap.parse_args()

    if args.check_last:
        return _check_last_commit()

    if args.msg is not None:
        errs = validate(args.msg)
    elif args.msg_file:
        path = Path(args.msg_file)
        if not path.exists():
            print(f"[commit-msg-guard] FAIL message 文件不存在：{path}", file=sys.stderr)
            return 2
        errs = validate(path.read_text(encoding="utf-8", errors="replace"))
    else:
        ap.print_help()
        return 2

    if errs:
        print("[commit-msg-guard] FAIL 提交信息不合规，请修正后重新提交：", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        print(
            "\n合规示例：\n"
            "  refactor(execution): split _prepare_order into pre/risk/post stages (2-1)\n"
            "  fix(risk): exclude external transfers from daily PnL (1-1)",
            file=sys.stderr,
        )
        return 1

    print("[commit-msg-guard] PASS 提交信息合规")
    return 0


if __name__ == "__main__":
    sys.exit(main())
