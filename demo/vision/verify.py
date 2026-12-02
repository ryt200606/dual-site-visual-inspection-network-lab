"""Independently check OOF partitioning, published masks, and repeat the CPU predictions."""
import argparse
from collections import Counter
import json
from pathlib import Path

import numpy as np
from PIL import Image

from .infer import RoutedPredictor, sha

DEMO = Path(__file__).resolve().parents[1]


def verify(directory, data, replay_all=True):
    load = lambda name: json.loads((directory / name).read_bytes())
    manifest = json.loads((data / "manifest.json").read_bytes())
    refs = {r["id"]: r for r in manifest["items"]}
    metrics = load("metrics.json")
    splits = load("splits.json")["folds"]
    trajectory = load("predictions.json")["items"]
    oof = load("oof.json")["items"]
    if metrics["manifest_sha256"] != sha((data/"manifest.json").read_bytes()):
        raise ValueError("wrong data release")
    if len(oof) != len(refs) or len(trajectory) != len(refs) or {r["source_id"] for r in oof} != set(refs):
        raise ValueError("incomplete predictions")
    expected = {}
    for fold in splits:
        groups = [{k.split("/")[0] for k in fold[n + "_ids"]} for n in ("train","validation","test")]
        hashes = [{refs[k]["sha256"] for k in fold[n + "_ids"]} for n in ("train","validation","test")]
        if any(a[i]&a[j] for a in (groups,hashes) for i in range(3) for j in range(i)):
            raise ValueError("training/validation/test overlap")
        for k in fold["test_ids"]:
            if k in expected:
                raise ValueError("duplicate test item")
            expected[k] = fold["fold"]
    routed = RoutedPredictor(directory, 2)
    counts = Counter()
    latency = []
    for row, public in zip(oof,trajectory):
        key = row["source_id"]
        ref = refs[key]
        blob = (data/ref["file"]).read_bytes()
        if row["fold"] != expected[key] or row["source_sha256"] != sha(blob):
            raise ValueError("wrong OOF fold or JPEG: " + key)
        if any(row.get(k)!=v for k,v in public.items()) or "reference_verdict" in public:
            raise ValueError("network trace contains reference or mismatched content")
        mb = (directory/row["mask_path"]).read_bytes()
        if row["predicted_mask_sha256"] != sha(mb):
            raise ValueError("mask bytes changed: " + key)
        with Image.open(directory/row["mask_path"]) as pm, Image.open(data/ref["mask"]) as gt:
            if pm.size != gt.size:
                raise ValueError("mask shape: " + key)
            actual = np.asarray(gt.convert("L"))>0
            predicted = np.asarray(pm.convert("L"))>0
            if actual.any() != (row["reference_verdict"]=="NG"):
                raise ValueError("reference state: " + key)
            if actual.any():
                d = 2*np.logical_and(actual,predicted).sum()/(actual.sum()+predicted.sum())
                if abs(d-row["positive_dice"])>1e-8:
                    raise ValueError("Dice mismatch: " + key)
        label=("T" if row["reference_verdict"]==row["predicted_verdict"] else "F")+("P" if row["predicted_verdict"]=="NG" else "N")
        counts[label]+=1
        if replay_all or key==next(iter(refs)):
            pred,mask=routed.predict_with_mask(blob)
            if (pred["fold"]!=row["fold"] or pred["predicted_verdict"]!=row["predicted_verdict"]
                    or pred["predicted_bbox"]!=row["predicted_bbox"] or abs(pred["score"]-row["score"])>1e-5
                    or not np.array_equal(np.asarray(mask)>0, predicted)):
                raise ValueError("CPU inference differs from frozen result: " + key)
            latency.append(pred["latency_ms"])
    if set(expected)!=set(refs) or any(metrics["views"][k.lower()]!=counts[k] for k in ("TP","FP","FN","TN")):
        raise ValueError("summary counts do not match per-view evidence")
    return {"checked":len(oof),"cpu_replayed":len(latency),"outcomes":dict(counts),
            "latency_p50_ms":float(np.median(latency)),"latency_p95_ms":float(np.percentile(latency,95))}


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",type=Path,default=DEMO/"evidence"/"v3"/"vision")
    parser.add_argument("--data",type=Path,default=DEMO/"data"/"kolektorsdd")
    parser.add_argument("--quick",action="store_true",help="validate all stored masks; re-infer only one JPEG")
    args=parser.parse_args()
    print(json.dumps(verify(args.out,args.data,not args.quick)))

