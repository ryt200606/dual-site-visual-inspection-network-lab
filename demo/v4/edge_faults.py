"""Batched, independent teaching transactions within one topology fault at a time."""
import argparse
import concurrent.futures as futures
import json
from pathlib import Path
import subprocess
import time

from edge import encode, tag, SOURCES
from edge_campaign import station, HERE

NG, SECOND, GOOD, BAD = SOURCES


def net(*args):
    return subprocess.check_output(["bash",str(HERE/"net.sh"),*args],timeout=8,text=True)


def head(site):
    return json.loads(net("ctl",site,"get","/mqv4/head","--consistency=s","--print-value-only"))


def transaction(task,rd,s,history):
    with station(s) as client:
        def call(op,expect=None,**args):
            t=time.monotonic()
            client.stdin.write(encode([rd,op,args,None])+"\n")
            client.stdin.flush()
            resp=json.loads(client.stdout.readline())
            history.append(dict(op=op,site=s,args=args,ms=round(1000*(time.monotonic()-t),3),**resp))
            if expect:
                assert resp.get("error") in expect,(rd,op,resp)
                return
            assert "result" in resp,(rd,op,resp)
            return resp["result"]

        def inspect(lot,src,v,mode="original"):
            data=call("capture",lot=lot,source=src,mode=mode)
            assert data["inference"]=="onnx" and data["predicted_verdict"]==v
            call("review",lot=lot,mode="sample" if mode=="resample" else "original",verdict=v)

        if task=="freeze":
            call("freeze")
        elif task=="proof":
            lot=s+"-other"
            inspect(lot,NG,"NG")
            call("sample_order",lot=lot,ref="resample")
            inspect(lot,SECOND,"OK","resample")
            for mode in ["original","sample"]:
                for node in "ab":
                    call("archive",lot=lot,mode=mode,target=node)
            grant=call("authorize",lot=lot,ref="release")
            assert all({v["site"] for v in p["copies"]}=={"a","b"} for p in grant["body"]["proof"])
            call("apply",lot=lot,ref="release")
            call("sync")
            assert call("ship",lot=lot,ref="move")["allowed"]
            call("sync")
        elif task=="disconnected":
            lot=s+"-only"
            inspect("common",GOOD,"OK")
            assert call("ship",lot="common",ref="shared")["reason"]=="local_facts_pending"
            inspect(lot,GOOD,"OK")
            assert call("ship",lot=lot,ref="one")["reason"]=="valid_exclusive"
            inspect(s+"-other",NG,"NG")
            assert call("ship",lot=s+"-other",ref="held")["reason"]=="local_risk_held"
            call("sync",expect=("commit_unknown","hq_unreachable"))
            state=call("state",lot=s+"-other")
            assert state["pending"]==9 and state["state"]["held"]
        elif task=="recover":
            assert 0<=call("sync")["sent"]<=9
            facts=call("facts")
            assert len(facts)==9 and all(row["ack"] for row in facts)
        else:
            raise ValueError(task)


def retry_after_restore(previous,out):
    """Resume only pending operations by original IDs. Preserve every 503."""
    assert not out.exists()
    data=json.loads(previous.read_text())
    item=data["episodes"][-1]
    assert not item["success"] and item["fault"] in ("b","all") and item["cut"]==item["before"]
    item["retried"]=[]
    for row in item["runs"]:
        if row["steps"][-1]["op"]=="facts":
            continue
        step=row["steps"][-1]
        assert step["op"]=="sync" and step.get("code")==503
        before=len(row["steps"])
        transaction("recover",row["run"],row["site"],row["steps"])
        item["retried"].append(dict(run=row["run"],from_step=before))
    now={s:head(s) for s in "abc"}
    assert now["a"]==now["b"]==now["c"]
    assert now["c"]["n"]==item["before"]["c"]["n"]+data["batch"]*9
    item.update(after=now,success=True)
    out.write_text(json.dumps(data,indent=1)+"\n")
    print("resumed",len(item["retried"]),"batches. History now at",now["a"]["n"])


def main(prefix,out,n,faults):
    tag(prefix+"all"+str(n))
    assert not out.exists()
    records=[]
    for fault in faults:
        entries=[{"run":prefix+fault+str(i+1),"site":"b" if fault=="b" or i%2 else "a",
                   "steps":[]} for i in range(n)]
        episode=dict(fault=fault,runs=entries,success=False)
        records.append(episode)
        def jobs(stage):
            with futures.ThreadPoolExecutor(max_workers=5) as pool:
                jobs=[pool.submit(transaction,stage,r["run"],r["site"],r["steps"]) for r in entries]
                for job in jobs:
                    job.result(timeout=70)
            print(fault,stage,"done",flush=True)

        def save():
            out.write_text(json.dumps(dict(batch=n,episodes=records),indent=1)+"\n")

        try:
            jobs("freeze")
            time.sleep(.5)
            episode["before"]={s:head(s) for s in "abc"}
            try:
                net("cut",fault)
                time.sleep(3.8)
                jobs("proof" if fault=="c" else "disconnected")
                episode["cut"]={s:head(s) for s in "abc"}
                if fault=="c":
                    assert episode["cut"]["c"]==episode["before"]["c"]
                    assert episode["cut"]["a"]["n"]>episode["cut"]["c"]["n"]
                else:
                    assert episode["before"]==episode["cut"]
            finally:
                net("heal","all")
            if fault!="c":
                time.sleep(6)
                jobs("recover")
            for _ in range(24):
                now={s:head(s) for s in "abc"}
                if now["a"]==now["b"]==now["c"]:
                    break
                time.sleep(.5)
            episode["after"]=now
            assert now["a"]==now["b"]==now["c"]
            assert now["c"]["n"]>episode["before"]["c"]["n"]
            episode.update(success=True)
            print(fault,"agreed",now["a"]["n"],flush=True)
        finally:
            save()


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--prefix")
    p.add_argument("--resume",type=Path)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--faults",nargs="+",choices=["c","b","all"],default=["c","b","all"])
    p.add_argument("--batch",type=int,default=10)
    args=p.parse_args()
    if args.resume:
        retry_after_restore(args.resume,args.out)
    else:
        main(args.prefix,args.out,args.batch,args.faults)
