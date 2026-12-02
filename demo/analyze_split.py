"""Recompute the historical diagnosis and paired effects from individual record and routing traces."""
import argparse
import itertools
import json
import math
from pathlib import Path
from statistics import median

RUNS = Path(__file__).resolve().parent / "evidence" / "runs"
ARMS = {("adaptive", "fifo"): "whole_fifo", ("adaptive", "weighted"): "whole_weighted",
        ("split", "fifo"): "split_fifo", ("split", "weighted"): "split_weighted"}


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def historical():
    counts = {"rounds": 0, "all_records": 0, "arrived_after_backup": 0, "late_confirm": 0, "late_branch": 0}
    survivors = []
    for path in sorted((RUNS / "MVQCourseFinal").glob("*-f???.json")):
        doc = load(path)
        counts["rounds"] += 1
        edges = doc["edge_rows"]
        counts["all_records"] += len(edges)
        restored = doc["schedule"][3]["end"]
        end = doc["schedule"][4]["start"]
        def fib_ready(sample):
            state = sample.get("wan", {})
            routes = [v for prefixes in state.get("fib", {}).values() for v in prefixes.values()]
            return (state.get("active_path") == "b" and state.get("bfd", {}).get("b") == "up"
                    and state.get("bgp", {}).get("b") == "Established"
                    and len(routes) == 3 and all(r == "b" for r in routes))
        first = next((s["at"] for s in doc["samples"] if restored <= s["at"] < end and fib_ready(s)), None)
        for row in edges:
            created, ack = row["created"], row["metadata_ack"]
            if restored <= created:
                first_read = doc["qa_observed"][row["id"]]["at"]
                counts["arrived_after_backup"] += 1
                counts["late_confirm"] += ack - created > 2
                counts["late_branch"] += first_read - created > 2
            if first is not None and first <= created < end:
                survivors.append({"id": row["id"], "round": path.stem, "source": path.name,
                                  "fib_seen": first, "created": created, "ack": ack,
                                  "confirmation_s": round(ack-created, 6),
                                  "older_unconfirmed": sum(r["created"] < created < r["metadata_ack"] for r in edges)})
    return {"source": "MVQCourseFinal", **counts, "after_fib_samples": survivors}


def summary(values):
    return {"median": round(median(values), 4), "min": round(min(values), 4),
            "max": round(max(values), 4), "per_block": [round(v, 4) for v in values]}


def measure(case, trace):
    win = next(w for w in case["windows"] if w["phase"] == "backup")
    start = win["fib_at"]
    rows = sorted(trace["edge"], key=lambda row: row["created"])
    initial = [r for r in rows if r["created"] <= start < r["metadata_ack"]]
    cohort = [r for r in rows if start <= r["created"] < win["end"]][:30]
    assert len(cohort) == 30
    delays = sorted((trace["observer"]["branch"]["found"][r["id"]]["at"]-r["created"])*1000 for r in cohort)
    p95 = delays[math.ceil(.95*len(delays))-1]
    recorded = case["phases"]["backup"]["first30_after_fib"]["branch"]
    assert abs(p95-recorded["p95_ms"]) <= .06
    acknowledged_start = [r for r in rows if start <= r["metadata_ack"] < win["end"]]
    arrival_start = [r for r in rows if start <= r["created"] < win["end"]]
    length = win["end"] - start
    return {"branch_p95_s":p95/1000, "late_pct":100*sum(d>2000 for d in delays)/len(delays),
            "soft_image_mbps":case["phases"]["delay"]["images_acked_mbps"],
            "old_clear_s":max((r["metadata_ack"]-start for r in initial),default=0),
            "max_old_wait_s":max((r["metadata_ack"]-r["created"] for r in initial),default=0),
            "total_drain_s":case["drain_s"], "starting_backlog":len(initial),
            "single_b_arrivals_per_s":len(arrival_start)/length,
            "single_b_acks_per_s":len(acknowledged_start)/length,
            "returned_branch_p95_s":case["phases"]["returned"]["first30_after_fib"]["branch"]["p95_ms"]/1000}


def paired(folder):
    run = load(folder/"summary.json")
    arms = {}
    per_case = []
    for item in run["completed"]:
        if item["scenario"] != "factorial":
            continue
        case_dir = folder/item["evidence"]
        case, trace = load(case_dir/"result.json"), load(case_dir/"trace.json")
        assert case["pass"] and trace["integrity"]["keys_and_digests"]
        seed = item["seed"]
        arm = ARMS[(item["routing"],item["scheduler"])]
        value = measure(case, trace)
        assert (seed,arm) not in arms
        arms[(seed,arm)] = (value,case["input_hash"])
        per_case.append({"seed":seed,"arm":arm,"path":item["evidence"],**value})
    seeds = sorted({k[0] for k in arms})
    if len(seeds)!=5 or len(arms)!=20:
        raise ValueError("All five complete paired blocks are required")
    for seed in seeds:
        assert len({arms[(seed,a)][1] for a in ARMS.values()})==1
    metrics = list(per_case[0].keys())[3:]
    levels = {arm:{m:summary([arms[seed,arm][0][m] for seed in seeds]) for m in metrics}
              for arm in ARMS.values()}
    comparisons = {}
    for a,b in itertools.combinations(ARMS.values(),2):
        comparisons[b+" minus "+a] = {m:summary([arms[seed,b][0][m]-arms[seed,a][0][m] for seed in seeds])
                                      for m in metrics}
    return {"run_id":run["run_id"],"p95_rule":"nearest rank, first 30 post-FIB arrivals on backup",
            "seeds":seeds,"rounds":per_case,"groups":levels,"paired_differences":comparisons}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--historical-only", action="store_true")
    args=parser.parse_args()
    if not args.run_id.isascii() or not all(c.isalnum() or c in "-_" for c in args.run_id):
        parser.error("invalid run ID")
    folder=RUNS/args.run_id
    if not folder.is_dir():
        parser.error("run directory missing")
    old=historical()
    save(folder/"historical-diagnostic.json",old)
    print("historical after physical / FIB recovery",old["arrived_after_backup"],len(old["after_fib_samples"]))
    if not args.historical_only:
        result=paired(folder)
        save(folder/"paired-record-statistics.json",result)
        print("paired arms",len(result["groups"]),"rounds",len(result["rounds"]))

