"""#122 改前必红反证（scratch，刻意不提交）。

对比 HEAD 的手写 tmp+os.replace 版本与工作区的 atomic_write_json 版本：
在同一个「第一次 os.replace 抛 PermissionError(WinError 5)」的注入下，
旧实现必须丢快照并留下 .tmp 残渣，新实现必须重试成功且不留残渣。

所有临时文件写在仓库外（tempfile.mkdtemp），实盘栈在跑，绝不往 data/ 落任何东西。
"""
import ast
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import types
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REL = "orchestration/quant_agi_orchestrator/_lifecycle_reflection.py"
sys.path.insert(0, str(REPO))

from loguru import logger  # noqa: E402
from utils.atomic_writer import atomic_write_json  # noqa: E402


def _old_persist_state():
    """从 HEAD 抽出改动前的 _persist_state 并编译成可调用函数。"""
    src = subprocess.run(["git", "-C", str(REPO), "show", f"HEAD:{REL}"],
                         capture_output=True, text=True, encoding="utf-8").stdout
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_persist_state")
    body = textwrap.dedent(ast.get_source_segment(src, fn))
    ns = {"os": os, "json": json, "logger": logger, "Dict": dict, "Any": object}
    exec(compile(body, "<HEAD _persist_state>", "exec"), ns)
    return ns["_persist_state"]


class _Host:
    def __init__(self, path):
        self.state_path = str(path)

    def _serialize_learning_state(self):
        return {"cycle": 696}


def _flaky(fail_times):
    calls = {"n": 0}
    real = os.replace

    def fake(src, dst, *a, **kw):
        calls["n"] += 1
        if calls["n"] <= fail_times:
            raise PermissionError(5, "拒绝访问")
        return real(src, dst, *a, **kw)

    fake.calls = calls
    return fake


def _run(fn, label, workdir):
    workdir = Path(workdir) / label
    workdir.mkdir(parents=True, exist_ok=True)
    target = workdir / "state.json"
    fake = _flaky(1)
    orig = os.replace
    os.replace = fake
    try:
        fn(_Host(target), {"cycle": 697, "pnl": -1.2})
    finally:
        os.replace = orig
    written = target.exists() and "697" in target.read_text(encoding="utf-8")
    residue = sorted(p.name for p in workdir.iterdir() if p.name.endswith(".tmp"))
    return {"快照保住": written, "replace尝试": fake.calls["n"], "tmp残渣": residue}


def main():
    from orchestration.quant_agi_orchestrator._lifecycle_reflection import LifecycleReflectionMixin

    work = tempfile.mkdtemp(prefix="qoder_122_")
    old = _run(_old_persist_state(), "old", work)
    new = _run(LifecycleReflectionMixin._persist_state, "new", work)
    print(f"旧实现(HEAD 裸 os.replace): {old}")
    print(f"新实现(atomic_write_json):  {new}")

    ok = (not old["快照保住"] and old["replace尝试"] == 1 and old["tmp残渣"]
          and new["快照保住"] and new["replace尝试"] >= 2 and not new["tmp残渣"])
    print("结论:", "COUNTER-PROOF OK" if ok else "COUNTER-PROOF INVALID")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
