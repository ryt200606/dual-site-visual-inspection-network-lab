#!/usr/bin/env python3
"""Offline AB campaign audit. Optional --capture requires the recovered A service."""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import statistics

import hq

HERE = Path(__file__).resolve().parent


def unique(fields):
    obj = dict(fields)
    assert len(fields) == len(obj), "duplicate JSON property"
    return obj


def decoded(text):
    return json.loads(text, object_pairs_hook=unique)


def ordered_events(rows, events):
    """Replay exact payloads in order, starting the chain at the first stored checkpoint."""
    ordered = []
    head = None
    for r in rows:
        prefix = r["id"] + "_"
        if r["type"] == "extra":
            suffixes = ["ab", "b", "c", "dropped"]
            positions = [r[s]["written"] for s in suffixes[:3]] + [r["ack_not_read"]["original"]]
            assert positions == list(range(positions[0], positions[0] + 4))
            head = r["head_before_loss"]
            assert head["n"] == positions[-1]
            for suffix in suffixes:
                event = events[prefix + suffix]
                assert event["site"] == "a"
                if suffix != "dropped":
                    assert event["epoch"] == r[suffix]["epoch"]
        else:
            suffixes = ["old", "new", "return"]
            if head is not None:
                assert head["n"] == r["before_head"]
                for suffix in suffixes:
                    head = hq.link(head, events[prefix + suffix])
                assert head == r["final_head"], "readback disagrees with the log chain"
            head = r["final_head"]
        ordered.extend(prefix + s for s in suffixes)
    assert list(events) == ordered, "missing, additional or reordered readback event"
    for key, event in events.items():
        body = dict(action="trace", id=key, lot="TEST-" + key)
        intent = dict(id=key, body=body, kind="test_order")
        assert event["body"] == body and event["kind"] == intent["kind"]
        assert event["intent"] == hq.fingerprint(intent) and event["risk"] == 0


def match_observer(path, rows, events, name):
    """Cross-check historical AB10 measurements against independent server log lines.

    The journal also contains a warm-up and Smoke01. Restrict by event ID
    and epoch. The agent and services use the same guest monotonic clock.
    """
    log = [decoded(line) for line in path.read_text(encoding="utf8").splitlines()]
    commits = [e for e in log if e["kind"] == "commit" and e["id"].startswith(name + "_")]
    assert [e["id"] for e in commits] == list(events), "server commits differ from client ledger"
    by_id = {e["id"]: e for e in commits}
    for e in commits:
        client = events[e["id"]]
        assert (e["server"], e["epoch"]) == (client["site"], client["epoch"])
    for r in rows:
        prefix = r["id"] + "_"
        if r["type"] == "extra":
            for suffix in ["ab", "b", "c"]:
                assert by_id[prefix + suffix]["head"] == r[suffix]["written"]
            assert by_id[prefix + "dropped"]["head"] == r["ack_not_read"]["original"]
            continue
        old, new, back = [by_id[prefix + s] for s in ["old", "new", "return"]]
        assert [e["head"] for e in (old, new, back)] == [
            r["confirmed_old"], r["confirmed_new"], r["final_head"]["n"]]
        assert old["revision"] == r["old_etcd_rev"] < new["revision"] < back["revision"]
        roles = [e for e in log if e["kind"] == "role" and e["server"] == "b"
                 and e["owner"] == "b" and e["epoch"] == r["after"]]
        moves = [e for e in log if e["kind"] == "handoff" and e["server"] == "b"
                 and e["epoch"] == r["failback_epoch"]]
        assert len(roles) == len(moves) == 1
        assert roles[0]["head"] == old["head"] and moves[0]["head"] == new["head"]
        start = r["t0_mono"]
        # Cumulative observer times were rounded to six decimal places.
        assert old["time"] < start < roles[0]["time"] <= start + r["b_ready_s"] + 1e-6
        assert start + r["last_seen_s"] - 1e-6 < new["time"] <= start + r["b_commit_s"] + 1e-6
        assert start + r["new_seen_s"] - 1e-6 < moves[0]["time"] < back["time"]


def verify(run, capture=False, trace_only=False):
    if not __debug__:
        raise RuntimeError("Assertions must be enabled.")
    assert not (capture and trace_only)
    spec = decoded((run/"protocol.json").read_text(encoding="utf8"))
    assert type(spec["rounds"]) is int and spec["rounds"] > 0
    assert spec["only"] in ("all", "extra", "lag_off", "old_live")
    assert (spec["lease_s"], spec["poll_s"], spec["timeout_s"]) == (3, .1, 20)
    assert spec["clock"] == "time.monotonic, WSL observer"
    rows = [decoded(l) for l in (run/"trials.jsonl").read_text(encoding="utf8").splitlines()]
    expected = [('extra',0)] + [(k,i) for i in range(1,spec['rounds']+1)
                               for k in ('lag_off','old_live')]
    actual = [(r["type"], r["round"]) for r in rows]
    assert actual == [x for x in expected if spec["only"] in ("all",x[0])], 'missing trials'
    assert len(set(x["id"] for x in rows)) == len(rows)
    run_name = spec["run"]
    artifact = run/"client-readback.json"
    if capture:
        status, result = hq.request('b','a','qa','/event?prefix='+run_name+'_',timeout=6)
        assert status == 200, result
        with artifact.open('x', encoding='utf8') as out:
            out.write(json.dumps(result, ensure_ascii=False,indent=2)+'\n')
    if not trace_only:
        assert artifact.is_file(), "client readback missing; --trace-only skips full verification"
        data = decoded(artifact.read_text(encoding='utf8'))
        events = {event["id"]:event for event in data["events"]}
        assert data["site"] == "a" and len(events)==len(data["events"])
    else:
        events = None
    stats = decoded((run/"summary.json").read_text(encoding="utf8"))
    assert set(stats) == {kind for kind, _ in actual}, "missing or extra summary group"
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
        assert r["before"] < r["after"] and r["after"] + 1 == r["failback_epoch"]
        assert r["confirmed_old"]==n+1 and r["confirmed_new"]==r["rejoin_head"]==n+2
        assert r["final_head"]["n"] == n+3
        assert all(r["present_on_all"][s]==[n+1,n+2,n+3] for s in "abc")
        timeline = [r[t] for t in ("isolation_complete_s","b_ready_s","last_seen_s",
                                    "b_commit_s","new_seen_s")]
        assert timeline == sorted(timeline) and 0 < min(timeline) <= max(timeline) <= spec["timeout_s"]
        assert all(math.isfinite(v) and v > 0 for v in
                   timeline + [r["t0_mono"], r["elapsed_s"], r["failback_s"]])
        assert r["new_seen_s"] + r["failback_s"] <= r["elapsed_s"] + 2e-6
        if kind == 'lag_off':
            h = r["pre_fault_heads"]
            assert h['a']==h['c']==n+1 and h['b']<n+1
            assert r["a_hq_inactive"] and r["a_hq_restarted"]
        else:
            assert r["a_isolated_http"] == 503
            assert r["old_epoch_rejected"] and r["staged_result"] == [409,{"applied":False}]
            assert r["handoff_blocked"] == [409, {"error": "A not reconciled"}]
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
            ordered_events(rows, events)
            if run_name == "AB10":
                assert spec["only"] == "all" and spec["rounds"] == 10
                match_observer(run / "observer.jsonl", rows, events, run_name)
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
    print(json.dumps(dict(run=run_name,checked=len(rows),failed=failed,trace_only=trace_only,
                          acknowledged_in_passed_trials=len(accounted),
                          client_readback=len(events) if events is not None else None)))
    return not failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run",type=Path,nargs="?",default=HERE.parent/"evidence"/"v4"/"hq"/"AB10")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--capture",action="store_true",help="Run once in mq4b on the live lab.")
    mode.add_argument("--trace-only",action="store_true",help="Check trial traces only, e.g. Smoke01.")
    args = parser.parse_args()
    raise SystemExit(0 if verify(args.run, args.capture, args.trace_only) else 1)

