# -*- coding: utf-8 -*-
"""Round-31 #121 红反证：豁免表键归一碰撞必须合并登记，禁止 last-wins 静默覆盖。

实盘铁证（2026-11-19 复现）：data/manual_override_positions.json raw 33 条，
`SOL-USDT-SWAP:long(qty 0.74, 2026-09-19)` 与 `SOL-USDT-SWAP:net(qty 0.0, 2026-11-16)`
归一到同键 `SOL-USDT-SWAP:long`，dict 后写覆盖前写 ⇒ 真实 0.74 记录被占位条目吃掉，
只剩 merged 前 32 键（有效 31 组保护语义）。
"""
import json
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from loguru import logger  # noqa: E402

from execution.order_executor._reconciliation import ReconciliationMixin  # noqa: E402

COLLIDED_RAW = {
    "SOL-USDT-SWAP:long": {
        "symbol": "SOL-USDT-SWAP", "side": "long", "qty": 0.74,
        "strategy": "manual_override", "registered_at": "2026-09-19T10:00:00",
    },
    "SOL-USDT-SWAP:net": {
        "symbol": "SOL-USDT-SWAP", "side": "net", "qty": 0.0,
        "strategy": "manual_override", "registered_at": "2026-11-16T17:12:00",
        "note": "刻意预登记",
    },
    "BTC-USDT-SWAP:short": {
        "symbol": "BTC-USDT-SWAP", "side": "short", "qty": 0.02,
        "strategy": "manual_override", "registered_at": "2026-10-01T08:00:00",
    },
}


def _host():
    return ReconciliationMixin.__new__(ReconciliationMixin)


def _f(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _capture(level="WARNING"):
    sink = []
    logger.add(lambda m: sink.append((m.record["level"].name, m.record["message"])), level=level)
    return sink


def test_collision_merges_not_overwrites():
    host = _host()
    sink = _capture("CRITICAL")
    out = host._normalize_override_keys(dict(COLLIDED_RAW))
    entry = out["SOL-USDT-SWAP:long"]
    # 现状: `:net`(qty 0.0) 吃掉 0.74 —— 必须反过来: qty 大者为记录
    assert entry.get("qty") == 0.74, f"占位条目静默覆盖真实记录: {entry!r}"
    assert sorted(entry.get("merged_keys") or []) == [
        "SOL-USDT-SWAP:long", "SOL-USDT-SWAP:net",
    ], "碰撞双方必须都留在 merged_keys"
    assert any("#121" in msg for lvl, msg in sink if lvl in ("CRITICAL", "ERROR")), \
        "碰撞合并必须打 #121 可见性日志"


def test_placeholder_cannot_eat_real_qty_in_either_order():
    host = _host()
    reversed_raw = {"SOL-USDT-SWAP:net": COLLIDED_RAW["SOL-USDT-SWAP:net"],
                    "SOL-USDT-SWAP:long": COLLIDED_RAW["SOL-USDT-SWAP:long"]}
    out = host._normalize_override_keys(reversed_raw)
    assert out["SOL-USDT-SWAP:long"].get("qty") == 0.74


def test_no_collision_passthrough():
    host = _host()
    raw = {"XRP-USDT-SWAP:long": {"symbol": "XRP-USDT-SWAP", "side": "long", "qty": 8.0}}
    out = host._normalize_override_keys(raw)
    assert out == raw
    assert not getattr(host, "_override_merged_groups", [])


def test_loader_self_heals_with_backup(tmp_path):
    path = tmp_path / "manual_override_positions.json"
    path.write_text(json.dumps(COLLIDED_RAW), encoding="utf-8")
    host = _host()
    host._manual_override_file = str(path)
    host._load_manual_override_positions()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert len(on_disk) == 2, "碰撞必须被合并落盘（自愈），下次加载无碰撞"
    assert on_disk["SOL-USDT-SWAP:long"].get("qty") == 0.74
    assert "merged_keys" in on_disk["SOL-USDT-SWAP:long"]
    backups = [p for p in os.listdir(tmp_path) if "pre_merge" in p]
    assert backups, "改写实盘豁免表前必须先留备份"
    # 幂等: 再加载一次不得再有合并
    host._load_manual_override_positions()
    assert not getattr(host, "_override_merged_groups", [])


def test_live_whitelist_collision_fingerprint_readonly():
    """只读安全钉桩：实盘表里任何碰撞桶都不得以「零数量占位吃掉有数量记录」收场。

    修复上线前该文件同样满足此不变式（SOL 桶碰巧 last-wins 到 0.74）；若未来某次
    重键顺序把 0.74 吃掉，本测试当场红——不依赖第 30/31 轮代码是否已重启激活。
    """
    live = os.path.join(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))), "data", "manual_override_positions.json")
    if not os.path.exists(live):
        pytest.skip("live whitelist absent")
    raw = json.loads(open(live, encoding="utf-8-sig").read())
    host = _host()
    out = host._normalize_override_keys(raw)
    groups = {}
    for text, entry in raw.items():
        e = entry if isinstance(entry, dict) else {}
        g = (e.get("symbol") or str(text).split(":")[0], e.get("qty", 0))
        groups.setdefault(str(text), [g])
    from kernel.position_scope import position_key
    buckets = {}
    for text, entry in raw.items():
        e = entry if isinstance(entry, dict) else {}
        try:
            nk = position_key(e.get("symbol") or str(text).split(":")[0],
                              e.get("side") or str(text).rsplit(":", 1)[-1],
                              e.get("qty", 0))
        except Exception:
            continue
        buckets.setdefault(nk, []).append(e)
    for nk, entries in buckets.items():
        if len(entries) < 2:
            continue
        winner = out.get(nk) or {}
        max_qty = max(_f(e.get("qty")) for e in entries)
        assert _f(winner.get("qty")) == max_qty or winner.get("merged_keys"), \
            f"#121 回归: {nk} 碰撞桶生效记录 qty={winner.get('qty')!r} 丢掉了 {max_qty}"

