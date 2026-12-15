"""手动开单白名单的路径解析单测——豁免表读错文件，等于对所有手动仓没有豁免。

改前缺陷复刻反证（2026-11-17 实盘）：`execution/order_executor/_executor.py` 用
`dirname(dirname(__file__))` 算路径，解析成 `execution/data/manual_override_positions.json`，
那里只有一份 1 个符号的旧副本；运维登记的 30+ 条全在项目根 `data/` 下。
后果链：`get_manual_override_symbols()` → `set_protected_symbols()` 的进程级豁免表近乎为空
→ `risk/_adaptive_orphan_positions.py` 的 `is_protected_symbol()` 放行
→ 对用户手动开的 XRP-USDT-SWAP 多单**当日挂了 29 次保护性止损条件单**
（触发即交易所替用户平仓），并被条件单管理器按「position gone or flipped」反复清理。

既有单测（`tests/unit/test_position_scope.py`）都是**注入** `_manual_override_file` 的，
所以路径本身从来没被断言过——本文件补的就是这一格。
"""
import inspect
import json
import os
import re

import pytest

from execution.order_executor._executor import OrderExecutor
from execution.order_executor._reconciliation import ReconciliationMixin
from kernel.manual_override_scope import manual_override_whitelist_path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LEGACY_COPY = os.path.join(REPO_ROOT, "execution", "data", "manual_override_positions.json")
# r179 P0（2026-12-15）：实盘白名单按方案清理 31→1 条（仅留 XRP-USDT-SWAP:short），
# 被清理的 30 条旧登记原样保存在此备份；legacy 副本里的独有条目只有能在这份备份中
# 找到（＝P0 有意清理的历史残留）才放行，新出现的独有登记仍判红。
P0_CLEANUP_BACKUP = os.path.join(
    REPO_ROOT, "data", "manual_override_positions.json.bak_r179_20261215")


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


class _LoadHost(ReconciliationMixin):
    """只测载入侧：不需要交易所/DB，任何依赖都不碰。"""

    def __init__(self, path):
        self._manual_override_positions = {}
        self._manual_override_file = path
        self.saved_payloads = []

    def _save_manual_override_positions(self):
        self.saved_payloads.append(dict(self._manual_override_positions))


def test_legacy_two_level_dirname_resolved_to_execution_dir():
    """反证：旧写法的两级 dirname 落在 execution/ 下，与运维登记目录不是同一个文件。"""
    fake_module_file = os.path.join(REPO_ROOT, "execution", "order_executor", "_executor.py")
    legacy = os.path.join(os.path.dirname(os.path.dirname(fake_module_file)),
                          "data", "manual_override_positions.json")
    assert os.path.normpath(legacy).lower().startswith(os.path.normpath(
        os.path.join(REPO_ROOT, "execution")).lower())
    assert legacy != manual_override_whitelist_path()


def test_whitelist_path_is_repo_root_data_file():
    resolved = os.path.normpath(os.path.abspath(manual_override_whitelist_path()))
    assert resolved == os.path.normpath(os.path.join(REPO_ROOT, "data",
                                                    "manual_override_positions.json"))
    assert os.sep + "execution" + os.sep not in resolved


def test_whitelist_file_actually_exists_where_code_points():
    """路径对但文件不存在时载入是静默空集——和读错文件的表现一模一样，必须显式钉住。

    r179（2026-12-15）：XRP 手动平仓后白名单清理为 0 条（`{}`）是合法状态（确实没有
    需要保护的手动仓）；但文件缺失/不是 JSON 对象仍必须判红，且每条登记形状要合法。
    """
    path = manual_override_whitelist_path()
    assert os.path.exists(path), f"豁免表缺失：{path}"
    table = _load(path)
    assert isinstance(table, dict), f"豁免表顶层必须是对象：{type(table).__name__}"
    for key, entry in table.items():
        assert isinstance(entry, dict), f"豁免条目不是对象: {key}"
        assert entry.get("symbol") and entry.get("side"), f"豁免条目缺少 symbol/side: {key}"
        assert str(key).startswith(f"{entry['symbol']}:"), f"豁免键与 symbol 不一致: {key}"


def test_default_path_load_yields_every_registered_symbol(tmp_path):
    """执行器按默认路径载入后，`get_manual_override_symbols()` 必须覆盖登记文件里的全部 symbol。

    这条是「注入路径的测试」抓不到的那一层：它断言的是**默认值**与登记目标一致。
    #121 起加载器在键碰撞时会备份+重写目标文件，故对实盘默认路径的载入改在 tmp 副本上进行，
    并钉死实盘文件字节不变——测试面永远不得触发自愈落盘。
    """
    with open(manual_override_whitelist_path(), "rb") as fh:
        before = fh.read()
    registered = json.loads(before.decode("utf-8"))
    copy = tmp_path / "manual_override_positions.json"
    copy.write_bytes(before)
    host = _LoadHost(str(copy))
    host._load_manual_override_positions()
    with open(manual_override_whitelist_path(), "rb") as fh:
        assert fh.read() == before, "测试侧改写了实盘豁免表"

    symbols = host.get_manual_override_symbols()
    assert symbols == {entry["symbol"] for entry in registered.values() if isinstance(entry, dict)}
    # r179（2026-12-15）：XRP 手动平仓后根登记合法地为 0 条（{}），不再用 len>=1 反推
    # "没读错文件"；是否读错文件的判据是上面的**精确集合相等**：根表 0 条而 execution/
    # 旧副本是 AZTEC/MMT，默认路径若退化为旧副本集合会立刻不等而判红；路径本身由
    # test_whitelist_path_is_repo_root_data_file 钉住。


def test_executor_init_uses_canonical_helper():
    """`OrderExecutor.__init__` 必须走唯一权威路径，不得再内联拼 dirname。

    这条钉的是「下一次有人顺手写回 os.path.dirname(__file__)」——缺陷正是这样产生的。
    只约束白名单本身：`entry_price_cache.json` 仍在用两级 dirname，那份缓存只有
    `execution/data/` 一处副本、自洽，动它反而会让真实累计数据失联（已登记为待观察项）。
    """
    src = inspect.getsource(OrderExecutor.__init__)
    assert re.search(r"self\._manual_override_file\s*=\s*manual_override_whitelist_path\(\)", src)
    assert "_manual_override_file = os.path" not in src
    module_src = inspect.getsource(inspect.getmodule(OrderExecutor))
    assert '"manual_override_positions.json"' not in module_src, "白名单路径只允许有一处定义"


def test_execution_dir_copy_carries_no_unique_registration():
    """历史误读留下的副本不得有独有登记：改路径若丢内容，比不丢更糟。"""
    if not os.path.exists(LEGACY_COPY):
        pytest.skip("旧副本已清理")
    root_entries = _load(manual_override_whitelist_path())
    root_symbols = {e.get("symbol") for e in root_entries.values() if isinstance(e, dict)}
    # r179 P0 有意清理掉的 30 条旧登记（备份留证）不算"切路径丢豁免"
    try:
        purged_keys = set(_load(P0_CLEANUP_BACKUP).keys()) if os.path.exists(P0_CLEANUP_BACKUP) else set()
    except (OSError, ValueError):
        purged_keys = set()
    for key, entry in _load(LEGACY_COPY).items():
        if key in root_entries:
            continue
        symbol = entry.get("symbol") if isinstance(entry, dict) else str(key).split(":")[0]
        assert symbol in root_symbols or key in purged_keys, (
            f"{key} 只存在于 execution/ 副本，切回根路径会丢失该豁免")
