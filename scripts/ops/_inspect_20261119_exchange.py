# -*- coding: utf-8 -*-
"""2026-11-19 巡检：交易所侧只读对账（权益/持仓/挂单/近期成交）。"""
import asyncio
import json
import os
import sys
from pathlib import Path

BASE = Path(r"E:/新建文件夹/okx_quant_trading")
os.chdir(str(BASE))
sys.path.insert(0, str(BASE))

env_path = BASE / ".env"
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip())


async def main():
    from configs.settings import load_config
    from core.okx_client import OKXClient

    cfg = load_config()
    client = OKXClient(cfg)
    try:
        # 1. 账户权益
        acct = await asyncio.to_thread(client.get_account_info)
        if isinstance(acct, dict):
            data = acct.get('data', [acct])[0] if 'data' in acct else acct
            print('totalEq:', data.get('totalEq'))
            details = data.get('details', []) or []
            usdt = next((x for x in details if x.get('ccy') == 'USDT'), {})
            print('USDT eq:', usdt.get('eq'), 'availEq:', usdt.get('availEq'),
                  'cashBal:', usdt.get('cashBal'))
        else:
            print('account raw:', json.dumps(acct, ensure_ascii=False)[:400])

        # 2. 持仓
        pos = await asyncio.to_thread(client.get_positions)
        rows = pos.get('data', []) if isinstance(pos, dict) else pos
        print('\n交易所持仓:')
        for p in rows or []:
            print(' ', p.get('instId'), p.get('posSide'), 'pos=', p.get('pos'),
                  'avgPx=', p.get('avgPx'), 'upl=', p.get('upl'),
                  'lever=', p.get('lever'), 'margin=', p.get('margin'))

        # 3. 算法挂单（条件单）
        algo = await asyncio.to_thread(client.get_algo_orders, None)
        arows = algo.get('data', algo) if isinstance(algo, dict) else algo
        if arows is None:
            arows = []
        print('\n交易所算法挂单:', len(arows))
        for a in arows[:12]:
            print(' ', a.get('instId'), a.get('algoId'), a.get('algoClOrdId'),
                  a.get('ordType'), 'slTrigger=', a.get('slTriggerPx'),
                  'tpTrigger=', a.get('tpTriggerPx'), 'state=', a.get('state'))

        # 4. 近 8 笔成交
        fills = await asyncio.to_thread(
            client.get_order_history, 8, 'filled') if hasattr(
            client, 'get_order_history') else None
        if fills:
            frows = fills.get('data', fills) if isinstance(fills, dict) else fills
            print('\n交易所近 8 笔成交(订单历史):')
            for f in (frows or [])[:8]:
                print(' ', f.get('instId'), f.get('side'), 'sz=', f.get('accFillSz'),
                      'px=', f.get('avgPx'), 'fee=', f.get('fee'),
                      'clOrdId=', f.get('clOrdId'), 'state=', f.get('state'),
                      'uTime=', f.get('uTime'))
    finally:
        try:
            await client.close()
        except Exception:
            pass


asyncio.run(main())
