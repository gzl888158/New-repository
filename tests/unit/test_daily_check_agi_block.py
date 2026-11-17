"""daily_check 第 6 区块（AGI 行情判断记分板）接线契约。

钉三件事，都是「读日报的人会不会被误导」这一层的：
1. rc=2（问不到）必须说成问不到，不能渲染成空区块——空区块会被读成「没异常」。
2. rc=1（判定 zero_variance / no_skill_over_baseline）正文要带 ⚠，但**不进 sections**，
   所以不影响 daily_check 退出码：当前基线就是 zero_variance，天天红会淹掉真异常。
3. 只读：子进程命令里不得出现任何动单/写实盘状态的路径。
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_daily_check():
    spec = importlib.util.spec_from_file_location("_dc_for_agi_block_test",
                                                 ROOT / "scripts" / "daily_check.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_dc_for_agi_block_test"] = mod
    spec.loader.exec_module(mod)
    return mod


dc = _load_daily_check()


class _Proc:
    def __init__(self, rc, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = rc, stdout, stderr


def _capture(monkeypatch, proc):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return proc

    monkeypatch.setattr(dc.subprocess, "run", fake_run)
    return calls


def test_verdict_line_is_flagged_and_block_stays_soft(monkeypatch):
    body = "AGI 行情判断记分板 生成于 x\n  判定：**zero_variance** — 199/200 条同一标签\n"
    calls = _capture(monkeypatch, _Proc(1, stdout=body))
    out = dc.section_agi_scoreboard()
    assert out["ok"] is True                      # 不进健康判定
    txt = "\n".join(out["lines"])
    assert "⚠   判定：" in txt or "⚠" in out["lines"][1]
    assert "zero_variance" in txt                 # 判定本身不能被吞掉
    cmd = calls[0][0]
    # 只读边界：就一个解释器 + 一个记分板脚本，不带任何开关，更不碰交易路径
    assert cmd[0] == sys.executable and Path(cmd[1]).name == "agi_judgment_scoreboard.py"
    assert len(cmd) == 2, cmd


def test_unavailable_is_not_rendered_as_clean(monkeypatch):
    _capture(monkeypatch, _Proc(2, stderr="[问不到] 行情/代理不可达：OSError: boom"))
    out = dc.section_agi_scoreboard()
    txt = "\n".join(out["lines"])
    assert "问不到" in txt or "不得" in txt
    assert "✅" not in txt                        # 拿不到数据绝不能显示成正常
    assert any("代理" in ln or "不可达" in ln for ln in out["lines"])


def test_timeout_is_reported_not_raised(monkeypatch):
    def boom(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=240)

    monkeypatch.setattr(dc.subprocess, "run", boom)
    out = dc.section_agi_scoreboard()
    assert out["ok"] is True
    assert any("TimeoutExpired" in ln for ln in out["lines"])


def test_block_numbering_and_exit_code_surface():
    """第 6 = 记分板，第 7 = 结论，且结论只看前 4 个健康区块。"""
    src = (ROOT / "scripts" / "daily_check.py").read_text(encoding="utf-8")
    assert 'lines.append("## 6. AGI 行情判断记分板（只读，不计入健康判定）")' in src
    assert 'lines.append("## 7. 结论")' in src
    gate = src.split("sections = {")[1].split("failed =")[0]
    assert "agi" not in gate and "carry" not in gate
