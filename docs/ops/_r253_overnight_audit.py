# -*- coding: utf-8 -*-
"""r253 read-only audit: natural UNKNOWN margin event after r251 deployment, L0 state and recovery."""
import json,os,sqlite3,zipfile,datetime,time
ROOT=r'E:\新建文件夹\okx_quant_trading'; D=os.path.join(ROOT,'data'); L=os.path.join(ROOT,'logs')
def dt(ts): return datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
rows=[json.loads(l) for l in open(os.path.join(D,'risk_events.jsonl'),encoding='utf-8') if '"event_type": "risk_margin"' in l]
print('RISK_MARGIN_COUNT',len(rows)); o=rows[-1]; ts=o['timestamp']
print('LAST_EVENT',dt(ts),o.get('level'),o.get('mitigation'),o.get('mitigation_result'),o.get('value'),o.get('threshold'),o.get('details'))
print('PREV_EVENT',dt(rows[-2]['timestamp']),rows[-2].get('mitigation_result'))
print('FULL_EVENT',json.dumps(o,ensure_ascii=False,sort_keys=True))
k=json.load(open(os.path.join(D,'kill_switch_state.json'),encoding='utf-8'))
print('KILL_NOW',{x:k.get(x) for x in ('enabled','reason','enabled_by','triggered_at','saved_at')})
print('HISTORY_SINCE_EVENT')
for h in k.get('history',[]):
    at=h.get('at','')
    if at>='2026-12-24T21:00:00': print(' ',json.dumps(h,ensure_ascii=False)[:1800])
# Search rotated log for event-related lines. Keep within 23:50:20-23:50:35 and r251 markers later.
zpath=os.path.join(L,'trading_2026-12-24.log.zip'); hits=[]; r251=[]; blocked=[]
with zipfile.ZipFile(zpath) as z:
    names=z.namelist(); print('ZIP_MEMBERS',names)
    for n in names:
        with z.open(n) as f:
            for bi,line in enumerate(f):
                s=line.decode('utf-8','replace').rstrip('\n')
                if '2026-12-24 23:50:2' in s[:23] and any(x in s for x in ('margin','KillSwitch','Risk alert','Mitigation','r251','UNKNOWN','Proxy','NETWORK')):
                    hits.append(s)
                if 'r251 margin observation UNKNOWN' in s or 'transient_block:margin_unknown' in s: r251.append(s)
                if 'risk_gate_blocked:L1_pre_trade' in s or '保证金观测失明拦截' in s: blocked.append(s)
print('EVENT_WINDOW_LINES',len(hits))
for s in hits[:30]: print(' ',s[:1000])
print('R251_LIVE_MARKERS',len(r251))
for s in r251[:20]: print(' ',s[:1000])
print('L1_GUARD_BLOCK_LINES',len(blocked))
for s in blocked[:10]: print(' ',s[:600])
# Orders/trades after event.
event_dt=datetime.datetime.fromtimestamp(ts)
o=sqlite3.connect('file:'+os.path.join(D,'orders.db').replace('\\','/')+'?mode=ro',uri=True); o.row_factory=sqlite3.Row
print('ORDERS_TOTAL',o.execute('select count(*) from orders').fetchone()[0])
print('ORDERS_AFTER_EVENT')
for r in o.execute('select rowid,trace_id,exchange_order_id,symbol,side,status,strategy,price,quantity,filled_quantity,create_time,update_time from orders where create_time>=? order by create_time',(ts,)):
    d=dict(r); d['create_local']=dt(d['create_time']); d['update_local']=dt(d['update_time']); print(' ',json.dumps(d,ensure_ascii=False,default=str))
print('LAST5_ORDERS_BEFORE_ANY')
for r in o.execute('select rowid,trace_id,exchange_order_id,symbol,side,status,strategy,price,quantity,filled_quantity,create_time,update_time from orders order by rowid desc limit 8'):
    d=dict(r); d['create_local']=dt(d['create_time']); d['update_local']=dt(d['update_time']); print(' ',json.dumps(d,ensure_ascii=False,default=str))
o.close()
c=sqlite3.connect('file:'+os.path.join(D,'trading.db').replace('\\','/')+'?mode=ro',uri=True); c.row_factory=sqlite3.Row
print('TRADES_TOTAL',c.execute('select count(*) from trades').fetchone()[0])
print('TRADES_AFTER_EVENT')
for r in c.execute('select trade_id,symbol,strategy_name,entry_time,exit_time,quantity,entry_price,exit_price,exit_reason,fees,pnl_usdt,created_at from trades where created_at>=? order by created_at',(event_dt.strftime('%Y-%m-%d %H:%M:%S'),)):
    print(' ',dict(r))
print('LAST4_TRADES')
for r in c.execute('select trade_id,symbol,strategy_name,entry_time,exit_time,quantity,entry_price,exit_price,exit_reason,fees,pnl_usdt,created_at from trades order by coalesce(exit_time,entry_time) desc limit 4'): print(' ',dict(r))
print('OPEN_RECORDS')
for r in c.execute("select id,symbol,strategy_name,quantity,filled_price,fees,create_time from trade_records where status='open'"): print(' ',dict(r))
print('LEDGER_COUNTS',[dict(r) for r in c.execute('select status,count(*) n from authoritative_fill_ledger group by status')])
print('UNRESOLVED_QUARANTINE',c.execute('select count(*) from ledger_quarantine where resolved=0').fetchone()[0])
c.close()
# allocation decisions after event
print('ALLOC_AFTER_EVENT')
p=os.path.join(D,'allocation_decisions.jsonl')
for l in open(p,encoding='utf-8'):
    if '"ts": "2026-12-24T23:50' in l or '"ts": "2026-12-24T23:51' in l or '"ts": "2026-12-25T' in l:
        try:
            a=json.loads(l)
            if a.get('strategy')=='ema_trend':
                print(' ',a.get('ts'),a.get('symbol'),a.get('allowed'),a.get('reason'),a.get('allocation'),a.get('trace_id'))
                if len(str(a))>0: pass
        except: pass
