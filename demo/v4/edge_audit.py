"""Recompute shipped facts, journal positions, per-site links and evidence from the archived experiments.

Only --extract reads the running lab, through read-only SQLite connections.
Default mode never opens a network socket and does not require the ONNX wheel.
"""
import argparse
from archived_images import image_ref
_manifest_only=False
def source_pair(source):
    return image_ref(source,_manifest_only)

import collections
import contextlib
import json
import sqlite3
from pathlib import Path

from edge import MODELS, RUNTIME, SOURCES, digest, encode, picture, tag

HERE = Path(__file__).resolve().parent
NG,SECOND,GOOD,BAD = SOURCES


def read(name):
    return json.loads((HERE/name).read_bytes())


def require(ok,what):
    if not ok:
        raise ValueError(what)


def open_db(path):
    return contextlib.closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=3))


def collect(first,last,groups,dbroot):
    views={}
    for site in "ab":
        with open_db(dbroot/site/"hq-view.sqlite") as db:
            rows=db.execute("SELECT n,event,hash FROM records WHERE n BETWEEN ? AND ? ORDER BY n",
                            (first-1,last)).fetchall()
        require(len(rows)==last-first+2, "incomplete HQ projection "+site)
        views[site]=rows
    require(views["a"]==views["b"],"A and B projections differ")
    start,*rows=views["a"]
    result={"previous":{"n":start[0],"hash":start[2]},"records":[],"archived":[]}
    wanted=set(groups)
    for i,raw,h in rows:
        event=json.loads(raw)
        require(any("_"+name+"_" in event["id"] or event["id"]=="policy_"+name for name in wanted),
                "unexpected event in requested range")
        result["records"].append(dict(n=i,event=event,hash=h))
    for run,sites in sorted(groups.items()):
        for site in sites:
            with open_db(dbroot/site/f"vault-{tag(run)}.db") as db:
                for sha,data,kind in db.execute("SELECT sha,body,purpose FROM images ORDER BY sha"):
                    require(digest(data)==sha,"damaged archived image")
                    result["archived"].append(dict(run=run,site=site,sha=sha,size=len(data),kind=kind))
    return result


def audit_ledger(snapshot):
    prev=snapshot["previous"]
    by_id={}
    local={}
    risk=collections.Counter()
    for row in snapshot["records"]:
        e=row["event"]
        n,key=row["n"],e["id"]
        require(key not in by_id and n==prev["n"]+1,"duplicate key or gap at "+str(n))
        require(digest([prev,e])==row["hash"],"HQ hash mismatch at "+str(n))
        intent={k:e[k] for k in ("id","kind","body","risk_key","bump","expected_risk") if k in e}
        require(digest(intent)==e["intent"],"request mismatch at "+str(n))
        if "risk_key" in e:
            rk=e["risk_key"]
            require(e.get("expected_risk",risk[rk])==risk[rk],"outdated order at "+str(n))
            risk[rk]+=int(e.get("bump",False))
            require(e["risk"]==risk[rk],"wrong supplier risk at "+str(n))
        if e["kind"]=="edge_fact":
            b=e["body"]
            bucket,seq=b["id"].rsplit("_",1)
            count,link=local.get(bucket,(0,"0"*64))
            require(b["id"]==key and b["seq"]==int(seq)==count+1 and b["previous"]==link,
                    "local history mismatch at "+str(n))
            local[bucket]=(count+1,digest(b))
        by_id[key]=row
        prev=dict(n=n,hash=row["hash"])
    return by_id


def audit_facts(reported,ledger):
    for item in reported:
        row=ledger[item["id"]]
        ack=item["ack"]
        require(ack and row["n"]==ack["revision"] and row["event"]["epoch"]==ack["epoch"]
                and {k:v for k,v in item.items() if k!="ack"}==row["event"]["body"],
                "incorrect confirmation "+item["id"])


def proof(run,steps,nodes,snapshot,ledger):
    copies={(v["site"],v["sha"],v["size"],v["kind"]) for v in snapshot["archived"] if v["run"]==run}
    expect={(site,source_pair(src)[0],source_pair(src)[1],kind)
            for site in nodes for kind,src in [("original",NG),("resample",SECOND)]}
    require(copies==expect,"readback inventory differs at "+run)
    grants=[s["result"] for s in steps if s["op"]=="authorize" and "result" in s]
    require(grants,"missing release order")
    for e in grants:
        require(ledger[e["id"]]["event"]==e,"grant was not committed")
        data=e["body"]
        sample=ledger[data["sample_for"]]["event"]
        require(sample["kind"]=="sample_order" and sample["epoch"]==e["epoch"]
                and sample["risk"]==e["risk"] and sample["body"]["lot"]==data["lot"],"wrong sample order")
        images={i["mode"]:i["copies"] for i in data["proof"]}
        for mode,src in [("original",NG),("sample",SECOND)]:
            require(len(images[mode])==2 and {x["site"] for x in images[mode]}==set(nodes) and
                    all(v["sha"]==source_pair(src)[0] and v["size"]==source_pair(src)[1] for v in images[mode]),
                    "incomplete evidence at "+run)


def check_cases(cases,groups,snapshot,ledger,references):
    counts=collections.Counter()
    denials=collections.Counter()
    movements=set()
    directions=collections.Counter()
    for row in cases:
        run=row["run"]
        trace=row["timeline"]
        site=row["other_site"]
        directions[row["risk_site"]+"->"+site]+=1
        policy=ledger["policy_"+run]
        freezes=[r["result"] for r in trace if r["op"]=="freeze"]
        require(freezes==[dict(ack=policy["n"],manifest=digest(policy["event"]["body"]))]*2,"freeze "+run)
        require([x["error"] for x in trace if "error" in x]==["role_mismatch","allocated_elsewhere",
                 "different_workpiece_required","two_verified_copies_required_original",
                 "two_verified_copies_required_sample","new_local_risk"],"guard failures "+run)
        cut,heal=[i for i,r in enumerate(trace) if r["op"] in ("AB_cut","AB_restored")]
        held=[r["result"]["reason"] for r in trace[cut+1:heal] if r["op"]=="ship"]
        require(held==["peer_unreachable","valid_exclusive","valid_exclusive","authorization_consumed",
                       "origin_unknown"],"disconnected decisions "+run)
        proof(run,trace,groups[run],snapshot,ledger)
        decisions=[]
        for step in trace:
            if step["op"]=="capture" and "result" in step:
                p=step["result"]
                ref=references[p["source_id"]]
                require(p["inference"]=="onnx" and all(p[k]==ref[k] for k in
                       ("model_version","source_sha256","predicted_verdict")),"inference "+run)
                counts["successful_inference"]+=1
            if step["op"]!="ship":
                continue
            v=step["result"]
            counts["requests"]+=1
            if v["replayed"]:
                require(v["allowed"] and v["movement"] in movements,"retry "+run)
                counts["replayed"]+=1
                continue
            decisions.append(v)
            if v["allowed"]:
                require(v["reason"] in ("valid_exclusive","online_verified") and v["movement"] not in movements,
                        "bad movement "+run)
                movements.add(v["movement"])
                counts["new_movements"]+=1
            else:
                denials[v["reason"]]+=1
                counts["denied"]+=1
        facts=trace[-1]["result"]
        require(len(facts)==27 and [r["detail"] for r in facts if r["kind"] in ("shipped","blocked")]==decisions,
                "dispatch mismatch "+run)
        require(sum(r["kind"]=="release_receipt" for r in facts)==1,"duplicate release "+run)
        require(len([r for r in trace if r["op"]=="apply" and "result" in r])==2,"retry missing")
        audit_facts(facts,ledger)
        other=[ledger[f"edge_{run}_{row['risk_site']}_{i}"]["event"] for i in (1,2)]
        require(all(t["bump"] and t["risk_key"]==run+"_common" for t in other),"risk reporting "+run)
        require([v["reason"] for v in decisions if v["lot"]=="common"]==
                ["peer_unreachable","peer_facts_pending","peer_risk_held"],"shared risk "+run)
    require(directions=={"a->b":10,"b->a":10} and counts=={"requests":200,"replayed":20,
            "new_movements":40,"denied":140,"successful_inference":180},"unexpected trial counts")
    return counts,denials,directions


def audit():
    if not __debug__:
        raise SystemExit("run without -O")
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--extract",type=Path,help="New file for a checked, read-only lab snapshot")
    cli.add_argument("--root",type=Path,default=RUNTIME)
    cli.add_argument("--snapshot",type=Path,default=HERE/"edge_snapshot.json")
    cli.add_argument("--summary",type=Path)
    global _manifest_only
    cli.add_argument("--manifest-only",action="store_true",help="Check identities and sizes against the pinned source manifest only")
    args=cli.parse_args()
    if args.extract and args.manifest_only: cli.error("Extraction requires source files")
    _manifest_only=args.manifest_only
    units=read("edge_unit_results.json")
    cases=read("edge_campaign_results.json")["rounds"]+read("edge_extended_results.json")["rounds"]
    episodes=read("edge_faults_results.json")["episodes"]
    groups={r["run"]:r["other_site"]+"c" for r in cases}
    for episode in episodes:
        for run in episode["runs"]:
            groups[run["run"]]="ab" if episode["fault"]=="c" else ""
    require(len(groups)==50 and len(cases)==20,"missing or duplicate batch")
    first=cases[0]["timeline"][1]["result"]["ack"]
    last=episodes[-1]["after"]["c"]["n"]
    snapshot=collect(first,last,groups,args.root) if args.extract else json.loads(args.snapshot.read_bytes())
    ledger=audit_ledger(snapshot)
    require(len(ledger)==last-first+1==1040 and len(snapshot["archived"])==120,"incorrect totals")
    references={r["source_id"]:r for r in json.loads((MODELS/"oof.json").read_bytes())["items"]}
    require([references[k]["outcome"] for k in SOURCES]==["TP","TN","TN","TP"],"sample labels")
    for k in SOURCES:
        require(units["image_sha"][k]==source_pair(k)[0]==references[k]["source_sha256"],"source mismatch")
    require(len(units["rounds"])==10,"local trials")
    for r in units["rounds"]:
        require(r["permitted_shipments"]==2 and r["disk_full"]=="local_storage_full"
                and r["damaged"]=="two_verified_copies_required_sample" and r["new_risk"]=="new_local_risk"
                and r["stale"]=="stale_sample_order" and r["same_id"]["replayed"]
                and r["late_policy"]=="assignment_not_preapproved"
                and r["expired_policy"]=="missing_or_expired_assignment","unit checks")
    late=read("edge_precheck_results.json")
    require(len(late)==10,"late enrollment trials")
    retries=0
    for check in late:
        attempts=[s for s in check["steps"] if s["op"]=="freeze"]
        require({s["at"] for s in attempts if s.get("code")==409 and
                s.get("error")=="assignment_not_preapproved"}==set("ab"),"late grant not blocked")
        require(all(s.get("code") in (409,503) for s in attempts),"unexpected enrollment response")
        retries+=sum(s.get("code")==503 for s in attempts)
        decision=check["steps"][-1]["result"]
        require(not decision["allowed"] and decision["reason"]=="missing_or_expired_assignment",
                "unapproved departure")
    counts,denials,directions=check_cases(cases,groups,snapshot,ledger,references)
    faults={}
    for episode in episodes:
        fault=episode["fault"]
        before,cut,after=[episode[k] for k in ("before","cut","after")]
        require(after["a"]==after["b"]==after["c"] and len(episode["runs"])==10,"recovery "+fault)
        require(after["a"]["n"]-before["a"]["n"]==(110 if fault=="c" else 90),"log delta "+fault)
        for head in (before,cut,after):
            for v in head.values():
                require(snapshot["records"][v["n"]-first]["hash"]==v["hash"],"projection hash")
        recoveries=0
        for row in episode["runs"]:
            steps=row["steps"]
            if fault=="c":
                require(cut["c"]==before["c"] and cut["a"]==cut["b"]==after["a"],"C isolation")
                proof(row["run"],steps,"ab",snapshot,ledger)
                require([v["result"]["reason"] for v in steps if v["op"]=="ship"]==["online_verified"],
                        "fallback not authorized")
            else:
                require(before==cut and [v["result"]["reason"] for v in steps if v["op"]=="ship"]==
                    ["local_facts_pending","valid_exclusive","local_risk_held"],"local guards "+fault)
                sync=[v for v in steps if v["op"]=="sync"]
                require(sync[0].get("code")==503 and sync[-1]["result"]["pending"]==0,"sync recovery")
                recoveries+=sum(s.get("code")==503 for s in sync[1:])
                facts=steps[-1]["result"]
                require(len(facts)==9 and len({r["id"] for r in facts})==9,"facts after heal")
                audit_facts(facts,ledger)
        faults[fault]=dict(injections=1,batches=10,before=before["a"]["n"],after=after["a"]["n"],
                           post_heal_503=recoveries)
    summary=dict(local_trials=10,late_permit_trials=len(late),late_permit_503=retries,risk_trials=dict(directions=directions,decisions=counts,denied_by=denials),
                 separate_faults=faults,range=[first,last],records=len(ledger),verified_site_blobs=len(snapshot["archived"]),
                 digest=snapshot["records"][-1]["hash"])
    if args.extract:
        with args.extract.open("x",encoding="utf8") as output:
            output.write(encode(snapshot)+"\n")
    if args.summary:
        args.summary.write_text(json.dumps(summary,indent=2)+"\n",encoding="utf8")
    print(json.dumps(summary,indent=2))


if __name__=="__main__":
    audit()
