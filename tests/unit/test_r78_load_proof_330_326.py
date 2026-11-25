"""第 78 轮 台账#330 装载指纹落盘 ＋ 台账#326 时钟偏移可见化 ＋ 两条只读出口。

改前红证（`docs/ops/_r78_pre_fix_red.txt`）钉住两个「说了就散」的事实：
  #330 `start.py:380-383` 把 `Git 提交: 2cff46a` print 到控制台后**磁盘上没有任何痕迹**
       （台账原文：「代码装载证明不可事后复核」），所以 r76/r77 的装载证明只剩 3 类探针里
       的 C 类（路由存在性），A 类「指纹」当场失效。
  #326 本机时钟比 OKX 快 ≈10.34 s 只在 `scripts/ops/exchange_drift_check.py:168` 算了一次，
       既不落盘也没有读端 —— 而所有「跨源时间窗」判据（#238 窗谓词、bills 对账）都隐含
       「本机时钟可信」这个前提。

两条都走 #272/#318 已立的只读出口契约：读不到也回 200，把「读不到」写进 `state`/`gaps`。
"""

import json
import os
import re
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)


# ====================================================================
# 台账#330：写侧
# ====================================================================

def test_boot_fingerprint_module_exists_and_path_is_absolute(tmp_path):
    from utils.boot_fingerprint import fingerprint_path

    p = fingerprint_path(path=str(tmp_path / "bp.json"))
    assert os.path.isabs(p), "路径必须是绝对量，否则读盘方又要靠 CWD 猜（#264 同族）"
    # 台账#338：不传 path 时的默认值在测试会话里必须是 None（详见下方 #338 用例）
    assert fingerprint_path() is None, (
        "默认路径在 pytest 会话里没有退让 ⇒ 只读探针会往实盘 data/ 里造文件"
    )


# ====================================================================
# 台账#338：默认路径不得命中实盘 data/（本轮自捕，改前实盘复现）
# ====================================================================

def test_338_default_paths_refuse_the_live_data_dir_under_pytest():
    """改前实盘证据：`data/clock_skew_status.json` 是被单测造出来的，守护报 created_not_removed。

    谓词：任何模块级「默认落盘路径」解析器在 pytest 会话里都必须返回 None。
    两处（#330 指纹、#326 偏移）同批断言，因为它们是同一个缺陷形状的两个实例；
    只测一处就等于把「另一个还会写实盘」这件事留给下一次事故发现。
    """
    from utils.boot_fingerprint import fingerprint_path
    from utils.clock_skew import status_path
    from utils.status_file import default_data_path

    assert status_path() is None, "偏移状态默认路径没有退让（台账#338）"
    assert fingerprint_path() is None, "装载指纹默认路径没有退让（台账#338）"
    assert default_data_path("anything.json") is None, "共享谓词本身在 pytest 下没退让"
    # 自证分母：显式注入仍然有效——退让只针对「默认」，不是把功能关掉
    assert os.path.isabs(status_path(path="clock_skew_relative.json"))


def test_338_write_helpers_refuse_and_speak_instead_of_touching_live_data(tmp_path):
    """不传 path 时：写侧必须退 False 且**不创建**实盘文件；读侧给结构化 missing，绝不抛。

    「不写」这一半用磁盘存在性直接证，不靠返回值推断——返回值 True 也可能是写到了别处。
    """
    from utils import clock_skew, status_file
    from utils.boot_fingerprint import read_boot_fingerprint, write_boot_fingerprint

    live_skew = os.path.join(REPO, "data", clock_skew.NAME)
    live_fp = os.path.join(REPO, "data", "boot_fingerprint.json")

    def _blob(path):
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError:
            return None

    before = (_blob(live_skew), _blob(live_fp))
    # 11-25 12:4x 实测：`boot_fingerprint.json` 已经有了**合法写入者**——引擎 pid 78012 于
    # 11:23:24 装载时落盘（commit=44893e8，#330 生效）。原来那句「前置就必须不存在」的前提
    # 因此作废：存在性是装载的证据，不是污染的证据。改判「字节不变」——这条无论盘上有没有
    # 同名文件都成立，且比存在性更强（既证明没新建，也证明没覆写）。
    assert clock_skew.record_exchange_skew(12, source="unit") is False, (
        "默认路径下写侧居然返回成功 —— 说明它落到了某处，必须查明是哪里"
    )
    assert write_boot_fingerprint("deadbee1", role="unit") is False

    assert (_blob(live_skew), _blob(live_fp)) == before, (
        "台账#338 复发：默认路径的写动了实盘 data/ 里的文件"
    )


    snap = clock_skew.read_status()
    assert snap["state"] == status_file.STATE_MISSING and snap["gaps"], snap
    fp = read_boot_fingerprint()
    assert fp["state"] == status_file.STATE_MISSING and fp["gaps"], fp
    for d, key in ((snap, "gaps"), (fp, "gaps")):
        assert any("no_default_path_in_test_session" in str(g) for g in d[key]), (
            f"退让必须可归因，否则读的人只能看到一个和「没记录」同形的 missing: {d[key]}"
        )


def test_338_the_accident_artifact_is_not_part_of_the_live_tree():
    """归属判据：实盘 data/ 里这两个文件只能由实盘栈/运维工具写，不能由测试进程写。

    改前那个 `data/clock_skew_status.json` 是单测 `test_ops_drift_and_backup_coverage.py`
    里 4 处 `dc.check()` 造出来的（pid 83840、recorded_at 2026-11-25T08:38:19、skew_ms=10），
    HEAD 里零消费者，已按 #338 删除。
    第 80 轮它**又出现了，但不是测试造的**：14:08:03 由 `scripts/ops/exchange_drift_check.py`
    在测试会话之外写下（pid 84412、source=exchange_drift_check、skew_ms=11730）——偏移落盘
    从 r78 起就有了合法写入者，和 #330 的装载指纹同一形状。于是「必须不存在」这条断言
    读的其实是环境态（判据第 4 次复发：#211/#301/#304/#338），第 80 轮回归实测撞红
    （`docs/ops/_regression_20261125_142218.txt`）。改成与 `boot_fingerprint.json` 同一把尺：
    **判归属（pid + 自带写入者），不判存在**。
    诚实交代这把尺的盲区：**过去**某次测试会话留下的文件与运维工具留下的文件在磁盘上同形
    （同一 `source`、只有 pid 不同），所以本用例只拦「本会话自己写实盘」这一种；跨会话的历史
    遗留不靠时间戳判——那会把「回归进行中恰好有人跑了 drift 工具」误判成红，而对要拦的那一类
    它并不比 pid 多给任何权力。历史遗留由 conftest 守护在它发生的那一次会话里报
    `created_not_removed`（r78 事故正是这么抓到的）。
    """
    skew = os.path.join(REPO, "data", "clock_skew_status.json")
    if os.path.exists(skew):
        with open(skew, encoding="utf-8") as fh:
            info = json.load(fh)
        assert info.get("pid") != os.getpid(), (
            f"偏移状态文件的 pid 就是当前测试进程 {os.getpid()} ⇒ 测试又写实盘了（台账#338）: {info}"
        )
        assert info.get("source"), f"偏移读数必须自带写入者，否则归属无法复核: {info}"

    fp = os.path.join(REPO, "data", "boot_fingerprint.json")
    live_checkout = os.path.exists(os.path.join(REPO, "data", "trading.db"))
    if not live_checkout:
        pytest.skip("非实盘检出（没有 data/trading.db）：本来就没有引擎落过盘，不构成判据")
    if not os.path.exists(fp):
        raise AssertionError(
            "实盘 data/ 里没有装载指纹：#330 的落盘证明无从复核——这是缺口，"
            "不是「没测到所以通过」（台账#330/#338）"
        )
    with open(fp, encoding="utf-8") as fh:
        info = json.load(fh)
    assert info["pid"] != os.getpid(), (
        f"装载指纹的 pid 就是当前测试进程 {os.getpid()} ⇒ 测试又写实盘了（台账#338）"
    )
    assert info["role"] != "unit", f"装载指纹被测试会话写过: {info}"
    assert info["writer"] == "utils/boot_fingerprint.write_boot_fingerprint", info


def test_write_then_read_boot_fingerprint_roundtrip(tmp_path):
    """写一次、读一次：装载证明必须能在**事后**被第三方复查，这是 #330 的全部诉求。"""
    from utils.boot_fingerprint import read_boot_fingerprint, write_boot_fingerprint

    target = str(tmp_path / "boot_fingerprint.json")
    ok = write_boot_fingerprint("abcdef1", path=target, extra={"role": "engine", "pid": 4242})
    assert ok is True, f"写入失败: {target}"

    snap = read_boot_fingerprint(path=target)
    assert snap["state"] == "ok", snap
    assert snap["commit"] == "abcdef1", snap
    assert snap["role"] == "engine" and snap["pid"] == 4242, snap
    assert snap["age_s"] is not None and snap["age_s"] < 60, (
        "陈旧度必须按挂钟差算（#311 常驻规则：不得写死日历时间）"
    )
    assert "checked_at" in snap and "path" in snap, snap


def test_read_boot_fingerprint_states_are_distinct_never_collapsed(tmp_path):
    """missing / empty / unreadable 三态不得折叠成一个判定（#263/#265 同族病）。"""
    from utils.boot_fingerprint import read_boot_fingerprint

    missing = read_boot_fingerprint(path=str(tmp_path / "nope.json"))
    assert missing["state"] == "missing", missing
    assert missing["gaps"], "missing 却不带 gaps ⇒ 读盘方拿不到原因"

    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    got = read_boot_fingerprint(path=str(empty))
    assert got["state"] == "empty", got
    assert got != missing, "「文件不存在」和「文件是空的」被读成同一件事"

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    unreadable = read_boot_fingerprint(path=str(bad))
    assert unreadable["state"] == "unreadable", unreadable
    assert {missing["state"], got["state"], unreadable["state"]} == {
        "missing", "empty", "unreadable"}


def test_write_boot_fingerprint_uses_the_atomic_gate(tmp_path):
    """写主必须走 r75 的原子门（#89 有界重试），不得裸 `os.replace`。"""
    src = open(os.path.join(REPO, "utils", "boot_fingerprint.py"), encoding="utf-8").read()
    assert "atomic_write_json" in src, "没有复用 utils/atomic_writer.py ⇒ 制造第 N+1 个裸写主（#308）"
    assert "os.replace(" not in src, "自己裸 os.replace ⇒ 绕开 #89 的 WinError 5 有界重试"


def test_start_py_persists_the_commit_it_prints():
    """启动器印指纹的那一行，必须同时有一个落盘调用。"""
    src = open(os.path.join(REPO, "start.py"), encoding="utf-8").read()
    assert re.search(r"Git 提交", src), "打印点不在了 ⇒ 本用例的判据前提已变，需重锚"
    assert "write_boot_fingerprint" in src, (
        "台账#330：只 print 不落盘，控制台缓冲一丢就无法事后复核装的是哪个提交"
    )
    calls = [ln for ln in src.splitlines() if "write_boot_fingerprint(" in ln
             and not ln.strip().startswith("#")]
    assert calls, "只有 import 没有调用点（假接线＝#258/#284 同族病）"


# ====================================================================
# 台账#326：时钟偏移
# ====================================================================

def test_clock_skew_module_records_and_reads_back(tmp_path):
    from utils.clock_skew import DEFAULT_MAX_AGE_S, read_status, record_exchange_skew

    assert DEFAULT_MAX_AGE_S > 0, "阈值本身必须可读，否则「陈旧」无尺可量（#337 同族）"
    target = str(tmp_path / "clock_skew_status.json")
    assert record_exchange_skew(10341, rtt_ms=180, source="exchange_drift_check",
                                path=target) is True
    snap = read_status(path=target)
    assert snap["state"] == "ok", snap
    assert snap["skew_ms"] == 10341, snap
    assert snap["sign_convention"] == "local_minus_server", (
        "符号约定必须随读数一起给出，否则 10341 到底是「快」还是「慢」要靠读代码猜"
    )
    assert snap["source"] == "exchange_drift_check", snap
    assert snap["exceeds_tolerance"] is True, "本机快 10.341 s 已超过告警阈值"


def test_clock_skew_stale_vs_missing_are_distinct(tmp_path):
    from utils.clock_skew import DEFAULT_MAX_AGE_S, read_status, record_exchange_skew

    missing = read_status(path=str(tmp_path / "none.json"))
    assert missing["state"] == "missing", missing
    assert "never_recorded" in json.dumps(missing["gaps"]), missing

    target = str(tmp_path / "clock_skew_status.json")
    assert record_exchange_skew(120, path=target) is True
    fresh = read_status(path=target)
    assert fresh["state"] == "ok" and fresh["age_s"] < 5, fresh

    old_now = fresh["recorded_at_epoch"] + DEFAULT_MAX_AGE_S + 1
    stale = read_status(path=target, now=old_now)
    assert stale["state"] == "stale", (
        f"超过阈值还报 ok ⇒ 读数会被当成「现在还准」: {stale}"
    )
    assert stale["skew_ms"] == 120, "判陈旧不等于把值藏掉"
    assert stale["gaps"], stale


def test_drift_tool_shares_the_clock_skew_ruler():
    """偏移的算法与阈值只能有一把尺：工具必须 import 共享谓词，不再自写一份（常驻规则）。"""
    from utils.clock_skew import SKEW_TOLERANCE_MS, skew_ms_from_roundtrip

    mid = 1_700_000_000.0
    assert skew_ms_from_roundtrip(t0=mid - 0.09, t1=mid + 0.09, server_ms=int(mid * 1000)) == 0, (
        "往返中点与服务器时刻相同 ⇒ 偏移应为 0"
    )
    ahead = skew_ms_from_roundtrip(t0=mid, t1=mid, server_ms=int(mid * 1000) - 10_341)
    assert ahead == 10_341, (
        f"符号约定应为「本机减交易所」（正＝本机快），got {ahead}"
    )

    tool = open(os.path.join(REPO, "scripts", "ops", "exchange_drift_check.py"),
                encoding="utf-8").read()
    assert "skew_ms_from_roundtrip" in tool, (
        "工具仍在自己算 `((t0+t1)/2)*1000 - srv_ms` ⇒ 两处判据会各自漂移"
    )
    assert "record_exchange_skew" in tool, (
        "算完不落盘 ⇒ 台账#326 的「一次性读数」病没被接掉"
    )
    assert str(SKEW_TOLERANCE_MS) not in tool, (
        f"阈值被写死在工具里（{SKEW_TOLERANCE_MS}）而不是引用常量"
    )


def test_clock_skew_never_raises_on_network_failure(tmp_path):
    """网络不可达时必须返回结构化失败，绝不抛——探针不能把工具自己搞崩（#309 同族）。"""
    from utils.clock_skew import measure_once

    monkey_off = tmp_path / "off.json"
    res = measure_once(base_url="http://127.0.0.1:9", timeout=1.5, proxy=None)
    assert res["ok"] is False, res
    assert res["skew_ms"] is None, res
    assert res["error"], "失败却不给原因 ⇒ 与「没测」同形（#309 静默空返回）"
    assert record_exchange_skew_failure(res, path=str(monkey_off), source="probe") is True
    snap = read_status_after_failure(monkey_off)
    assert snap["state"] == "failed", (
        f"测量失败被读成 missing/ok 都不对，必须是第四态: {snap}"
    )


def record_exchange_skew_failure(res, path, source):  # noqa: D401 - 便利包装，测试内用
    from utils.clock_skew import record_exchange_skew

    return record_exchange_skew(None, source=source, path=path, error=str(res.get("error")))


def read_status_after_failure(p):
    from utils.clock_skew import read_status

    return read_status(path=str(p))


# ====================================================================
# 两条只读出口（路由存在性双证，C 类探针）
# ====================================================================

@pytest.fixture()
def client():
    from flask import Flask

    import dashboard.system_routes as module

    app = Flask("r78_test")
    module.register_routes(app)
    return app.test_client()


def test_route_boot_fingerprint_reports_missing_honestly(client, monkeypatch):
    """路由必须能报「磁盘上没有指纹」，而不是 500 或干脆不实现。"""
    import utils.boot_fingerprint as bp

    monkeypatch.setattr(bp, "fingerprint_path", lambda path=None: "/nonexistent/r78/bp.json",
                        raising=False)
    r = client.get("/api/system/boot_fingerprint")
    assert r.status_code == 200, (r.status_code, r.data[:300])
    body = r.get_json()
    assert body["state"] in {"missing", "empty", "unreadable", "stat_error"}, body


def test_route_clock_skew_answers_200_with_state(client, monkeypatch):
    import utils.clock_skew as cs

    monkeypatch.setattr(cs, "status_path", lambda path=None: "/nonexistent/r78/skew.json",
                        raising=False)
    r = client.get("/api/system/clock_skew")
    assert r.status_code == 200, (r.status_code, r.data[:300])
    assert r.get_json()["state"], r.get_json()


def test_git_commit_probe_is_the_same_ruler():
    """`get_git_commit()` 是启动器用的那把尺，落盘侧不得另写一份 git 命令。"""
    from utils.deploy_utils import get_git_commit

    src = open(os.path.join(REPO, "utils", "boot_fingerprint.py"), encoding="utf-8").read()
    assert "get_git_commit" in src, (
        "没有复用 utils/deploy_utils.get_git_commit ⇒ 第二把尺，且 #330 的现场值无从对齐"
    )
    head = subprocess.run(["git", "-C", REPO, "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout.strip()
    assert head and get_git_commit(), "git 探针本身不可用 ⇒ 本用例分母为 0，判读无意义"
