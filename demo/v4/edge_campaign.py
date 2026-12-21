"""Run isolated mTLS edge trials. Requires a healthy approved lab with no other runs."""
import argparse
import contextlib
import json
import subprocess
import sys
import time
from pathlib import Path

from edge import Refusal, SOURCES, encode, tag
from edge_net import local

NG, SECOND, GOOD, BAD = SOURCES
HERE = Path(__file__).resolve().parent


def fault(op):
    subprocess.run(["bash",str(HERE/"net.sh"),op,"ab"],check=True,timeout=8)


def actor(site):
    for line in sys.stdin:
        args=json.loads(line)
        try:
            data=local(site,*args)
            msg={"result":data}
        except Refusal as e:
            msg={"error":e.reason,"code":e.status}
        print(encode(msg),flush=True)


@contextlib.contextmanager
def station(site):
    proc=subprocess.Popen(["ip","netns","exec","mq4"+site,sys.executable,"-B",str(Path(__file__).resolve()),
                            "--actor",site],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
    try:
        yield proc
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)
        proc.stdout.close()


def one(actors,i,rd):
    start=time.monotonic()
    history=[]
    record={"run":rd,"success":False,"timeline":history}
    origin,target=("a","b") if i%2==0 else ("b","a")
    record.update(risk_site=origin,other_site=target)

    def call(site,op,expected=None,role=None,**args):
        proc=actors[site]
        t0=time.monotonic()
        proc.stdin.write(encode([rd,op,args,role])+"\n")
        proc.stdin.flush()
        resp=json.loads(proc.stdout.readline())
        history.append(dict(ms=round((time.monotonic()-start)*1000,3),
                            elapsed_ms=round((time.monotonic()-t0)*1000,3),site=site,op=op,
                            request=args, **resp))
        if expected:
            assert resp.get("error")==expected,(op,resp)
            return
        assert "result" in resp,(op,resp)
        return resp["result"]

    def inspect(site,lot,source,verdict,mode="original"):
        row=call(site,"capture",lot=lot,source=source,mode=mode)
        assert row["predicted_verdict"]==verdict and row["inference"]=="onnx",row
        call(site,"review",lot=lot,mode="sample" if mode=="resample" else "original",verdict=verdict)

    def mark(stage):
        history.append(dict(op=stage,ms=round((time.monotonic()-start)*1000,3)))

    try:
        mark("precheck")
        init=call(origin,"freeze")
        assert init==call(target,"freeze")
        call(target,"sample_order",role="viewer",expected="role_mismatch",lot="common",ref="forbidden")
        inspect(target,"common",GOOD,"OK")
        call(target,"sync")
        assert call(target,"state",lot="common")["pending"]==0
        try:
            fault("cut")
            mark("AB_cut")
            inspect(origin,"common",BAD,"NG")
            deny=call(target,"ship",lot="common",ref="shared1")
            assert not deny["allowed"] and deny["reason"]=="peer_unreachable",deny
            independent=target+"-only"
            inspect(target,independent,GOOD,"OK")
            call(origin,"capture",lot=independent,source=GOOD,expected="allocated_elsewhere")
            ok=call(target,"ship",lot=independent,ref="first")
            assert ok["allowed"] and ok["reason"]=="valid_exclusive"
            assert call(target,"ship",lot=independent,ref="first")["replayed"]
            assert call(target,"ship",lot=independent,ref="second")["reason"]=="authorization_consumed"
            inspect(target,"no_binding",GOOD,"OK")
            assert call(target,"ship",lot="no_binding",ref="unknown")["reason"]=="origin_unknown"
        finally:
            fault("heal")
            mark("AB_restored")
        call(target,"sync")
        assert call(target,"ship",lot="common",ref="shared2")["reason"]=="peer_facts_pending"
        call(origin,"sync")
        call(target,"sync")
        assert call(target,"ship",lot="common",ref="shared3")["reason"]=="peer_risk_held"
        lot=target+"-other"
        inspect(target,lot,NG,"NG")
        assert not call(target,"ship",lot=lot,ref="locked")["allowed"]
        order=call(target,"sample_order",lot=lot,ref="extra")
        assert order["kind"]=="sample_order"
        call(target,"capture",lot=lot,source=NG,mode="resample",expected="different_workpiece_required")
        inspect(target,lot,SECOND,"OK",mode="resample")
        call(target,"archive",lot=lot,target=target,mode="original")
        call(target,"authorize",lot=lot,ref="no1",expected="two_verified_copies_required_original")
        call(target,"archive",lot=lot,target="c",mode="original")
        call(target,"archive",lot=lot,target=target,mode="sample")
        call(target,"authorize",lot=lot,ref="no2",expected="two_verified_copies_required_sample")
        call(target,"archive",lot=lot,target="c",mode="sample")
        grant=call(target,"authorize",lot=lot,ref="released")
        assert grant["kind"]=="release_order"
        assert all({x["site"] for x in pair["copies"]}=={target,"c"} for pair in grant["body"]["proof"])
        call(target,"apply",lot=lot,ref="released")
        call(target,"apply",lot=lot,ref="released")
        call(target,"sync")
        assert call(target,"ship",lot=lot,ref="approved")["allowed"]
        assert call(target,"ship",lot=lot,ref="duplicate")["reason"]=="authorization_consumed"
        call(target,"sync")
        pending=target+"-stale"
        inspect(target,pending,NG,"NG")
        call(target,"sample_order",lot=pending,ref="again")
        inspect(target,pending,SECOND,"OK",mode="resample")
        call(target,"authorize",lot=pending,ref="old")
        call(target,"capture",lot=pending,mode="risk",source=BAD)
        call(target,"apply",lot=pending,ref="old",expected="new_local_risk")
        call(target,"sync")
        facts=call(target,"facts")
        shipments=[e["detail"] for e in facts if e["kind"]=="shipped"]
        assert len(shipments)==len({r["movement"] for r in shipments})==2
        assert all(f["ack"] for f in facts)
        assert len([e for e in facts if e["kind"]=="release_receipt"])==1
        record.update(success=True,acknowledged=len(facts),movements=len(shipments),
                      elapsed_s=round(time.monotonic()-start,3))
    except Exception as e:
        record["error"]=repr(e)
    return record


def run(prefix,n,output):
    tag(prefix+str(n))
    assert not output.exists()
    results=[]
    with station("a") as a, station("b") as b:
        for i in range(n):
            current=one({"a":a,"b":b},i,prefix+str(i+1))
            results.append(current)
            data=dict(injection="Only A-B WAN was cut, both A-C and B-C links retained",
                 acquisition="mTLS operators in mq4a / mq4b; ONNX CPU; KSDD fixed TP/TN cases; vault readback",
                 rounds=results,planned=n,passed=sum(r["success"] for r in results))
            output.write_text(json.dumps(data,ensure_ascii=False,indent=1)+"\n",encoding="utf8")
            print(current["run"],current["success"],current.get("error"),current.get("elapsed_s"),flush=True)
            if not current["success"]:
                raise SystemExit(1)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--actor",choices=["a","b"])
    p.add_argument("--prefix")
    p.add_argument("--rounds",type=int,default=10)
    p.add_argument("--out",type=Path)
    args=p.parse_args()
    if args.actor:
        actor(args.actor)
    else:
        assert args.rounds>0 and args.prefix and args.out
        run(args.prefix,args.rounds,args.out)

