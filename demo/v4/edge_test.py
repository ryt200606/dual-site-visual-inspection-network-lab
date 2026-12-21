"""Local, deterministic business regressions. No WAN inference from these tests."""
import argparse
import json
import os
import tempfile
from pathlib import Path

from edge import Edge, Refusal, Vault, db, digest, picture, SOURCES

NG, SECOND, GOOD, BAD = SOURCES


class OfflineModel:
    """Test double for quorum replies. Real-network tests live in edge_net.py."""
    def __init__(self, root, rd):
        self.journal, self.risks, self.epoch = {}, {}, 1
        self.muted, self.lost = False, False
        self.vaults = {s:Vault(root/f"{s}.db",s) for s in "abc"}
        self.sites = {s:Edge(root,s,rd,self) for s in "ab"}

    def peer(self, other, run, lot):
        if self.muted:
            raise Refusal("peer_offline",503)
        return self.sites[other].state(lot)

    def post(self, event, supervisor=False):
        if event["id"] in self.journal:
            row=self.journal[event["id"]]
            assert row["event"]["body"]==event["body"]
            return row
        if event.get("epoch",self.epoch)!=self.epoch:
            raise Refusal("old_epoch")
        key=event.get("risk_key")
        if event.get("expected_risk",self.risks.get(key,0))!=self.risks.get(key,0):
            raise Refusal("invalid_risk")
        if event.get("bump"):
            self.risks[key]=self.risks.get(key,0)+1
        row = dict(event={**event,"epoch":self.epoch},revision=len(self.journal)+1)
        self.journal[event["id"]]=row
        if self.lost:
            self.lost=False
            raise Refusal("commit_unknown",503)
        return row

    def get(self, ident):
        return self.journal[ident]["event"]

    def risk(self,key):
        return dict(risk=self.risks.get(key,0),epoch=self.epoch)

    def put(self,node,sha,data,kind):
        return self.vaults[node].put(sha,data,kind)

    def read(self,node,sha):
        return self.vaults[node].read(sha)


def refused(label, call):
    try:
        call()
    except Refusal as exc:
        assert exc.reason==label,(exc.reason,label)
        return exc.reason
    raise AssertionError(label)


def inspect(edge,lot,src):
    record=edge.capture(lot,src)
    edge.review(lot,"original",record["predicted_verdict"])
    return record


def check_round(root,index):
    model = OfflineModel(root,"unit"+str(index))
    a,b = (model.sites[k] for k in ("ab" if index%2==0 else "ba"))
    both="common"
    own=b.site+"-only"
    evidence=b.site+"-other"
    stale=b.site+"-stale"
    a.freeze()
    b.freeze()
    model.muted=True
    out={"direction":a.site+"->"+b.site}
    inspect(a,both,BAD)
    inspect(b,both,GOOD)
    b.sync()
    out["partition"]=b.ship(both,"shared1")
    assert not out["partition"]["allowed"] and out["partition"]["reason"]=="peer_offline"
    model.muted=False
    b.sync()
    out["lag"]=b.ship(both,"shared2")
    assert not out["lag"]["allowed"] and out["lag"]["reason"]=="peer_facts_pending"
    model.lost=True
    refused("commit_unknown",a.sync)
    a.sync()
    b.sync()
    assert model.risks[a.key(both)]==2
    out["after_sync"]=b.ship(both,"shared3")
    assert out["after_sync"]["reason"]=="peer_risk_held"
    model.muted=True
    inspect(b,own,GOOD)
    inspect(b,"no_binding",GOOD)
    inspect(b,"common2",GOOD)
    out["unknown"]=b.ship("no_binding","unknown1")
    assert out["unknown"]["reason"]=="origin_unknown"
    b.sync()
    out["fake_exclusive"]=b.ship("common2","fake1")
    assert not out["fake_exclusive"]["allowed"]
    refused("allocated_elsewhere",lambda:a.capture(own,GOOD))
    out["exclusive"]=b.ship(own,"order1")
    out["same_id"]=b.ship(own,"order1")
    out["second_id"]=b.ship(own,"order2")
    assert out["exclusive"]["allowed"] and out["same_id"]["replayed"]
    assert out["second_id"]["reason"]=="authorization_consumed"
    refused("request_scope_mismatch",lambda:b.ship("common2","order1"))
    b=Edge(root,b.site,b.run,model)
    model.sites[b.site]=b
    assert b.ship(own,"order1")["replayed"]
    assert len([row for row in b.facts() if row["kind"]=="shipped"])==1
    model.muted=False
    for lot in (evidence,stale):
        inspect(b,lot,NG)
        assert b.ship(lot,"reject"+lot)["reason"]=="local_risk_held"
        b.sample_order(lot,"sample"+lot)
        refused("different_workpiece_required",lambda:b.capture(lot,NG,"resample"))
        b.capture(lot,SECOND,"resample")
        refused("independent_review_required",lambda:b.authorize(lot,"pre"+lot))
        b.review(lot,"sample","OK")
        if lot==evidence:
            b.archive(lot,b.site,"original")
            out["one_copy"]=refused("two_verified_copies_required_original",
                                     lambda:b.authorize(lot,"no1"))
            b.archive(lot,"c","original")
            b.archive(lot,b.site,"sample")
            out["no_sample"]=refused("two_verified_copies_required_sample",
                                      lambda:b.authorize(lot,"no2"))
            jpg=picture(SECOND)
            refused("image_mismatch",lambda:model.put("c",digest(jpg),picture(GOOD),"resample"))
            refused("c_evidence_only",lambda:model.put("c",digest(jpg),jpg,"ordinary"))
            b.archive(lot,"c","sample")
            with db(model.vaults["c"].path) as c:
                c.execute("UPDATE images SET body=? WHERE sha=?",(b"corrupt",digest(jpg)))
            out["damaged"]=refused("two_verified_copies_required_sample",
                                    lambda:b.authorize(lot,"no3"))
            with db(model.vaults["c"].path) as c:
                c.execute("UPDATE images SET body=? WHERE sha=?",(jpg,digest(jpg)))
            cmd=b.authorize(lot,"ok")
            assert all(len({doc["site"] for doc in img["copies"]})==2 for img in cmd["body"]["proof"])
            b.apply(lot,"ok")
            b.apply(lot,"ok")
            b.sync()
            out["released"]=b.ship(lot,"allowed")
            assert out["released"]["allowed"]
            assert not b.ship(lot,"reject"+lot)["allowed"]
        else:
            b.authorize(lot,"old")
            model.epoch += 1
            out["stale"]=refused("stale_sample_order",lambda:b.apply(lot,"old"))
            b.capture(lot,BAD,"risk")
            out["new_risk"]=refused("new_local_risk",lambda:b.apply(lot,"old"))
            assert b.state(lot)["state"]["held"]
    transfer=b.sync()
    assert not transfer["pending"] and all(f["ack"] for f in b.facts())
    with db(b.path) as c:
        c.execute("UPDATE policy SET expires=1")
    assert not b.state(own)["exclusive_ok"]
    out["expired_policy"]=refused("missing_or_expired_assignment",b.freeze)
    rb=Edge(root,b.site,"cap"+str(index),model,capacity=1)
    out["disk_full"]=refused("local_storage_full",lambda:rb.capture(own,GOOD))
    assert rb.state(own)["head"]==0
    rb.capacity=128*10**9
    rb.capture(own,GOOD)
    rb.review(own,"original","OK")
    out["late_policy"]=refused("assignment_not_preapproved",rb.freeze)
    assert rb.ship(own,"reauth")["reason"]=="missing_or_expired_assignment"
    assert len([x for x in rb.facts() if x["kind"]=="inspection"])==1
    out["local_facts"]=len(b.facts())
    out["committed_mock_events"]=len(model.journal)
    out["permitted_shipments"]=len([row for row in b.facts() if row["kind"]=="shipped"])
    assert out["permitted_shipments"]==2
    return out


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--rounds",type=int,default=10)
    p.add_argument("--output", type=Path)
    arg=p.parse_args()
    assert arg.rounds>0
    runs=[]
    for index in range(arg.rounds):
        with tempfile.TemporaryDirectory() as d:
            runs.append(check_round(Path(d),index))
    record=dict(scope="SQLite application checks only. Mock HQ/peer, real catalog JPEGs and archived OOF predictions.",
                image_sha={src:digest(picture(src)) for src in SOURCES},rounds=runs)
    if arg.output:
        arg.output.write_text(json.dumps(record,indent=2)+"\n",encoding="utf-8")
    print(f"application cases 03,12,14,15 and edge capacity: {len(runs)} rounds passed; mock consensus only")


if __name__=="__main__":
    main()

