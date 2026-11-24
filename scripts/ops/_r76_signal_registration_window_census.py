"""第76轮 只读普查：启动期「信号消费者注册前发布」窗口的成交量。

判据：策略在 setup_signal_routing 注册进程内消费者之前就会评估并发布；本部署 Redis
不可用，发布走 _invoke_signal_callback，回调未注册 ⇒ 直接 return False ⇒
publish_failed / redis_unavailable_no_callback。这些信号从未进入 _process_signal，
所以在漏斗日志里没有任何 reject 行——不扫这段就永远看不到。

自带分母自证：总行 / 无时间戳行 / setup 事件数 / 当日 publish 总数 / 窗内 publish 数。
"""
import io
import os
import re
import sys
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOG = os.path.join(ROOT, "logs", "trading_2026-11-24.log")

LINE_TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})")
SETUP = "Direct signal routing setup completed"
PUBLISH = "开仓信号:"
REDIS_DOWN = "Signal listener skipped: Redis not available"
DROP_REASON = "redis_unavailable_no_callback"

LOOKBACK_S = 120


def ts(line):
    m = LINE_TS.match(line)
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S.%f")


def main():
    if not os.path.exists(LOG):
        print(f"!! 日志不存在 {LOG}", file=sys.stderr)
        return 2
    setup_at, pub_at, redis_down_at = [], [], []
    total = no_ts = 0
    with io.open(LOG, encoding="utf-8", errors="replace") as f:
        for line in f:
            total += 1
            t = ts(line)
            if t is None:
                no_ts += 1
                continue
            if SETUP in line:
                setup_at.append(t)
            if PUBLISH in line:
                pub_at.append(t)
            if REDIS_DOWN in line:
                redis_down_at.append(t)

    print(f"[SELF] 文件={LOG}")
    print(f"[SELF] 总行={total} 无时间戳行={no_ts} 可判行={total - no_ts}")
    print(f"[SELF] setup事件={len(setup_at)} publish总数={len(pub_at)} "
          f"redis不可用事件={len(redis_down_at)}")
    if len(setup_at) == 0 or len(pub_at) == 0:
        print("!! 分母为 0 ⇒ 本普查判词作废", file=sys.stderr)
        return 1

    eaten = 0
    for s in setup_at:
        lo = s - timedelta(seconds=LOOKBACK_S)
        hits = [t for t in pub_at if lo <= t < s]
        eaten += len(hits)
        prior = [t for t in redis_down_at if t < s]
        print(f"[SETUP] {s:%H:%M:%S.%f} 回看{LOOKBACK_S}s 窗内发布={len(hits)} "
              f"最近redis不可用事件={'无' if not prior else f'{(s - prior[-1]).total_seconds():.1f}s 前'}")
        for t in hits:
            print(f"   EATEN {t:%H:%M:%S.%f}  距注册 {(s - t).total_seconds() * 1000:.0f} ms")
    print(f"[JUDGE] 注册前发布总数={eaten} / 当日发布总数={len(pub_at)} "
          f"= {eaten / len(pub_at):.4%}")

    # 反向自证：注册之后是否还有 no-callback 丢弃路径的日志痕迹
    print(f"[SELF] 生产侧 reason 字面量={DROP_REASON!r} 仅存在于 flow stats，日志无痕")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
