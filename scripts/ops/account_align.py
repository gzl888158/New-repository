"""账户数据对齐（第 79 轮 台账#342/#172/#344/#341/#345/#346/#347/#350/#351）：命令行渲染器。

判据不住在这里——`utils/account_alignment.py` 是唯一一把尺，本工具与
`GET /api/system/account_alignment` 都只是它的渲染器（承 #308/#326「同一把尺」规则：
两处各写一份 SELECT，迟早一个说 7.31、另一个说 0）。

为什么需要一个专门的出口：11-25 实盘采样时，`account_history` 冻结在 04:33:49（引擎读不到
账户），而 `equity_curve` 每分钟照常在追加，`available_balance == total_equity == 29.3925`，
但最后一次真实交易所读数是 `avail=22.1180`——7.27 USDT 的缺口被本地派生值冒充实测（#342）。

用法：
    python scripts/ops/account_align.py            # 人类可读
    python scripts/ops/account_align.py --json     # 机器可读
    python scripts/ops/account_align.py --probe    # 额外走一次交易所探测并落盘（台账#341）

退出码：0 无分歧 / 1 有分歧 / 2 不可测（既读不到库、也读不到任何可达性判定）。
默认只读盘、不发网络请求；绝不打印任何凭证。
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from utils.account_alignment import (FROZEN_LAG_S, alignment_gaps,  # noqa: E402
                                     alignment_report, pause_surfaces, risk_budget_basis)
from utils.exchange_reachability import (probe_reachability,  # noqa: E402
                                         read_reachability_status, record_reachability)


def reachability(do_probe: bool):
    """默认只读上一次落盘的判定；`--probe` 才真发一次网络请求（并落盘，#341）。"""
    if not do_probe:
        return read_reachability_status()
    from scripts.ops.exchange_drift_check import _load_settings  # 一把尺，不再复制

    st = _load_settings()
    result = probe_reachability(st["base_url"], configured_proxy=st["proxy"],
                                creds={"api_key": st["api_key"], "secret": st["secret"],
                                       "passphrase": st["passphrase"]},
                                is_testnet=st["is_testnet"])
    result["persisted"] = record_reachability(result)
    return result


def _config_path():
    """配置文件路径交给渲染器：`utils` 只依赖 `kernel`（架构门禁按 fan-out 记账），
    所以判据收路径而不自己找路径。解析用的是 #375/r75 立的同一把尺
    `configs.settings.config_yaml_path()`，不是再写一份搜索。"""
    try:
        from configs.settings import config_yaml_path

        return config_yaml_path()
    except Exception as e:  # 读不到就让它成为一条 gap，别拿 None 冒充「没有这笔配置」
        print(f"[warn] config_yaml_path 解析失败: {type(e).__name__}: {e}")
        return None


def build_report(do_probe: bool = False):
    report = alignment_report(config_path=_config_path())
    report["generated"] = datetime.now().astimezone().isoformat(timespec="seconds")
    report["reachability"] = reachability(do_probe)
    merged = alignment_gaps(report)
    report["divergences"] = merged["divergences"]
    report["gaps"] = merged["gaps"]
    return report


def _text(r):
    ln = [f"账户数据对齐 {r['generated']}  库={r['db_path']} 可读={r['db_readable']}"]
    eq = r["equity_curve"]
    last, last_ex = eq.get("last_row") or {}, eq.get("last_exchange_row") or {}
    ln.append(f"#342 equity_curve 末行={last.get('timestamp')} source={last.get('data_source')} "
              f"avail={last.get('available_balance')}")
    ln.append(f"      最后交易所实测={last_ex.get('timestamp')} "
              f"avail={last_ex.get('available_balance')} 缺口={eq.get('avail_gap_usdt')} USDT "
              f"距今={eq.get('seconds_since_exchange_read')}s")
    ln.append(f"      近 60min 来源分布={eq.get('source_counts_last_60min')} gaps={eq['gaps']}")
    ah = r["account_history"]
    ln.append(f"#172 account_history 同刻多写组={len(ah.get('duplicate_timestamp_rows_last') or [])} "
              f"其中 rate 不同={ah.get('divergent_rate_groups')} gaps={ah['gaps']}")
    for row in (ah.get("last_rows") or [])[:3]:
        ln.append(f"      {row.get('timestamp')} eq={row.get('total_equity')} "
                  f"rate={row.get('margin_rate')} id={str(row.get('id'))[:24]}")
    ps = r["pause_surfaces"]
    ln.append(f"#344 暂停面一致={ps['surfaces_agree']}"
              f"（可比 {ps['pause_faces_known']}/{ps['pause_faces_denominator']} 张，"
              f"KillSwitch 武装另计＝{ps['kill_switch_enabled']}）")
    ln.append(f"      risk_status={ps['risk_status']['is_paused']} "
              f"({ps['risk_status']['state']}, {ps['risk_status']['age_s']}s) "
              f"global_state={ps['global_state']['trading_paused']} "
              f"({ps['global_state']['state']}, {ps['global_state']['age_s']}s, "
              f"authority={ps['global_state']['pause_authority']}) "
              f"kill_switch={ps['kill_switch']['enabled']} "
              f"({ps['kill_switch']['state']}, {ps['kill_switch']['age_s']}s)")
    rc = r["reachability"]
    # 本次实测（--probe）没有「文件龄」可言；只读模式报的是上一次落盘的判定，必须标明。
    mode = "本次实测" if rc.get("transport_checks") else f"上次落盘（{rc.get('age_s')}s 前）"
    ln.append(f"#341 可达性判定={rc.get('verdict')} 出口={rc.get('egress_path')} "
              f"分母={rc.get('denominator')} 试={rc.get('paths_attempted')} {mode} "
              f"gaps={rc.get('gaps')}")
    rb = r["risk_budget_basis"]
    ln.append(f"#345 预算分母={rb.get('total_equity')} 基准={rb.get('exchange_equity_baseline')}"
              f"（{rb.get('baseline_source')}）比值={rb.get('basis_ratio')} "
              f"＝config常量={rb.get('matches_configured_capital')} "
              f"单笔上限={rb.get('max_per_trade_risk')} gaps={rb.get('gaps')}")
    ff = r.get("fund_flow") or {}
    ln.append(f"#350 资金流事件={len(ff.get('events') or [])} 次 合计={ff.get('flow_total_usdt')} "
              f"未吸收流出={ff.get('unabsorbed_outflow_usdt')} 未吸收流入="
              f"{ff.get('unabsorbed_inflow_usdt')}（已吸收={ff.get('absorbed_total_usdt')}）"
              f"近 {ff.get('window_h')}h 事件={ff.get('events_in_window')} 次"
              f"基准原地不动最长={ff.get('stale_baseline_rows_max')} 行 "
              f"扫描={ff.get('rows_scanned')} 行（{ff.get('first_ts')}→{ff.get('last_ts')}） "
              f"gaps={ff.get('gaps')}")
    for ev in (ff.get("events") or [])[-4:]:
        ln.append(f"      {ev['timestamp']} flow={ev['external_flow_usdt']} "
                  f"equity={ev['okx_equity']} 上限={ev['cap_usdt']}"
                  f"({ev['cap_basis']}) 可吸收={ev['absorbable']} "
                  f"基准 {ev['baseline_before']}→{ev['baseline_after']} "
                  f"该行 okx_total_pnl={ev['okx_total_pnl_at_row']}")
    ln.append(f"#351 基准跳变={ff.get('baseline_jump_count')} 次 无解释="
              f"{len(ff.get('unexplained_baseline_jumps') or [])} 次 "
              f"{[j.get('timestamp') for j in (ff.get('unexplained_baseline_jumps') or [])][-4:]}")
    cp = r.get("capital_peak") or {}
    ln.append(f"#346 peak={cp.get('peak_equity')} 回撤={cp.get('implied_drawdown_pct')} "
              f"窗内({cp.get('window_h')}h)最大实测={cp.get('observed_max_equity')} "
              f"超窗界={cp.get('peak_exceeds_window_max')} 扫描={cp.get('observed_max_rows_scanned')} 行 "
              f"未吸收资金流={cp.get('unabsorbed_flow_usdt')} gaps={cp.get('gaps')}")
    wl = r.get("account_history_lag") or {}
    ln.append(f"#347 account_history 末行={wl.get('account_history_last')} "
              f"equity_curve 末行={wl.get('equity_curve_last')} "
              f"滞后={wl.get('seconds_behind_equity_curve')}s 冻结={wl.get('frozen')} "
              f"门槛={FROZEN_LAG_S}s gaps={wl.get('gaps')}")
    eb = r.get("equity_baseline") or {}
    ln.append(f"#352 权益基准已建立={eb.get('baseline_established')} 证据={eb.get('evidence')} "
              f"文件龄={eb.get('age_s')}s gaps={eb.get('gaps')}")
    rb_shape = (r.get("risk_budget_basis") or {}).get("file_shape")
    ln.append(f"#353 risk_budget_state 形状={rb_shape} "
              f"snapshots={(r.get('risk_budget_basis') or {}).get('snapshot_count')} "
              f"记录时戳={(r.get('risk_budget_basis') or {}).get('record_timestamp')}")
    ln.append(f"缺口计数={sum(len(v) for v in r['gaps'].values())}")
    ln.append("分歧：" + ("；".join(r["divergences"]) if r["divergences"] else "无"))
    return "\n".join(ln)


def main():
    ap = argparse.ArgumentParser(
        description="账户数据对齐只读出口（#342/#172/#344/#341/#345-#351）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--probe", action="store_true",
                    help="额外走一次交易所探测（默认只读盘，不发网络请求）")
    args = ap.parse_args()
    report = build_report(do_probe=args.probe)
    print(json.dumps(report, ensure_ascii=False, default=str, indent=2)
          if args.json else _text(report))
    if not report["db_readable"] and report["reachability"].get("verdict") in (None, "missing"):
        return 2
    return 1 if report["divergences"] else 0


if __name__ == "__main__":
    sys.exit(main())
