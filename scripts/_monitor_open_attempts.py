"""开仓尝试监控：扫描最近日志，分类汇总每层拦截记录"""
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

LOG = "logs/trading_2026-10-10.log"
CUTOFF = datetime(2026, 10, 10, 12, 48, 30)  # 系统启动时间

# 拦截层分类（按责任域）
LAYERS = {
    # 信号生成层
    "信号生成/grid":     [r"grid_strategy.*signal", r"signal_generator"],
    "信号质量门":         [r"signal_quality", r"quality.*gate", r"min_signal_quality"],
    # 成本/利润层
    "利润成本比门":       [r"profit_cost_ratio", r"cost_ratio", r"expected_profit", r"cost_analyzer"],
    "滑点/费用":          [r"slippage", r"fees?.*exceed", r"taker"],
    # 仓位/状态层
    "持仓冲突":           [r"already.*position", r"position.*exist", r"co_hold", r"focused_allocation"],
    "冷却/防抖":          [r"cooldown", r"anti_debounce", r"post_exit"],
    "min_hold 门":        [r"min_hold"],
    # 风控层
    "熔断/kill":          [r"kill_switch", r"circuit_breaker", r"breaker", r"trip"],
    "日亏熔断":           [r"daily.*loss", r"hourly.*loss", r"weekly.*loss", r"daily_pnl"],
    "回撤门":             [r"drawdown", r"max_dd"],
    "仓位上限":           [r"position.*limit", r"size.*limit", r"kelly"],
    # 趋势/方向层
    "regime 趋势门":      [r"regime_aware", r"trend_gate", r"regime.*block", r"trend.*block"],
    "方向感知":           [r"direction_unifier", r"direction.*bias", r"trend_bias"],
    # 数据层
    "数据陈旧":           [r"stale", r"tick.*age", r"kline.*old", r"data.*quality"],
    "ticker 时效":        [r"ticker.*fresh", r"tick.*stale", r"get_tick"],
    # 暂停/退出
    "策略暂停/退出":      [r"strategy.*pause", r"strategy.*exit", r"strategy.*frozen", r"reinstate"],
    "deployability":     [r"deployability", r"deploy.*0", r"weight.*0"],
    # 全局
    "交易暂停":           [r"trading_paused", r"trading_enabled.*false", r"halt"],
}

# 实际通过的开仓事件
OPEN_EVENTS = [
    r"place_order", r"order_place", r"submit.*order", r"opening",
    r"开仓", r"position.*opened", r"entry.*fill"
]

def classify(line):
    """返回 (layer, matched_keyword_line)"""
    for layer, patterns in LAYERS.items():
        for p in patterns:
            if re.search(p, line, re.IGNORECASE):
                return layer
    return None

def is_open_event(line):
    for p in OPEN_EVENTS:
        if re.search(p, line, re.IGNORECASE):
            return True
    return False

def parse_ts(line):
    m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        except Exception:
            return None
    return None

def main():
    with open(LOG, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.readlines()

    # 只保留 cutoff 之后
    recent = []
    for l in lines:
        ts = parse_ts(l)
        if ts and ts >= CUTOFF:
            recent.append((ts, l))

    print(f"=== cutoff: {CUTOFF} ===")
    print(f"=== post-start log lines: {len(recent)} ===\n")

    # 分层统计
    layer_hits = Counter()
    layer_samples = defaultdict(list)

    for ts, line in recent:
        layer = classify(line)
        if layer:
            layer_hits[layer] += 1
            if len(layer_samples[layer]) < 3:
                layer_samples[layer].append(line.rstrip()[:250])

    # 开仓事件
    open_hits = [(ts, l) for ts, l in recent if is_open_event(l)]

    # === 输出 ===
    print("## 一、各拦截层触发计数")
    if layer_hits:
        for layer, cnt in layer_hits.most_common():
            print(f"  {cnt:4d}  {layer}")
    else:
        print("  (无拦截记录)")

    print(f"\n## 二、开仓事件: {len(open_hits)} 次")
    for ts, l in open_hits[:5]:
        print(f"  [{ts.strftime('%H:%M:%S')}] {l.rstrip()[:200]}")

    print("\n## 三、样本（每层最多 3 条）")
    for layer, samples in layer_samples.items():
        print(f"\n--- {layer} ---")
        for s in samples:
            print(f"  {s}")

    # === 关键判定 ===
    print("\n## 四、判定")
    if len(open_hits) > 0:
        print(f"  ✅ 已有 {len(open_hits)} 次实际开仓动作")
    elif layer_hits:
        top_layer, top_cnt = layer_hits.most_common(1)[0]
        print(f"  ⚠️  零开仓，主要拦截层：{top_layer} ({top_cnt} 次)")
    else:
        print("  ⚠️  零开仓且零拦截记录 → 信号可能根本没到达评估环节")

if __name__ == "__main__":
    main()
