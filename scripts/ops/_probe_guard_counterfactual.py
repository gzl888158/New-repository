"""临时探针（不提交）：把手动开单豁免判据改成恒 False，逐条重跑 #96 守卫测试。

用途 = 证明这些断言真的在拦单：HEAD（无守卫）下它们必须全部失败。
不改动生产代码、不碰 git 状态，只在内存里替换模块属性。
"""
import sys
import traceback

sys.path.insert(0, ".")

import risk.global_risk as gr
import execution.order_executor._signal_handling as sh
import core.account_manager as am
import core.position_manager as pm
import core.conditional_order_manager as com
import risk.correlation_risk as cr
import risk.black_swan_protection as bs
import risk._adaptive_orphan_positions as ao
import kernel.manual_override_scope as mos

TESTS = []
import tests.unit.test_global_risk_manual_override_guard as t_gr
import tests.unit.test_manual_override_scope_wiring as t_wire

TARGETS = [(gr, "_force_liquidation/_reduce_position"), (sh, "_manage_orphan_risk"),
           (am, "_reduce_exposure"), (pm, "_trigger_drawdown_reduce"),
           (com, "heartbeat_check/_sync_with_exchange"), (cr, "_reduce_high_corr_positions"),
           (bs, "_direct_close_all"), (ao, "_submit_orphan_stop_order/_submit_orphan_market_close")]

for mod, label in TARGETS:
    if hasattr(mod, "is_protected_symbol"):
        mod.is_protected_symbol = lambda *a, **k: False
mos._protected.clear()  # 判据虽恒 False，仍保持注册表可写入（测试自身会写）

cases = [(n, f) for n, f in vars(t_gr).items() if n.startswith("test_") and callable(f)]
cases += [(n, f) for n, f in vars(t_wire).items() if n.startswith("test_") and callable(f)]

red = green = 0
for name, fn in cases:
    try:
        fn()
        green += 1
        print(f"[GREEN-WITHOUT-GUARD] {name}  <-- 断言无效，需要加强")
    except AssertionError:
        red += 1
        print(f"[RED] {name}")
    except Exception:
        red += 1
        print(f"[RED-EXC] {name}: {traceback.format_exc().splitlines()[-1][:160]}")

print(f"\nno-guard run: red={red} green={green} / total={len(cases)}")
