"""异步阻塞守卫（#6）单元测试
================================
用临时目录构造迷你 okx_client 与调用方，验证三条规则：
  1. async 函数内直接调用同步 okx_client 方法 → 违规；
  2. 已 await、同步函数内、非 okx_client 接收者、嵌套同步函数 → 不算违规；
  3. 基线冻结：新 key 或次数增加 → 失败；相同 → 通过。
外加真实仓库元门禁。
"""
import importlib.util
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "blocking_rest_guard.py"
_spec = importlib.util.spec_from_file_location("blocking_rest_guard", _SCRIPT)
brg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(brg)


_CLIENT_SOURCE = '''
class Client:
    def _make_request(self, method, path):
        return None

    def get_positions(self):
        return self.get_positions_checked()

    def get_positions_checked(self):
        return self._make_request("GET", "/api/v5/account/positions")

    def get_ticker(self, symbol):
        return self._make_request("GET", "/api/v5/market/ticker")

    def _helper(self):
        return self._make_request("GET", "/x")

    def get_via_helper(self):
        return self._helper()

    async def get_ticker_async(self, symbol):
        return None
'''


def _write_client(root: Path) -> None:
    path = root / "core" / "okx_client.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_CLIENT_SOURCE, encoding="utf-8")


# ── 敏感方法推导（含经公共方法的一次跳转）──────────────────────

def test_collect_sync_io_methods_transitive(tmp_path):
    _write_client(tmp_path)
    names = brg.collect_sync_io_methods(tmp_path)
    assert {"get_positions", "get_positions_checked", "get_ticker", "get_via_helper"} <= names
    assert "get_ticker_async" not in names
    assert "_make_request" not in names and "_helper" not in names


# ── 扫描规则 ─────────────────────────────────────────────────

SENSITIVE = {"get_positions", "get_ticker"}


def test_async_direct_call_flagged():
    source = "class M:\n    async def f(self):\n        return self.okx_client.get_positions()\n"
    keys = brg.scan_source(source, "core/x.py", SENSITIVE)
    assert keys == ["core/x.py::f::get_positions"]


def test_awaited_call_not_flagged():
    source = "class M:\n    async def f(self):\n        return await self.okx_client.get_positions()\n"
    assert brg.scan_source(source, "core/x.py", SENSITIVE) == []


def test_sync_function_not_flagged():
    source = "class M:\n    def f(self):\n        return self.okx_client.get_positions()\n"
    assert brg.scan_source(source, "core/x.py", SENSITIVE) == []


def test_other_receiver_not_flagged():
    source = "class M:\n    async def f(self):\n        return self._account_manager.get_positions()\n"
    assert brg.scan_source(source, "core/x.py", SENSITIVE) == []


def test_nested_sync_def_inside_async_not_flagged():
    source = (
        "class M:\n"
        "    async def f(self):\n"
        "        def g():\n"
        "            return self.okx_client.get_positions()\n"
        "        return g()\n"
    )
    assert brg.scan_source(source, "core/x.py", SENSITIVE) == []


def test_repeated_calls_counted():
    source = (
        "class M:\n"
        "    async def f(self):\n"
        "        self.okx_client.get_ticker('A')\n"
        "        self.okx_client.get_ticker('B')\n"
    )
    assert brg.scan_source(source, "core/x.py", SENSITIVE) == ["core/x.py::f::get_ticker"] * 2


# ── 基线冻结 ─────────────────────────────────────────────────

def test_new_violation_fails():
    problems = brg.evaluate({"a.py::f::get_positions": 1}, {"violations": {}})
    assert problems and "新增" in problems[0]


def test_count_increase_fails():
    problems = brg.evaluate(
        {"a.py::f::get_positions": 2},
        {"violations": {"a.py::f::get_positions": 1}},
    )
    assert problems and "增加" in problems[0]


def test_same_violations_pass():
    problems = brg.evaluate(
        {"a.py::f::get_positions": 1},
        {"violations": {"a.py::f::get_positions": 1, "old.py::g::get_ticker": 3}},
    )
    assert problems == []


def test_update_then_check_roundtrip(tmp_path, monkeypatch):
    _write_client(tmp_path)
    (tmp_path / "core" / "m.py").write_text(
        "class M:\n    async def f(self):\n        return self.okx_client.get_positions()\n",
        encoding="utf-8",
    )
    target = tmp_path / "baseline.json"
    monkeypatch.setattr(brg, "baseline_path", lambda root: target)
    snapshot = brg.update(tmp_path)
    assert target.exists()
    assert snapshot["violations"] == {"core/m.py::f::get_positions": 1}
    problems, current, _, _ = brg.check(tmp_path)
    assert problems == [] and current


# ── 真实仓库元门禁 ───────────────────────────────────────────

def test_live_repo_matches_committed_baseline():
    problems, current, baseline, sensitive = brg.check(_REPO)
    assert problems == [], (
        "异步阻塞守卫未通过：\n" + "\n".join(problems)
        + "\n\n新增调用请改用 okx_client 的 *_async 方法；"
          "如确认接受，执行 python scripts/blocking_rest_guard.py --update 并说明理由"
    )
    assert {"get_positions", "get_ticker", "get_account_info"} <= sensitive
    assert current == baseline["violations"]
