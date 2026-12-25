# -*- coding: utf-8 -*-
import zipfile,os,json
ROOT=r'E:\新建文件夹\okx_quant_trading'; L=os.path.join(ROOT,'logs'); trace='evt-my1qqc0n-00017'
print('=== ZIP lines for first post-event order trace ===')
with zipfile.ZipFile(os.path.join(L,'trading_2026-12-24.log.zip')) as z:
 for n in z.namelist():
  with z.open(n) as f:
   for raw in f:
    s=raw.decode('utf-8','replace').rstrip('\n')
    if trace in s and any(k in s for k in ('RiskGate','FUNNEL','Order executed','Order filled:','Order added','margin observation','r251','ERROR','WARNING','PASS','TradeCost')):
     print(s[:900])
print('=== allocations around recovery/first order ===')
p=os.path.join(ROOT,'data','allocation_decisions.jsonl')
for l in open(p,encoding='utf-8'):
 if '2026-12-24T23:5' in l and ('evt-my1qqc0n-00017' in l or 'ema_trend' in l): print(l.strip()[:900])
print('=== risk_state file content ===')
st=json.load(open(os.path.join(ROOT,'data','risk_status.json'),encoding='utf-8')); print({k:st.get(k) for k in ('current_equity','effective_peak','is_paused','pause_reason','last_update')})
