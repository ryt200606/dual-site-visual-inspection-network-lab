"""Run registered trials on the real WSL experiment, one isolated block at a time."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from statistics import median

HERE = Path(__file__).resolve().parent
DEMO = HERE.parent
sys.path.insert(0, str(DEMO))
import analyze_split
import verify_split as experiment

PROTOCOL = HERE / "protocol.json"
SPEC = json.loads(PROTOCOL.read_text(encoding="utf-8"))
RUNS = DEMO / "evidence" / "v3" / "campaigns"


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path, data):
    temporary = path.with_suffix(".partial")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def planned_arms(seed):
    primary = next(arm for arm in SPEC["arms"] if arm["id"] == SPEC["primary"])
    if seed not in SPEC["ablation_seeds"]:
        return [primary]
    alternatives = [arm for arm in SPEC["arms"] if arm != primary]
    order = [primary, *alternatives]
    return order if seed == SPEC["ablation_seeds"][0] else list(reversed(order))


def fingerprint():
    files = ["industrial_workload.py", "verify_split.py", "quality.py", "wan_policy.py", "network.sh", "trials_v3/protocol.json", "trials_v3/campaign.py"]
    return {f: hashlib.sha256((DEMO / f).read_bytes()).hexdigest() for f in files}


def measure(case, trace):
    values = analyze_split.measure(case, trace)
    window = next(w for w in case["windows"] if w["phase"] == "backup")
    start, end = window["fib_at"], window["end"]
    values["old_pending_at_primary_return"] = sum(r["created"] <= start and r["metadata_ack"] >= end for r in trace["edge"])
    values["all_images_verified"] = trace["integrity"]["keys_and_digests"]
    return values


def run_one(folder, batch, arm, seed):
    folder.mkdir(parents=True, exist_ok=False)
    started = time.time()
    result = {"batch": batch, "seed": seed, "arm": arm["id"], "started": started, "pass": False}
    save(folder / "trial.json", result)
    try:
        experiment.lab.script("lab", "transport", arm["transport"])
        case = experiment.run_case(folder, batch.split("-")[0], batch, arm["routing"], arm["scheduler"],
                                   "factorial", seed, "kolektorsdd-oof")
        save(folder / "result.json", case)
        result.update(input_hash=case["input_hash"], records=case["records"], hashes=case["hashes"])
        result["metrics"] = measure(case, read(folder/"trace.json"))
        result["pass"] = bool(case["pass"] and result["metrics"]["all_images_verified"])
    except Exception as exc:
        result["error"] = str(exc)
        result["details"] = str(getattr(exc, "stderr", ""))[-1200:]
    finally:
        result["ended"] = time.time()
        save(folder / "trial.json", result)
    return result


def coverage(run, first, last):
    file = run / "host" / "power-samples.jsonl"
    if not file.exists():
        return {"valid":False, "reason":"host sampling absent"}
    rows = []
    for l in file.read_text(encoding="utf-8").splitlines():
        try: rows.append(json.loads(l))
        except ValueError: continue
    left = [i for i, s in enumerate(rows) if s["at"] <= first]
    right = [i for i, s in enumerate(rows) if s["at"] >= last]
    if not left or not right:
        return {"valid":False,"reason":"uncovered time window"}
    window = rows[left[-1]:right[0]+1]
    gap = max((b["at"]-a["at"] for a,b in zip(window,window[1:])), default=0)
    return {"valid": all(r.get("valid") for r in window) and gap<=3,"samples":len(window),"max_gap_s":gap}


def summarize(run):
    groups = {"design": SPEC["design_seeds"], "holdout": SPEC["holdout_seeds"]}
    result = {"run_id":run.name, "protocol_sha256":hashlib.sha256(PROTOCOL.read_bytes()).hexdigest(),"groups":{}}
    for cohort, seeds in groups.items():
        accepted, blocks = [], []
        for seed in seeds:
            attempts = []
            for block in sorted((run/str(seed)).glob("block-*")):
                trials = [read(p) for p in sorted(block.glob("*/trial.json"))]
                if not trials: continue
                env = coverage(run,min(t["started"] for t in trials),max(t.get("ended",t["started"]) for t in trials))
                complete = {t["arm"] for t in trials} == {a["id"] for a in planned_arms(seed)}
                valid = complete and len({t.get("input_hash") for t in trials})==1 and all("metrics" in t and t["metrics"]["all_images_verified"] for t in trials) and env["valid"]
                attempts.append({"folder":block.relative_to(run).as_posix(),"power":env,"eligible":valid,"trials":trials})
            chosen = next((b for b in attempts if b["eligible"]),None)
            if chosen: accepted.extend(chosen["trials"])
            blocks.append({"seed":seed,"chosen":chosen["folder"] if chosen else None,"attempts":attempts})
        arms = {}
        for arm in SPEC["arms"]:
            ts = [t for t in accepted if t["arm"]==arm["id"]]
            if ts:
                arms[arm["id"]] = {"seeds":[t["seed"] for t in ts],"median":{k:median(t["metrics"][k] for t in ts) for k in ts[0]["metrics"] if type(ts[0]["metrics"][k]) in (float,int)}}
        primary = [t for t in accepted if t["arm"]==SPEC["primary"]]
        result["groups"][cohort] = {"blocks":blocks,"arms":arms,"all_blocks":len(primary)==len(seeds),
            "targets_met":len(primary)==len(seeds) and all(t["pass"] and t["metrics"]["branch_p95_s"]<=2 for t in primary) and median(t["metrics"]["old_clear_s"] for t in primary)<=25}
    save(run/"summary.json",result)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=["run","summary","child"])
    parser.add_argument("run_id")
    parser.add_argument("--seed",type=int,choices=SPEC["design_seeds"]+SPEC["holdout_seeds"])
    parser.add_argument("--arm",choices=[a["id"] for a in SPEC["arms"]])
    parser.add_argument("--block",type=int)
    args=parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9]{1,18}",args.run_id): parser.error("use a short alphanumeric run ID")
    run=RUNS/args.run_id
    if args.command=="summary":
        print({k:v["all_blocks"] for k,v in summarize(run)["groups"].items()}); return
    if not hasattr(os,"geteuid") or os.geteuid()!=0: parser.error("run inside the root WSL course lab")
    run.mkdir(parents=True,exist_ok=True)
    if args.command=="child":
        arm=next(a for a in SPEC["arms"] if a["id"]==args.arm)
        folder=run/str(args.seed)/f"block-{args.block:02}"/args.arm
        res=run_one(folder,f"{args.run_id}-{args.seed}-{args.block}-{args.arm}",arm,args.seed)
        print(json.dumps(res,ensure_ascii=False),flush=True)
        raise SystemExit(0 if res["pass"] else 1)
    import fcntl
    lock=(experiment.lab.STATE/"campaign-v3.lock").open("a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    hashes=fingerprint()
    if (run/"environment.json").exists():
        if read(run/"environment.json")["source"] != hashes: raise RuntimeError("code changed; start a new run")
    else:
        kernel=subprocess.check_output(["uname","-a"],text=True).strip()
        packages=subprocess.check_output(["dpkg-query","-W","frr","wireguard-tools","qemu-system-x86","nftables","iproute2"],text=True)
        save(run/"environment.json",{"source":hashes,"kernel":kernel,"packages":packages,"dataset":experiment.dataset_fingerprint("kolektorsdd-oof"),"ingress":experiment.ingress_environment()})
    all_seeds=SPEC["design_seeds"]+SPEC["holdout_seeds"]
    for seed in all_seeds:
        if args.seed is not None and args.seed!=seed: continue
        summaries=summarize(run)["groups"]
        if any(b["attempts"] and {t["arm"] for t in b["attempts"][-1]["trials"] if "ended" in t} == {a["id"] for a in planned_arms(seed)} for g in summaries.values() for b in g["blocks"] if b["seed"]==seed): continue
        parent=run/str(seed)
        block=max((int(d.name.split('-')[-1]) for d in parent.glob("block-*")),default=0)+1
        for arm in planned_arms(seed):
            cmd=[sys.executable,str(Path(__file__).resolve()),"child",args.run_id,"--seed",str(seed),"--arm",arm["id"],"--block",str(block)]
            try:
                child=subprocess.run(cmd,timeout=SPEC["timeout_case_s"])
                if child.returncode:
                    print(f"Retained negative trial: {seed} {arm['id']}", flush=True)
                    for link in "ab": experiment.lab.network("wan", link, "up")
            except subprocess.TimeoutExpired:
                for path in "ab": experiment.lab.network("wan",path,"up")
                raise
        time.sleep(1.2)
        summarize(run)
    summarize(run)


if __name__=="__main__":
    main()

