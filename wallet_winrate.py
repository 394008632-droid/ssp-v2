import json, collections, subprocess, concurrent.futures
rows=[json.loads(l) for l in open('/home/hatch/workspace/ssp/track/trades.jsonl')]
slugs=sorted(set(r['slug'] for r in rows if r['slug']))
def fetch(slug):
    out=subprocess.run(['curl','-s','--socks5-hostname','127.0.0.1:1080','--max-time','20',f'https://gamma-api.polymarket.com/markets?slug={slug}&closed=true'],capture_output=True,text=True)
    try:
        d=json.loads(out.stdout)
        if d: return slug,d[0]
    except Exception: pass
    return slug,None
markets={}
with concurrent.futures.ThreadPoolExecutor(10) as ex:
    for slug,m in ex.map(fetch,slugs): markets[slug]=m
print('slugs',len(slugs),'found',sum(1 for v in markets.values() if v))
pos=collections.defaultdict(lambda:{'size':0,'cost':0,'buys':0})
for r in rows:
    p=pos[(r['wallet'],r['slug'],r['outcome'])]
    if r['side']=='BUY': p['size']+=r['size']; p['cost']+=r['usdc']; p['buys']+=1
    else: p['size']-=r['size']; p['cost']-=r['usdc']
agg=collections.defaultdict(lambda:{'settled':0,'wins':0,'pnl':0,'cost':0,'open':0,'unresolved':0})
for (w,slug,outcome),p in pos.items():
    a=agg[w]; m=markets.get(slug)
    if not m or not m.get('closed'):
        a['open']+=1; continue
    try:
        outcomes=json.loads(m['outcomes']); prices=[float(x) for x in json.loads(m['outcomePrices'])]
    except Exception:
        a['unresolved']+=1; continue
    if outcome not in outcomes:
        a['unresolved']+=1; continue
    win=prices[outcomes.index(outcome)]>0.5
    a['settled']+=1; a['wins']+=win; a['cost']+=p['cost']
    a['pnl']+= (p['size'] if win else 0)-p['cost']
for w in sorted(agg):
    a=agg[w]
    wr=f"{a['wins']/a['settled']*100:.1f}%" if a['settled'] else '-'
    roi=f"{a['pnl']/a['cost']*100:+.1f}%" if a['cost'] else '-'
    print(f"{w}: settled {a['settled']} W{a['wins']}-L{a['settled']-a['wins']} winrate {wr} pnl ${a['pnl']:+.2f} cost ${a['cost']:.2f} ROI {roi} open {a['open']} unresolved {a['unresolved']}")
json.dump({w:dict(a) for w,a in agg.items()},open('/tmp/winrate.json','w'))
