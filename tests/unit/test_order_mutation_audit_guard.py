"""#76 的 CI 守卫：动单出口反查清单必须与代码同步。

重启前预检靠的是 `scripts/ops/order_mutation_audit.py --check`：它按 REST 写出口反查
所有下单/撤单/改单/平仓调用点，要求每个点都在基线里登记并带结论。历史上这条清单是
按包名正查出来的（#76 的教训：那样必然漏 `execution/stale_order_manager.py`）。
把它挂进回归，新增动单出口而未复核就会被 CI 拦下，而不是等下一次重启预检。
"""

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
AUDIT = REPO / "scripts" / "ops" / "order_mutation_audit.py"

sys.path.insert(0, str(REPO / "scripts" / "ops"))
import order_mutation_audit as audit  # noqa: E402


def test_every_mutation_site_is_registered_with_a_verdict():
    """等价于重启前预检：未登记/基线过期/结论非法/缺归属边界 → 退出码非 0。"""
    proc = subprocess.run([sys.executable, str(AUDIT), "--check"],
                          cwd=REPO, capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")


def test_exchange_enumerating_sinks_carry_their_own_boundary():
    """`cancel_all_orders` / 断连全撤 自己在函数内枚举交易所挂单，边界必须长在出口本体上。"""
    sinks, _ = audit.find_sinks()
    internal = audit.client_internal_guards(sinks)
    for name in audit.SINKS_REQUIRING_GUARD:
        assert name in sinks, f"出口本体清单变了，{name} 需要重新确认"
        assert internal.get(name), f"{name} 失去归属边界（GUARD_TOKENS 口径）"


def test_baseline_covers_both_normal_and_algo_ownership_criteria():
    """普通单与条件单判据不同，基线里两种都得有结论（#91 的算法单口径不能退化成前缀单判）。"""
    sites = audit.load_baseline().get("sites", [])
    assert sites, "基线未生成"
    verdicts = {s["verdict"] for s in sites}
    assert verdicts <= set(audit.VERDICTS), f"存在非法结论取值: {verdicts - set(audit.VERDICTS)}"
    assert "unguarded" not in verdicts, "仍有无归属判定的动单出口"
    algo_sites = [s for s in sites if s["sink"] == "cancel_algo_order"]
    assert algo_sites, "条件单撤单出口从清单里消失，反查口径可能失效"
