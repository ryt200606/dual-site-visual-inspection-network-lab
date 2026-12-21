#!/usr/bin/env python3
"""Sample active underlay loss and current overlay routes without exposing credentials."""
import subprocess,json,time,sys
from pathlib import Path
def run(s,cmd):
    return subprocess.check_output(['ip','netns','exec','mq4'+s]+cmd.split(),timeout=2,text=True)
end=time.monotonic()+int(sys.argv[1])
last={}
with Path(sys.argv[2]).open('x') as f:
    while time.monotonic()<end:
        row={}
        for s in 'abc':
            q=run(s,'tc qdisc show').splitlines()
            row[s]={'blocked':[x.split(' dev ')[1].split()[0] for x in q if 'loss 100%' in x],
                    'routes':run(s,'ip -o route show').strip().splitlines()}
        if row!=last:
            print(json.dumps(dict(monotonic=time.monotonic(),wall=time.time(),sites=row)),file=f,flush=True)
            last=row
        time.sleep(.21)
