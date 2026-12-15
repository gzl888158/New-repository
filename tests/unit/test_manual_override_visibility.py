"""#117 豁免表启动期可见性：读不到、读错文件、键全丢、存在第二份表，都必须留下可见痕迹。

**Why**：白名单是「非自己下的单不撤不改不碰」的唯一数据源，而它的所有失效模式过去都表现为
一句安静日志甚至零日志。三条真实历史失效各有对应的判据：

1. 路径算错（两级 dirname 落到 `execution/data/`）⇒ 读到陈旧副本，日志一切正常。
2. 键格式退化（`:net` 旧键与实查键不相交，#81）⇒ 归一化后条目归零，名单形同清空。
3. JSON 损坏 ⇒ 只 `logger.warning` 一句然后把表清空，之后再无人提起。

本文件同时钉住接线：载入侧必须无条件过判据，判据本身不得改动任何状态（观测，不拦截）。
"""
import inspect
import json
import os

import pytest
from loguru import logger

from execution.order_executor._reconciliation import ReconciliationMixin
from kernel.manual_override_scope import manual_override_whitelist_path
from kernel.manual_override_visibility import audit_copies, audit_load, report_findings

AUTH = manual_override_whitelist_path()
XRP = "XRP-USDT-SWAP"
ETH = "ETH-USDT-SWAP"


@pytest.fixture(autouse=True)
def _clean_reported_state():
    """进程级去重集合必须每例清空：否则后跑的用例看不见任何日志。"""
    from kernel import manual_override_visibility as visibility
    visibility._REPORTED.clear()
    yield
    visibility._REPORTED.clear()


@pytest.fixture(autouse=True)
def _no_live_repo_scan(monkeypatch):
    """默认关掉真实目录扫描：判据用例不该耦合仓库里恰好躺着哪些副本（副本用例自己打开）。"""
    monkeypatch.setattr("kernel.manual_override_visibility._iter_sibling_whitelists",
                        lambda: iter([]))


@pytest.fixture
def logs():
    """捕获 loguru 记录为 (级别名, 文本) 列表。"""
    sink = []
    handler = logger.add(lambda message: sink.append(
        (message.record["level"].name, message.record["message"])), level="INFO")
    yield sink
    logger.remove(handler)


def _codes(findings):
    return [finding.code for finding in findings]


def _entry(symbol, side="long"):
    return {f"{symbol}:{side}": {"symbol": symbol, "side": side, "qty": 154.0}}


# ── 判据本体 ──────────────────────────────────────────────

def test_non_authoritative_path_is_critical():
    """读错文件是这条链最隐蔽的失效：路径不等于权威路径必须是 CRITICAL。"""
    findings = audit_load(path=os.path.join("execution", "data", "manual_override_positions.json"),
                          raw=_entry(XRP), entries=_entry(XRP))
    assert "non_authoritative_path" in _codes(findings)
    assert [f.level for f in findings if f.code == "non_authoritative_path"] == ["CRITICAL"]


def test_authoritative_path_has_no_path_complaint():
    """正向例：路径正确时不得凭空造出告警（挡住「把告警常开」这种假修复）。"""
    findings = audit_load(path=AUTH, raw=_entry(XRP), entries=_entry(XRP))
    assert "non_authoritative_path" not in _codes(findings)


def test_load_error_is_critical_and_short_circuits():
    """加载异常必须 CRITICAL，且不再产出「已加载」这种误导性 INFO。"""
    findings = audit_load(path=AUTH, raw=None, entries={}, error="Expecting value: line 1")
    assert "load_failed" in _codes(findings)
    assert "whitelist_loaded" not in _codes(findings)
    assert "whitelist_absent" not in _codes(findings)


def test_missing_file_warns_that_table_is_empty():
    """文件不存在 = 本次启动零豁免：必须是 WARNING 而不是静默。"""
    findings = audit_load(path="/nonexistent/manual_override_positions.json",
                          raw=None, entries={})
    assert "whitelist_absent" in _codes(findings)
    assert "本次启动豁免表为空" in next(
        f.message for f in findings if f.code == "whitelist_absent")


def test_non_mapping_payload_is_critical():
    """顶层结构不是对象（例如被写成列表）时内容已被忽略，必须留下 CRITICAL。"""
    findings = audit_load(path=AUTH, raw=[{"symbol": XRP}], entries={})
    assert "whitelist_not_mapping" in _codes(findings)


def test_normalized_to_zero_entries_is_critical():
    """改前必红：原始条目非空却归一化出 0 条——#81 的 `:net` 失配正是这个样子。"""
    raw = {f"{XRP}:net": {"symbol": XRP}}
    findings = audit_load(path=AUTH, raw=raw, entries={})
    assert "keys_normalized_to_zero" in _codes(findings)
    assert "名单形同清空" in next(f.message for f in findings if f.code == "keys_normalized_to_zero")


def test_healthy_load_is_single_info_line():
    """正常路径只该有一条 INFO，不制造噪声。"""
    findings = audit_load(path=AUTH, raw=_entry(XRP), entries=_entry(XRP))
    assert [f.code for f in findings] == ["whitelist_loaded"]
    assert "1 条生效" in findings[0].message


def test_partial_key_collision_is_critical():
    """改前必红：`:net` 旧键归一后与真实方向键撞成同一个键，一条豁免被静默覆盖。

    实盘登记表此刻就是这个状态（32 条原始条目只剩 31 条生效），所以这条判据不是理论用例。
    """
    raw = {**_entry(XRP, "long"), f"{XRP}:net": {"symbol": XRP, "side": "net", "qty": 0.0}}
    entries = {f"{XRP}:long": raw[f"{XRP}:long"]}
    findings = audit_load(path=AUTH, raw=raw, entries=entries)
    assert "keys_collapsed" in _codes(findings)
    assert "whitelist_loaded" not in _codes(findings), "有覆盖发生时不能再报『正常加载』"
    assert next(f.level for f in findings if f.code == "keys_collapsed") == "CRITICAL"


def test_collision_group_names_both_losing_keys():
    """告警必须点名被覆盖的原始键，否则操作者无法判断丢的是哪条豁免。"""
    raw = {**_entry(XRP, "long"), f"{XRP}:net": {"symbol": XRP, "side": "net", "qty": 0.0}}
    message = next(f.message for f in audit_load(path=AUTH, raw=raw,
                                                 entries={f"{XRP}:long": raw[f"{XRP}:long"]})
                   if f.code == "keys_collapsed")
    assert f"{XRP}:net" in message and f"{XRP}:long" in message


def test_distinct_keys_are_not_reported_as_collision():
    """正反例：多键各自生效时不得凭空造出覆盖告警（挡住「把正常归一当故障」）。"""
    raw = {**_entry(XRP, "long"), **_entry(ETH, "long")}
    entries = {**_entry(XRP, "long"), **_entry(ETH, "long")}
    assert "keys_collapsed" not in _codes(audit_load(path=AUTH, raw=raw, entries=entries))


def test_audit_never_raises_on_any_shape():
    """可见性判据绝不能自己变成新的故障源：任意畸形输入只能返回列表。"""
    for entries in (None, [], "table", 0, {"k": None}):
        for raw in (None, {}, [], "x", 3):
            out = audit_load(path="", raw=raw, entries=entries)
            assert isinstance(out, list)


# ── 第二份表检测 ──────────────────────────────────────────

def test_second_copy_with_unique_symbol_escalates(tmp_path, monkeypatch):
    """副本里有生效表没有的 symbol ⇒ 操作者可能编辑了错的那份，必须 CRITICAL。"""
    copy = tmp_path / "manual_override_positions.json"
    copy.write_text(json.dumps(_entry(ETH)), encoding="utf-8")
    monkeypatch.setattr("kernel.manual_override_visibility._iter_sibling_whitelists",
                        lambda: iter([str(copy)]))
    findings = audit_copies(AUTH, _entry(XRP))
    assert [f.code for f in findings] == ["duplicate_whitelist_conflict"]
    assert findings[0].level == "CRITICAL"


def test_second_copy_without_unique_symbol_is_warning(tmp_path, monkeypatch):
    """副本只是子集 ⇒ 没有额外暴露，降为 WARNING（建议删除以免误编辑）。"""
    copy = tmp_path / "manual_override_positions.json"
    copy.write_text(json.dumps(_entry(XRP)), encoding="utf-8")
    monkeypatch.setattr("kernel.manual_override_visibility._iter_sibling_whitelists",
                        lambda: iter([str(copy)]))
    findings = audit_copies(AUTH, _entry(XRP))
    assert [f.code for f in findings] == ["duplicate_whitelist_copy"]


def test_authoritative_path_is_never_reported_as_copy(monkeypatch):
    """权威表自身不算副本：否则每次启动都会自己告警自己。"""
    monkeypatch.setattr("kernel.manual_override_visibility._iter_sibling_whitelists",
                        lambda: iter([AUTH]))
    assert audit_copies(AUTH, _entry(XRP)) == []


def test_unreadable_copy_degrades_instead_of_raising(tmp_path, monkeypatch):
    """副本读不出（损坏/非 JSON）时只能降级为 WARNING，不许把启动审计炸掉。"""
    copy = tmp_path / "manual_override_positions.json"
    copy.write_text("{ this is not json", encoding="utf-8")
    monkeypatch.setattr("kernel.manual_override_visibility._iter_sibling_whitelists",
                        lambda: iter([str(copy)]))
    assert [f.code for f in audit_copies(AUTH, _entry(XRP))] == ["duplicate_whitelist_copy"]


# ── 接线：真载入侧 → 真判据 ────────────────────────────────

class _LoadHost(ReconciliationMixin):
    """只测载入侧：不碰交易所、不碰数据库。"""

    def __init__(self, path):
        self._manual_override_file = path
        self._manual_override_positions = {}


def test_loader_logs_missing_file(tmp_path, logs):
    """改前必红：旧代码遇到文件不存在时一行日志都没有。"""
    _LoadHost(str(tmp_path / "absent.json"))._load_manual_override_positions()
    assert any("manual-override-visibility" in text and "whitelist_absent" in text
               for _level, text in logs), logs


def test_loader_logs_non_authoritative_path(tmp_path, logs):
    """改前必红：读到别处的表时，旧代码一样静默。"""
    other = tmp_path / "manual_override_positions.json"
    other.write_text(json.dumps(_entry(XRP)), encoding="utf-8")
    _LoadHost(str(other))._load_manual_override_positions()
    assert any("non_authoritative_path" in text for _level, text in logs), logs
    assert any("CRITICAL" == level for level, _text in logs), logs


def test_loader_logs_corrupt_file_as_critical(tmp_path, logs):
    """JSON 损坏：旧代码只有一句中文 warning，判据层再补一条结构化 CRITICAL。"""
    broken = tmp_path / "manual_override_positions.json"
    broken.write_text("{ broken", encoding="utf-8")
    host = _LoadHost(str(broken))
    host._load_manual_override_positions()
    assert host._manual_override_positions == {}
    assert any("load_failed" in text for _level, text in logs), logs


def test_loader_reports_live_whitelist_without_crashing(tmp_path, logs):
    """可见性只观测不拦截：读真实登记副本不得改变条目口径（归一化前后可差，但必须解释差异）。

    #121 起加载器带自愈落盘：直接对实盘路径跑载入会把登记表重写（2026-11-19 15:42:56 实际
    发生过一次）。改为 tmp 副本载入，并钉死「测试全程未触碰实盘文件字节」。
    """
    with open(AUTH, "rb") as fh:
        before = fh.read()
    copy = tmp_path / "manual_override_positions.json"
    copy.write_bytes(before)
    host = _LoadHost(str(copy))
    host._load_manual_override_positions()
    registered = json.loads(before.decode("utf-8"))
    kept = len(host._manual_override_positions)
    # r179（2026-12-15）：XRP 手动平仓后清理登记，空表（0 条）是合法状态；
    # 归一化仍不得凭空增加条目（0 <= kept <= len(registered)）。
    assert 0 <= kept <= len(registered)
    with open(AUTH, "rb") as fh:
        assert fh.read() == before, "测试侧改写了实盘豁免表——自愈落盘不得从测试面触发"
    assert any("whitelist_loaded" in text for _level, text in logs) or \
        any("keys_collapsed" in text for _level, text in logs), logs


def test_loader_survives_missing_attribute(tmp_path):
    """属性还没初始化时也不该抛：可见性检查不能变成启动故障。"""
    host = _LoadHost(str(tmp_path / "absent.json"))
    del host._manual_override_positions
    host._load_manual_override_positions()


def test_loader_is_wired_to_the_audit(monkeypatch):
    """接线钉子：载入侧必须真调判据，而不是只加了一条中文日志。"""
    src = inspect.getsource(ReconciliationMixin._load_manual_override_positions)
    assert "audit_load(" in src and "report_findings(" in src
    module_src = inspect.getsource(inspect.getmodule(ReconciliationMixin))
    assert "from kernel.manual_override_visibility import" in module_src


def test_report_findings_dedupes_per_key(logs):
    """同一份表被反复重载时只报一次：启动可见性不是刷屏许可证。"""
    findings = audit_load(path=AUTH, raw=None, entries={})
    assert report_findings(findings, dedupe_key="boot")
    assert report_findings(findings, dedupe_key="boot") == []


def test_stale_entries_flagged_but_not_deleted():
    from kernel.manual_override_visibility import audit_stale_entries
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(days=61)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()
    findings = audit_stale_entries({
        "XRP-USDT-SWAP:long": {"symbol": "XRP-USDT-SWAP", "registered_at": old},
        "ETH-USDT-SWAP:short": {"symbol": "ETH-USDT-SWAP", "registered_at": fresh},
        "SOL-USDT-SWAP:long": {"symbol": "SOL-USDT-SWAP"},  # 无 registered_at
    })
    codes = {f.code for f in findings}
    assert "stale_entries" in codes
    assert any("XRP-USDT-SWAP:long" in f.message for f in findings)
    # fresh/无时间戳 的条目不得被判过期
    assert not any("ETH-USDT-SWAP" in f.message for f in findings)
    assert not any("SOL-USDT-SWAP" in f.message for f in findings)
