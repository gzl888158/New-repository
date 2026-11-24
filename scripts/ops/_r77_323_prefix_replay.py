# -*- coding: utf-8 -*-
"""#323 改前红证的重放器：把 HEAD 版 `data/redis_cache.py` 注入后再跑同一份测试。

为什么重放而不是「改前跑一次」：#323 的出声接线已经写进工作树，红证时刻没留档；而实盘引擎就从这个
工作树加载代码，用 `git stash`／临时回退文件去重放红证，等于在活着的交易进程旁边短暂换回旧代码——
万一观察窗内发生计划外重启，装载的就是被临时退回去的版本。资金安全优先于取证便利，所以不动工作树
（#322 重放脚本同一手法）：`git show HEAD:` 取旧源码 → 编译注入 `sys.modules` → in-process
`pytest.main` 跑同一份测试。

两条腿都要指向旧码，少一条就是半真半假的红：
- **行为腿**：`sys.modules["data.redis_cache"]` 换成 HEAD 编译出的模块，测试里 `RedisCache(...)`
   构造的就是旧类；
- **静态腿**：探针的判据对象默认是工作树文件，所以把 `OKQUANT_R77_323_TARGET` 指到 HEAD 源码的
   临时副本——否则「无声出口 = 2」这类判词读的还是新码，红证会假少几根。

诚实口径（每条带分母，#309/#327）：
- HEAD 源码必须真的取到（字节数 > 0、能编译），否则「红」可能来自夹具失败而不是旧码；
- 正证：注入模块**没有** `_note_signal_drop` / `signal_drop_stats`，工作树**有** —— 必须相反，
  否则本次重放与改前形态无关，直接退 `[VOID]`；
- 静态腿指向的临时文件必须可解析且 `func_found=True`，即判据在旧码上是**跑通了**而不是读不到；
- 汇总行必须唯一，红数必须 > 0，否则不算改前证据。
"""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import types

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TARGET = "data/redis_cache.py"
TEST_FILE = os.path.join("tests", "unit", "test_r77_drop_visibility_323.py")
#: 判据锚点：出声辅助与只读出口只存在于修复后的版本里。
FIX_MARKERS = ("_note_signal_drop", "signal_drop_stats")


def _git_show(rev: str) -> bytes:
    proc = subprocess.run(["git", "show", f"{rev}:{TARGET}"], cwd=REPO, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git show 失败 rc={proc.returncode}: "
            f"{proc.stderr.decode('utf-8', 'replace')}")
    return proc.stdout


def seed(rev: str, tmp_dir: str) -> dict:
    """把 `rev` 版本的 TARGET 装成 `data.redis_cache`，并让探针也指向该版本。"""
    old_bytes = _git_show(rev)
    old_src = old_bytes.decode("utf-8-sig")
    with open(os.path.join(REPO, TARGET), "rb") as fh:
        work_src = fh.read().decode("utf-8-sig")
    if not old_src.strip():
        raise RuntimeError("#323 红证重放失败：HEAD 版本源码为空——空分母不能宣布任何红")
    try:
        code = compile(old_src, os.path.join(REPO, TARGET), "exec")
    except SyntaxError as e:
        raise RuntimeError(f"#323 红证重放失败：HEAD 版本不可解析：{e}") from e

    # 静态腿：HEAD 源码落一份临时副本，探针按它判「无声出口 / 原因词表 / 出声方法」。
    head_copy = os.path.join(tmp_dir, "redis_cache_HEAD.py")
    with open(head_copy, "w", encoding="utf-8") as fh:
        fh.write(old_src)
    os.environ["OKQUANT_R77_323_TARGET"] = head_copy

    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    import data  # noqa: F401  (包先存在，`from data.redis_cache import ...` 才会命中注入项)

    mod = types.ModuleType("data.redis_cache")
    mod.__file__ = os.path.join(REPO, TARGET)
    sys.modules["data.redis_cache"] = mod
    setattr(data, "redis_cache", mod)
    exec(code, mod.__dict__)

    cls = mod.__dict__.get("RedisCache")
    return {
        "rev": rev,
        "old_bytes": len(old_bytes),
        "head_copy": head_copy,
        "injected_symbols": sum(1 for k in mod.__dict__ if not k.startswith("__")),
        "class_found": cls is not None,
        "old_has_markers": [m for m in FIX_MARKERS if hasattr(cls, m)] if cls else [],
        "work_has_markers": [m for m in FIX_MARKERS if m in work_src] if work_src else [],
    }


def probe_self_proof(tmp_dir: str) -> dict:
    """静态腿自证：探针在 HEAD 副本上要真跑通（func_found 且分母完整），否则红是空的。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_r77_drop_probe_for_replay",
        os.path.join(REPO, "scripts", "ops", "_r77_drop_visibility_probe.py"))
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    res = probe.analyse()
    return {
        "target": res["path"],
        "func_found": res["func_found"],
        "denominator_complete": res["denominator_complete"],
        "booked": res["failure_booked_total"],
        "loud": len(res["loud_bookings"]),
        "silent": len(res["silent_bookings"]),
        "undeclared_helpers": probe.helper_audit()["undeclared"],
    }


def main() -> int:
    out = sys.stdout
    if hasattr(out, "buffer"):
        out = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    import pytest

    tmp_dir = tempfile.mkdtemp(prefix="r77_323_replay_")
    proof = seed("HEAD", tmp_dir)
    print(f"[SEED] rev={proof['rev']} bytes={proof['old_bytes']} "
          f"symbols={proof['injected_symbols']} class_found={proof['class_found']} "
          f"head_copy={proof['head_copy']}", file=out)
    print(f"[SEED] marker{list(FIX_MARKERS)} old={proof['old_has_markers']} "
          f"worktree={proof['work_has_markers']} —— 必须一真一假，否则红证与旧码无关", file=out)
    if bool(proof["old_has_markers"]) == bool(proof["work_has_markers"]):
        print("[VOID] 正证不成立：注入的旧码与工作树在判据锚点上同形 ⇒ 本次重放不能作改前证据",
              file=out)
        out.flush()
        return 2
    sp = probe_self_proof(tmp_dir)
    print(f"[PROBE] target={sp['target']} func_found={sp['func_found']} "
          f"denominator_complete={sp['denominator_complete']} "
          f"booked={sp['booked']} loud={sp['loud']} silent={sp['silent']} "
          f"undeclared_helpers={sp['undeclared_helpers']}", file=out)
    if not (sp["func_found"] and sp["denominator_complete"] and sp["booked"] > 0):
        print("[VOID] 静态腿没跑通：探针在 HEAD 副本上读不到目标或分母为零 ⇒ 红证不可归主", file=out)
        out.flush()
        return 2

    sys.stdout.flush()
    rc = pytest.main(["-q", "--timeout=120", "-p", "no:cacheprovider", TEST_FILE])
    # 重定向到文件时 sys.stdout 是块缓冲的：不显式 flush，pytest 的失败明细与汇总行
    # 会排在下一行之后甚至丢失，取证文件就只剩半截（#223/#327 家族）。
    sys.stdout.flush()
    sys.stderr.flush()
    print(f"[PYTEST-RC] {rc}", file=out)
    print("[NOTE] 本文件是 HEAD 版 data/redis_cache.py 的重放红证：行为腿注入 sys.modules、"
          "静态腿经 OKQUANT_R77_323_TARGET 指向 HEAD 副本；工作树未被改动，实盘装载源未变。",
          file=out)
    out.flush()
    return int(rc)


if __name__ == "__main__":
    raise SystemExit(main())
