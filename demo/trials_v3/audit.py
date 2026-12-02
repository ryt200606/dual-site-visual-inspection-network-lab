"""Check packaged measurements from original JPEGs, event timestamps, and released files. No network or inference."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
from statistics import median
import sys

HERE = Path(__file__).resolve().parent
DEMO = HERE.parent
ROOT = DEMO.parent
EVIDENCE = DEMO / "evidence" / "v3"
sys.path.insert(0, str(DEMO))
import analyze_split


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check(condition, location):
    if not condition:
        raise ValueError(f"Evidence mismatch: {location}")


def vision():
    directory = EVIDENCE / "vision"
    raw = DEMO / "data" / "kolektorsdd"
    manifest = read(raw / "manifest.json")
    originals = {row["id"]: row for row in manifest["items"]}
    folds = {x["fold"]: x for x in read(directory / "splits.json")["folds"]}
    items = read(directory / "oof.json")["items"]
    seen = set()
    for fold_id, fold in folds.items():
        model = directory / f"fold-{fold_id}"
        check(sha(model / "model.onnx") == read(model / "model.json")["onnx_sha256"], model)
        test_hashes = {originals[x]["sha256"] for x in fold["test_ids"]}
        test_parts = set(fold["test_groups"])
        for subset in ("train", "validation"):
            check(test_parts.isdisjoint(fold[subset + "_groups"]), fold_id)
            check(test_hashes.isdisjoint(originals[x]["sha256"] for x in fold[subset + "_ids"]), fold_id)
    for row in items:
        key = row["source_id"]
        src = originals[key]
        check(key not in seen and key in folds[row["fold"]]["test_ids"], key)
        check(sha(raw / src["file"]) == row["source_sha256"] == src["sha256"], key)
        check(sha(raw / src["mask"]) == row["reference_mask_sha256"] == src["mask_sha256"], key)
        check(sha(directory / row["mask_path"]) == row["predicted_mask_sha256"], key)
        seen.add(key)
    check(seen == set(originals), "views")
    metrics = read(directory / "metrics.json")
    totals = Counter(row["outcome"].lower() for row in items)
    check(all(metrics["views"][k] == v for k, v in totals.items()), "confusion matrix")
    return {r["source_id"]: r for r in items}, dict(totals)


def trial(directory, images):
    plan = read(directory / "manifest.json")
    raw = read(directory / "trace.json")
    result = read(directory / "result.json")
    stamp = read(directory / "trial.json")
    digest = hashlib.sha256(json.dumps(plan["input"], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    check(digest == plan["input_hash"] == raw["input_hash"] == result["input_hash"] == stamp["input_hash"], directory)
    assert set(raw["observer"]) == {"branch", "hq"}
    archive = {row["id"]: row for row in raw["integrity"]["archive"]}
    keys = {row["id"] for row in raw["edge"]}
    check(keys == set(archive) == set(raw["observer"]["branch"]["found"]) == set(raw["observer"]["hq"]["found"]), directory)
    for phase, expected_path in (("backup", "b"), ("returned", "a")):
        snapshots = [f for f in raw["fib_snapshots"] if f["phase"] == phase]
        check(snapshots and all(path[direction]["path"] == expected_path for path in snapshots[0]["lookups"].values()
                                for direction in ("out", "back")), f"{directory}/{phase}/bidirectional FIB")
    count = 0
    for planned in plan["input"]:
        row = archive[f"B/{planned['camera']}/{stamp['batch']}/{planned['seq']}"]
        source = images[planned["source"]["id"]]
        check(row["source"]["sha256"] == planned["source"]["sha256"] == source["source_sha256"], row["id"])
        check(row["verdict"] == planned["source"]["verdict"] == source["predicted_verdict"], row["id"])
        image_digest = source["source_sha256"] if row["verdict"] == "NG" else None
        check(row["sha256"] == raw["integrity"]["origin_sha256"][row["id"]] == image_digest, row["id"])
        count += int(image_digest is not None)
    check(len(keys) == len(images) == len(plan["input"]) and count == stamp["hashes"], directory)
    metrics = analyze_split.measure(result, raw)
    window = next(w for w in result["windows"] if w["phase"] == "backup")
    metrics["old_pending_at_primary_return"] = sum(row["created"] <= window["fib_at"] and row["metadata_ack"] >= window["end"] for row in raw["edge"])
    for name, value in metrics.items():
        check(math.isclose(value, stamp["metrics"][name], rel_tol=1e-8, abs_tol=1e-5), f"{directory}/{name}")
    return stamp


def verify_campaign(name, images):
    run = EVIDENCE / "campaigns" / name
    summary = read(run / "summary.json")
    spec = read(HERE / "protocol.json")
    check(summary["protocol_sha256"] == sha(HERE / "protocol.json"), name)
    with (run / "host/power-samples.jsonl").open(encoding="utf-8") as file:
        power = [json.loads(line) for line in file if line.strip()]
    times = [sample["at"] for sample in power]
    results = {}
    for group, seeds in (("design", spec["design_seeds"]), ("holdout", spec["holdout_seeds"])):
        expected = summary["groups"][group]
        selected = []
        for block in expected["blocks"]:
            if not block["chosen"]:
                continue
            directory = run / block["chosen"]
            records = [trial(p.parent, images) for p in sorted(directory.glob("*/trial.json"))]
            expected_arms = {a["id"] for a in spec["arms"]} if block["seed"] in spec["ablation_seeds"] else {spec["primary"]}
            check({r["arm"] for r in records} == expected_arms and len({r["input_hash"] for r in records}) == 1, directory)
            first = bisect_right(times,min(t["started"] for t in records))-1
            last = bisect_left(times,max(t["ended"] for t in records))
            check(0 <= first <= last < len(times), f"{directory}/power coverage")
            observed = power[first:last+1]
            gap = max((b["at"] - a["at"] for a,b in zip(observed,observed[1:])),default=0)
            check(all(x["valid"] and x["ac"] == 1 for x in observed) and gap <= 3, f"{directory}/power")
            selected.extend(records)
        primary = [r for r in selected if r["arm"] == spec["primary"]]
        qualified = {r["seed"] for r in primary} == set(seeds)
        met = qualified and all(r["pass"] and r["metrics"]["branch_p95_s"] <= spec["limits"]["fresh_p95_s_each_design_seed"] for r in primary) and median(r["metrics"]["old_clear_s"] for r in primary) <= spec["limits"]["median_old_clear_s"]
        check(qualified == expected["all_blocks"] and met == expected["targets_met"], group)
        for key, desc in expected["arms"].items():
            values = [r["metrics"] for r in selected if r["arm"] == key]
            for metric, v in desc["median"].items():
                check(math.isclose(median(m[metric] for m in values), v, abs_tol=1e-5), f"{group}/{key}/{metric}")
        results[group] = {"primary_seeds_verified": len(primary), "trials_checked": len(selected), "targets_met": met, "all_blocks": qualified}
    return results


def delivery(office=True):
    latest = read(EVIDENCE / "showcase" / "latest.json")
    dest = ROOT / "deliverables"
    for field, name in (("video_sha256", "质检处置_连续实操.mp4"), ("replay_sha256", "质检处置_离线实测回放.html")):
        check(sha(dest / name) == latest[field], name)
    check(sha(ROOT / latest["session"]) == latest["session_sha256"], latest["session"])
    if not office:
        return
    for name, digest in read(DEMO / "publication" / "validation.json")["sha256"].items():
        check(sha(dest / name) == digest, name)
    for src in read(DEMO / "publication" / "sources.json")["inputs"].values():
        if src and src.get("sha256"):
            check(sha(ROOT / src["path"]) == src["sha256"], src["path"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", default="MVQ3C")
    parser.add_argument("--lab-only", action="store_true", help="Verify public experiment and replay without local teaching templates and Office submissions")
    parser.add_argument("--trial", type=Path, help="Check a single completed new trial without any service calls")
    args = parser.parse_args()
    images, confusion = vision()
    if args.trial:
        trial(args.trial, images)
        print("Verified original JPEGs, predictions and trial", args.trial)
    else:
        groups = verify_campaign(args.campaign, images)
        delivery(office=not args.lab_only)
        print(json.dumps({"run_id": args.campaign, "views": len(images), "confusion": confusion, "groups": groups, "delivery_files_verified": True}, indent=2))

