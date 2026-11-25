"""#117 改前必红反证（一次性取证脚本，故意不提交）。

口径：HEAD 上**旧版** `_load_manual_override_positions` 遇到「文件不存在」「路径算错」「JSON 损坏」
三种失效时，能不能产出任何一条 `[manual-override-visibility][code]` 结构化痕迹？

期望：旧版 0 条（改前必红），新版 ≥1 条（接线成功）。

判据本体 `kernel/manual_override_visibility.py` 是新增文件，HEAD 上不存在，所以反证不比代码行数，
只比「有没有结构化可见性」。

只读实盘：所有临时文件写在仓库之外（`tempfile.mkdtemp()`），绝不向 `data/` 落盘（#61/#99 教训）。
"""
import ast
import json
import os
import subprocess
import sys
import tempfile
import textwrap

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from loguru import logger

from execution.order_executor._reconciliation import ReconciliationMixin
from kernel.manual_override_scope import manual_override_whitelist_path

REL = "execution/order_executor/_reconciliation.py"
FUNC = "_load_manual_override_positions"
MARKER = "[manual-override-visibility]["
XRP = "XRP-USDT-SWAP"


class _Host(ReconciliationMixin):
    """只测载入侧：不碰交易所、不碰数据库。"""

    def __init__(self, path):
        self._manual_override_file = path
        self._manual_override_positions = {}


def _old_loader():
    """从 `git show HEAD:` 里取出旧版函数并 exec 成可调用对象。"""
    shown = subprocess.run(["git", "show", f"HEAD:{REL}"], capture_output=True, text=True,
                           cwd=os.getcwd(), encoding="utf-8")
    if shown.returncode != 0:
        raise SystemExit(f"git show 失败: {shown.stderr[:200]}")
    src = shown.stdout
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == FUNC:
            body = textwrap.dedent(ast.get_source_segment(src, node))
            ns = {"json": json, "os": os, "logger": logger}
            exec(compile(body, f"<HEAD:{REL}:{FUNC}>", "exec"), ns)
            return ns[FUNC], body
    raise SystemExit(f"HEAD 上找不到 {FUNC}")


def _run(loader, path, *, payload=None, corrupt=False):
    """跑一次载入，返回 (结构化判据行, 生效条目数)。"""
    if payload is not None or corrupt:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{ this is not json" if corrupt else json.dumps(payload))
    sink = []
    handler = logger.add(lambda m: sink.append(m.record["message"]), level="DEBUG")
    try:
        host = _Host(path)
        loader(host)
        return ([line for line in sink if MARKER in line],
                len(getattr(host, "_manual_override_positions", {})))
    finally:
        logger.remove(handler)
        if os.path.exists(path):
            os.remove(path)


def _entry(symbol, side="long"):
    return {f"{symbol}:{side}": {"symbol": symbol, "side": side, "qty": 154.0}}


def main(tmp):
    old_loader, old_body = _old_loader()
    new_loader = ReconciliationMixin._load_manual_override_positions
    print("=" * 76)
    print("#117 反证：旧载入侧 vs 新生载入侧的结构化可见性判据条数")
    print("=" * 76)
    print(f"旧版函数体是否已含判据接线: {MARKER in old_body or 'audit_load' in old_body}"
          f"（应为 False，否则反证不成立）")

    scenarios = (
        ("文件不存在（本次启动零豁免）", dict(payload=None, corrupt=False),
         os.path.join(tmp, "absent.json")),
        ("路径算错（读到非权威文件）", dict(payload=_entry(XRP), corrupt=False),
         os.path.join(tmp, "wrong_location.json")),
        ("JSON 损坏（静默清空）", dict(payload=None, corrupt=True),
         os.path.join(tmp, "manual_override_positions.json")),
    )

    failed = 0
    for title, kwargs, path in scenarios:
        old_hits, old_count = _run(old_loader, path, **kwargs)
        new_hits, new_count = _run(new_loader, path, **kwargs)
        print(f"\n场景: {title}")
        print(f"  旧版判据 {len(old_hits)} 条 / 生效 {old_count} 条   <- 期望 0 条（改前必红）")
        print(f"  新版判据 {len(new_hits)} 条 / 生效 {new_count} 条   <- 期望 ≥1 条")
        for line in new_hits:
            print(f"     {line[:150]}")
        if old_hits or not new_hits:
            failed += 1
            print("  >> 反证不成立")
        else:
            print("  >> OK：改前静默、改后可见")

    print("\n" + "=" * 76)
    print(f"结论: {'COUNTER-PROOF OK' if not failed else f'{failed} 个场景反证不成立'}")
    print("=" * 76)
    return 1 if failed else 0


if __name__ == "__main__":
    tmp = tempfile.mkdtemp(prefix="probe_117_")
    try:
        rc = main(tmp)
    finally:
        for name in os.listdir(tmp):
            os.remove(os.path.join(tmp, name))
        os.rmdir(tmp)
        print(f"\n临时目录已清理（仓库外）: {tmp}")
        print(f"权威表未被触碰: {manual_override_whitelist_path()}")
    sys.exit(rc)
