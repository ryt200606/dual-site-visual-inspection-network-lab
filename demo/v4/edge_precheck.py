"""Test that a late first request cannot give either plant an offline permit."""
import argparse
import json
import time
from pathlib import Path

from edge import SOURCES, encode, tag
from edge_campaign import station


def verify(prefix,n,out):
    tag(prefix+str(n))
    samples=[]
    assert not out.exists()
    with station("a") as a, station("b") as b:
        for i in range(n):
            site,caller,peer=("a",a,b) if i%2==0 else ("b",b,a)
            run=prefix+str(i+1)
            lot=site+"-only"
            row=dict(run=run,site=site,steps=[])
            def invoke(proc,op,**kw):
                proc.stdin.write(encode([run,op,kw,None])+"\n")
                proc.stdin.flush()
                reply=json.loads(proc.stdout.readline())
                row["steps"].append(dict(at=site if proc is caller else ("b" if site=="a" else "a"),
                                        op=op,args=kw,**reply))
                return reply
            shot=invoke(caller,"capture",lot=lot,source=SOURCES[2])["result"]
            assert shot["predicted_verdict"]=="OK" and shot["inference"]=="onnx"
            invoke(caller,"review",lot=lot,mode="original",verdict="OK")
            for app in (caller,peer):
                for _ in range(8):
                    verdict=invoke(app,"freeze")
                    if app is caller or verdict!=dict(code=503,error="peer_unreachable"):
                        break
                    time.sleep(.7)
                assert verdict==dict(code=409,error="assignment_not_preapproved"),(run,site,app is caller,verdict)
            rejected=invoke(caller,"ship",lot=lot,ref="late")["result"]
            assert not rejected["allowed"] and rejected["reason"]=="missing_or_expired_assignment"
            samples.append(row)
    out.write_text(json.dumps(samples,indent=1)+"\n")
    print("late policy enrollment rejected at both sites in",len(samples),"runs")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix",required=True)
    parser.add_argument("--rounds",type=int,default=10)
    parser.add_argument("--out",type=Path,required=True)
    args=parser.parse_args()
    verify(args.prefix,args.rounds,args.out)
