#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""r254 whitelist recovery for XRP reversal lifecycle 4216134835305689089.

The r245 completeness sweep treated the prior LONG's pre-snapshot BUY entry
(4216128985291796481 / 979441926, 06:54:22) as a close of the new SHORT opened
06:56:52.  That erased the new snapshot.  The real closing BUYs (2 + 5 XRP)
then hit no_journal_snapshot and ghost backfill hit bill_already_quarantined.

The r254 root-cause fix excludes pre-snapshot fills.  This script repairs the
already-corrupted projections using six independently captured OKX fills/bills.
Default is dry-run. --apply is one transaction, verifies exact baseline and
post-state, backs up first; a second apply is a zero-change no-op. No network.
"""
from __future__ import annotations
import argparse, hashlib, json, math, sqlite3, sys, tempfile, time
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from data.ledger_snapshots import (
    SCHEMA_VERSION, TERMINAL_STATE, TerminalPositionSnapshot, replace_snapshot,
)

SYMBOL = 'XRP-USDT-SWAP'; RID = '4216134835305689089'; CTVAL = Decimal('100')
ENTRY_ORD = RID; ENTRY_TRADE = '979443073'
WRONG_ORD = '4216128985291796481'; WRONG_TRADE = '979441926'
WRONG_CLAIM = f'okx_fill:{WRONG_ORD}:{WRONG_TRADE}'
TP_CLAIM = 'okx_fill:4216135350768873473:979443084'
SL_CLAIM = 'okx_fill:4216143411214528513:979445171'
Q_TP = TP_CLAIM + ':no_journal_snapshot'
Q_GHOST = f'ghost:{RID}:bill_already_quarantined'
Q_SL = SL_CLAIM + ':no_journal_snapshot'
RES_TP = 'R254_AUTHORITATIVE_RECOVERY'
RES_GHOST = 'R254_SUPERSEDED_BY_AUTHORITATIVE_RECOVERY'
RES_SL = 'R254_AUTHORITATIVE_RECOVERY'
ADJUSTED = {'authoritative_fill_ledger', 'ledger_trade_links', 'trade_lifecycle_snapshots',
            'trades', 'trade_records', 'ledger_quarantine'}
EXPECTED = {(RID, ENTRY_TRADE), ('4216132127362363393', '979442336'),
            ('4216133638486208513', '979442889'), ('4216135350768873473', '979443084'),
            ('4216143411214528513', '979445171'), (WRONG_ORD, WRONG_TRADE)}
DEFAULT_EVIDENCE = ROOT / 'docs/ops/_r254_xrp_authoritative_fills.json'


class RecoveryRefused(RuntimeError):
    pass


def D(v): return Decimal(str(v))
def F(v): return float(D(v))
def close(a, b, tol=1e-8): return math.isclose(float(a), float(b), rel_tol=1e-8, abs_tol=tol)
def iso_ms(ms): return datetime.fromtimestamp(ms / 1000).isoformat()
def space_ms(ms): return datetime.fromtimestamp(ms / 1000).strftime('%Y-%m-%d %H:%M:%S.%f')
def _one(conn, sql, params=()):
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None
def _all(conn, sql, params=()): return [dict(r) for r in conn.execute(sql, params).fetchall()]


def derive_truth(evidence: Dict[str, Any]) -> Dict[str, Any]:
    fills = [f for f in evidence.get('fills', []) if isinstance(f, dict)]
    bills = [b for b in evidence.get('bills', []) if isinstance(b, dict)]
    keys = {(str(f.get('ordId')), str(f.get('tradeId'))) for f in fills}
    if len(fills) != 6 or len(bills) != 6 or keys != EXPECTED:
        raise RecoveryRefused(f'unexpected authoritative set fills={len(fills)} bills={len(bills)} keys={sorted(keys)}')
    rows = []
    for f in sorted(fills, key=lambda x: int(x.get('ts', 0))):
        if str(f.get('instId')) != SYMBOL or str(f.get('feeCcy') or 'USDT') != 'USDT':
            raise RecoveryRefused(f'bad instrument/fee currency: {f}')
        qty = D(f['fillSz']) * CTVAL; px = D(f['fillPx']); fee = -D(f.get('fee')); gross = D(f.get('fillPnl') or '0')
        if qty <= 0 or px <= 0 or fee < 0:
            raise RecoveryRefused(f'invalid fill values: {f}')
        rows.append({'ord_id': str(f['ordId']), 'trade_id': str(f['tradeId']),
                     'bill_id': str(f.get('billId') or ''), 'ts_ms': int(str(f['ts'])),
                     'contracts': F(D(f['fillSz'])), 'coin_qty': F(qty), 'price': F(px),
                     'gross': F(gross), 'fee': F(fee), 'side': str(f.get('side') or ''), 'raw': dict(f)})
    by_bill = {str(b.get('billId')): b for b in bills}
    for r in rows:
        b = by_bill.get(r['bill_id'])
        if (b is None or str(b.get('ordId')) != r['ord_id'] or str(b.get('tradeId')) != r['trade_id']
                or not (close(b['px'], r['price']) and close(D(b['sz']) * CTVAL, D(str(r['coin_qty'])))
                        and close(b['pnl'], r['gross']) and close(-D(b['fee']), r['fee']))):
            raise RecoveryRefused(f'independent bill does not corroborate fill {r["bill_id"]}')
    def leg(oid, tid):
        r = next((x for x in rows if x['ord_id'] == oid and x['trade_id'] == tid), None)
        if r is None: raise RecoveryRefused(f'missing authoritative leg {oid}/{tid}')
        return r
    a_entry = leg(WRONG_ORD, WRONG_TRADE)
    a_ex = [leg('4216132127362363393', '979442336'), leg('4216133638486208513', '979442889')]
    b_entry = leg(ENTRY_ORD, ENTRY_TRADE)
    b_ex = [leg('4216135350768873473', '979443084'), leg('4216143411214528513', '979445171')]
    def dsum(rs, k): return sum((D(str(x[k])) for x in rs), D('0'))
    # Pinned facts: changed evidence must be manually reviewed, never auto-applied.
    if (a_entry['side'], a_entry['coin_qty'], a_entry['price'], a_entry['fee']) != ('buy', 7.0, 0.8112, 0.00113568):
        raise RecoveryRefused('prior LONG entry evidence changed')
    if (b_entry['side'], b_entry['coin_qty'], b_entry['price'], b_entry['fee']) != ('sell', 7.0, 0.8103, 0.00283605):
        raise RecoveryRefused('SHORT entry evidence changed')
    aq, ag, af = dsum(a_ex, 'coin_qty'), dsum(a_ex, 'gross'), dsum(a_ex, 'fee')
    bq, bg, bf = dsum(b_ex, 'coin_qty'), dsum(b_ex, 'gross'), dsum(b_ex, 'fee')
    if (aq, ag, af) != (D('7'), D('0.0001'), D('0.00283925')):
        raise RecoveryRefused(f'prior LONG closing totals changed {aq} {ag} {af}')
    if (bq, bg, bf) != (D('7'), D('0.0018'), D('0.00283515')):
        raise RecoveryRefused(f'SHORT closing totals changed {bq} {bg} {bf}')
    final = b_ex[-1]
    if b_ex[0]['ord_id'] != '4216135350768873473' or final['ord_id'] != '4216143411214528513' or not close(final['price'], 0.8099):
        raise RecoveryRefused('SHORT exit order/price changed')
    if b_ex[0]['side'] != 'buy' or final['side'] != 'buy':
        raise RecoveryRefused('SHORT exits must be BUY')
    bnet = bg - bf; btot = bf + D(str(b_entry['fee']))
    return {'event': 'r254_xrp_reversal_recovery_truth', 'record_id': RID, 'symbol': SYMBOL,
            'direction': 'short', 'entry_order_id': ENTRY_ORD, 'entry_trade_id': ENTRY_TRADE,
            'entry_price': b_entry['price'], 'entry_fee': b_entry['fee'], 'entry_coin_qty': b_entry['coin_qty'],
            'closed_quantity': F(bq), 'exit_gross': F(bg), 'exit_fees': F(bf), 'total_fees': F(btot),
            'net_pnl': F(bnet), 'pnl_ratio': F(bnet / (D(str(b_entry['price'])) * bq)),
            'exit_price': final['price'], 'exit_reason': 'stop_loss', 'final_exit_ms': final['ts_ms'],
            'terminal_at': iso_ms(final['ts_ms']), 'close_time': space_ms(final['ts_ms']),
            'exit_fills': b_ex, 'prior_long_entry': a_entry, 'prior_long_close_fills': a_ex,
            'prior_long_closed_quantity': F(aq), 'prior_long_exit_gross': F(ag),
            'prior_long_exit_fees': F(af), 'fills': rows}


def _table_names(conn):
    return [r[0] for r in conn.execute("select name from sqlite_master where type='table' and name not like 'sqlite_%' order by name")]
def _rows(conn, table):
    try: return [dict(r) for r in conn.execute(f'select rowid as __rowid,* from "{table}" order by rowid')]
    except sqlite3.OperationalError: return [dict(r) for r in conn.execute(f'select * from "{table}"')]
def _rowhash(row):
    return hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()
def fingerprints(conn):
    out = {}
    for t in _table_names(conn):
        h = hashlib.sha256()
        for r in _rows(conn, t): h.update(_rowhash(r).encode()); h.update(b'\n')
        out[t] = h.hexdigest()
    return out


def expected_snapshot(truth, rec):
    return replace_snapshot(TerminalPositionSnapshot(
        record_id=RID, symbol=SYMBOL, strategy_name=str(rec.get('strategy_name') or 'trend'),
        direction='short', quantity=0.0, closed_quantity=truth['closed_quantity'],
        avg_cost=truth['entry_price'], entry_fee=truth['entry_fee'], total_fees=truth['exit_fees'],
        realized_pnl_usdt=truth['net_pnl'], gross_pnl_usdt=truth['exit_gross'],
        leverage=int(rec.get('leverage') or 2), opened_at='2026-12-25T06:56:52.037296',
        terminal_at=truth['terminal_at'], exit_price=truth['exit_price'], exit_reason='stop_loss',
        state=TERMINAL_STATE, revision=2, signal_type=str(rec.get('signal_type') or 'vol_spike'),
        trace_id=str(rec.get('trace_id') or 'evt-my25v78g-00642')))


def read_state(conn):
    rec = _one(conn, 'select * from trade_records where id=?', (RID,))
    trade = _one(conn, 'select * from trades where trade_id=?', (RID,))
    snap = _one(conn, 'select * from trade_lifecycle_snapshots where record_id=?', (RID,))
    wrong = _one(conn, 'select * from authoritative_fill_ledger where claim_key=?', (WRONG_CLAIM,))
    wronglink = _one(conn, 'select * from ledger_trade_links where claim_key=?', (WRONG_CLAIM,))
    q1 = _one(conn, 'select * from authoritative_fill_ledger where claim_key=?', (TP_CLAIM,))
    q2 = _one(conn, 'select * from authoritative_fill_ledger where claim_key=?', (SL_CLAIM,))
    qs = _all(conn, 'select * from ledger_quarantine where quarantine_key in (?,?,?) order by id', (Q_TP, Q_GHOST, Q_SL))
    links = _all(conn, "select * from ledger_trade_links where trade_id=? and status in ('applied','records_synced') order by created_at", (RID,))
    active = _all(conn, "select * from authoritative_fill_ledger where (applied_trade_id=? or trade_record_id=?) and status in ('applied','records_synced') order by created_at", (RID, RID))
    totals = _one(conn, "select count(*) n,coalesce(sum(coin_qty),0) qty,coalesce(sum(gross_pnl),0) gross,coalesce(sum(fee),0) fee,coalesce(sum(gross_pnl-fee),0) net from authoritative_fill_ledger where (applied_trade_id=? or trade_record_id=?) and status in ('applied','records_synced')", (RID, RID))
    counts = {r['status']: r['n'] for r in conn.execute('select status,count(*) n from authoritative_fill_ledger group by status')}
    return {'record': rec, 'trade': trade, 'snapshot': snap, 'wrong_ledger': wrong,
            'wrong_link': wronglink, 'q1': q1, 'q2': q2, 'quarantines': qs, 'links': links,
            'active_ledger': active, 'totals': totals, 'status_counts': counts,
            'unresolved_total': conn.execute('select count(*) from ledger_quarantine where resolved=0').fetchone()[0],
            'ledger_total': conn.execute('select count(*) from authoritative_fill_ledger').fetchone()[0],
            'links_total': conn.execute('select count(*) from ledger_trade_links').fetchone()[0],
            'snapshot_total': conn.execute('select count(*) from trade_lifecycle_snapshots').fetchone()[0]}


def initial_problems(st):
    r, t, s, w, wl, q1, q2, qs = [st[k] for k in ('record','trade','snapshot','wrong_ledger','wrong_link','q1','q2','quarantines')]
    if not all([r,t,s,w,wl,q1,q2]) or len(qs) != 3: return ['missing target rows']
    checks = [
        (r['status']=='closed' and close(r['quantity'],7) and close(r['pnl'],-0.007435680000000083) and close(r['fees'],0.00283605) and r['exit_reason']=='ghost_close' and close(r['filled_price'],0.8103) and close(r['margin'],2.8350000000000004), 'record baseline'),
        (t['direction']=='short' and t['exit_reason']=='authoritative_fill_recovery' and t['exit_time']=='2026-12-25T06:56:57.345441' and close(t['pnl_usdt'],-0.007435680000000083) and close(t['fees'],0.00113568) and close(t['direction_gross_pnl_usdt'],-0.006300000000000083) and t['win']==0 and t['direction_realized']==0, 'trade baseline'),
        (s['state']=='terminal' and s['revision']==1 and close(s['exit_fees'],0.00113568) and close(s['gross_pnl'],-0.006300000000000083) and close(s['realized_pnl'],-0.007435680000000083) and close(s['last_exit_price'],0.8112) and s['last_exit_reason']=='authoritative_fill_recovery' and s['snapshot_hash']=='d4229809d5e714cf821f9d1e5b9a87c3d336615198ef5156693d043fc11a9f4f' and s['terminal_at']=='2026-12-25T06:56:57.346474', 'snapshot baseline'),
        (w['status']=='records_synced' and w['applied_trade_id']==RID and w['trade_record_id']==RID and w['source']=='fills' and close(w['coin_qty'],7) and close(w['gross_pnl'],0) and close(w['fee'],0.00113568), 'wrong ledger baseline'),
        (wl['status']=='records_synced' and wl['trade_id']==RID and close(wl['applied_qty'],7) and close(wl['applied_gross'],-0.006300000000000084) and close(wl['applied_fee'],0.00113568), 'wrong link baseline'),
        (q1['status']=='quarantined' and q1['trade_id']=='979443084' and q1['applied_trade_id']=='' and q1['trade_record_id']=='' and close(q1['coin_qty'],2) and close(q1['gross_pnl'],-0.0002) and close(q1['fee'],0.0008104) and q1['exit_reason']=='tp_tp1', 'TP quarantined row baseline'),
        (q2['status']=='quarantined' and q2['trade_id']=='979445171' and q2['applied_trade_id']=='' and q2['trade_record_id']=='' and close(q2['coin_qty'],5) and close(q2['gross_pnl'],0.002) and close(q2['fee'],0.00202475) and q2['exit_reason']=='stop_loss', 'SL quarantined row baseline'),
        (sorted(q['quarantine_key'] for q in qs)==sorted([Q_TP,Q_GHOST,Q_SL]) and all(q['resolved']==0 for q in qs), 'quarantine keys/unresolved'),
        (st['unresolved_total']==3 and st['status_counts'].get('quarantined')==2 and len(st['active_ledger'])==1 and st['active_ledger'][0]['claim_key']==WRONG_CLAIM and len(st['links'])==1 and st['links'][0]['claim_key']==WRONG_CLAIM, 'active attribution baseline'),
    ]
    return [name for ok, name in checks if not ok]


def recovered_problems(st, truth):
    r, t, s, w, wl, q1, q2, qs, links, act, tot = [st[k] for k in ('record','trade','snapshot','wrong_ledger','wrong_link','q1','q2','quarantines','links','active_ledger','totals')]
    if not all([r,t,s,w,wl,q1,q2]) or len(qs) != 3: return ['missing target rows']
    want = expected_snapshot(truth, r)
    checks = [
        (r['status']=='closed' and close(r['quantity'],truth['closed_quantity']) and close(r['pnl'],truth['net_pnl']) and close(r['fees'],truth['total_fees']) and r['exit_reason']=='stop_loss' and close(r['filled_price'],truth['exit_price']) and close(r['pnl_percent'],truth['net_pnl']/r['margin']*100.0) and close(r['slippage_cost'],0) and close(r['funding_cost'],0) and close(r['spread_cost'],0), 'record recovery'),
        (t['exit_reason']=='stop_loss' and close(t['quantity'],truth['closed_quantity']) and close(t['pnl_usdt'],truth['net_pnl']) and close(t['pnl'],truth['pnl_ratio']) and close(t['fees'],truth['exit_fees']) and close(t['direction_gross_pnl_usdt'],truth['exit_gross']) and t['direction_realized']==1 and t['win']==0 and t['exit_time']==truth['terminal_at'] and close(t['slippage_cost'],0) and close(t['funding_cost'],0) and close(t['spread_cost'],0), 'trade recovery'),
        (s['state']=='terminal' and s['revision']==2 and close(s['closed_quantity'],truth['closed_quantity']) and close(s['remaining_quantity'],0) and close(s['entry_fee'],truth['entry_fee']) and close(s['exit_fees'],truth['exit_fees']) and close(s['realized_pnl'],truth['net_pnl']) and close(s['gross_pnl'],truth['exit_gross']) and close(s['last_exit_price'],truth['exit_price']) and s['last_exit_reason']=='stop_loss' and s['terminal_at']==truth['terminal_at'] and s['snapshot_hash']==want.snapshot_hash, 'snapshot recovery'),
        (w['status']=='reversed' and (w['applied_trade_id'] or '')=='' and (w['trade_record_id'] or '')=='' and w['quarantine_reason']=='reversed_pre_snapshot_entry_fill', 'wrong ledger reversed'),
        (wl['status']=='reversed', 'wrong link reversed'),
        (q1['status']=='records_synced' and q2['status']=='records_synced' and q1['applied_trade_id']==RID and q2['applied_trade_id']==RID and q1['trade_record_id']==RID and q2['trade_record_id']==RID and not q1['last_error'] and not q2['last_error'] and not q1['quarantine_reason'] and not q2['quarantine_reason'], 'quarantined claims promoted'),
        (len(act)==2 and sorted(x['claim_key'] for x in act)==sorted([TP_CLAIM,SL_CLAIM]) and tot['n']==2 and close(tot['qty'],truth['closed_quantity']) and close(tot['gross'],truth['exit_gross']) and close(tot['fee'],truth['exit_fees']) and close(tot['net'],truth['net_pnl']), 'active ledger totals'),
        (len(links)==2 and all(x['status']=='records_synced' for x in links) and sorted(x['claim_key'] for x in links)==sorted([TP_CLAIM,SL_CLAIM]) and close(sum(D(str(x['applied_qty'])) for x in links), D(str(truth['closed_quantity']))) and close(sum(D(str(x['applied_gross'])) for x in links), D(str(truth['exit_gross']))) and close(sum(D(str(x['applied_fee'])) for x in links), D(str(truth['exit_fees']))), 'links recovery'),
        (all(q['resolved']==1 for q in qs) and sorted(q['resolution_code'] for q in qs)==sorted([RES_TP,RES_GHOST,RES_SL]) and all(q['resolution_ref'] and q['resolved_by']=='r254_recover_xrp_4216134835305689089.py' for q in qs), 'quarantine resolution'),
        (st['unresolved_total']==0 and st['status_counts'].get('quarantined',0)==0 and st['status_counts'].get('reversed')==1, 'residual counts'),
    ]
    return [name for ok, name in checks if not ok]


def _link_state(rec, trade, *, qty, gross, fee, closed, reason, exit_price, filled_price, record_fee):
    """Small before/expect audit payload for the sequential recovery legs."""
    return {'record': {'status': closed, 'quantity': qty, 'pnl': gross-fee, 'fees': record_fee,
                       'filled_price': filled_price, 'exit_reason': reason},
            'trade': {'quantity': qty, 'pnl_usdt': gross-fee, 'fees': fee,
                      'exit_reason': reason, 'exit_price': exit_price}}


def apply_recovery(conn, truth, *, evidence_ref, evidence_sha256, now=None):
    now = time.time() if now is None else float(now); conn.row_factory = sqlite3.Row
    before = read_state(conn)
    if not recovered_problems(before, truth): return {'status': 'already_recovered', 'changed': False, 'after_state': before}
    bad = initial_problems(before)
    if bad: raise RecoveryRefused('database does not match exact incident baseline: ' + ', '.join(bad))
    r, t, s = before['record'], before['trade'], before['snapshot']; snap = expected_snapshot(truth, r)
    bf = fingerprints(conn); counts0 = dict(before['status_counts']); ledger_total0 = before['ledger_total']; snap_total0 = before['snapshot_total']
    before_summary = {'record': {k:r[k] for k in ('status','quantity','pnl','fees','exit_reason','filled_price','pnl_percent')}, 'trade': {k:t[k] for k in ('pnl_usdt','fees','pnl','quantity','exit_price','exit_reason','exit_time','direction_gross_pnl_usdt','win','direction_realized')}, 'snapshot_hash': s['snapshot_hash'], 'status_counts': counts0}
    evidence = {'schema': 'r254_xrp_reversal_recovery.v1', 'evidence_ref': evidence_ref, 'evidence_sha256': evidence_sha256,
                'truth': {k: truth[k] for k in ('closed_quantity','entry_fee','exit_fees','total_fees','exit_gross','net_pnl','exit_price','exit_reason','pnl_ratio')},
                'final_fill': truth['exit_fills'][-1], 'exit_fills': truth['exit_fills'], 'prior_long_entry': truth['prior_long_entry'],
                'wrong_claim_reversed': WRONG_CLAIM, 'recovered_claims': [TP_CLAIM, SL_CLAIM], 'before': before_summary,
                'terminal_snapshot_hash': snap.snapshot_hash}
    ej = json.dumps(evidence, ensure_ascii=False, sort_keys=True, default=str)
    payload = asdict(snap); payload['schema_version'] = SCHEMA_VERSION
    pj = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    try:
        conn.execute('BEGIN IMMEDIATE')
        cur = conn.execute("update authoritative_fill_ledger set status='reversed',applied_trade_id='',trade_record_id='',quarantine_reason='reversed_pre_snapshot_entry_fill',last_error='r254: prior LONG entry fill predates SHORT snapshot; misclose reversed',updated_at=? where claim_key=? and status='records_synced' and applied_trade_id=?", (now, WRONG_CLAIM, RID))
        if cur.rowcount != 1: raise RecoveryRefused('wrong ledger row update !=1')
        cur = conn.execute("update ledger_trade_links set status='reversed',updated_at=? where claim_key=? and trade_id=? and status='records_synced'", (now, WRONG_CLAIM, RID))
        if cur.rowcount != 1: raise RecoveryRefused('wrong link update !=1')
        for claim in (TP_CLAIM, SL_CLAIM):
            cur = conn.execute("update authoritative_fill_ledger set status='records_synced',applied_trade_id=?,trade_record_id=?,applied_at=?,journal_applied_at=?,records_synced_at=?,last_error='',quarantine_reason='',attempts=0,updated_at=? where claim_key=? and status='quarantined'", (RID,RID,now,now,now,now,claim))
            if cur.rowcount != 1: raise RecoveryRefused(f'quarantined claim promotion !=1 {claim}')
        # Sequential, evidence-backed projections for the two real SHORT exit legs.
        q1, q2 = truth['exit_fills']; f1 = q1['gross'] - q1['fee']; f2 = q2['gross'] - q2['fee']
        before1 = {'record': {'status':'open','quantity':7.0,'pnl':0.0,'fees':truth['entry_fee'],'filled_price':0.8103,'exit_reason':'manual'}, 'trade': None}
        mid = _link_state(r, t, qty=5.0, gross=q1['gross'], fee=q1['fee'], closed='open', reason='tp_tp1', exit_price=q1['price'], filled_price=0.8103, record_fee=truth['entry_fee']+q1['fee'])
        mid['record']['pnl'] = f1; mid['record']['exit_reason'] = 'tp_tp1'
        after = _link_state(r, t, qty=7.0, gross=truth['exit_gross'], fee=truth['exit_fees'], closed='closed', reason='stop_loss', exit_price=truth['exit_price'], filled_price=truth['exit_price'], record_fee=truth['total_fees'])
        after['record']['pnl'] = truth['net_pnl']; after['record']['exit_reason'] = 'stop_loss'
        for i, (claim, leg, pnl, before_json, expect_json) in enumerate(((TP_CLAIM,q1,f1,json.dumps(before1,ensure_ascii=False,sort_keys=True),json.dumps(mid,ensure_ascii=False,sort_keys=True)),(SL_CLAIM,q2,f2,json.dumps(mid,ensure_ascii=False,sort_keys=True),json.dumps(after,ensure_ascii=False,sort_keys=True)))):
            conn.execute('insert into ledger_trade_links(claim_key,trade_id,symbol,applied_qty,applied_gross,applied_fee,applied_pnl,before_json,expect_json,status,created_at,updated_at) values(?,?,?,?,?,?,?,?,?,?,?,?)', (claim,RID,SYMBOL,leg['coin_qty'],leg['gross'],leg['fee'],pnl,before_json,expect_json,'records_synced',now+i*0.001,now+i*0.001))
        conn.execute("update trades set pnl_usdt=?,pnl=?,fees=?,win=0,exit_reason='stop_loss',exit_price=?,exit_time=?,slippage_cost=0,funding_cost=0,spread_cost=0,direction_gross_pnl_usdt=?,direction_realized=1,quantity=? where trade_id=?", (truth['net_pnl'],truth['pnl_ratio'],truth['exit_fees'],truth['exit_price'],truth['terminal_at'],truth['exit_gross'],truth['closed_quantity'],RID))
        conn.execute("update trade_records set quantity=?,pnl=?,pnl_percent=?,fees=?,status='closed',exit_reason='stop_loss',filled_price=?,close_time=?,slippage_cost=0,funding_cost=0,spread_cost=0 where id=?", (truth['closed_quantity'],truth['net_pnl'],truth['net_pnl']/r['margin']*100.0,truth['total_fees'],truth['exit_price'],truth['close_time'],RID))
        cur = conn.execute('update trade_lifecycle_snapshots set schema_version=?,strategy_name=?,direction=?,opened_at=?,terminal_at=?,closed_quantity=?,remaining_quantity=?,avg_cost=?,last_exit_price=?,last_exit_reason=?,entry_fee=?,exit_fees=?,realized_pnl=?,gross_pnl=?,leverage=?,state=?,revision=?,signal_type=?,trace_id=?,snapshot_hash=?,payload_json=?,updated_at=? where record_id=?', (SCHEMA_VERSION,snap.strategy_name,snap.direction,snap.opened_at,snap.terminal_at,snap.closed_quantity,snap.quantity,snap.avg_cost,snap.exit_price,snap.exit_reason,snap.entry_fee,snap.total_fees,snap.realized_pnl_usdt,snap.gross_pnl_usdt,snap.leverage,snap.state,snap.revision,snap.signal_type,snap.trace_id,snap.snapshot_hash,pj,now,RID))
        if cur.rowcount != 1: raise RecoveryRefused('snapshot corrected rowcount !=1')
        for key, code, ref in ((Q_TP,RES_TP,evidence_ref),(Q_SL,RES_SL,evidence_ref),(Q_GHOST,RES_GHOST,evidence_ref)):
            cur = conn.execute('update ledger_quarantine set resolved=1,resolved_at=?,resolution_code=?,resolution_ref=?,resolved_by=?,evidence_json=? where quarantine_key=? and resolved=0', (now,code,ref,'r254_recover_xrp_4216134835305689089.py',ej,key))
            if cur.rowcount != 1: raise RecoveryRefused(f'quarantine resolution !=1 {key}')
        after_state = read_state(conn); problems = recovered_problems(after_state, truth)
        if problems: raise RecoveryRefused('post-apply verification failed: '+', '.join(problems))
        aft = fingerprints(conn)
        for table, digest in bf.items():
            if table not in ADJUSTED and aft.get(table) != digest: raise RecoveryRefused(f'unexpected change in unrelated table {table}')
        c1 = after_state['status_counts']; expected_counts = dict(counts0); expected_counts['records_synced'] = expected_counts.get('records_synced',0)+1; expected_counts['quarantined'] = expected_counts.get('quarantined',0)-2; expected_counts['reversed'] = 1
        expected_counts = {k: v for k, v in expected_counts.items() if v}
        if c1 != expected_counts: raise RecoveryRefused(f'global status counts changed unexpectedly {counts0} -> {c1}')
        if after_state['ledger_total'] != ledger_total0 or after_state['snapshot_total'] != snap_total0: raise RecoveryRefused('ledger/snapshot row count changed')
        conn.commit()
    except Exception:
        conn.rollback(); raise
    return {'status':'recovered','changed':True,'truth':{k:truth[k] for k in ('closed_quantity','entry_fee','exit_fees','total_fees','exit_gross','net_pnl','exit_price','exit_reason','pnl_ratio')},'snapshot_hash':snap.snapshot_hash,'before_status_counts':counts0,'after_status_counts':c1,'evidence':evidence,'after_state':after_state}


def backup_database(db_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True); dest = backup_dir / ('trading_pre_r254_recovery_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '.db')
    src = sqlite3.connect(str(db_path), timeout=30); dst = sqlite3.connect(str(dest))
    try: src.backup(dst)
    finally: dst.close(); src.close()
    return dest


def run(db_path: Path, evidence_path: Path, *, apply=False, backup_dir=None, evidence_ref='', report_path=None, no_backup=False):
    raw = evidence_path.read_bytes(); sha = hashlib.sha256(raw).hexdigest(); evidence = json.loads(raw.decode('utf-8')); truth = derive_truth(evidence)
    ref = evidence_ref or str(evidence_path.relative_to(ROOT)).replace('\\','/')
    if not apply:
        c = sqlite3.connect('file:'+db_path.as_posix()+'?mode=ro', uri=True); c.row_factory = sqlite3.Row
        try:
            st = read_state(c); bad = initial_problems(st)
            if recovered_problems(st, truth) == []: report = {'status':'already_recovered','changed':False,'evidence_sha256':sha}
            elif bad: raise RecoveryRefused('not ready: '+', '.join(bad))
            else: report = {'status':'ready_for_apply','changed':False,'evidence_sha256':sha,'initial_summary':{'status_counts':st['status_counts'],'unresolved':st['unresolved_total'],'active_ledger_rows':len(st['active_ledger']),'links_for_target':len(st['links'])},'truth':{k:truth[k] for k in ('closed_quantity','entry_fee','exit_fees','total_fees','exit_gross','net_pnl','exit_price','exit_reason')}}
        finally: c.close()
    else:
        backup_path = None if no_backup else str(backup_database(db_path, backup_dir or ROOT/'backups'))
        c = sqlite3.connect(str(db_path), timeout=30); c.row_factory = sqlite3.Row
        try: report = apply_recovery(c, truth, evidence_ref=ref, evidence_sha256=sha); report['evidence_sha256']=sha; report['backup_path']=backup_path
        finally: c.close()
    if report_path:
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str, sort_keys=True), encoding='utf-8')
    return report


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--db', default=str(ROOT/'data/trading.db')); ap.add_argument('--evidence', default=str(DEFAULT_EVIDENCE)); ap.add_argument('--apply', action='store_true'); ap.add_argument('--no-backup', action='store_true'); ap.add_argument('--backup-dir', default=str(ROOT/'backups')); ap.add_argument('--evidence-ref', default=''); ap.add_argument('--report', default='')
    a = ap.parse_args()
    try:
        out = run(Path(a.db), Path(a.evidence), apply=a.apply, backup_dir=Path(a.backup_dir), evidence_ref=a.evidence_ref, report_path=Path(a.report) if a.report else None, no_backup=a.no_backup)
        print(json.dumps({k:v for k,v in out.items() if k not in ('after_state','evidence')}, ensure_ascii=False, default=str, sort_keys=True))
    except RecoveryRefused as e:
        print('RECOVERY_REFUSED', str(e), file=sys.stderr); return 2
    return 0


if __name__ == '__main__': raise SystemExit(main())
