# -*- coding: utf-8 -*-
import sqlite3,json,os,datetime
D=r'E:\新建文件夹\okx_quant_trading\data'; c=sqlite3.connect('file:'+D.replace('\\','/')+'/trading.db?mode=ro',uri=True); c.row_factory=sqlite3.Row
print('=== UNRESOLVED QUARANTINE ===')
for r in c.execute('select * from ledger_quarantine where resolved=0 order by id'):
 d=dict(r)
 for k,v in list(d.items()):
  if isinstance(v,str) and len(v)>1400: d[k]=v[:1400]+'...'
 print(json.dumps(d,ensure_ascii=False,default=str,sort_keys=True))
print('=== QUARANTINED LEDGER ===')
for r in c.execute("select * from authoritative_fill_ledger where status not in ('records_synced') order by rowid desc limit 12"):
 d=dict(r)
 for k,v in list(d.items()):
  if isinstance(v,str) and len(v)>1400: d[k]=v[:1400]+'...'
 print(json.dumps(d,ensure_ascii=False,default=str,sort_keys=True))
print('=== RECENT LEDGER ===')
for r in c.execute('select claim_key,ord_id,trade_id,trade_record_id,symbol,source,strategy_name,direction,exit_reason,coin_qty,contracts,px,gross_pnl,fee,status,quarantine_reason,last_error,attempts,created_at,applied_at from authoritative_fill_ledger order by rowid desc limit 10'): print(json.dumps(dict(r),ensure_ascii=False,default=str,sort_keys=True))
print('=== TRADES recent raw ===')
for r in c.execute('select trade_id,symbol,strategy_name,entry_time,exit_time,quantity,entry_price,exit_price,exit_reason,fees,pnl_usdt,created_at from trades order by rowid desc limit 14'): print(json.dumps(dict(r),ensure_ascii=False,default=str,sort_keys=True))
print('=== RECORDS recent ===')
for r in c.execute('select id,symbol,strategy_name,quantity,status,filled_price,exit_reason,fees,pnl,create_time,close_time,trace_id from trade_records order by create_time desc limit 12'): print(json.dumps(dict(r),ensure_ascii=False,default=str,sort_keys=True))
print('=== SNAPSHOTS recent ===')
for r in c.execute('select record_id,symbol,strategy_name,state,revision,closed_quantity,remaining_quantity,entry_fee,exit_fees,gross_pnl,realized_pnl,last_exit_price,last_exit_reason,terminal_at,snapshot_hash from trade_lifecycle_snapshots order by rowid desc limit 10'): print(json.dumps(dict(r),ensure_ascii=False,default=str,sort_keys=True))
c.close()
o=sqlite3.connect('file:'+D.replace('\\','/')+'/orders.db?mode=ro',uri=True); o.row_factory=sqlite3.Row
print('=== RECENT ORDERS ===')
for r in o.execute('select rowid,trace_id,exchange_order_id,algo_id,symbol,side,pos_side,order_type,status,strategy,price,quantity,filled_quantity,create_time,update_time from orders order by rowid desc limit 10'): print(json.dumps(dict(r),ensure_ascii=False,default=str,sort_keys=True))
o.close()
