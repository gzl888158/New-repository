"""r290 (P0-6): 实盘运行时测试进程禁止写仓库 data/ 的写保护门禁。"""
import os
import shutil

import pytest

from tests import conftest as cf


def test_live_data_write_barrier_blocks_writes_and_removes(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    target = data_dir / "risk_status.json"
    target.write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside.json"

    before = len(cf._LIVE_WRITE_BLOCKED)
    originals = cf._install_live_data_write_barrier(str(data_dir))
    try:
        with pytest.raises(cf.LiveDataWriteBlocked):
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("polluted")
        with pytest.raises(cf.LiveDataWriteBlocked):
            os.remove(target)
        with pytest.raises(cf.LiveDataWriteBlocked):
            os.replace(str(outside), str(target))
        with pytest.raises(cf.LiveDataWriteBlocked):
            shutil.rmtree(str(data_dir))
        with pytest.raises(cf.LiveDataWriteBlocked):
            os.mkdir(str(data_dir / "newdir"))
        # 非实盘 data 路径仍允许写
        outside.write_text('{"ok": true}', encoding="utf-8")
        assert outside.read_text(encoding="utf-8") == '{"ok": true}'
        assert target.read_text(encoding="utf-8") == "{}"
    finally:
        cf._uninstall_live_data_write_barrier(originals)
        events = cf._LIVE_WRITE_BLOCKED[before:]
        del cf._LIVE_WRITE_BLOCKED[before:]
    assert len(events) >= 5
    assert all(ev[1] in ("open", "os.remove", "os.replace", "shutil.rmtree", "os.mkdir") for ev in events)
    # 卸载后恢复写入
    target.write_text('{"restored": true}', encoding="utf-8")
    assert target.read_text(encoding="utf-8") == '{"restored": true}'


def test_live_data_write_barrier_allows_tmp_and_blocks_under_repo_data_only(tmp_path, monkeypatch):
    assert cf._under_live_data(os.path.join(cf._DATA_DIR, "kill_switch_state.json"))
    assert cf._under_live_data(os.path.join(cf._DATA_DIR, "nested", "x.json"))
    assert not cf._under_live_data(os.path.join(cf._DATA_DIR, "..", "tmp", "x.json"))
    monkeypatch.chdir(tmp_path)
    assert not cf._under_live_data("data/risk_status.json")  # 相对 data/ 在 tmp cwd 下不拦


def test_session_gate_fails_session_when_blocked_recorded():
    class _Session:
        exitstatus = pytest.ExitCode.OK

    before = list(cf._LIVE_WRITE_BLOCKED)
    cf._LIVE_WRITE_BLOCKED.append(("fake::test", "open", "/tmp/x"))
    try:
        session = _Session()
        cf.pytest_sessionfinish(session, pytest.ExitCode.OK)
        assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    finally:
        cf._LIVE_WRITE_BLOCKED[:] = before
