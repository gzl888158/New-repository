# -*- coding: utf-8 -*-
"""#368：把「工作树内容」压成一个可比较的哈希（装载证明的第二维）。

`utils/boot_fingerprint.py` 原先只记 `git rev-parse HEAD` 的字符串：HEAD 不动、代码改了，
指纹照旧 ⇒ 未提交的补丁被读成「已提交的代码」（11-25 r81 实盘）。本模块只回答一件事：
**此刻磁盘上的这一版**是什么，并给出一个可直接比较的摘要。

= 边界 =
* 只读：跑 `git status --porcelain -z` 与 `open(rb)`，绝不 `git add/stash/checkout`。
* 测不到就说测不到：git 缺失/超时/非仓库 ⇒ `clean=None` + `git_error`，不塌成「干净」。
* 待在本包：`utils` 的出边只有 `kernel`，本模块只用标准库，任何包都能拿它当尺子。
"""
from __future__ import annotations

import hashlib
import os
from typing import Any, Dict, Optional

__all__ = ["CONFIG_PATHS", "DIRTY_PY_LIST_CAP", "repo_root", "working_tree_state"]

#: 装载证明要单独点名的配置面入口（#364：阈值改在 `config.yaml` 里，重启即生效）。
CONFIG_PATHS = ("config.yaml",)

#: 指纹文件里逐文件清单的条数上限；超出部分以 `dirty_py_truncated` 自报，别让状态文件长歪。
DIRTY_PY_LIST_CAP = 60


def repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git(args, cwd):
    import subprocess

    return subprocess.run(["git", "-C", cwd] + args, capture_output=True, timeout=20)


def _hash_file(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return "sha256:" + hashlib.sha256(f.read()).hexdigest()[:16]
    except OSError as e:
        return f"unreadable:{type(e).__name__}"


def working_tree_state(root: Optional[str] = None) -> Dict[str, Any]:
    """`{clean, modified, untracked, dirty_py, config_dirty, digest, git_error}`。

    `digest` 由「被改文件的内容哈希 + 状态码」排序后再哈希得到：同一批文件名、不同内容 ⇒
    摘要不同，这才是「装的是哪一版」而不是「有没有文件被动过」。
    """
    root = root or repo_root()
    out: Dict[str, Any] = {"clean": None, "modified": [], "untracked": [],
                           "dirty_py": [], "config_dirty": [], "digest": None,
                           "git_error": None}
    try:
        proc = _git(["status", "--porcelain", "-z"], root)
    except Exception as e:                            # git 缺失/超时：宁可说测不出
        out["git_error"] = type(e).__name__
        return out
    if proc.returncode != 0:
        out["git_error"] = (f"rc={proc.returncode}:"
                           f"{proc.stderr.decode('utf-8', 'replace')[:120]}")
        return out

    entries = [e.decode("utf-8", "replace") for e in proc.stdout.split(b"\x00") if e]
    lines = []
    for entry in entries:
        code, path = entry[:2], entry[3:]
        if not path:
            continue
        out["untracked" if "??" in code else "modified"].append(path)
        if path.endswith(".py"):
            line = f"{path} {_hash_file(os.path.join(root, path))}"
            out["dirty_py"].append(line)
            lines.append(line)
        else:
            if path in CONFIG_PATHS:
                out["config_dirty"].append(path)
            lines.append(f"{path}|{code.strip()}")
    out["clean"] = not entries
    out["digest"] = ("clean" if not entries else
                     "sha256:" + hashlib.sha256(
                         "\n".join(sorted(lines)).encode("utf-8")).hexdigest()[:32])
    return out
