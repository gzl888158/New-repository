# -*- coding: utf-8 -*-
"""#322 改前红证的重放器：把 HEAD 版本的 `core/adaptive_audit.py` 注入 sys.modules 后再跑测试。

为什么要这个脚本而不是「改前跑一次」：#322 的修复已经写进工作树，红证时刻没有留档；而实盘引擎
就从这个工作树加载代码，用 `git stash` / 临时回退文件去重放红证，等于在活着的交易进程旁边
短暂换回旧代码——万一观察窗内发生计划外重启，装载的就是被临时退回去的版本。资金安全优先于
取证便利，所以这里**不动工作树**：从 `git show HEAD:` 取旧源码，编译成模块塞进 `sys.modules`，
再用 in-process `pytest.main` 跑同一份测试文件。

诚实口径（每条带分母，#309/#327）：
- 旧源码必须**真的被取到**（字节数 > 0、能编译），否则「红」可能来自夹具失败而不是旧码；
- 正证：注入的模块里 `criterion_absence_reading` 相关实现**不存在**（这是「旧」的定义），
  工作树版本里**存在**（这是「新」的定义）——两者必须相反，不然红证是空的；
- 汇总行必须唯一（`候选集大小`），并且红数 > 0，否则本次重放不算改前证据。
"""
from __future__ import annotations

import io
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TARGET = "core/adaptive_audit.py"
TEST_FILE = os.path.join("tests", "unit", "test_r77_reverse_conclusion_322.py")
#: 判据锚点：#322 的三态读数只存在于修复后的版本里。
FIX_MARKER = "criterion_absence_reading"


def _git_show(rev: str) -> bytes:
    proc = subprocess.run(["git", "show", f"{rev}:{TARGET}"], cwd=REPO, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git show 失败 rc={proc.returncode}: {proc.stderr.decode('utf-8', 'replace')}")
    return proc.stdout


def seed(rev: str) -> dict:
    """把 `rev` 版本的 TARGET 装成 `core.adaptive_audit`，返回注入自证。"""
    old_src_bytes = _git_show(rev)
    old_src = old_src_bytes.decode("utf-8-sig")
    with open(os.path.join(REPO, TARGET), "rb") as fh:
        work_src = fh.read().decode("utf-8-sig")
    proof = {
        "rev": rev,
        "old_bytes": len(old_src_bytes),
        "old_parses": True,
        "old_has_marker": FIX_MARKER in old_src,
        "work_has_marker": FIX_MARKER in work_src,
    }
    if not old_src.strip():
        raise RuntimeError("#322 红证重放失败：HEAD 版本源码为空——空分母不能宣布任何红")
    try:
        code = compile(old_src, os.path.join(REPO, TARGET), "exec")
    except SyntaxError as e:
        proof["old_parses"] = False
        raise RuntimeError(f"#322 红证重放失败：HEAD 版本不可解析：{e}") from e
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    import core  # noqa: F401  (包必须先存在，属性查找才走得到被注入的子模块)
    import types

    mod = types.ModuleType("core.adaptive_audit")
    mod.__file__ = os.path.join(REPO, TARGET)
    sys.modules["core.adaptive_audit"] = mod
    setattr(core, "adaptive_audit", mod)
    exec(code, mod.__dict__)
    proof["injected_symbols"] = sum(1 for k in mod.__dict__ if not k.startswith("__"))
    proof["has_collect"] = callable(getattr(mod, "collect_adaptive_audit", None))
    return proof


def main() -> int:
    out = sys.stdout
    if hasattr(out, "buffer"):
        out = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    proof = seed("HEAD")
    print(f"[SEED] rev={proof['rev']} bytes={proof['old_bytes']} "
          f"parses={proof['old_parses']} symbols={proof['injected_symbols']} "
          f"has_collect={proof['has_collect']}", file=out)
    print(f"[SEED] marker「{FIX_MARKER}」 old={proof['old_has_marker']} "
          f"worktree={proof['work_has_marker']} —— 必须一真一假，否则红证与旧码无关", file=out)
    if proof["old_has_marker"] == proof["work_has_marker"]:
        print("[VOID] 正证不成立：注入的旧码与工作树在判据锚点上同形 ⇒ 本次重放不能作改前证据",
              file=out)
        return 2
    import pytest

    sys.stdout.flush()
    rc = pytest.main(["-q", "--timeout=120", "-p", "no:cacheprovider", TEST_FILE])
    # 重定向到文件时 sys.stdout 是块缓冲的：不显式 flush，pytest 的失败明细与汇总行
    # 会排在下一行（本脚本自己的 print）之后甚至丢失，取证文件就只剩半截（#223/#327 家族）。
    sys.stdout.flush()
    sys.stderr.flush()
    print(f"[PYTEST-RC] {rc}", file=out)
    print("[NOTE] 本文件是 HEAD 版 core/adaptive_audit.py 的重放红证，未改动工作树。", file=out)
    out.flush()
    return int(rc)


if __name__ == "__main__":
    raise SystemExit(main())
