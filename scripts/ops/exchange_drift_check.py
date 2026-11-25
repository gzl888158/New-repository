"""停机/恢复前置检查：把本地状态与交易所权威口径做差，输出资金漂移与在途外部单。

系统停机时本地零日志、零写库，只查本地会得出「一切正常」的错误结论；账户侧仍可能被
手动/外部渠道继续交易。本工具只读，不下单、不撤单、不改配置。

用法：
    python scripts/ops/exchange_drift_check.py            # 人类可读
    python scripts/ops/exchange_drift_check.py --json      # 机器可读
    python scripts/ops/exchange_drift_check.py --alert     # 有漂移则推告警（未配置通道时落 outbox）
    python scripts/ops/exchange_drift_check.py --baseline-equity 100.4421

退出码：0 无漂移 / 1 有漂移 / 2 交易所或代理不可达。
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import socket
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except Exception:
    pass

CLORD_PREFIX_DEFAULT = "okxqt"
# 台账#326（第 78 轮）：偏移算法与告警阈值收编进 utils.clock_skew，本工具改为 import 使用
# ——常驻规则「门禁不得重写探针的谓词」，两处各写一份 `((t0+t1)/2)*1000 - srv_ms` 迟早分叉。
from utils.clock_skew import (SKEW_TOLERANCE_MS, record_exchange_skew,  # noqa: E402
                              skew_ms_from_roundtrip)
# 台账#341：可达性分级判定收编进 utils.exchange_reachability——本工具与 account_align
# 共用同一把尺（门禁不得重写探针的谓词）。
from utils.exchange_reachability import (  # noqa: E402
    VERDICT_IP_NOT_WHITELISTED, probe_reachability, record_reachability, redact)


def _resolve_env(value):
    """config.yaml 里密钥写成 ${OKX_API_KEY}，取值时展开一次。"""
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        return os.getenv(value[2:-1], "")
    return value


def _load_settings():
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    okx = cfg.get("okx", {})
    return {
        "base_url": okx.get("base_url", "https://www.okx.com"),
        "proxy": _resolve_env(okx.get("proxy", "")) or "",
        "is_testnet": bool(okx.get("is_testnet", False)),
        "api_key": _resolve_env(okx.get("api_key", "")) or os.getenv("OKX_API_KEY", ""),
        "secret": os.getenv("OKX_SECRET_KEY", ""),
        "passphrase": os.getenv("OKX_PASSPHRASE", ""),
        "clord_prefix": (cfg.get("execution", {}) or {}).get(
            "idempotency_prefix", CLORD_PREFIX_DEFAULT),
    }


class Okx:
    def __init__(self, st):
        self.st = st
        self.proxies = {"http": st["proxy"], "https": st["proxy"]} if st["proxy"] else None

    def _headers(self, method, path, body=""):
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        msg = f"{ts}{method}{path}{body}"
        sign = base64.b64encode(
            hmac.new(self.st["secret"].encode(), msg.encode(), hashlib.sha256).digest()
        ).decode()
        h = {"OK-ACCESS-KEY": self.st["api_key"], "OK-ACCESS-SIGN": sign,
             "OK-ACCESS-TIMESTAMP": ts, "OK-ACCESS-PASSPHRASE": self.st["passphrase"],
             "Content-Type": "application/json"}
        if self.st["is_testnet"]:
            h["x-simulated-trading"] = "1"
        return h

    def get(self, path, auth=True, timeout=20.0):
        url = self.st["base_url"] + path
        headers = self._headers("GET", path) if auth else {}
        resp = requests.get(url, headers=headers, proxies=self.proxies, timeout=timeout)
        data = resp.json()
        if auth and data.get("code") not in ("0", 0, None):
            raise RuntimeError(f"OKX {path} -> code={data.get('code')} msg={data.get('msg')}")
        return data

    def public_time_ms(self, use_proxy=True, timeout=10):
        url = self.st["base_url"] + "/api/v5/public/time"
        proxies = self.proxies if use_proxy else {"http": None, "https": None}
        t0 = time.time()
        resp = requests.get(url, proxies=proxies, timeout=timeout)
        t1 = time.time()
        return int(resp.json()["data"][0]["ts"]), t0, t1, resp.status_code


def _to_ms(value):
    """本地时间戳列有三套写法：epoch 秒 / epoch 毫秒 / ISO 文本。"""
    try:
        f = float(value)
        return int(f * 1000) if f < 1e11 else int(f)
    except (TypeError, ValueError):
        pass
    try:
        return int(datetime.fromisoformat(str(value)).timestamp() * 1000)
    except ValueError:
        return None


def _local_baseline():
    """本地最后活动时间与最后已知权益——停机态的参照系。"""
    out = {"since_ms": None, "equity": None, "sources": []}
    rs = ROOT / "data" / "risk_status.json"
    if rs.exists():
        try:
            d = json.loads(rs.read_text(encoding="utf-8"))
            lu = d.get("last_update")
            if lu:
                out["since_ms"] = int(datetime.fromisoformat(lu).timestamp() * 1000)
                out["equity"] = float(d.get("current_equity") or 0)
                out["sources"].append(f"risk_status.json last_update={lu}")
        except Exception as e:
            out["sources"].append(f"risk_status.json unreadable: {e}")
    for db, table, col in (("orders.db", "orders", "update_time"),
                           ("trading.db", "trade_records", "create_time")):
        p = ROOT / "data" / db
        if not p.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=20)
            row = con.execute(f"SELECT MAX({col}) FROM {table}").fetchone()
            con.close()
            if row and row[0]:
                ms = _to_ms(row[0])
                if ms and (out["since_ms"] is None or ms > out["since_ms"]):
                    out["since_ms"] = ms
                    out["sources"].append(f"{db}.{table}.{col} -> "
                                          f"{datetime.fromtimestamp(ms/1000).isoformat(timespec='seconds')}")
        except Exception as e:
            out["sources"].append(f"{db} unreadable: {e}")
    return out


def _own(clord, prefix):
    return bool(clord) and str(clord).startswith(prefix)


def check(baseline_equity=None):
    st = _load_settings()
    okx = Okx(st)
    base = _local_baseline()
    report = {"generated": datetime.now().astimezone().isoformat(timespec="seconds"),
              "is_testnet": st["is_testnet"], "proxy": st["proxy"],
              "local_baseline": base, "flags": [], "errors": []}
    since = base["since_ms"] or int((time.time() - 86400) * 1000)

    # 1) 出口与时间戳：偏移取往返中点，且必须先于直连探测，否则会被直连超时污染
    try:
        srv_ms, t0, t1, _ = okx.public_time_ms(use_proxy=True)
        report["proxy_reachable"] = True
        report["proxy_rtt_ms"] = int((t1 - t0) * 1000)
        skew = skew_ms_from_roundtrip(t0, t1, srv_ms)
        report["clock_skew_ms"] = skew
        if abs(skew) > SKEW_TOLERANCE_MS:
            report["flags"].append("CLOCK_SKEW")
        # 台账#326：算完即落盘。这条偏移以前只活在本报告的文本里，而本仓所有跨源时间窗
        # 判据都隐含「本机时钟可信」——前提错了 10 秒，窗口两端就都被挪动 10 秒。
        report["clock_skew_persisted"] = record_exchange_skew(
            skew, rtt_ms=report["proxy_rtt_ms"], source="exchange_drift_check",
            server_ts_ms=srv_ms)
    except Exception as e:
        # 代理不可达不是「时钟结论」，所以不写失败记录去覆盖上一次的有效读数；
        # 读数有多旧由 utils.clock_skew.read_status() 的 `stale` 态表达。
        report["proxy_reachable"] = False
        report["errors"].append(f"proxy {st['proxy']} unreachable: {e}")
        report["flags"].append("PROXY_DOWN")
    if st["proxy"]:
        u = urlparse(st["proxy"])
        try:
            with socket.create_connection((u.hostname, u.port or 80), timeout=2):
                report["proxy_port_open"] = True
        except OSError as e:
            report["proxy_port_open"] = False
            report["flags"].append("PROXY_PORT_CLOSED")
            report["errors"].append(f"proxy port {st['proxy']}: {e}")
    try:
        _, _, _, code = okx.public_time_ms(use_proxy=False, timeout=5)
        direct = {"ok": code == 200, "http_status": code}
    except Exception as e:
        direct = {"ok": False, "http_status": f"error {type(e).__name__}"}
    report["direct_without_proxy"] = direct
    # 台账#341：本工具原先在 PROXY_DOWN 时提前 return，于是「管道通了但 API key 的 IP
    # 白名单把这台出口拒了（code 50110）」这种形状在仓里没有任何出口能说出来——操作者
    # 只能看到「不可达」，分不清该修代理还是该去控制台改白名单。这里补上分级判定并落盘。
    reach = probe_reachability(st["base_url"], configured_proxy=st["proxy"],
                               creds={"api_key": st["api_key"], "secret": st["secret"],
                                      "passphrase": st["passphrase"]},
                               is_testnet=st["is_testnet"])
    report["reachability"] = {"verdict": reach["verdict"],
                              "egress_path": reach["egress_path"],
                              "denominator": reach["denominator"],
                              "paths_attempted": reach["paths_attempted"],
                              "paths_skipped": reach["paths_skipped"],
                              "gaps": reach.get("gaps", [])}
    report["reachability_persisted"] = record_reachability(reach)
    if reach["verdict"] == VERDICT_IP_NOT_WHITELISTED:
        report["flags"].append("API_KEY_IP_NOT_WHITELISTED")
        report["errors"].append(redact(reach.get("auth_check", {}).get("okx_msg"),
                                       (st["api_key"], st["secret"], st["passphrase"])))

    if st["proxy"] and not report["proxy_reachable"]:
        return report

    # 2) 账户权威口径
    bal = okx.get("/api/v5/account/balance")["data"][0]
    report["equity"] = {"totalEq": float(bal["totalEq"] or 0),
                        "isoEq": float(bal.get("isoEq") or 0),
                        "upl": float(bal.get("upl") or 0)}
    usdt = next((x for x in bal["details"] if x["ccy"] == "USDT"), {})
    report["usdt"] = {k: float(usdt.get(k) or 0) for k in
                      ("availBal", "cashBal", "frozenBal", "ordFrozen", "imr")}
    pos = okx.get("/api/v5/account/positions")["data"]
    report["positions"] = [{"instId": p["instId"], "side": p.get("side"),
                            "pos": p.get("pos"), "lever": p.get("lever"),
                            "mgnMode": p.get("mgnMode"), "clOrdId": p.get("clOrdId"),
                            "unrealizedPnl": p.get("upl")} for p in pos]

    # 3) 在途挂单：外部单 + 已冻结保证金 + 距成交
    pend = okx.get("/api/v5/trade/orders-pending?limit=100")["data"]
    mark_cache = {}
    listed = []
    for o in pend:
        inst = o["instId"]
        if inst not in mark_cache:
            try:
                if "SWAP" in inst or "FUTURES" in inst:
                    fam = "-".join(inst.split("-")[:2])
                    mp = okx.get(f"/api/v5/public/mark-price?instType=SWAP"
                                 f"&instFamily={fam}", auth=False)
                    mark_cache[inst] = float(mp["data"][0]["markPx"])
                else:
                    tk = okx.get(f"/api/v5/market/ticker?instId={inst}", auth=False)
                    mark_cache[inst] = float(tk["data"][0]["last"])
            except Exception:
                mark_cache[inst] = None
        px = float(o["px"]) if o.get("px") else None
        ref = mark_cache.get(inst)
        listed.append({
            "instId": inst, "ordId": o["ordId"], "side": o["side"], "ordType": o["ordType"],
            "sz": o.get("sz"), "px": px, "lever": o.get("lever"), "tdMode": o.get("tdMode"),
            "state": o.get("state"), "clOrdId": o.get("clOrdId", ""),
            "own": _own(o.get("clOrdId", ""), st["clord_prefix"]),
            "ref_price": ref,
            "distance_pct": round((px - ref) / ref * 100, 2) if px and ref else None,
            "ctime": datetime.fromtimestamp(int(o["cTime"]) / 1000).isoformat(timespec="seconds"),
        })
        if not _own(o.get("clOrdId", ""), st["clord_prefix"]):
            report["flags"].append("EXTERNAL_PENDING_ORDER")
    report["pending_orders"] = listed
    report["margin_frozen_by_orders"] = report["usdt"].get("ordFrozen", 0)

    # 4) 停栈以来的成交与已实现盈亏
    bills = okx.get(f"/api/v5/account/bills?limit=100")["data"]
    fills = [b for b in bills if int(b["ts"]) > since]
    external = [b for b in fills if not _own(b.get("clOrdId", ""), st["clord_prefix"])]
    by_inst = {}
    for b in external:
        d = by_inst.setdefault(b["instId"], {"n": 0, "pnl": 0.0, "fee": 0.0})
        d["n"] += 1
        d["pnl"] += float(b.get("pnl") or 0)
        d["fee"] += float(b.get("fee") or 0)
    report["fills_since_baseline"] = {
        "total": len(fills), "external": len(external),
        "realized_pnl_gross": round(sum(float(b.get("pnl") or 0) for b in external), 4),
        "fees": round(sum(float(b.get("fee") or 0) for b in external), 4),
        "by_inst": {k: {kk: round(vv, 4) for kk, vv in v.items()}
                    for k, v in by_inst.items()},
        "window_from": datetime.fromtimestamp(since / 1000).isoformat(timespec="seconds"),
    }
    if external:
        report["flags"].append("EXTERNAL_FILLS_WHILE_STOPPED")

    # 5) 已平仓记录：净已实现（含费用与资金费），权益桥的可靠来源
    hist = okx.get("/api/v5/account/positions-history?limit=100")["data"]
    closed = []
    for h in hist:
        ut = int(h.get("uTime") or h.get("cTime") or 0)
        if ut > since:
            cl = h.get("clOrdId") or ""
            closed.append({"instId": h["instId"], "realizedPnl": float(h.get("realizedPnl") or 0),
                           "pnl": float(h.get("pnl") or 0), "clOrdId": cl,
                           "attributed": ("本系统" if _own(cl, st["clord_prefix"])
                                          else ("外部" if cl else "未标注")),
                           "utime": datetime.fromtimestamp(ut / 1000).isoformat(timespec="seconds")})
    report["closed_positions_since_baseline"] = closed
    report["net_realized_since_baseline"] = round(sum(c["realizedPnl"] for c in closed), 4)

    # 6) 权益桥
    eq_now = report["equity"]["totalEq"]
    ref_eq = baseline_equity if baseline_equity is not None else base["equity"]
    if ref_eq is not None:
        residual = round(eq_now - (ref_eq + report["net_realized_since_baseline"]), 4)
        report["equity_bridge"] = {"baseline_equity": ref_eq,
                                   "baseline_source": "arg" if baseline_equity else "risk_status.json",
                                   "exchange_equity_now": round(eq_now, 4),
                                   "net_realized": report["net_realized_since_baseline"],
                                   "unexplained_residual": residual}
        if abs(residual) > 1.0:
            report["flags"].append("EQUITY_RESIDUAL")
        if ref_eq is not None and abs(eq_now - ref_eq) > 1.0:
            report["flags"].append("LOCAL_VS_EXCHANGE_EQUITY_DIVERGENCE")
    return report


def _text(r):
    ln = [f"交易所漂移检查 {r['generated']}  网络={'代理可达' if r.get('proxy_reachable') else '代理不可达'}"
          f"  直连={r.get('direct_without_proxy', {}).get('http_status')}"
          f"  测试网={r['is_testnet']}"]
    ln.append(f"本地基线 since={r['local_baseline']['sources']}")
    reach = r.get("reachability") or {}
    if reach:
        ln.append(f"可达性判定={reach.get('verdict')} 出口={reach.get('egress_path')} "
                  f"分母=试了 {reach.get('denominator')} 条"
                  f"（跳过 {len(reach.get('paths_skipped') or [])} 条）"
                  f" 落盘={r.get('reachability_persisted')}（台账#341）")
        for g in reach.get("gaps") or []:
            ln.append(f"  - gap: {g}")
    if "clock_skew_ms" in r:
        ln.append(f"时钟偏移 {r['clock_skew_ms']}ms（代理往返 {r.get('proxy_rtt_ms')}ms，"
                  f"代理端口存活={r.get('proxy_port_open')}）")
        ln.append(f"  偏移落盘={r.get('clock_skew_persisted')} → data/clock_skew_status.json"
                  f"（台账#326：正数＝本机比交易所快）")
    if "equity" in r:
        ln.append(f"交易所权益 totalEq={r['equity']['totalEq']} upl={r['equity']['upl']} "
                  f"USDT 可用={r['usdt']['availBal']} 冻结={r['usdt']['frozenBal']} "
                  f"挂单占用={r['usdt']['ordFrozen']}")
    ln.append(f"活跃持仓 {len(r.get('positions', []))} 个；在途挂单 {len(r.get('pending_orders', []))} 笔")
    for o in r.get("pending_orders", []):
        ln.append(f"  - {o['instId']} {o['side']} {o['sz']}@{o['px']} {o['ordType']} "
                  f"lever={o['lever']} {o['tdMode']} 基准价={o['ref_price']} "
                  f"距成交={o['distance_pct']}% clOrdId='{o['clOrdId']}' {'本系统' if o['own'] else '外部'}")
    f = r.get("fills_since_baseline", {})
    if f:
        ln.append(f"基线后成交 {f['total']} 笔（外部 {f['external']}）自 {f['window_from']}；"
                  f"毛已实现 {f['realized_pnl_gross']} 费用 {f['fees']} 分布={f['by_inst']}")
    ln.append(f"基线后净已实现（含费用/资金费）= {r.get('net_realized_since_baseline')}")
    for c in r.get("closed_positions_since_baseline", []):
        ln.append(f"  平仓 {c['instId']} net={c['realizedPnl']} clOrdId='{c['clOrdId']}' "
                  f"{c['attributed']} @{c['utime']}")
    if "equity_bridge" in r:
        ln.append(f"权益桥 {json.dumps(r['equity_bridge'], ensure_ascii=False)}")
    ln.append(f"标记: {sorted(set(r['flags'])) or '无'}")
    if r.get("errors"):
        ln.append(f"错误: {r['errors']}")
    return "\n".join(ln)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--alert", action="store_true")
    ap.add_argument("--baseline-equity", type=float, default=None)
    args = ap.parse_args()
    try:
        r = check(args.baseline_equity)
    except Exception as e:
        print(json.dumps({"fatal": str(e)}, ensure_ascii=False))
        return 2
    print(json.dumps(r, ensure_ascii=False, indent=1) if args.json else _text(r))
    if args.alert and r["flags"]:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "alert_push", ROOT / "scripts" / "ops" / "alert_push.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.push_alert("P1", "交易所侧账户与本地停机状态出现漂移",
                   json.dumps({"flags": sorted(set(r["flags"])),
                               "fills": r.get("fills_since_baseline", {}),
                               "pending": [o["instId"] for o in r.get("pending_orders", [])],
                               "bridge": r.get("equity_bridge", {})}, ensure_ascii=False)[:900],
                   "exchange_drift_check.py 只读探测，未下单未撤单", "exchange_drift_check")
    if r.get("errors") and not r.get("proxy_reachable"):
        return 2
    return 1 if r["flags"] else 0


if __name__ == "__main__":
    sys.exit(main())
