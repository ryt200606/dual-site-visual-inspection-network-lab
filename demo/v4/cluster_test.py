#!/usr/bin/env python3
"""Read-only observer and fault injector for an isolated mq4 lab.

Run from v4 as WSL root with the lab services up in --test-hooks mode.
The worker processes only know their own site's credentials and URLs.
Result files are append-only per run. Timeout and failure rows are retained.
"""
from pathlib import Path
import collections
import json
import subprocess
import os
import sys
import argparse
import select
import traceback
import time
import statistics
import hq

NOW = time.monotonic
POLL = .10
DEADLINE = 20
HERE = Path(__file__).resolve().parent


def worker(site):
    kv = hq.KV(site)
    for line in sys.stdin:
        try:
            op, *args = json.loads(line)
            if op == 'local':
                result = kv.local(args[0])
            elif op == 'drop':
                headers = {"Authorization": "Bearer " + json.loads(
                    (hq.ROOT/site/'hq-roles.json').read_text())["supervisor"],
                    "Content-Type": "application/json"}
                c = hq.http.client.HTTPSConnection(hq.IP[site], 8446, timeout=2,
                                                   context=hq.tls(site))
                c.request("POST", "/event", hq.dump(args[0]).encode(), headers=headers)
                c.close()  # Intentionally never read the ACK.
                result = "response_not_read"
            else:
                target, role, path, doc = args
                result = hq.request(site, target, role, path, doc, timeout=1.85)
        except Exception as e:
            result = {"worker_error": repr(e)}
        print(hq.dump(result), flush=True)


def shell(*argv):
    return subprocess.run(argv, text=True, capture_output=True, check=True, timeout=8).stdout


def net(cmd, link):
    shell('bash', 'net.sh', cmd, link)


def stop_a():
    shell('systemctl', 'stop', 'mq4hqa')
    assert shell('systemctl', 'show', '-p', 'ActiveState', '--value', 'mq4hqa').strip() == 'inactive'


def start_a():
    shell('systemd-run', '--quiet', '--collect', '--unit=mq4hqa',
          '--working-directory=' + str(HERE), '/usr/sbin/ip', 'netns', 'exec', 'mq4a',
          '/usr/bin/python3', '-B', 'hq.py', 'serve', 'a', '--test-hooks')


class Monitor:
    def __init__(self):
        self.workers = {s: subprocess.Popen(
            ["ip", "netns", "exec", "mq4"+s, sys.executable, "-Bu", __file__, "--worker", s],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for s in 'abc'}

    def close(self):
        for child in self.workers.values():
            child.stdin.close()
            child.wait(5)

    def rpc(self, site, op, *args):
        child = self.workers[site]
        child.stdin.write(hq.dump([op, *args])+'\n')
        child.stdin.flush()
        if not select.select([child.stdout], [], [], 5)[0]:
            raise TimeoutError("site probe "+site)
        result = json.loads(child.stdout.readline())
        if isinstance(result, dict) and "worker_error" in result:
            raise ValueError(result)
        return result

    def http(self, site, path, doc=None, role=None, source=None):
        return self.rpc(source or site, "http", site,
                        role or ("qa" if doc is None else "supervisor"), path, doc)

    def wait(self, site, name=None, online=0, timeout=DEADLINE):
        end = NOW() + timeout
        owner = name or site
        while NOW() < end:
            code, data = self.http(site, "/status")
            # A replacement process may see a lease for its site's previous
            # instance. Only /status.ready verifies the server's own nonce.
            if (code == 200 and data["site"] == site and data["owner"] == owner
                    and data["ready"] is (site == owner) and data["online_s"] >= online):
                return data
            time.sleep(POLL)
        raise TimeoutError(f"{site} owner={name or site}: {code} {data}")

    def same_head(self):
        end = NOW()+DEADLINE
        while NOW() < end:
            try:
                heads = {s:self.rpc(s,'local','head') for s in 'abc'}
                if heads['a'] == heads['b'] == heads['c']:
                    return heads['a']
            except ValueError:
                pass
            time.sleep(POLL)
        raise TimeoutError("inconsistent heads")

    def failback(self, row, interrupted=False):
        a = self.wait('a','b',1.10)
        b = self.wait('b')
        assert a["digest"] == b["digest"] and a["head"] == b["head"]
        doc = dict(head=b["head"], digest=b["digest"], epoch=b["epoch"],
                   approve=True, risk_reconciled=True, evidence_checked=True)
        denied = self.http("b","/handoff",dict(doc,approve=False),"admin")
        row["review_missing_http"] = denied[0]
        assert denied[0] == 409, denied
        if interrupted:
            # Break the independent readiness probe, not the consensus majority.
            net('cut','ab')
            try:
                response = self.http("b","/handoff",doc,"admin")
                row['handoff_blocked'] = response
                assert response == [409, {"error": "A not reconciled"}], response
            finally:
                net('heal','all')
            b2 = self.wait('b')
            assert b2["epoch"] == b["epoch"]
            self.wait('a','b',1.10)
        mark = NOW()
        result = self.http("b", "/handoff", doc, "admin")
        assert result[0] == 200, result
        a = self.wait('a')
        row.update(failback_s=round(NOW()-mark,6), failback_epoch=a["epoch"])
        assert a['epoch'] == b['epoch']+1
        return a

    def stabilize(self):
        net("heal","all")
        end = NOW()+DEADLINE
        while NOW()<end:
            code, data = self.http("a", "/status")
            if code == 200 and data.get("owner") in ('a','b'):
                if data['owner']=='b':
                    self.failback({})
                self.wait("b","a")
                return self.wait("a")
            time.sleep(POLL)
        raise TimeoutError("cannot recover A")

    @staticmethod
    def order(ident, epoch):
        return {"id":ident,"kind":"test_order","epoch":epoch,
                "body":{"id":ident,"action":"trace","lot":"TEST-"+ident}}

    def verify_same(self, site, doc, source=None):
        res = self.http(site,"/event?id="+doc["id"],source=source)
        assert res[0] == 200 and res[1]["event"]["body"] == doc["body"], res
        return res[1]["revision"]

    def run_trial(self, row):
        """Two independent fault types. Each starts on A and finishes on A."""
        run = row['id']
        off = row["type"] == "lag_off"
        a = self.stabilize()
        doc = self.order(run+"_old",a["epoch"])
        row.update(before=a["epoch"],before_head=a["head"])
        if off:
            net('cut','b')
            # When B was the raft leader A+C must elect before committing.
            a = self.wait('a')
            doc["epoch"] = a["epoch"]
            row['before'] = a["epoch"]
        put = self.http('a','/event',doc)
        assert put[0] == 201, put
        row['confirmed_old'] = put[1]["revision"]
        row['old_etcd_rev'] = put[1]['etcd_revision']
        end = NOW()+3
        while NOW() < end:
            if self.rpc('c','local','id/'+doc["id"]) == row['confirmed_old']:
                break
            time.sleep(.03)
        else:
            raise TimeoutError("C missing confirmed event")
        if off:
            row['pre_fault_heads'] = {s:hq.sequence(self.rpc(s,'local','head')) for s in 'abc'}
            assert row["pre_fault_heads"]["b"] < row["confirmed_old"]
            assert self.rpc('b','local','id/'+doc["id"]) is None
        else:
            staged = self.order(run+"_stale",a["epoch"])
            probe = self.http("a","/test/stage",staged,"admin")
            assert probe[0] == 200, probe
            row["staged"] = probe[1]["staged"]
        row['t0_mono'] = start = NOW()
        net("cut","a")
        if off:
            stop_a()
            row['a_hq_inactive'] = True
            net('heal','bc')
        row['isolation_complete_s'] = round(NOW()-start,6)
        b = self.wait("b")
        row["b_ready_s"] = round(NOW()-start,6)
        row["after"] = b["epoch"]
        assert b["epoch"] > a["epoch"] and b["head"] == row["confirmed_old"]
        assert self.verify_same("b",doc) == row["confirmed_old"]
        row['last_seen_s'] = round(NOW()-start,6)
        fresh = self.order(run+"_new",b["epoch"])
        saved = self.http("b","/event",fresh)
        assert saved[0] == 201, saved
        row["confirmed_new"] = saved[1]["revision"]
        row["b_commit_s"] = round(NOW()-start,6)
        assert self.verify_same("b",fresh) == row["confirmed_new"]
        row["new_seen_s"] = round(NOW()-start,6)
        assert row["new_seen_s"] <= DEADLINE
        replay = self.http("b","/event",fresh)
        assert replay[0] == 200 and replay[1]["revision"] == row["confirmed_new"]
        row["replay"] = replay[0]
        assert self.http("b","/event",dict(fresh,body={'modified':1}))[0] == 409
        if off:
            start_a()
            row["a_hq_restarted"] = True
        else:
            rejected = self.http("a","/event",staged)
            row["a_isolated_http"] = rejected[0]
            assert rejected[0] == 503, rejected
        net("heal","all")
        self.wait("a","b")
        if not off:
            replay = self.http("a","/test/resume",{},"admin")
            assert replay == [409, {"applied": False}], replay
            row["staged_result"] = replay
            assert self.http("b","/event?id="+staged['id'])[0] == 404
            assert self.http("a","/event",staged)[0] == 503
            assert self.http("b","/event",staged)[0] == 409
            row['old_epoch_rejected'] = True
        row['rejoin_head'] = self.same_head()['n']
        final = self.failback(row,interrupted=not off)
        assert self.http('b','/event',self.order(run+"_b_old",b["epoch"]))[0] == 503
        self.verify_same("a",doc,source="b")
        self.verify_same("a",fresh,source="b")
        last = self.order(run+"_return",final["epoch"])
        assert self.http('a','/event',last)[0] == 201
        self.verify_same('a',last,source="b")
        head = self.same_head()
        row['final_head'] = head
        assert head["n"] == row["before_head"] + 3
        row['present_on_all'] = {s:[self.rpc(s,'local','id/'+d["id"])
                                    for d in (doc,fresh,last)] for s in 'abc'}
        assert all(ixs == list(range(head["n"]-2,head["n"]+1)) for ixs in row["present_on_all"].values())

    def extra(self, row):
        run = row['id']
        st = self.stabilize()
        for key in ['ab','b','c']:
            net('cut',key)
            try:
                pre = self.wait('a')
                doc = self.order(run+'_'+key, pre['epoch'])
                saved = self.http('a', '/event', doc)
                assert saved[0] == 201, saved
                self.verify_same('a',doc)
                missing = 'b' if key in ('b','ab') else 'c'
                remaining = 'c' if missing=='b' else 'b'
                row[key] = {'epoch':pre['epoch'],'written':saved[1]['revision']}
                if key == 'ab':
                    denied = self.http('b','/event', self.order(run+'_forbidden',pre['epoch']))
                    row[key]['no_takeover'] = denied[0]
                    assert denied[0] == 503
                if key != 'ab':
                    time.sleep(.15)
                    assert self.rpc(remaining,'local','id/'+doc['id']) == saved[1]['revision']
            finally:
                net('heal','all')
            self.wait('b','a')
            self.same_head()
        st = self.wait('a')
        doc = self.order(run+'_dropped',st['epoch'])
        self.rpc('a','drop',doc)
        time.sleep(.25)
        before = self.verify_same('a',doc)
        retried = self.http('a','/event',doc)
        assert retried[0] == 200 and retried[1]['revision'] == before, retried
        row['ack_not_read'] = {'original':before, 'retry':retried[1]['revision']}
        row['qa_write'] = self.http('a','/event',doc,'qa')[0]
        assert row['qa_write'] == 403
        row['head_before_loss'] = self.same_head()
        net('cut','all')
        try:
            results = {s:self.http(s,"/event",self.order(run+'_deny'+s,st['epoch'])) for s in 'ab'}
            row['minority'] = results
            assert all(x[0]==503 for x in results.values()), results
        finally:
            net('heal','all')
        self.stabilize()
        assert self.same_head()==row['head_before_loss']
        for s in 'ab':
            assert self.http('a','/event?id='+run+'_deny'+s)[0] == 404
        row['denied_not_applied'] = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--worker")
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--output", type=Path, required=False)
    ap.add_argument("--run", default=time.strftime('R%Y%m%d%H%M%S'))
    ap.add_argument("--only", choices=['lag_off','old_live','extra','all'], default='all')
    args = ap.parse_args()
    if args.worker:
        return worker(args.worker)
    if not __debug__:
        raise RuntimeError("Do not disable test assertions")
    assert args.rounds >= 1
    assert hq.valid(args.run)
    out = args.output or (HERE.parent / "evidence" / "v4" / "hq" / args.run)
    out.mkdir(parents=True, exist_ok=False)
    spec = dict(run=args.run,only=args.only,rounds=args.rounds,poll_s=POLL,
                timeout_s=DEADLINE,lease_s=hq.LEASE,
                clock="time.monotonic, WSL observer",
                definitions={"lag_off":"B lag + A site partition + A HQ process stopped",
                             "old_live":"A still running, both WAN paths cut, old transaction resumed",
                             "extra":"A-B isolation, B isolation, C isolation, ACK loss, minority"})
    (out/"protocol.json").write_text(hq.dump(spec))
    env = Monitor()
    plan = [('extra',0)]+[(kind,i) for i in range(1,args.rounds+1)
                          for kind in ('lag_off','old_live')]
    rows = []
    try:
        for kind, i in plan:
            if args.only not in ("all",kind):
                continue
            row = dict(id=f"{args.run}_{kind}_{i}",type=kind,round=i,ok=False)
            t = NOW()
            try:
                if kind == 'extra':
                    env.extra(row)
                else:
                    env.run_trial(row)
                row["ok"] = True
            except Exception:
                row['failure'] = traceback.format_exc()
                print(row['failure'],flush=True)
                if row.get("a_hq_inactive") and not row.get("a_hq_restarted"):
                    start_a()
            finally:
                net('heal','all')
                row['elapsed_s'] = round(NOW()-t,6)
                rows.append(row)
                with (out/"trials.jsonl").open("a") as fh:
                    print(hq.dump(row),file=fh)
                print(row["id"],row["ok"],row.get('new_seen_s'),row['elapsed_s'],flush=True)
            if args.rounds==1 and not row["ok"]:
                break
    finally:
        net("heal","all")
        env.close()
    summary = {}
    for group in sorted(set(x['type'] for x in rows)):
        allrows = [r for r in rows if r['type']==group]
        good = [r for r in allrows if r['ok']]
        summary[group] = {'n':len(allrows),'ok':len(good)}
        for field in ('b_ready_s','last_seen_s','b_commit_s','new_seen_s','failback_s'):
            times = [r[field] for r in good if field in r]
            if times:
                summary[group][field] = {"median":round(statistics.median(times),6),
                                         "max":max(times),"min":min(times)}
    (out/"summary.json").write_text(json.dumps(summary,indent=2)+"\n")
    print(hq.dump(summary))
    if not all(r['ok'] for r in rows):
        raise SystemExit(1)


if __name__ == '__main__':
    main()

