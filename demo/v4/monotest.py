"""Measure from fault injection to independent observation of a fresh ACK on one monotonic clock."""
import sys,time,json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import acceptance as a

def probe(tag, out, t):
    # This batch does not exist until after the injection (SAN: after DM detects failure).
    assert not a.queue_rows('branch',tag)
    started=time.monotonic()
    p=a.producer('B',tag,1,.25,0,out/(tag+'.jsonl'))
    try:
        ack=a.wait_for(lambda:next((r['id'] for r in a.queue_rows('branch',tag)
                      if r['metadata_ack'] is not None), None),24,'missing ACK',.025)
        obs=time.monotonic()
        a.finish(p,15)
    finally:
        if p.poll() is None: p.terminate()
    return {'id':ack,'t_start':t,'t_probe':started,'t_obs':obs,'seconds':round(obs-t,6)}

def one(tag,out,link):
    san=link in ['a','b']
    control=a.storage if san else a.network
    args=['path',link] if san else ['wan','a']
    batch=tag+'flow'
    assert not a.queue_rows('branch',batch)
    p=a.producer('B',batch,88 if san else 33,.25,5 if san else 0,out/(batch+'.jsonl'))
    try:
        a.wait_for(lambda:any(r['metadata_ack'] is not None for r in a.queue_rows('branch',batch)),15,'no warm ack')
        t=time.monotonic()
        control(*args,'down')
        if san:
            snap=a.wait_for(lambda:a.san_degraded(link),24,'no degradation')
            stats=probe(tag,out,t)
            stats['multipath']=snap
        else:
            stats=probe(tag,out,t)
            a.wait_for(lambda:a.active('b'),10,'no switch')
            stats['wan']=a.status()
        if san:
            a.finish(p,38)
            counts=a.wait_drained(batch,88,35)
            stats['counts']={k:counts[k] for k in ('complete','hash_ok','images')}
    finally:
        control(*args,'up')
    a.wait_for(a.san_ready if san else lambda:a.active('a'),35,'no recovery')
    if not san:
        a.finish(p,28)
        a.wait_drained(batch,33,30)
    stats['pass']=stats['seconds']<=(20 if san else 5) and (not san or stats['counts']==dict(complete=88,hash_ok=17,images=17))
    a.save_json(out/(tag+'.json'),stats)
    print(tag,stats['seconds'],stats['pass'],flush=True)
    return stats['seconds'],stats['pass']

if __name__=='__main__':
    batch=sys.argv[1]
    assert batch.isalnum()
    out=Path(__file__).resolve().parents[1]/'evidence/v4/modules'/batch
    out.mkdir()
    items=[str(i+1) for i in range(10)]+['a','b']
    rows={k:one(batch+k,out,k) for k in items}
    a.save_json(out/'summary.json',rows)
    assert all(p for t,p in rows.values())

