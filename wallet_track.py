#!/usr/bin/env python3
"""Shadow-track wallets' new trades (record only, no orders)."""
import json, time
from pathlib import Path
import httpx
WALLETS={"DolphinBaller":"0xf60aac5de7b026ab4a06670f7f182b9f05d780f4","capitalalley569":"0xac73d16c424724405f483f406d9075a4cbbc7f25","goofytoad7185":"0x508787dd6b0070a26fccc06fd58fbad492c11c10","fekefee":"0x6acc53b652be5105fe12e90abe825b24bcfe6a11","goofyseal8299":"0xbe5334f738b8df35ae2885fbbd552fe2bafbc1db","fountaim":"0x4b72b21f7e9999d568d9b93f0be110257d9938d5","0x71e04ffee":"0x71e04ffee15e8f1b023ba211d9e8720c5d72b2f5","bouncyotter3565":"0xe46c0743f750c11a6c95e9472ffdbea825232080","tuesdaycoffee":"0xfa3b313affbcbd34120f4a2f63bf2897e9ea59ce","Ronaldinfung":"0x5091f69b787e121e036d865cd1c4d55ad61e215c","0x45f15151":"0x45f15151ab1e522481361a59e2dba91671fe904d","Amiree":"0x8d173f2e562a49791c1c2d06ebcc7813a5257ee3"}
OUT=Path(__file__).parent/"track"; OUT.mkdir(exist_ok=True)
LOG=OUT/"trades.jsonl"; STATE=OUT/"state.json"; BASE=OUT/"baselined.json"
c=httpx.Client(proxy="socks5://127.0.0.1:1080",timeout=20,trust_env=False)
seen=set(json.loads(STATE.read_text())) if STATE.exists() else set()
# Wallets already tracked before this file existed are baselined; a newly
# added wallet seeds its history into `seen` on first poll without recording,
# so old fills never pollute the shadow log as if they were new.
baselined=set(json.loads(BASE.read_text())) if BASE.exists() else set(WALLETS)
while True:
    try:
        for name,w in WALLETS.items():
            first=name not in baselined
            r=c.get("https://data-api.polymarket.com/v2/activity",
                    params={"user":w,"limit":100,"type":"TRADE"}); r.raise_for_status()
            rows=r.json().get("data",[])
            for x in rows:
                k=f"{x['transaction_hash']}:{x['token_id']}:{x['side']}:{x['size']}"
                if k in seen: continue
                seen.add(k)
                if not first:
                    rec={"wallet":name,"ts":x["timestamp"],"slug":x.get("slug"),
                         "title":x.get("title"),"outcome":x.get("outcome"),
                         "side":x["side"],"price":x["price"],"size":x["size"],
                         "usdc":x.get("usdc_size")}
                    with LOG.open("a") as f: f.write(json.dumps(rec,ensure_ascii=False)+"\n")
            baselined.add(name)
        BASE.write_text(json.dumps(sorted(baselined)))
        STATE.write_text(json.dumps(sorted(seen)[-5000:]))
    except Exception as e:
        print("err",e,flush=True)
    time.sleep(300)
