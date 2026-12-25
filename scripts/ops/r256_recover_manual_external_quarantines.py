#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r256 evidence-backed repair: external/manual CRML round-trip + ignore external BTC fill.

CRML was an operator/manual position mirrored as open record with strategy=sync,
registered manual_override. During engine downtime it was closed externally.
All 11 CRML fills have explicit empty clOrdId (8 entry BUY + 3 exit SELL).
Startup partially applied only 179 exit, then orphan cleanup closed the remainder;
quarantines id8/9/10 followed. Rebuild exact full external round-trip accounting.
BTC id75 is an unrelated external cross fill (empty clOrdId) with no engine claim;
resolve it as external without writing any monetary ledger/trade row.
Dry-run by default; --apply one verified transaction. No network.
"""
from __future__ import annotations
import argparse,hashlib,json,math,os,re,sqlite3,sys,time
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any,Dict

ROOT=Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
from data.ledger_snapshots import SCHEMA_VERSION,TERMINAL_STATE,TerminalPositionSnapshot,replace_snapshot
CRML='CRML-USDT-SWAP'; BTC='BTC-USDT-SWAP'; RID='0c7cdea0-3e7b-4bc6-b0f4-e5669d3afaa1'
ENTRY_ORD='4216409853705039873'; EXIT_ORD='4216451531329482755'
CRML_CLOSING_CLAIMS=['okx_fill:%s:%s'%(EXIT_ORD,t) for t in ('375906','375907','375908')]
DEFAULT_EVIDENCE=ROOT/'docs/ops/_r256_authoritative_fills_bills.json'
Q8='okx_fill:4216451531329482755:375908:post_apply_state_mismatch'
Q9='fill_completeness:CRML-USDT-SWAP:4216451531329482755:375907:uncovered_closing_fill'
Q10='fill_completeness:CRML-USDT-SWAP:4216451531329482755:375906:uncovered_closing_fill'
Q75='fill_completeness:BTC-USDT-SWAP:4216490469737869313:3349785699:uncovered_closing_fill'
RES='R256_AUTHORITATIVE_RECOVERY'; RES_EXTERNAL='R256_EXTERNAL_FILL_NOT_ENGINE_OWNED'; ACTOR='r256_recover_manual_external_quarantines.py'
ADJUSTED={'authoritative_fill_ledger','ledger_trade_links','trade_lifecycle_snapshots','trades','trade_records','ledger_quarantine'}
class RecoveryRefused(RuntimeError): pass
def D(v): return Decimal(str(v))
def F(v): return float(D(v))
def close(a,b,tol=1e-8): return math.isclose(float(a),float(b),rel_tol=1e-8,abs_tol=tol)
def iso_ms(ms): return datetime.fromtimestamp(ms/1000).isoformat()
def space_ms(ms): return datetime.fromtimestamp(ms/1000).strftime('%Y-%m-%d %H:%M:%S.%f')
def one(c,q,p=()):
 r=c.execute(q,p).fetchone(); return dict(r) if r else None
def allrows(c,q,p=()): return [dict(r) for r in c.execute(q,p).fetchall()]

def derive_truth(ev:Dict[str,Any])->Dict[str,Any]:
 fills=[f for f in ev.get('fills',{}).get(CRML,[]) if isinstance(f,dict)]; bills=[b for b in ev.get('bills',{}).get(CRML,[]) if isinstance(b,dict)]
 if len(fills)!=11 or len(bills)!=11: raise RecoveryRefused(f'CRML evidence count fills={len(fills)} bills={len(bills)}')
 if any(f.get('instId')!=CRML or str(f.get('side')) not in ('buy','sell') for f in fills): raise RecoveryRefused('CRML instrument/side invalid')
 if any(('clOrdId' not in f or str(f.get('clOrdId') or '').strip()!='') for f in fills): raise RecoveryRefused('CRML no longer all explicit external empty clOrdId')
 bm={str(b.get('billId')):b for b in bills}
 entry=[]; exits=[]
 for f in sorted(fills,key=lambda x:(int(x['ts']),int(x['tradeId']))):
  if f.get('feeCcy')!='USDT': raise RecoveryRefused('fee currency changed')
  b=bm.get(str(f.get('billId')))
  if b is None or str(b.get('ordId'))!=str(f['ordId']) or str(b.get('tradeId'))!=str(f['tradeId']): raise RecoveryRefused(f'bill identity mismatch {f.get("tradeId")}')
  vals={'coin_qty':F(D(f['fillSz'])),'px':F(D(f['fillPx'])),'gross':F(D(f.get('fillPnl') or '0')),'fee':F(-D(f['fee']))}
  if not (close(b['sz'],vals['coin_qty']) and close(b['px'],vals['px']) and close(b['pnl'],vals['gross']) and close(-D(b['fee']),D(str(vals['fee'])))): raise RecoveryRefused(f'bill values mismatch {f.get("tradeId")}')
  row=dict(vals,ord_id=str(f['ordId']),trade_id=str(f['tradeId']),bill_id=str(f['billId']),ts_ms=int(f['ts']),side=str(f['side']))
  (entry if row['ord_id']==ENTRY_ORD else exits).append(row)
 if len(entry)!=8 or len(exits)!=3 or {x['trade_id'] for x in exits}!={'375906','375907','375908'} or any(x['ord_id']!=EXIT_ORD or x['side']!='sell' for x in exits): raise RecoveryRefused('CRML lifecycle leg set changed')
 if any(x['side']!='buy' or x['px']!=3.1248 or abs(x['gross'])>1e-12 for x in entry) or any(x['px']!=3.1316 for x in exits): raise RecoveryRefused('CRML price/side evidence changed')
 q=D(str(sum((D(str(x['coin_qty'])) for x in entry),D('0')))).quantize(D('0.00000001')); qx=sum((D(str(x['coin_qty'])) for x in exits),D('0'))
 eg=sum((D(str(x['gross'])) for x in exits),D('0')); ef=sum((D(str(x['fee'])) for x in exits),D('0')); efee=sum((D(str(x['fee'])) for x in entry),D('0'))
 if (q,qx,eg,ef,efee)!=(D('192'),D('192'),D('1.3056'),D('0.3006336'),D('0.2999808')): raise RecoveryRefused(f'CRML totals changed qty={q}/{qx} gross={eg} exitfee={ef} entryfee={efee}')
 net=eg-ef; tot=ef+efee; first=min(entry,key=lambda x:x['ts_ms']); last=max(exits,key=lambda x:x['ts_ms']); avg=D('3.1248'); margin=D('59.99616')
 return {'event':'r256_crml_external_recovery_truth','record_id':RID,'symbol':CRML,'direction':'long','closed_quantity':F(q),'entry_price':F(avg),'entry_fee':F(efee),'exit_gross':F(eg),'exit_fees':F(ef),'total_fees':F(tot),'net_pnl':F(net),'economic_net_after_all_fees':F(eg-tot),'pnl_ratio':F(net/(avg*q)),'pnl_percent':F(net/margin*100),'exit_price':F(D('3.1316')),'exit_reason':'manual','opened_ms':first['ts_ms'],'terminal_ms':last['ts_ms'],'opened_at':iso_ms(first['ts_ms']),'terminal_at':iso_ms(last['ts_ms']),'close_time':space_ms(last['ts_ms']),'entry_fills':entry,'exit_fills':exits}
def btc_evidence(ev):
 fills=[f for f in ev.get('fills',{}).get(BTC,[]) if isinstance(f,dict)]; bills=[b for b in ev.get('bills',{}).get(BTC,[]) if isinstance(b,dict)]
 if len(fills)!=1 or len(bills)!=1: raise RecoveryRefused('BTC id75 evidence count changed')
 f=fills[0]; b=bills[0]
 if (str(f['ordId']),str(f['tradeId']),f['instId'],f['side'],f['fillSz'],f['fillPx'],f['fillPnl'],f['fee'],f.get('clOrdId'))!=('4216490469737869313','3349785699',BTC,'sell','4.32','49520.9','3.42144','-0.427860576',''): raise RecoveryRefused('BTC id75 raw fill changed')
 if str(b.get('ordId'))!=str(f['ordId']) or str(b.get('tradeId'))!=str(f['tradeId']) or not (close(b['sz'],'4.32') and close(b['px'],'49520.9') and close(b['pnl'],'3.42144')): raise RecoveryRefused('BTC id75 bill mismatch')
 return {'ord_id':str(f['ordId']),'trade_id':str(f['tradeId']),'ts_ms':int(f['ts']),'external_empty_clOrdId':True,'contracts':4.32,'coin_qty':0.0432,'px':49520.9,'gross':3.42144,'fee_raw':0.427860576,'resolution':'outside engine ownership; no engine ledger or trade projections written'}
def external_index(ev):
 out={}
 pool=list(ev.get('external_fills',[]))
 for rows in ev.get('fills',{}).values(): pool.extend(rows if isinstance(rows,list) else [])
 for f in pool:
  if isinstance(f,dict) and 'clOrdId' in f and not str(f.get('clOrdId') or '').strip():
   out[(str(f.get('ordId')),str(f.get('tradeId')))]=f
 return out

def _rows(c,t):
 try:return [dict(r) for r in c.execute(f'select rowid as __rowid,* from "{t}" order by rowid')]
 except sqlite3.OperationalError:return [dict(r) for r in c.execute(f'select * from "{t}"')]
def fingerprints(c):
 out={}
 for (t,) in c.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%' order by name"):
  h=hashlib.sha256()
  for r in _rows(c,t): h.update(json.dumps(r,ensure_ascii=False,sort_keys=True,default=str,separators=(',',':')).encode()); h.update(b'\n')
  out[t]=h.hexdigest()
 return out

def expected_snapshot(tr:Dict[str,Any]):
 return replace_snapshot(TerminalPositionSnapshot(record_id=RID,symbol=CRML,strategy_name='sync',direction='long',quantity=0.0,closed_quantity=tr['closed_quantity'],avg_cost=tr['entry_price'],entry_fee=tr['entry_fee'],total_fees=tr['exit_fees'],realized_pnl_usdt=tr['net_pnl'],gross_pnl_usdt=tr['exit_gross'],leverage=10,opened_at=tr['opened_at'],terminal_at=tr['terminal_at'],exit_price=tr['exit_price'],exit_reason='manual',state=TERMINAL_STATE,revision=1,signal_type='unknown',trace_id=''))
def read_state(c):
 qs=allrows(c,'select * from ledger_quarantine where quarantine_key in (?,?,?,?) order by id',(Q8,Q9,Q10,Q75))
 return {'record':one(c,'select * from trade_records where id=?',(RID,)),'trade':one(c,'select * from trades where trade_id=?',(RID,)),'snap':one(c,'select * from trade_lifecycle_snapshots where record_id=?',(RID,)),'q179':one(c,'select * from authoritative_fill_ledger where claim_key=?',(CRML_CLOSING_CLAIMS[2],)),'q9':one(c,'select * from authoritative_fill_ledger where claim_key=?',(CRML_CLOSING_CLAIMS[1],)),'q4':one(c,'select * from authoritative_fill_ledger where claim_key=?',(CRML_CLOSING_CLAIMS[0],)),'active':allrows(c,"select * from authoritative_fill_ledger where (applied_trade_id=? or trade_record_id=?) and status in ('applied','records_synced')",(RID,RID)),'links':allrows(c,'select * from ledger_trade_links where trade_id=?',(RID,)),'quarantines':qs,'unresolved_total':c.execute('select count(*) from ledger_quarantine where resolved=0').fetchone()[0],'status_counts':{r['status']:r['n'] for r in c.execute('select status,count(*) n from authoritative_fill_ledger group by status')},'ledger_total':c.execute('select count(*) from authoritative_fill_ledger').fetchone()[0],'links_total':c.execute('select count(*) from ledger_trade_links').fetchone()[0],'snap_total':c.execute('select count(*) from trade_lifecycle_snapshots').fetchone()[0]}
def btc_exclusion_problem(c,btc):
 if one(c,'select 1 from authoritative_fill_ledger where ord_id=? or trade_id=?',(btc['ord_id'],btc['trade_id'])): return 'BTC id75 has engine ledger row'
 if one(c,'select 1 from trade_records where symbol=? and ((create_time<=? and (close_time is null or close_time>=?)) or close_time=?)',(BTC,space_ms(btc['ts_ms']),space_ms(btc['ts_ms']),space_ms(btc['ts_ms']))): return 'BTC has local record closing at id75 time; manual attribution ambiguous'
 return ''
def initial_problems(s):
 r,t,sn,q179,q9,q4=s['record'],s['trade'],s['snap'],s['q179'],s['q9'],s['q4']; qs=s['quarantines']
 if not all([r,t,q179,sn]) or q9 or q4 or s['active'] or len(s['links'])!=1 or len(qs)!=4:return ['missing/unexpected target baseline rows']
 checks=[(r['status']=='closed' and r['exit_reason']=='orphaned_cleanup' and close(r['quantity'],13) and close(r['fees'],.2802782) and close(r['pnl'],.9369218000000248) and r['filled_price']==0 and r['signal_type']=='unknown' and r['strategy_name']=='sync','record baseline'),(t['direction']=='long' and t['exit_reason']=='authoritative_fill_recovery' and close(t['quantity'],179) and close(t['fees'],.2802782) and close(t['pnl_usdt'],.9369218000000248) and close(t['exit_price'],3.1316) and close(t['direction_gross_pnl_usdt'],1.2172),'trade baseline'),(q179['status']=='quarantined' and q179['quarantine_reason']=='post_apply_state_mismatch' and q179['ord_id']==EXIT_ORD and q179['trade_id']=='375908' and close(q179['coin_qty'],179) and close(q179['gross_pnl'],1.2172) and close(q179['fee'],.2802782),'179 quarantined baseline'),(sn['state']=='closed_unsettled' and close(sn['closed_quantity'],179) and close(sn['remaining_quantity'],13) and close(sn['entry_fee'],0) and close(sn['exit_fees'],.2802782) and sn['last_exit_reason']=='orphaned_cleanup','closed_unsettled snapshot baseline'),(s['links'][0]['claim_key']==CRML_CLOSING_CLAIMS[2] and s['links'][0]['status']=='applying' and close(s['links'][0]['applied_qty'],179) and close(s['links'][0]['applied_fee'],.2802782),'applying partial link baseline'),(sorted(q['quarantine_key'] for q in qs)==sorted([Q8,Q9,Q10,Q75]) and all(q['resolved']==0 for q in qs),'quarantine set baseline'),(s['status_counts'].get('quarantined')==1,'ledger quarantined baseline')]
 return [name for ok,name in checks if not ok]
def recovered_problems(s,tr):
 r,t,sn,qs=s['record'],s['trade'],s['snap'],s['quarantines']; want=expected_snapshot(tr); act=s['active']; links=s['links']
 if not all([r,t,sn]) or len(qs)!=4:return ['missing recovered rows']
 checks=[(r['status']=='closed' and r['exit_reason']=='manual' and close(r['quantity'],192) and close(r['fees'],tr['total_fees']) and close(r['pnl'],tr['net_pnl']) and close(r['pnl_percent'],tr['pnl_percent']) and close(r['filled_price'],3.1316) and r['close_time']==tr['close_time'],'record truth'),(t['direction']=='long' and t['exit_reason']=='manual' and close(t['quantity'],192) and close(t['fees'],tr['exit_fees']) and close(t['pnl_usdt'],tr['net_pnl']) and close(t['pnl'],tr['pnl_ratio']) and close(t['exit_price'],3.1316) and t['exit_time']==tr['terminal_at'] and t['entry_time']==tr['opened_at'] and close(t['direction_gross_pnl_usdt'],tr['exit_gross']) and t['direction_realized']==1 and t['win']==1,'trade truth'),(sn['state']=='terminal' and sn['revision']==1 and sn['snapshot_hash']==want.snapshot_hash and close(sn['closed_quantity'],192) and close(sn['remaining_quantity'],0) and close(sn['entry_fee'],tr['entry_fee']) and close(sn['exit_fees'],tr['exit_fees']) and close(sn['gross_pnl'],tr['exit_gross']) and close(sn['realized_pnl'],tr['net_pnl']) and sn['last_exit_reason']=='manual' and close(sn['last_exit_price'],3.1316) and sn['terminal_at']==tr['terminal_at'],'terminal snapshot truth'),(len(act)==3 and sorted(x['claim_key'] for x in act)==sorted(CRML_CLOSING_CLAIMS) and all(x['status']=='records_synced' and x['applied_trade_id']==RID and x['trade_record_id']==RID and not x['last_error'] and not x['quarantine_reason'] for x in act),'3 ledger claims synced'),(len(links)==3 and all(x['status']=='records_synced' for x in links) and close(sum(D(str(x['applied_qty'])) for x in links),D('192')) and close(sum(D(str(x['applied_gross'])) for x in links),D('1.3056')) and close(sum(D(str(x['applied_fee'])) for x in links),D('.3006336')) and close(sum(D(str(x['applied_pnl'])) for x in links),D('1.0049664')),'3 links sums'),(all(q['resolved']==1 for q in qs) and sorted(q['resolution_code'] for q in qs)==sorted([RES,RES,RES,RES_EXTERNAL]) and all(q['resolution_ref'] and q['resolved_by']==ACTOR for q in qs),'quarantine resolution'),(s['status_counts'].get('quarantined',0)==0 and s['status_counts'].get('records_synced',0)>=36,'ledger target clean')]
 return [n for ok,n in checks if not ok]

def apply_recovery(c,tr,btc,ref,sha,now,raw_evidence=None):
 now=time.time() if now is None else now; c.row_factory=sqlite3.Row; before=read_state(c)
 if not recovered_problems(before,tr):return {'status':'already_recovered','changed':False}
 bad=initial_problems(before)
 if bad:raise RecoveryRefused('baseline refused: '+', '.join(bad))
 bp=btc_exclusion_problem(c,btc)
 if bp:raise RecoveryRefused('baseline refused: '+bp)
 # Validate BTC evidence against quarantine and absence of local projections; never mutate amounts.
 q75=next(q for q in before['quarantines'] if q['quarantine_key']==Q75)
 if q75['symbol']!=BTC or q75['reason']!='uncovered_closing_fill_without_snapshot':raise RecoveryRefused('BTC quarantine identity')
 bf=fingerprints(c); counts0=dict(before['status_counts']); lt0=before['ledger_total']; st0=before['snap_total']; ln0=before['links_total']; r=before['record']; sn=expected_snapshot(tr)
 ev={'schema':'r256_recovery.v1','evidence_ref':ref,'evidence_sha256':sha,'crml_truth':{k:tr[k] for k in ('closed_quantity','entry_fee','exit_fees','total_fees','exit_gross','net_pnl','pnl_ratio','exit_price','exit_reason','opened_at','terminal_at')},'crml_entry_fills':tr['entry_fills'],'crml_exit_fills':tr['exit_fills'],'btc_external_not_engine_owned':btc}; ej=json.dumps(ev,ensure_ascii=False,sort_keys=True,default=str)
 try:
  c.execute('begin immediate')
  # 1) Promote already-existing 179 claim and insert the other two real closing claims.
  cur=c.execute("update authoritative_fill_ledger set status='records_synced',applied_trade_id=?,trade_record_id=?,applied_at=?,journal_applied_at=?,records_synced_at=?,last_error='',quarantine_reason='',attempts=0,updated_at=? where claim_key=? and status='quarantined'",(RID,RID,now,now,now,now,CRML_CLOSING_CLAIMS[2]))
  if cur.rowcount!=1:raise RecoveryRefused('promote179 !=1')
  for x in tr['exit_fills']:
   if x['trade_id']=='375908':continue
   key='okx_fill:%s:%s'%(EXIT_ORD,x['trade_id']); payload={'op':'fill','fill_data':{'trade_id':x['trade_id'],'symbol':CRML,'strategy_name':'sync','direction':'sell','price':x['px'],'quantity':x['coin_qty'],'leverage':10,'fees':x['fee'],'signal_type':'authoritative_fill_recovery','exit_reason':'authoritative_fill_recovery','authoritative_fill':True,'is_close':True,'trace_id':''}}
   c.execute("insert into authoritative_fill_ledger(claim_key,symbol,source,ord_id,trade_id,bill_ts_ms,gross_pnl,fee,size,px,status,applied_trade_id,created_at,applied_at,payload,coin_qty,contracts,strategy_name,direction,exit_reason,trade_record_id,journal_applied_at,records_synced_at,last_error,attempts,updated_at,quarantine_reason,group_id) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(key,CRML,'fills',EXIT_ORD,x['trade_id'],x['ts_ms'],x['gross'],x['fee'],x['coin_qty'],x['px'],'records_synced',RID,now,now,json.dumps(payload,ensure_ascii=False,sort_keys=True),x['coin_qty'],x['coin_qty'],'sync','sell','authoritative_fill_recovery',RID,now,now,'',0,now,'',''))
  # 2) Sequential links with true per-leg realized amounts.
  running_q=D('0'); running_g=D('0'); running_f=D('0')
  for i,x in enumerate(tr['exit_fills']):
   q=D(str(x['coin_qty'])); g=D(str(x['gross'])); f=D(str(x['fee'])); p=g-f
   before_json={'qty':float(running_q),'gross':float(running_g),'fees':float(running_f)}; running_q+=q; running_g+=g; running_f+=f
   expect_json={'qty':float(running_q),'gross':float(running_g),'fees':float(running_f),'status':'open' if running_q<D('192') else 'closed','exit_reason':'authoritative_fill_recovery' if running_q<D('192') else 'manual'}
   key='okx_fill:%s:%s'%(EXIT_ORD,x['trade_id'])
   if x['trade_id']=='375908':
    cur=c.execute("update ledger_trade_links set applied_qty=?,applied_gross=?,applied_fee=?,applied_pnl=?,before_json=?,expect_json=?,status='records_synced',updated_at=? where claim_key=? and trade_id=? and status='applying'",(x['coin_qty'],x['gross'],x['fee'],float(p),json.dumps(before_json),json.dumps(expect_json),now+i*.001,key,RID))
    if cur.rowcount!=1:raise RecoveryRefused('partial link repair !=1 '+key)
   else:
    c.execute('insert into ledger_trade_links(claim_key,trade_id,symbol,applied_qty,applied_gross,applied_fee,applied_pnl,before_json,expect_json,status,created_at,updated_at) values(?,?,?,?,?,?,?,?,?,?,?,?)',(key,RID,CRML,x['coin_qty'],x['gross'],x['fee'],float(p),json.dumps(before_json),json.dumps(expect_json),'records_synced',now+i*.001,now+i*.001))
  # 3) Correct partial projections to complete external/manual round-trip truth.
  cur=c.execute("update trades set entry_price=?,exit_price=?,quantity=?,fees=?,pnl=?,pnl_usdt=?,win=1,exit_reason='manual',entry_time=?,exit_time=?,direction_gross_pnl_usdt=?,direction_realized=1,slippage_cost=0,funding_cost=0,spread_cost=0,mae_usdt=0,mfe_usdt=0 where trade_id=?",(tr['entry_price'],tr['exit_price'],tr['closed_quantity'],tr['exit_fees'],tr['pnl_ratio'],tr['net_pnl'],tr['opened_at'],tr['terminal_at'],tr['exit_gross'],RID))
  if cur.rowcount!=1:raise RecoveryRefused('trade update !=1')
  cur=c.execute("update trade_records set status='closed',quantity=?,pnl=?,pnl_percent=?,fees=?,filled_price=?,exit_reason='manual',close_time=?,slippage_cost=0,funding_cost=0,spread_cost=0 where id=?",(tr['closed_quantity'],tr['net_pnl'],tr['pnl_percent'],tr['total_fees'],tr['exit_price'],tr['close_time'],RID))
  if cur.rowcount!=1:raise RecoveryRefused('record update !=1')
  payload=asdict(sn); payload['schema_version']=SCHEMA_VERSION
  cur=c.execute('update trade_lifecycle_snapshots set schema_version=?,symbol=?,strategy_name=?,direction=?,opened_at=?,terminal_at=?,closed_quantity=?,remaining_quantity=?,avg_cost=?,last_exit_price=?,last_exit_reason=?,entry_fee=?,exit_fees=?,realized_pnl=?,gross_pnl=?,leverage=?,state=?,revision=?,signal_type=?,trace_id=?,snapshot_hash=?,payload_json=?,updated_at=? where record_id=? and state=?',(SCHEMA_VERSION,sn.symbol,sn.strategy_name,sn.direction,sn.opened_at,sn.terminal_at,sn.closed_quantity,sn.quantity,sn.avg_cost,sn.exit_price,sn.exit_reason,sn.entry_fee,sn.total_fees,sn.realized_pnl_usdt,sn.gross_pnl_usdt,sn.leverage,sn.state,sn.revision,sn.signal_type,sn.trace_id,sn.snapshot_hash,json.dumps(payload,ensure_ascii=False,sort_keys=True,default=str),now,RID,'closed_unsettled'))
  if cur.rowcount!=1:raise RecoveryRefused('closed_unsettled snapshot update !=1')
  # 4) Resolve three CRML accounting gaps with truth; exclude BTC external fill without writing amounts.
  for key in (Q8,Q9,Q10):
   cur=c.execute('update ledger_quarantine set resolved=1,resolved_at=?,resolution_code=?,resolution_ref=?,resolved_by=?,evidence_json=? where quarantine_key=? and resolved=0',(now,RES,ref,ACTOR,ej,key))
   if cur.rowcount!=1:raise RecoveryRefused('CRML quarantine resolve !=1 '+key)
  evb={'schema':'r256_external_exclusion.v1','evidence_ref':ref,'evidence_sha256':sha,'evidence':btc,'no_amounts_written':True}
  cur=c.execute('update ledger_quarantine set resolved=1,resolved_at=?,resolution_code=?,resolution_ref=?,resolved_by=?,evidence_json=? where quarantine_key=? and resolved=0',(now,RES_EXTERNAL,ref,ACTOR,json.dumps(evb,ensure_ascii=False,sort_keys=True),Q75))
  if cur.rowcount!=1:raise RecoveryRefused('BTC quarantine resolve !=1')
  # Other already-recorded external-gap alarms (e.g. INIT manual closes) were
  # caused by the same missing ownership check. Resolve only exact (ordId,
  # tradeId) matches to raw OKX fills with explicit empty clOrdId; amounts are
  # never written into bot ledger/trade tables.
  ext=external_index(raw_evidence or {}); resolved_external=[]
  for q in allrows(c,"select * from ledger_quarantine where resolved=0 and reason='uncovered_closing_fill_without_snapshot' order by id"):
   m=re.search(r'ord=(\d+)\s+trade=(\d+)',str(q.get('detail') or '')); hit=m and ext.get((m.group(1),m.group(2)))
   if not hit:continue
   evx={'schema':'r256_external_gap_exclusion.v1','evidence_ref':ref,'evidence_sha256':sha,'symbol':q['symbol'],'ord_id':m.group(1),'trade_id':m.group(2),'raw_clOrdId':'','no_amounts_written':True}
   cur=c.execute('update ledger_quarantine set resolved=1,resolved_at=?,resolution_code=?,resolution_ref=?,resolved_by=?,evidence_json=? where id=? and resolved=0',(now,RES_EXTERNAL,ref,ACTOR,json.dumps(evx,ensure_ascii=False,sort_keys=True),q['id']))
   if cur.rowcount!=1:raise RecoveryRefused('external gap resolve !=1 '+str(q['id']))
   resolved_external.append({'id':q['id'],'symbol':q['symbol'],'ord_id':m.group(1),'trade_id':m.group(2)})
  after=read_state(c); prob=recovered_problems(after,tr)
  if prob:raise RecoveryRefused('post verify: '+', '.join(prob))
  aft=fingerprints(c)
  for t,h in bf.items():
   if t not in ADJUSTED and aft.get(t)!=h:raise RecoveryRefused('unrelated table changed '+t)
  exp=dict(counts0); exp['records_synced']=exp.get('records_synced',0)+3
  exp['quarantined']=exp.get('quarantined',0)-1; exp={k:v for k,v in exp.items() if v}
  if after['status_counts']!=exp or after['ledger_total']!=lt0+2 or after['links_total']!=ln0+2 or after['snap_total']!=st0:raise RecoveryRefused('unexpected global count delta '+str(after['status_counts']))
  c.commit()
 except Exception:
  c.rollback(); raise
 return {'status':'recovered','changed':True,'truth':{k:tr[k] for k in ('closed_quantity','entry_fee','exit_fees','total_fees','exit_gross','net_pnl','pnl_ratio','pnl_percent','exit_price','exit_reason','opened_at','terminal_at')},'snapshot_hash':sn.snapshot_hash,'before_counts':counts0,'after_counts':after['status_counts'],'btc_external_resolved_without_amounts':btc,'additional_external_gaps_resolved_without_amounts':resolved_external,'remaining_unresolved_ids':[x['id'] for x in allrows(c,'select id from ledger_quarantine where resolved=0 order by id')],'evidence':ev,'after_state':after}

def run(db_path,evidence_path,*,apply=False,evidence_ref='',report_path=None):
 raw=evidence_path.read_bytes(); sha=hashlib.sha256(raw).hexdigest(); ev=json.loads(raw); truth=derive_truth(ev); btc=btc_evidence(ev); ref=evidence_ref or str(evidence_path.relative_to(ROOT)).replace('\\','/')
 if not apply:
  c=sqlite3.connect('file:'+db_path.as_posix()+'?mode=ro',uri=True); c.row_factory=sqlite3.Row
  try:
   st=read_state(c)
   if not recovered_problems(st,truth):rep={'status':'already_recovered','changed':False,'evidence_sha256':sha}
   else:
    bad=initial_problems(st)
    bprob=btc_exclusion_problem(c,btc)
    if bprob: bad.append(bprob)
    if bad:raise RecoveryRefused('baseline refused: '+', '.join(bad))
    rep={'status':'ready_for_apply','changed':False,'evidence_sha256':sha,'truth':{k:truth[k] for k in ('closed_quantity','entry_fee','exit_fees','total_fees','exit_gross','net_pnl','exit_price','exit_reason')},'quarantines':[(q['id'],q['symbol'],q['reason']) for q in st['quarantines']]}
  finally:c.close()
 else:
  c=sqlite3.connect(str(db_path),timeout=30); c.row_factory=sqlite3.Row
  try:rep=apply_recovery(c,truth,btc,ref,sha,time.time(),raw_evidence=ev);rep['evidence_sha256']=sha
  finally:c.close()
 if report_path:Path(report_path).write_text(json.dumps(rep,ensure_ascii=False,indent=1,default=str,sort_keys=True),encoding='utf-8')
 return rep
def main():
 ap=argparse.ArgumentParser();ap.add_argument('--db',default=str(ROOT/'data/trading.db'));ap.add_argument('--evidence',default=str(DEFAULT_EVIDENCE));ap.add_argument('--apply',action='store_true');ap.add_argument('--evidence-ref',default='');ap.add_argument('--report',default='');a=ap.parse_args()
 try:
  out=run(Path(a.db),Path(a.evidence),apply=a.apply,evidence_ref=a.evidence_ref,report_path=a.report); print(json.dumps({k:v for k,v in out.items() if k not in ('after_state','evidence')},ensure_ascii=False,default=str))
 except RecoveryRefused as e:print('RECOVERY_REFUSED',str(e),file=sys.stderr);return 2
 return 0
if __name__=='__main__':raise SystemExit(main())
