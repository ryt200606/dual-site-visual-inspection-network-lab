"""Local reproductions of races, post-dispatch risk, proof and image quota errors.

Use python -B demo/v4/edge_regression.py after preparing the course JPEGs.
Temporary SQLite files, archived model output and an in-process mock HQ only.
No sockets, WSL services or archived experimental results are touched.
"""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import edge_net
from edge_test import BAD, GOOD, NG, SECOND, OfflineModel, inspect, refused


LOT = "common"


def pair(folder, run, sender):
    m = OfflineModel(folder, run)
    a = m.sites[sender]
    b = m.sites[a.peer]
    assert a.freeze() == b.freeze()
    for e in (a,b):
        inspect(e,LOT,GOOD)
        e.sync()
    return m,a,b


def check_race(folder, sender, when):
    m,a,b = pair(folder, "Race"+when, sender)
    # Read the real /peer projection without a network or a listening socket.
    def peer(site,run,lot):
        request = SimpleNamespace(path=f"/peer?run={run}&lot={lot}",command="GET",
                                  server=SimpleNamespace(live=False))
        with patch.object(edge_net,"instance",return_value=m.sites[site]):
            snap = edge_net.Handler.vault(request,site)
        assert snap["state"]=={"held":False,"hazard":0}
        if when=="BeforeRiskRead":
            a.capture(LOT,BAD,"risk")
            a.sync()
        return snap

    orig_risk = m.risk
    def read(key):
        prior = orig_risk(key)
        if when=="BeforeCommit":
            a.capture(LOT,BAD,"risk")
            a.sync()
        return prior

    m.peer,m.risk = peer,read
    result=b.ship(LOT,"once")
    reason="risk_snapshot_changed" if when=="BeforeRiskRead" else "invalid_risk"
    assert result["reason"]==reason and not result["allowed"]
    assert orig_risk(a.key(LOT))["risk"]==1
    assert not any(key.startswith("ship_") for key in m.journal)


def check_late_alert(folder,sender):
    m,a,b = pair(folder,"AfterShip",sender)
    old=a.ship(LOT,"once")
    assert old["allowed"]
    a.sync()
    a.capture(LOT,BAD,"risk")
    a.review(LOT,"original","NG")
    assert b.ship(LOT,"first")["reason"]=="peer_facts_pending"
    a.sync()
    b.sync()
    assert b.ship(LOT,"second")["reason"]=="peer_risk_held"
    assert a.state(LOT)["state"]["dispatch"]==old and a.state(LOT)["state"]["held"]
    assert a.ship(LOT,"once")["replayed"]
    refused("dispatch_closed",lambda:a.sample_order(LOT,"again"))
    assert len([v for v in a.facts() if v["kind"]=="shipped"])==1


def check_quota(folder,sender):
    m,a,b = pair(folder,"Quota",sender)
    exclusive=a.site+"-only"
    inspect(a,exclusive,GOOD)
    a.capacity=1
    for lot in (exclusive,LOT):
        refused("risk_image_unavailable",lambda:a.capture(lot,BAD,"risk"))
        refused("risk_image_unavailable",lambda:a.review(lot,"original","OK"))
        assert a.state(lot)["state"]["held"]
    assert a.ship(exclusive,"depart")["reason"]=="local_risk_held"
    a.sync()
    assert b.ship(LOT,"depart")["reason"]=="peer_risk_held"
    assert m.risk(a.key(LOT))["risk"]==1
    a.capacity=128*10**9
    a.capture(exclusive,BAD,"risk")
    a.review(exclusive,"original","NG")
    assert a.state(exclusive)["state"]["held"]


def check_order(folder,sender):
    m,a,b = pair(folder,"CheckOrder",sender)
    a.capture(LOT,NG,"risk")
    a.review(LOT,"original","NG")
    a.sample_order(LOT,"sample")
    a.capture(LOT,SECOND,"resample")
    a.review(LOT,"sample","OK")
    for node in (a.site,"c"):
        for mode in ("original","sample"):
            a.archive(LOT,node,mode)
    grant=a.authorize(LOT,"clear")
    copies=grant["body"]["proof"][0]["copies"]
    variants=[
        ("invalid_release_scope",lambda x:x.update(kind="edge_consent")),
        ("invalid_release_scope",lambda x:x.update(risk_key="other")),
        ("invalid_release_proof",lambda x:x["body"].update(proof=[])),
        ("invalid_release_proof",lambda x:x["body"]["proof"][0].update(copies=[copies[0]]*2)),
        ("invalid_release_proof",lambda x:x["body"]["proof"][1]["copies"][0].update(sha="0"*64)),
    ]
    for error,change in variants:
        invalid=deepcopy(grant)
        change(invalid)
        with patch.object(m,"get",side_effect=lambda k:invalid if k==grant["id"] else m.journal[k]["event"]):
            refused(error,lambda:a.apply(LOT,"clear"))
        assert a.state(LOT)["state"]["held"]
        assert not any(f["kind"]=="release_receipt" for f in a.facts())
    a.apply(LOT,"clear")
    a.sync()
    # A legitimately cleared shared lot may have a nonzero cumulative risk.
    assert m.risk(a.key(LOT))["risk"]==2
    assert b.ship(LOT,"permitted")["allowed"]


def main():
    if not __debug__:
        raise SystemExit("Use Python without -O or PYTHONOPTIMIZE")
    for sender in "ab":
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            for when in ("BeforeRiskRead","BeforeCommit"):
                check_race(root,sender,when)
            check_late_alert(root,sender)
            check_quota(root,sender)
            check_order(root,sender)
        print(sender.upper(), "local checks passed: risk ordering, late alarm, JPEG quota, grant proofs")


if __name__=="__main__":
    main()
