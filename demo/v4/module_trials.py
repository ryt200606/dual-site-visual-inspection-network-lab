"""Isolated original workloads, monotonic observation of wall-clock drift."""
import sys,time,threading,json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import acceptance as a
mode,batch,where=sys.argv[1:]
out=Path(where)
clock=[]
def sample():
    while True:
        clock.append((time.monotonic(),time.time()))
        time.sleep(.04)
threading.Thread(target=sample,daemon=True).start()
cap=a.capture(out) if mode=='wan' else []
try:
    t=time.monotonic()
    stats={'wan':a.test_wan,'san':a.test_san}[mode](batch,out)
    stats['elapsed']=time.monotonic()-t
    offsets=[w-m for m,w in list(clock)]
    stats['clock_range_ms']=round((max(offsets)-min(offsets))*1000,4)
    stats['timestamp_consistent']=stats['clock_range_ms']<30
    a.save_json(out/(mode+'-result.json'),stats)
    print(stats)
    assert stats['pass'] and stats['timestamp_consistent']
finally:
    a.clean_processes(cap)
