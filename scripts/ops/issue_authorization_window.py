"""授权窗口下发工具（台账#388，第 86 轮）：限时/限范围/限量地放行 L0，而不是解除 L0。

现行令「KillSwitch 不得由人解除」的替代出口。运营者在这里做一次**会自己失效**的授权：

    python scripts/ops/issue_authorization_window.py --status
    python scripts/ops/issue_authorization_window.py --minutes 30 --symbols SUI-USDT-SWAP \\
        --strategies scalping --max-orders 6 --max-notional 60 --reason "账户对齐后首批"
    python scripts/ops/issue_authorization_window.py --revoke --reason "先停一下"

三条口径：
  · 令牌只从环境变量 `KILLSWITCH_DISABLE_TOKEN` 读（不走命令行，避免进进程列表/外壳历史），
    值永不打印、永不落盘；磁盘上只留 `sha256` 摘要与 `actor_token_fp`。
  · 窗口到期即失效，链路会自动重新武装 L0（`orchestration/scheduler/_authorization_chain.py`）；
    本工具**不**接触 `kill_switch_state.json`，也不解除任何东西。
  · L0 若由风险事件自动武装（`arm_class=risk_auto`）或启动时凭证不可信回武装
    （`boot_fail_closed`），窗口一律无效——判据在 `core/authorization_window.py`，本工具只复述。

退出码：0 成功 / 1 被拒（无令牌、时长越界、撤销失败）/ 2 状态不可读。
"""
import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except Exception:
    pass

from core.authorization_window import (  # noqa: E402
    HARD_MAX_DURATION_S, AuthorizationWindow, default_window_path,
)
from core.deferred_signal_queue import DeferredSignalQueue, default_queue_path  # noqa: E402
from utils.operator_authorization import ENV_TOKEN_KEY  # noqa: E402


def _read_arm_class() -> str:
    """只读盘上的武装类别（不实例化 KillSwitch，避免这个工具去写实盘状态文件）。"""
    path = os.path.join(str(ROOT), "data", "kill_switch_state.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh) or {}
        return str(data.get("arm_class") or ("unknown" if not data.get("enabled") else "unknown"))
    except FileNotFoundError:
        return "no_state_file"
    except Exception as e:
        return f"unreadable:{type(e).__name__}"


def _show_status(win: AuthorizationWindow, queue: DeferredSignalQueue) -> int:
    st = win.status()
    qs = queue.stats()
    print(f"[window] path={default_window_path(None)}")
    print(f"[window] active={st.get('active')} verdict={st.get('verdict') or '(有效)'} "
          f"window_id={st.get('window_id')} expires_at={st.get('expires_at')} "
          f"remaining_s={st.get('remaining_s')}")
    print(f"[window] usage={st.get('usage') or 'n/a'} limits={st.get('limits') or 'n/a'}")
    print(f"[kill_switch] arm_class={_read_arm_class()} "
          f"（risk_auto/boot_fail_closed 任何窗口都压不过）")
    print(f"[queue] path={default_queue_path(None)} pending={qs.get('pending')} "
          f"by_state={qs.get('by_state')} oldest_pending_age_s={qs.get('oldest_pending_age_s')} "
          f"max_age_s={qs.get('max_age_s')} pushed={qs.get('pushed')} "
          f"dispatched={qs.get('dispatched')} expired={qs.get('expired')}")
    return 0 if st.get("path") or st.get("verdict") != "state_unreadable" else 2


def main() -> int:
    ap = argparse.ArgumentParser(description="下发/撤销运营者开仓授权窗口（台账#388）")
    ap.add_argument("--status", action="store_true", help="只读：窗口结论 + 队列台账（默认行为）")
    ap.add_argument("--minutes", type=float, help="窗口时长（分钟，≤ %.0f）" % (HARD_MAX_DURATION_S / 60))
    ap.add_argument("--start-in", type=float, default=0.0, help="延迟生效秒数")
    ap.add_argument("--symbols", default="", help="逗号分隔的授权币种；留空且不给 --allow-all-symbols 即拒绝")
    ap.add_argument("--strategies", default="", help="逗号分隔的授权策略")
    ap.add_argument("--allow-all-symbols", action="store_true")
    ap.add_argument("--allow-all-strategies", action="store_true")
    ap.add_argument("--max-orders", type=int, default=10)
    ap.add_argument("--max-notional", type=float, default=10.0, help="窗口内累计名义金额上限（USDT）")
    ap.add_argument("--reason", default="cli_authorization_window")
    ap.add_argument("--revoke", action="store_true", help="撤销当前窗口")
    ap.add_argument("--request-id", default="", help="与审计行同源的 rid（缺省自动生成）")
    args = ap.parse_args()

    win = AuthorizationWindow()
    queue = DeferredSignalQueue()

    if args.revoke:
        out = win.revoke(reason=args.reason, request_id=args.request_id)
        print(f"[revoke] ok={out.get('ok')} verdict={out.get('verdict') or '(applied)'} "
              f"window_id={out.get('window_id')} at={datetime.now().isoformat(timespec='seconds')}")
        return 0 if out.get("ok") else 1

    if args.minutes is None:
        return _show_status(win, queue)

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    strategies = [s.strip().lower() for s in (args.strategies or _infer_strategies()).split(",") if s.strip()]
    if not args.allow_all_symbols and not symbols:
        print("[issue] 拒绝：必须显式给出 --symbols 或 --allow-all-symbols（不给默认全开）")
        return 1
    if not args.allow_all_strategies and not strategies:
        print("[issue] 拒绝：必须显式给出 --strategies 或 --allow-all-strategies")
        return 1

    out = win.issue(expires_in_s=args.minutes * 60.0, starts_in_s=args.start_in,
                    symbols=symbols, strategies=strategies,
                    allow_all_symbols=args.allow_all_symbols,
                    allow_all_strategies=args.allow_all_strategies,
                    max_orders=args.max_orders, max_notional_usdt=args.max_notional,
                    reason=args.reason, request_id=args.request_id)
    if not out.get("ok"):
        print(f"[issue] 被拒 verdict={out.get('verdict')} detail={out.get('detail', '')} "
              f"（令牌键名 {ENV_TOKEN_KEY}，值不打印）")
        return 1
    print(f"[issue] 窗口已下发 window_id={out['window_id']} rid={out['request_id']}")
    print(f"[issue] 起={out['starts_at']} 止={out['expires_at']}")
    print(f"[issue] scope symbols={symbols or 'ALL'} strategies={strategies or 'ALL'} "
          f"limits orders={args.max_orders} notional={args.max_notional}")
    print(f"[issue] 队列里等待的信号将在下一个 tick（≤5s）被重新推回主链；"
          f"到期后链路自动重新武装 L0。当前 pending={queue.pending_count()}")
    return 0


def _infer_strategies() -> str:
    """没给 --strategies 时不猜：返回空串，由调用方按「显式拒绝」处理。"""
    return ""


if __name__ == "__main__":
    raise SystemExit(main())
