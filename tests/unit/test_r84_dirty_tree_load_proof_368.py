# -*- coding: utf-8 -*-
"""r84（台账#368）：装载证明必须哈希工作树，而不只是记 HEAD 的提交号。

= 实盘成因（11-25，取证不是推测）=
r81 会话在 boot 前 23 分 34 秒（16:03:52）改了 `core/capital_adaptive_allocator.py`，16:33:40
才提交 `87c814d`；而 16:27:26 那次启动的指纹记的是 boot 时刻 `git rev-parse HEAD` 的**字符串**
（`commit=2542f26`），于是读数长成 `gaps=["head_mismatch:disk=2542f26 head=87c814d"]`——
**看起来像「HEAD 前进了」，实际是「未提交的改动被装载了」**。我据此把 r81 的 fail-open 补丁
判成「已装载」用的是行为反证（reason_code 在 boot 前后归零），而不是指纹本身。
根因是尺子缺一个维度：`commit` 只钉提交，不钉工作树；只要 HEAD 不动，改十个文件指纹照旧。
配置面同理（#364）：`config.yaml` 未提交也能被装载，而它改的是阈值本身。

= 本文件的判据 =
* `working_tree_state()` 给出 `clean/modified/untracked/dirty_py/config_dirty/digest`，
  `.py` 逐文件哈希；git 坏掉时 `clean is None` + `git_error`，**不许塌成「干净」**。
* `write_boot_fingerprint` 把这些写进盘，脏树时**当场** CRITICAL 出声（启动期必报）。
* `read_boot_fingerprint` 比「boot 时那版工作树」与「此刻这版」：不同 ⇒ `tree_drift_since_boot`；
  脏树 ⇒ `dirty_tree_at_boot`、`matches_head_unreliable:dirty_tree_#368`，
  且 `load_proof_complete` 只有在「提交对得上 **且** 工作树干净」时才为真。
* 老指纹（没有 tree 字段）⇒ `tree_field_absent:*`，不假装匹配、不抛异常。
"""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

import utils.boot_fingerprint as bf  # noqa: E402
import utils.working_tree as wt  # noqa: E402  (#368 的尺子在 working_tree，_git 要打在它身上)

TREE_KEYS = {"clean", "modified", "untracked", "dirty_py", "config_dirty", "digest", "git_error"}
DIRTY_FIELDS = {"tree_clean", "tree_digest", "dirty_count", "dirty_py",
                "dirty_py_truncated", "config_dirty", "tree_gaps"}


def _porcelain(entries):
    """按 `git status --porcelain -z` 的字节格式造返回值（NUL 分隔、无尾换行）。"""
    class _P:
        returncode = 0
        stderr = b""
        stdout = b"\x00".join(e.encode("utf-8") for e in entries)
    return _P()


class _Proc:
    def __init__(self, entries=None, rc=0, err=""):
        self.entries, self.rc, self.err = entries or [], rc, err

    def __call__(self, args, cwd):
        if self.rc:
            class _Bad:
                returncode, stderr = self.rc, self.err.encode()
                stdout = b""
            return _Bad()
        return _porcelain(self.entries)


def _module_src():
    with open(os.path.join(ROOT, "utils", "boot_fingerprint.py"), encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------------------
# working_tree_state
# ---------------------------------------------------------------------------
def test_clean_tree_is_reported_clean(monkeypatch):
    monkeypatch.setattr(wt, "_git", _Proc([]))
    st = bf.working_tree_state(bf.repo_root())
    assert st["clean"] is True and st["digest"] == "clean", st
    assert st["git_error"] is None


def test_modified_python_is_hashed_and_a_second_edit_moves_the_digest(tmp_path, monkeypatch):
    (tmp_path / "pkg").mkdir()
    victim = tmp_path / "pkg" / "a.py"
    victim.write_text("X = 1\n", encoding="utf-8")
    monkeypatch.setattr(wt, "_git", _Proc([" M pkg/a.py"]))
    first = bf.working_tree_state(str(tmp_path))
    assert first["clean"] is False and first["modified"] == ["pkg/a.py"]
    assert len(first["dirty_py"]) == 1 and first["dirty_py"][0].startswith("pkg/a.py sha256:")
    assert first["digest"] != "clean"

    victim.write_text("X = 2\n", encoding="utf-8")          # 同一个 HEAD、同一批文件名
    second = bf.working_tree_state(str(tmp_path))
    assert second["digest"] != first["digest"], "#368 没修：改了代码但哈希不动＝尺子是假的"
    assert second["modified"] == first["modified"], "两个版本的差异必须只在内容哈希上"


def test_config_yaml_is_named_separately_from_code(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("risk: {x: 1}\n", encoding="utf-8")
    monkeypatch.setattr(wt, "_git", _Proc([" M config.yaml", "?? data/junk.json"]))
    st = bf.working_tree_state(str(tmp_path))
    assert st["config_dirty"] == ["config.yaml"], st
    assert st["untracked"] == ["data/junk.json"] and st["dirty_py"] == []


def test_broken_git_never_claims_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(wt, "_git", _Proc(rc=128, err="not a git repository"))
    st = bf.working_tree_state(str(tmp_path))
    assert st["clean"] is None, "git 测不出来却回 clean＝把「不知道」卖成「安全」"
    assert st["git_error"] and "rc=128" in st["git_error"]


def test_raising_git_is_recorded_not_propagated(tmp_path, monkeypatch):
    def boom(args, cwd):
        raise OSError("git missing")
    monkeypatch.setattr(wt, "_git", boom)
    st = bf.working_tree_state(str(tmp_path))
    assert st["clean"] is None and st["git_error"] == "OSError"


# ---------------------------------------------------------------------------
# 写侧
# ---------------------------------------------------------------------------
def _write(tmp_path, tree, commit="abc1234"):
    target = str(tmp_path / "data" / bf.NAME)
    assert bf.write_boot_fingerprint(commit, path=target, role="engine", tree=tree) is True
    with open(target, encoding="utf-8") as f:
        return json.load(f)


def test_dirty_tree_is_persisted_and_shouts(tmp_path):
    tree = {"clean": False, "modified": ["core/x.py"], "untracked": [],
            "dirty_py": ["core/x.py sha256:0123456789abcdef"], "config_dirty": ["config.yaml"],
            "digest": "sha256:" + "a" * 32, "git_error": None}
    payload = _write(tmp_path, tree)
    assert DIRTY_FIELDS <= set(payload), sorted(set(payload) ^ DIRTY_FIELDS)
    assert payload["tree_clean"] is False and payload["dirty_count"] == 1
    assert payload["dirty_py"] == ["core/x.py sha256:0123456789abcdef"]
    assert payload["config_dirty"] == ["config.yaml"]


def test_clean_tree_writes_a_clean_marker(tmp_path):
    payload = _write(tmp_path, {"clean": True, "modified": [], "untracked": [], "dirty_py": [],
                                "config_dirty": [], "digest": "clean", "git_error": None})
    assert payload["tree_clean"] is True and payload["tree_digest"] == "clean"
    assert payload["dirty_count"] == 0 and payload["dirty_py"] == []


def test_unmeasurable_tree_is_a_gap_not_a_silence(tmp_path):
    payload = _write(tmp_path, {"clean": None, "modified": [], "untracked": [], "dirty_py": [],
                                "config_dirty": [], "digest": None, "git_error": "OSError"})
    assert payload["tree_clean"] is None
    assert payload["tree_gaps"] == ["git_error:OSError"], "测不到＝必须留痕"
    assert payload["dirty_count"] == 0


def test_dirty_py_list_is_bounded(tmp_path):
    many = [f"pkg/f{i}.py sha256:deadbeef" for i in range(bf.DIRTY_PY_LIST_CAP + 25)]
    payload = _write(tmp_path, {"clean": False, "modified": [m.split()[0] for m in many],
                                "untracked": [], "dirty_py": many, "config_dirty": [],
                                "digest": "sha256:b" * 32, "git_error": None})
    assert len(payload["dirty_py"]) == bf.DIRTY_PY_LIST_CAP
    assert payload["dirty_py_truncated"] == 25, "截断量必须自报，否则读的人以为看全了"


# ---------------------------------------------------------------------------
# 读侧
# ---------------------------------------------------------------------------
def _read(tmp_path, payload, now_tree, head="abc1234", monkeypatch=None):
    target = str(tmp_path / "data" / bf.NAME)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    monkeypatch.setattr(bf, "working_tree_state", lambda root=None: now_tree)
    import utils.deploy_utils as du
    monkeypatch.setattr(du, "get_git_commit", lambda *a, **k: head, raising=False)
    return bf.read_boot_fingerprint(path=target, now=payload.get("epoch"))


BASE_PAYLOAD = {"commit": "abc1234", "role": "engine", "pid": 1, "epoch": 1732000000.0,
                "recorded_at": "2026-11-25T20:00:00", "tree_clean": True,
                "tree_digest": "clean", "dirty_count": 0, "dirty_py": [], "config_dirty": [],
                "tree_gaps": []}
CLEAN_TREE = {"clean": True, "modified": [], "untracked": [], "dirty_py": [],
              "config_dirty": [], "digest": "clean", "git_error": None}


def test_clean_boot_and_clean_now_is_a_complete_load_proof(tmp_path, monkeypatch):
    out = _read(tmp_path, dict(BASE_PAYLOAD), CLEAN_TREE, monkeypatch=monkeypatch)
    assert out["matches_head"] is True and out["tree_matches_boot"] is True
    assert out["load_proof_complete"] is True, out["gaps"]


def test_same_head_different_worktree_is_caught(tmp_path, monkeypatch):
    """:368 的主案形：HEAD 没动，代码动过——旧尺子只会说 matches_head=True。"""
    payload = dict(BASE_PAYLOAD, tree_clean=False, dirty_count=1,
                   tree_digest="sha256:" + "1" * 32,
                   dirty_py=["core/x.py sha256:aaaa"], config_dirty=[])
    drift = dict(CLEAN_TREE, clean=False, digest="sha256:" + "2" * 32,
                 modified=["core/y.py"], dirty_py=["core/y.py sha256:bbbb"])
    out = _read(tmp_path, payload, drift, monkeypatch=monkeypatch)
    assert out["matches_head"] is True, "本用例的前提就是「提交号对得上」"
    assert out["tree_matches_boot"] is False
    assert any(g.startswith("tree_drift_since_boot") for g in out["gaps"]), out["gaps"]
    assert "dirty_tree_at_boot:count=1" in out["gaps"]
    assert "matches_head_unreliable:dirty_tree_#368" in out["gaps"]
    assert out["load_proof_complete"] is False


def test_dirty_config_at_boot_is_named_not_folded_into_count(tmp_path, monkeypatch):
    payload = dict(BASE_PAYLOAD, tree_clean=False, dirty_count=1,
                   tree_digest="sha256:" + "3" * 32, config_dirty=["config.yaml"])
    out = _read(tmp_path, payload, dict(CLEAN_TREE, digest="sha256:" + "3" * 32),
                monkeypatch=monkeypatch)
    assert "dirty_config_at_boot:config.yaml" in out["gaps"], out["gaps"]
    assert out["tree_matches_boot"] is True, "没漂移就该说没漂移，脏本身不是漂移"
    assert out["load_proof_complete"] is False


def test_pre_368_fingerprint_reports_missing_fields(tmp_path, monkeypatch):
    legacy = {k: v for k, v in BASE_PAYLOAD.items() if k not in DIRTY_FIELDS}
    out = _read(tmp_path, legacy, CLEAN_TREE, monkeypatch=monkeypatch)
    assert any(g.startswith("tree_field_absent") for g in out["gaps"]), out["gaps"]
    assert out["load_proof_complete"] is False, "老指纹问不出工作树 ⇒ 不能当已签字"
    assert out["tree_digest"] is None


def test_unmeasurable_now_tree_is_a_gap(tmp_path, monkeypatch):
    unknown = {"clean": None, "modified": [], "untracked": [], "dirty_py": [],
               "config_dirty": [], "digest": None, "git_error": "rc=128:not a git repository"}
    out = _read(tmp_path, dict(BASE_PAYLOAD), unknown, monkeypatch=monkeypatch)
    assert "tree_probe_unavailable:rc=128:not a git repository" in out["gaps"]
    assert out["tree_matches_boot"] is None


def test_head_mismatch_still_says_mismatch(tmp_path, monkeypatch):
    out = _read(tmp_path, dict(BASE_PAYLOAD), CLEAN_TREE, head="ffee539", monkeypatch=monkeypatch)
    assert out["matches_head"] is False and out["load_proof_complete"] is False
    assert any(g.startswith("head_mismatch") for g in out["gaps"])


# ---------------------------------------------------------------------------
# 结构闸门：启动链必须真的调这条尺子
# ---------------------------------------------------------------------------
def test_start_and_engine_still_write_the_fingerprint():
    for rel in ("start.py", "main.py"):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            src = f.read()
        assert "write_boot_fingerprint(" in src, f"{rel} 不再自报装载指纹"


def test_dirty_shout_lives_in_the_writer_not_the_caller():
    src = _module_src()
    assert 'logger.critical(f"[#368]' in src, "脏树出声被搬走＝启动期必报失效"
    assert src.count("def write_boot_fingerprint(") == 1


def test_the_tree_ruler_has_one_owner_and_the_writer_only_references_it():
    """尺子住在 `utils/working_tree.py`（#368 让 frozen 的 boot_fingerprint 别再长胖）。"""
    src = _module_src()
    assert "def working_tree_state(" not in src, "boot_fingerprint 自己又长了一把尺＝两把尺分叉"
    assert "from utils.working_tree import" in src, "写侧没引用共享尺子"
    with open(os.path.join(ROOT, "utils", "working_tree.py"), encoding="utf-8") as f:
        wt_src = f.read()
    assert wt_src.count("def working_tree_state(") == 1
    assert wt_src.count("subprocess.run") == 1, "第二条 git 通道＝观测面可能悄悄变成写侧"
    assert '"status", "--porcelain", "-z"' in wt_src, "唯一的 git 调用必须是被动观测"
    assert '"w"' not in wt_src and "makedirs" not in wt_src and "os.remove" not in wt_src


def test_read_side_stays_write_free():
    src = _module_src()
    read = src[src.index("def read_boot_fingerprint("):]
    # `writable_evidence` 那行自带「open(w)/makedirs」字样，是声明不是调用 ⇒ 先摘掉再看
    body = "\n".join(l for l in read.splitlines() if "writable_evidence" not in l)
    assert "open(" not in body, "只读出口里出现 open( ⇒ 又一次「读状态顺手写状态」（#325 同课）"
    assert "makedirs" not in body and "atomic_write" not in body
