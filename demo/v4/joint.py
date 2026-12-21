"""Run inside mq4b with v4/transit.sh connected. No retry changes the event ID."""
import json,sys,subprocess,time,math,os
from pathlib import Path
import hq
mono=time.monotonic
def shell(*cmd):
    return subprocess.run(cmd,check=True,timeout=12,capture_output=True,text=True).stdout.strip()
def paths():
    return [shell('ip','netns','exec',ns,'ip','route','get',addr).splitlines()[0]
            for ns,addr in [('mvq-br','10.10.50.21'),('mvq-hq','10.20.20.21')]]
def wait(dev):
    end=mono()+18
    while mono()<end:
        p=paths()
        if all('dev wg-'+dev+' ' in r for r in p):
            return p
        time.sleep(.10)
    raise RuntimeError(p)
def wan(up):
    shell('bash','network.sh','wan','a',up)

def push(name):
    event=dict(id=name,kind='edge_fact',body=dict(test='synthetic-link-probe',sample=name))
    start=mono()
    codes=[]
    while mono()<start+14:
        status,data=hq.request('b','a','edge','/event',event,timeout=1.2)
        codes.append(status)
        if status in (200,201):
            assert data['site']=='a' and data['event']['id']==name
            ack=mono()
            break
        time.sleep(.05)
    else: raise RuntimeError(codes)
    while mono()<start+18:
        status,current=hq.request('b','a','qa','/event?id='+name,timeout=1.2)
        if status==200:
            seen=mono()
            assert data['event']==current['event']
            return dict(id=name,rev=data['revision'],epoch=data['epoch'],codes=codes,t_start=start,
                        t_ack=ack,t_seen=seen,dt=round(seen-start,6))
        time.sleep(.05)
    raise TimeoutError(name)

def run(label,n):
    assert label.isalnum() and n>0
    out=Path('evidence/v4/joint')/label
    out.mkdir(parents=True)
    stats=[]
    for k in range(1,n+1):
        key=f'{label}_{k}_'
        r=dict(round=k,before=wait('a'),warm=push(key+'warm'))
        try:
            t=r['inject']=mono()
            wan('down')
            first=r['first']=push(key+'first')
            r['recovery_s']=round(first['t_ack']-t,6)
            r['backup']=wait('b')
            r['ready']=mono()
            rows=r['samples']=[push(key+str(i)) for i in range(30)]
            r['after']=paths()
            assert all('dev wg-b ' in path for path in r['after'])
            r['p95_s']=sorted(row['dt'] for row in rows)[math.ceil(len(rows)*.95)-1]
            print(k,r['recovery_s'],r['p95_s'],flush=True)
        finally:
            wan('up')
        r['restored']=wait('a')
        (out/f'{k:02}.json').write_text(json.dumps(r,indent=1))
        stats.append({j:r[j] for j in ('round','recovery_s','p95_s')})
    (out/'summary.json').write_text(json.dumps(stats,indent=1))
if __name__=='__main__':
    os.chdir(Path(__file__).resolve().parents[1])
    run(sys.argv[1],int(sys.argv[2]))

