#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""r80 ④（台账#357）：钉节点能不能真的收敛 OKX 看到的出口——测，而不是推。

用法：
    ./.venv/Scripts/python.exe -X utf8 scripts/ops/_probe_r80_egress_stability.py [--samples 12]

测两件事，分开报，**不许互相冒充**：
1. **代理出口分布**：连走 N 次 IP 回显（每条都是新建连接）→  distinct 个数。
   这测的是「同一条规则下，中转池给我换了几个出口」。
2. **签名层结果分布**：连发 N 次 OKX 私有签名请求 → 通过/被拒（50110）计数，
   并把 50110 文案里的出口 IP 抽出来（OKX 自己说的，不是回显服务猜的）。

为什么必须分开：回显服务的连接与 OKX 的连接不是同一条 TCP，mihomo/vortex 是
**per-connection** 选路 ⇒ 回显分布只能证明「池子在换」，不能证明「OKX 那一条换了」。
反过来 50110 里的 IP 是 OKX 实测，但只在被拒时才出现——全通过时它给不出 IP，
于是第 1 项是唯一能报出「当前是哪个出口」的读数（来源已在输出里标明）。

选择器状态从控制面 `GET /proxies` 读（只读），用来回答「现在是不是已经钉住了」。

纯读：不投递、不改节点、不写任何文件（要改节点用 `PUT /proxies/节点选择`，本脚本不做）。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from collections import Counter

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

import requests  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from utils.exchange_reachability import _auth_read, _sign_headers  # noqa: E402  # 同一把尺

PROXY = "http://127.0.0.1:7897"
CONTROLLER = "http://127.0.0.1:39797"
SELECTOR = "节点选择"
ECHOES = ("https://api.ip.sb/ip", "https://ifconfig.me/ip")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|\b[0-9a-fA-F:]{12,39}\b")


def selector_state() -> dict:
    """读选择器当前节点（只读）。读不到就报读不到，不猜「已钉住」。"""
    out = {"controller": False, "now": None, "type": None, "gap": ""}
    try:
        r = requests.get(f"{CONTROLLER}/proxies", timeout=6)
        group = r.json().get("proxies", {}).get(SELECTOR, {})
        out["controller"] = True
        out["now"] = group.get("now")
        out["type"] = group.get("type")
        if group.get("type") not in (None, "Selector"):
            out["gap"] = f"{SELECTOR} 不是 Selector 而是 {group.get('type')}（自动测速会继续漂）"
    except Exception as exc:
        out["gap"] = f"controller_unreadable:{type(exc).__name__}"
    return out


def echo_samples(n: int, proxies: dict) -> dict:
    seen = Counter()
    errors = Counter()
    for i in range(n):
        for url in ECHOES:
            try:
                r = requests.get(url, proxies=proxies, timeout=12)
                ip = (r.text or "").strip()
                if r.status_code == 200 and ip:
                    seen[ip] += 1
                    break
                errors[f"{url}:{r.status_code}"] += 1
            except Exception as exc:
                errors[f"{url}:{type(exc).__name__}"] += 1
        time.sleep(0.4)
    return {"samples": n, "distinct": len(seen), "by_ip": dict(seen),
            "errors": dict(errors), "source": "ip_echo_service(per-connection)"}


def signed_samples(n: int, creds: dict, base: str, proxies: dict) -> dict:
    ok, rejected, other = 0, 0, 0
    ips = Counter()
    codes = Counter()
    secrets = tuple(v for v in creds.values() if v)
    for _ in range(n):
        headers = _sign_headers("/api/v5/account/config", creds, is_testnet=False)
        res = _auth_read(f"{base}/api/v5/account/config", proxies, headers, 12.0, secrets)
        code = str(res.get("okx_code") or "")
        codes[code or f"http{res.get('http_status')}/{res.get('error_class', 'na')}"] += 1
        if code == "0":
            ok += 1
        elif code == "50110":
            rejected += 1
            for ip in _IP_RE.findall(str(res.get("okx_msg") or "")):
                ips[ip] += 1
        else:
            other += 1
        time.sleep(0.3)
    return {"samples": n, "passed": ok, "ip_not_whitelisted_50110": rejected, "other": other,
            "rejected_ips": dict(ips), "codes": dict(codes),
            "source": "okx_signed_request(okx_own_words)"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="OKX 出口稳定性实测（#357，只读）")
    ap.add_argument("--samples", type=int, default=12)
    args = ap.parse_args(argv)

    load_dotenv(os.path.join(REPO, ".env"))
    creds = {"api_key": os.getenv("OKX_API_KEY") or "",
             "secret": os.getenv("OKX_SECRET_KEY") or "",
             "passphrase": os.getenv("OKX_PASSPHRASE") or ""}
    if not all(creds.values()):
        print("密钥三要素不全 ⇒ 签名层无法测（不降级成「没问题」）")
        return 2
    base = os.getenv("OKX_REST_URL") or "https://www.okx.com"
    proxies = {"http": PROXY, "https": PROXY}

    sel = selector_state()
    print(f"选择器 {SELECTOR}: type={sel['type']} now={sel['now']!r} gap={sel['gap'] or '-'}")

    echo = echo_samples(args.samples, proxies)
    print(f"[1] 回显出口: distinct={echo['distinct']} / {echo['samples']} 次（来源 {echo['source']}）")
    for ip, c in sorted(echo["by_ip"].items(), key=lambda kv: -kv[1]):
        print(f"      {ip}  ×{c}")
    if echo["errors"]:
        print(f"      回显失败: {echo['errors']}")

    signed = signed_samples(min(args.samples, 10), creds, base, proxies)
    print(f"[2] 签名层: 通过 {signed['passed']} / 50110 拒绝 {signed['ip_not_whitelisted_50110']} "
          f"/ 其它 {signed['other']}（来源 {signed['source']}）")
    if signed["rejected_ips"]:
        print(f"      OKX 报出的被拒出口: {signed['rejected_ips']}")
    print(f"      code 分布: {signed['codes']}")

    sel_after = selector_state()
    if sel_after["now"] != sel["now"]:
        print(f"      注意：测期间选择器换了 {sel['now']!r} → {sel_after['now']!r}")

    if echo["distinct"] > 1:
        print(f"结论: 同一个 Selector 节点下回显仍有 {echo['distinct']} 个出口 ⇒ "
              "**漂在中转池最后一跳，客户端钉节点收敛不了**（#357 取「加白名单范围」一侧）")
    else:
        print("结论: 回显单一出口 ⇒ 当前节点出口稳定；仍须看 [2] 是否 0 拒绝才敢说白名单够")
    if signed["ip_not_whitelisted_50110"]:
        print(f"      但签名层仍有 {signed['ip_not_whitelisted_50110']} 次 50110 ⇒ 白名单没覆盖全")
    return 0 if signed["ip_not_whitelisted_50110"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
