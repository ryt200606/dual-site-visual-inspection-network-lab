"""Controlled split vs slo tests for a disposable WSL course lab; see paired_lab.sh."""
from concurrent.futures import ThreadPoolExecutor
import argparse
import contextlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import acceptance as lab
import verify_split as vs
import quality
from check_business_policy import phase_qdisc

PLAN = Path(__file__).with_name("paired_protocol.json")
SPEC = json.loads(PLAN.read_bytes())
save = lab.save_json


def archive(action):
    lab.remote("sudo systemctl kill -s " + action + " mvq-archive", timeout=8)


def reset():
    archive("CONT")
    phase_qdisc(False)
    lab.script("lab", "policy", "static")


def queue_status():
    return {ns: json.loads(lab.command("ip", "netns", "exec", ns, "tc", "-s", "-j",
                                      "qdisc", "show", "dev", "wg-a", timeout=3).stdout)
            for ns in ("mvq-br", "mvq-hq")}


def sampler(stop, samples):
    while not stop.is_set():
        p = vs.read_policy()
        samples.append({"at": time.time(), "policy": p, "queues": queue_status()})
        stop.wait(.19)


def metrics(trace):
    m = trace["marks"]
    rows = trace["edge"]
    found = trace["found"]
    active = [r for r in rows if m["on"] <= r["created"] < m["recovery"]]
    before = [r for r in rows if r["created"] < m["recovery"]]
    old = [r["metadata_ack"] for r in before if r["metadata_ack"] > m["recovery"]]
    payload = [max(r["metadata_ack"],r["image_ack"] or 0) for r in before]
    samples = [s for s in trace["samples"] if m["injection"] <= s["policy"]["updated_at"] < m["recovery"]]
    changes, last, seen = [], "a", set()
    for sample in samples:
        p = sample["policy"]
        path = p["business_paths"]["metadata"]
        seen.add(p["updated_at"])
        if path in ("a","b") and path != last:
            changes.append({"to":path,"since_injection_s":round(p["updated_at"]-m["injection"],5),
                            "reason":p["reason"],"business":p["business_observation"]})
            last = path
    checks = trace["integrity"]
    delays = [found[r["id"]]["at"]-r["created"] for r in active]
    ack = [r["metadata_ack"]-r["created"] for r in active]
    decision = next((c["since_injection_s"] for c in changes if c["to"]=="b"),None)
    return {"n":len(active), "ack_p95_s":round(lab.percentile(ack),6),
            "branch_p95_s":round(lab.percentile(delays),6),"to_b_s":decision,"transitions":changes,
            "false_switches":sum(c["to"]=="b" for c in changes) if trace["test"]=="pause" else None,
            "initial_old":len(old),"clear_old_s":round(max(old,default=m["recovery"])-m["recovery"],6),
            "clear_all_old_s":round(max(0,max(payload)-m["recovery"]),6),
            "post_production_drain_s":round(max(max(r["metadata_ack"],r["image_ack"] or 0) for r in rows)
                                             -max(r["created"] for r in rows),6),
            "samples":len(seen), "duration_s":round(m["recovery"]-m["on"],4),
            "keys":len(rows),"images":checks["verified"],"input_hash":trace["input_hash"],
            "icmp_max_median_ms":max(s["policy"]["paths"]["a"]["rtt_ms"] or 0 for s in samples),
            "bfd_up":all(s["policy"]["bfd"]=={"a":"up","b":"up"} for s in samples),
            "integrity":bool(checks["keys_and_digests"] and checks["verified"]==checks["expected_images"]
                             and set(found)=={r["id"] for r in rows})}


def run_phase(folder, seed, mode, name, config):
    folder.mkdir()
    count,every,interval=config["count"],config["every"],SPEC["interval_s"]
    batch=f"Pair{seed}{mode}{name}"
    if lab.edge_data("branch",batch)["total"] or lab.summary_for(batch)["total"]:
        raise RuntimeError("use a fresh disposable lab for the new run")
    lab.script("lab","policy","static")
    lab.script("lab","transport",SPEC["transport"])
    vs.select_modes(mode,SPEC["scheduler"])
    manifest=vs.input_rows("kolektorsdd-oof",seed,count,every,"recovery",interval)
    m={}
    trace={"test":name,"batch":batch,"seed":seed,"mode":mode,"input_hash":quality.digest(quality.json_bytes(manifest)),
           "marks":m,"samples":[],"fibs":{}}
    save(folder/"manifest.json",manifest)
    observer=vs.Observer(batch,True)
    stop=threading.Event()
    captures=vs.capture_inner(folder)
    camera=None
    cmd=["ip","netns","exec","mvq-camera","python3",str(ROOT/"verify_split.py"),
         "producer","--batch",batch,"--count",str(count),"--every",str(every),"--seed",str(seed),
         "--dataset","kolektorsdd-oof","--profile","recovery","--interval",str(interval)]
    logfile=folder/"producer.jsonl"
    with (lab.STATE/"branch.jsonl").open() as log, ThreadPoolExecutor(2) as pool:
        log.seek(0,2)
        work=[pool.submit(observer.run,stop),pool.submit(sampler,stop,trace["samples"])]
        try:
            with logfile.open("w") as out:
                camera=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=out,stderr=out,text=True)
            lab.wait_for(lambda: camera.poll() is not None or '"ready"' in logfile.read_text(),30,"no source")
            if camera.poll() is not None:
                raise RuntimeError(logfile.read_text()[-500:])
            lab.wait_for(lambda: observer.queries and observer.queries[-1]["code"]==0,8,"QA unreachable")
            trace["fibs"]["baseline"]=vs.fib_snapshot()
            epoch=time.monotonic()+.2
            m["producer"]=time.time()+epoch-time.monotonic()
            camera.stdin.write(f"{epoch}\n")
            camera.stdin.close()
            time.sleep(max(0,epoch+config["offset_s"]-time.monotonic()))
            m["injection"]=time.time()
            try:
                if name=="queue":
                    phase_qdisc(True)
                else:
                    archive("STOP")
                m["on"]=time.time()
                deadline=time.monotonic()+config["duration_s"]
                time.sleep(config["duration_s"]*.65)
                trace["fibs"]["fault"]=vs.fib_snapshot()
                time.sleep(max(0,deadline-time.monotonic()))
            finally:
                m["recovery"]=time.time()
                if name=="queue":
                    phase_qdisc(False)
                else:
                    archive("CONT")
                m["restored"]=time.time()
            lab.finish(camera,20)
            lab.wait_drained(batch,count,60)
            lab.wait_for(lambda:len(observer.found)==count,10,"partial branch visibility")
            trace["fibs"]["finish"]=vs.fib_snapshot()
            for f in work:
                if f.done(): f.result()
        finally:
            stop.set()
            if camera and camera.poll() is None:
                camera.terminate()
                camera.wait(5)
            lab.clean_processes(captures)
            trace["found"]=observer.found
            trace["queries"]=observer.queries
            trace["edge"]=lab.queue_rows("branch",batch)
            trace["dispatch"]=[v for v in map(json.loads,log) if batch in v.get("id","")]
            save(folder/"trace.json",trace)
        for f in work: f.result()
    trace["integrity"]=vs.check_archive(batch,trace["edge"],manifest)
    save(folder/"trace.json",trace)
    result=metrics(trace)
    save(folder/"result.json",result)
    packets=vs.packet_evidence(folder,m["on"]+config["duration_s"]*.55,m["recovery"])
    save(folder/"packets.json",packets)
    print(batch,result,flush=True)
    return result


def child(path, seed, mode):
    def expired(*_):
        raise TimeoutError("per-arm deadline")
    signal.signal(signal.SIGALRM,expired)
    signal.alarm(SPEC["timeout_s_per_arm"]-15)
    try:
        results={k:run_phase(path/k,seed,mode,k,v) for k,v in SPEC["tests"].items()}
        save(path/"result.json",results)
    finally:
        signal.alarm(0)
        reset()


def run(path):
    path.mkdir(parents=True,exist_ok=False)
    (path/"protocol.json").write_bytes(PLAN.read_bytes())
    files=["net_v3/paired_policy.py","net_v3/check_business_policy.py","quality.py","wan_policy.py",
           "network.sh","verify_split.py","industrial_workload.py","acceptance.py","net_v3/paired_lab.sh"]
    save(path/"environment.json",{"kernel":os.uname().release,"source":{f:quality.digest((ROOT/f).read_bytes()) for f in files},
          "qemu":Path("/var/cache/mvq-san/run/environment.log").read_text(),"started":time.time(),
          "deployment":"Private mount + network namespaces, disposable QEMU disk and empty edge outbox"})
    summary=[]
    for seed,modes in SPEC["orders"].items():
        for mode in modes:
            case=path/f"{seed}-{mode}"
            case.mkdir()
            rec={"seed":int(seed),"mode":mode,"started":time.time()}
            print("Starting",case,flush=True)
            try:
                subprocess.run([sys.executable,"-u",__file__,"child",str(case),seed,mode],check=True,
                               timeout=SPEC["timeout_s_per_arm"])
                rec.update(json.loads((case/"result.json").read_bytes()))
            except Exception:
                rec["failure"]=traceback.format_exc()
                print(rec["failure"],flush=True)
                reset()
            rec["finished"]=time.time()
            summary.append(rec)
            save(path/"summary.json",summary)
            if "failure" in rec:
                raise RuntimeError("retained failed run; inspect laboratory before starting a fresh campaign")


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("op",choices=["run","child"])
    p.add_argument("path",type=Path)
    p.add_argument("seed",nargs="?",type=int)
    p.add_argument("mode",nargs="?",choices=["split","slo"])
    a=p.parse_args()
    if a.op=="run":
        run(a.path.resolve())
    else:
        child(a.path.resolve(),a.seed,a.mode)
