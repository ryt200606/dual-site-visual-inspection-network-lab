#!/usr/bin/env python3
"""Offline AB campaign audit. Optional --capture requires the recovered A service."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import statistics

HERE = Path(__file__).resolve().parent


def verify(run, capture=False):
    if not __debug__:
        raise RuntimeError("Assertions must be enabled.")
    spec = json.loads((run/"protocol.json").read_text(encoding="utf8"))
    rows = [json.loads(l) for l in (run/"trials.jsonl").read_text(encoding="utf8").splitlines()]
    expected = [('extra',0)] + [(k,i) for i in range(1,spec['rounds']+1)
                               for k in ('lag_off','old_live')]
    actual = [(r["type"], r["round"]) for r in rows]
    assert actual == [x for x in expected if spec["only"] in ("all",x[0])], 'missing trials'
    assert len(set(x["id"] for x in rows)) == len(rows)
    run_name = spec["run"]
    artifact = run/"client-readback.json"
    if capture:
        import hq
        status, result = hq.request('b','a','qa','/event?prefix='+run_name+'_',timeout=6)
        assert status == 200, result
        with artifact.open('x', encoding='utf8') as out:
            out.write(json.dumps(result, ensure_ascii=False,indent=2)+'\n')
    if artifact.exists():
        data = json.loads(artifact.read_text(encoding='utf8'))
        events = {event["id"]:event for event in data["events"]}
        assert data["site"] == "a" and len(events)==len(data["events"])
    else:
        events = None
    stats = json.loads((run/"summary.json").read_text(encoding="utf8"))
    successes = defaultdict(list)
    accounted = set()
    failed = []
    for r in rows:
        name, kind = r["id"], r["type"]
        assert name == f"{run_name}_{kind}_{r['round']}"
        if not r["ok"]:
            assert 'failure' in r
            failed.append(name)
            continue
        if kind == 'extra':
            assert r["denied_not_applied"] and r["qa_write"]==403
            assert r["ab"]["no_takeover"] == 503
            assert r["ack_not_read"]["original"]==r["ack_not_read"]["retry"]
            assert all(r["minority"][s][0]==503 for s in 'ab')
            for suffix in ("ab","b","c","dropped"):
                accounted.add(name+"_"+suffix)
            if events is not None:
                for suffix in ("denya","denyb","forbidden"):
                    assert name+"_"+suffix not in events
            successes[kind].append(r)
            continue
        n = r["before_head"]
        assert r['review_missing_http']==409 and r["replay"]==200
        assert r["before"] < r["after"] < r["failback_epoch"]
        assert r["confirmed_old"]==n+1 and r["confirmed_new"]==r["rejoin_head"]==n+2
        assert r["final_head"]["n"] == n+3
        assert all(r["present_on_all"][s]==[n+1,n+2,n+3] for s in "abc")
        timeline = [r[t] for t in ("isolation_complete_s","b_ready_s","last_seen_s",
                                    "b_commit_s","new_seen_s")]
        assert timeline == sorted(timeline) and 0 < min(timeline) <= max(timeline) <= spec["timeout_s"]
        if kind == 'lag_off':
            h = r["pre_fault_heads"]
            assert h['a']==h['c']==n+1 and h['b']<n+1
            assert r["a_hq_inactive"] and r["a_hq_restarted"]
        else:
            assert r["a_isolated_http"] == 503
            assert r["old_epoch_rejected"] and r["staged_result"] == [409,{"applied":False}]
            assert r["handoff_blocked"][0] != 200
            if events is not None:
                assert r["staged"] not in events and name+"_b_old" not in events
        for suffix,site,epoch in [('old','a','before'),('new','b','after'),
                                   ('return','a','failback_epoch')]:
            order = name+"_"+suffix
            accounted.add(order)
            if events is not None:
                event = events[order]
                assert event["site"] == site and event["epoch"] == r[epoch]
                assert event['body']==dict(action='trace',id=order,lot='TEST-'+order)
        successes[kind].append(r)
    if events is not None:
        assert accounted <= events.keys()
        if not failed:
            assert accounted==events.keys()
    for kind, report in stats.items():
        group = successes[kind]
        assert report["ok"]==len(group)
        assert report["n"]==sum(1 for r in rows if r['type']==kind)
        if kind=='extra' or not group:
            continue
        for key in ("b_ready_s","last_seen_s","b_commit_s","new_seen_s","failback_s"):
            seq = [r[key] for r in group]
            assert report[key] == {"median":round(statistics.median(seq),6),
                                   "max":max(seq),"min":min(seq)}
    print(json.dumps(dict(run=run_name,checked=len(rows),failed=failed,
                          acknowledged_in_passed_trials=len(accounted),
                          client_readback=len(events) if events is not None else None)))
    return not failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run",type=Path,nargs="?",default=HERE.parent/"evidence"/"v4"/"hq"/"AB10")
    parser.add_argument("--capture",action="store_true",help="Run once in mq4b on the live lab.")
    args = parser.parse_args()
    raise SystemExit(0 if verify(args.run, args.capture) else 1)

