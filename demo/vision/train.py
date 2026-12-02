"""Fit and evaluate three isolated folds. Run from demo as python -m vision.train."""
import argparse
import collections
import copy
import io
import json
from pathlib import Path
import platform
import statistics
import time

import numpy as np
import onnxruntime as ort
from PIL import Image
import torch
from torch.nn import functional as F

from .infer import SIZE, Predictor, image_score, make_session, prepare, sha, tensor
from .model import ExportModel, TinyUNet

DEMO = Path(__file__).resolve().parents[1]
DEFAULT_DATA = DEMO / "data" / "kolektorsdd"
DEFAULT_OUTPUT = DEMO / "evidence" / "v3" / "vision"
SEED = 42432
PATCH = 80


def write_json(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def grouped_split(rows):
    parent = {r["id"].split("/")[0]: r["id"].split("/")[0] for r in rows}

    def root(item):
        while parent[item] != item:
            item = parent[item]
        return item

    owner = {}
    for r in rows:
        part = r["id"].split("/")[0]
        other = owner.setdefault(r["sha256"], part)
        a, b = sorted((root(part), root(other)))
        parent[b] = a
    groups = collections.defaultdict(list)
    for r in rows:
        groups[root(r["id"].split("/")[0])].append(r)
    # Deterministic group assignment, balancing fold sizes/visible-positive counts.
    rng = np.random.default_rng(SEED)
    random_order = {k: rng.random() for k in sorted(groups)}
    positives = {k: sum(r["verdict"] == "NG" for r in v) for k, v in groups.items()}
    order = sorted(groups, key=lambda k: (-len(groups[k]), -positives[k], random_order[k]))
    outer = [[], [], []]
    for k in order:
        index = min(range(3), key=lambda i: (sum(positives[g] for g in outer[i]),
                                               sum(len(groups[g]) for g in outer[i]), i))
        outer[index].append(k)

    folds = []
    for i, test in enumerate(outer, 1):
        remaining = np.array(sorted(set(groups) - set(test)))
        val = list(np.random.default_rng(SEED + i).permutation(remaining)[:7])
        train = sorted(set(remaining) - set(val))
        membership = {}
        for name, selected in (("train", train), ("validation", val), ("test", test)):
            membership[name + "_groups"] = sorted(selected)
            membership[name + "_ids"] = sorted(r["id"] for k in selected for r in groups[k])
        folds.append({"fold": i, **membership})
    return dict(seed=SEED, rule="Connected components of part directory and JPEG SHA-256",
                groups={k: sorted({r["id"].split("/")[0] for r in g}) for k,g in sorted(groups.items())},
                folds=folds)


def load_arrays(data, rows):
    arrays = {}
    for r in rows:
        blob = (data / r["file"]).read_bytes()
        label = (data / r["mask"]).read_bytes()
        if sha(blob) != r["sha256"] or sha(label) != r["mask_sha256"]:
            raise ValueError("source hash mismatch: " + r["id"])
        pixels, original = prepare(blob)
        with Image.open(io.BytesIO(label)) as im:
            if im.size != original:
                raise ValueError("mask dimensions disagree: " + r["id"])
            mask = (np.asarray(im.convert("L").resize(SIZE, Image.Resampling.BOX)) >= 32).astype(np.uint8)
        if bool(mask.any()) != (r["verdict"] == "NG"):
            raise ValueError("reference mismatch: " + r["id"])
        arrays[r["id"]] = (pixels, mask, np.argwhere(mask))
    return arrays


def draw_batch(arrays, ids, positives, rng):
    h, w = SIZE[1], SIZE[0]
    xs, ys = [], []
    for i in range(10):
        positive = i < 6
        key = rng.choice(positives if positive else ids)
        image, mask, positions = arrays[key]
        if positive:
            y, x = positions[rng.integers(len(positions))]
            top = int(np.clip(y-rng.integers(10,PATCH-10), 0, h-PATCH))
            left = int(np.clip(x-rng.integers(10,PATCH-10), 0, w-PATCH))
        else:
            top = int(rng.integers(h-PATCH+1))
            left = int(rng.integers(w-PATCH+1))
        crop = image[top:top+PATCH, left:left+PATCH]
        target = mask[top:top+PATCH, left:left+PATCH]
        if rng.integers(2):
            crop, target = crop[::-1], target[::-1]
        if rng.integers(2):
            crop, target = crop[:,::-1], target[:,::-1]
        xs.append((crop.astype(np.float32)/127.5 - 1) * rng.uniform(.92,1.08) + rng.uniform(-.07,.07))
        ys.append(target)
    return torch.tensor(np.stack(xs), dtype=torch.float32)[:,None], torch.tensor(np.stack(ys), dtype=torch.float32)[:,None]


def average_precision(labels, scores):
    # Group tied scores before advancing recall.
    pairs = sorted(zip(scores,labels), reverse=True)
    npos = sum(labels)
    if not npos:
        return None
    pos=seen=0
    area=0.
    by_score = collections.defaultdict(list)
    for score, truth in pairs:
        by_score[float(score)].append(truth)
    for labels_at_score in by_score.values():
        step = sum(labels_at_score)
        seen += len(labels_at_score)
        pos += step
        area += (step / npos) * (pos / seen)
    return float(area)


def binary_metrics(labels, predictions):
    tp = sum(t and p for t,p in zip(labels,predictions))
    fp = sum(not t and p for t,p in zip(labels,predictions))
    fn = sum(t and not p for t,p in zip(labels,predictions))
    tn = len(labels) - tp-fp-fn
    return {"tp": int(tp), "fp": int(fp), "fn": int(fn), "tn": int(tn),
            "precision": float(tp/max(1,tp+fp)), "recall": float(tp/max(1,tp+fn)),
            "f1": float(2*tp/max(1,2*tp+fp+fn)), "f2": float(5*tp/max(1,5*tp+fp+4*fn))}


def dice_iou(pred, actual):
    overlap = int(np.logical_and(pred, actual).sum())
    denom = int(pred.sum()) + int(actual.sum())
    return 2*overlap/max(1,denom), overlap/max(1,denom-overlap)


def calibrate(model, arrays, ids):
    probs=[]
    with torch.no_grad():
        for k in ids:
            p = torch.sigmoid(model(torch.from_numpy(tensor(arrays[k][0]))))[0,0].numpy()
            probs.append(p)
    scores = [image_score(p) for p in probs]
    truth = [bool(arrays[k][2].size) for k in ids]
    def score_key(thresh):
        result = binary_metrics(truth, [s >= thresh for s in scores])
        return result["f2"], result["precision"], thresh
    threshold = max(scores, key=score_key)
    foreground = [(p, arrays[k][1]) for k,p in zip(ids,probs) if arrays[k][2].size]
    def pixel_dice(t):
        return statistics.mean(dice_iou(p>=t, m)[0] for p,m in foreground)
    pixel = max([.15,.25,.35,.45,.55,.65,.75,.85], key=pixel_dice)
    return dict(score_threshold=threshold, pixel_threshold=pixel, validation_ap=average_precision(truth,scores),
                validation_f2=score_key(threshold)[0], validation_positive_dice=pixel_dice(pixel))


def fit_fold(arrays, fold, dest, steps, threads):
    seed = SEED + fold["fold"]
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    ids = fold["train_ids"]
    positives = [i for i in ids if arrays[i][2].size]
    model = TinyUNet()
    optimizer = torch.optim.AdamW(model.parameters(), lr=.002, weight_decay=1e-4)
    log = []
    best = (-1.,-1.)
    started = time.perf_counter()
    for step in range(1, steps+1):
        model.train()
        images, target = draw_batch(arrays, ids, positives, rng)
        logits = model(images)
        prob = torch.sigmoid(logits)
        bce = F.binary_cross_entropy_with_logits(logits,target,pos_weight=torch.tensor(4.))
        dice = 1 - (2*(prob*target).sum()+1)/(prob.sum()+target.sum()+1)
        loss = bce + dice
        optimizer.zero_grad()
        loss.backward()
        optimizer.step()
        if step in {steps//3, steps*2//3, steps}:
            model.eval()
            setting = calibrate(model, arrays, fold["validation_ids"])
            log.append(dict(step=step, loss=float(loss.detach()), **setting))
            criterion = (setting["validation_ap"],setting["validation_positive_dice"])
            if criterion > best:
                best, state, selected, chosen_step = criterion, copy.deepcopy(model.state_dict()), setting, step
            print(f"fold {fold['fold']}, update {step}/{steps}, validation AP {criterion[0]:.3f}, elapsed {time.perf_counter()-started:.1f}s",flush=True)
    model.load_state_dict(state)
    exported = ExportModel(model.eval())
    sample = torch.from_numpy(tensor(arrays[fold["validation_ids"][0]][0]))
    path = dest/"model.onnx"
    torch.onnx.export(exported, sample, str(path), input_names=["image"], output_names=["probability"],
                      opset_version=17, dynamo=False)
    session=make_session(path,threads)
    max_err=0.
    with torch.no_grad():
        for k in fold["validation_ids"][:4]:
            x=tensor(arrays[k][0])
            native=exported(torch.from_numpy(x)).numpy()
            onnx=session.run(None,{"image":x})[0]
            max_err=max(max_err,float(np.max(np.abs(native-onnx))))
    if max_err>1e-4:
        raise ValueError(f"ONNX parity failed: {max_err}")
    digest=sha(path.read_bytes())
    config=dict(model_version=f"tiny-unet-f{fold['fold']}-{digest[:12]}", onnx_sha256=digest, fold=fold["fold"],
                input_size_wh=list(SIZE), input="grayscale bilinear resize; uint8 / 127.5 - 1", **selected,
                selected_step=chosen_step, training_log=log, train_steps=steps, patch_wh=PATCH,
                seed=seed, threads=threads, parity_max_abs_error=max_err, fit_seconds=round(time.perf_counter()-started,3),
                train_ids_sha256=sha("\n".join(ids).encode()))
    write_json(dest/"model.json",config)
    return config


def evaluate_fold(data, rows, fold, dest, threads):
    predictor=Predictor(dest,threads)
    items=[]
    for k in fold["test_ids"]:
        r=rows[k]
        pred,mask=predictor.predict_with_mask((data/r["file"]).read_bytes())
        mask_name = "masks/" + k + ".png"
        mask_path=dest.parent/mask_name
        mask_path.parent.mkdir(parents=True,exist_ok=True)
        mask.save(mask_path,optimize=True)
        with Image.open(data/r["mask"]) as ref:
            actual=np.asarray(ref.convert("L"))>0
        predicted=np.asarray(mask)>0
        dice,iou=dice_iou(predicted,actual)
        outcome=("T" if pred["predicted_verdict"]==r["verdict"] else "F")+("P" if pred["predicted_verdict"]=="NG" else "N")
        items.append(dict(source_id=k, fold=fold["fold"], **pred, mask_path=mask_name,
                          predicted_mask_sha256=sha(mask_path.read_bytes()), reference_verdict=r["verdict"],
                          reference_mask_sha256=r["mask_sha256"], outcome=outcome,
                          positive_dice=dice if actual.any() else None, positive_iou=iou if actual.any() else None))
    write_json(dest/"oof.json",dict(items=items))
    return items


def summarize(items):
    labels=[r["reference_verdict"]=="NG" for r in items]
    pred=[r["predicted_verdict"]=="NG" for r in items]
    scores=[r["score"] for r in items]
    latency=[r["latency_ms"] for r in items]
    return dict(n=len(items), **binary_metrics(labels,pred), average_precision=average_precision(labels,scores),
                mean_positive_dice=statistics.mean(r["positive_dice"] for r in items if r["positive_dice"] is not None),
                mean_positive_iou=statistics.mean(r["positive_iou"] for r in items if r["positive_iou"] is not None),
                latency_p50_ms=float(np.median(latency)), latency_p95_ms=float(np.percentile(latency,95)),
                false_positive_ids=[r["source_id"] for r in items if r["outcome"]=="FP"],
                false_negative_ids=[r["source_id"] for r in items if r["outcome"]=="FN"])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=DEFAULT_DATA)
    parser.add_argument("--out",type=Path,default=DEFAULT_OUTPUT)
    parser.add_argument("--threads",type=int,default=2)
    parser.add_argument("--steps",type=int,default=450)
    args=parser.parse_args()
    if args.steps<3 or args.threads<1:
        parser.error("at least three training updates and one thread required")
    torch.set_num_threads(args.threads)
    torch.set_num_interop_threads(1)
    torch.use_deterministic_algorithms(True)
    rows=json.loads((args.data/"manifest.json").read_bytes())["items"]
    index={r["id"]:r for r in rows}
    folds=grouped_split(rows)
    args.out.mkdir(parents=True,exist_ok=True)
    existing=list(args.out.glob("fold-*/model.onnx"))
    if existing:
        raise FileExistsError("use a new --out for training; existing model files are preserved")
    observed=[]
    for fold in folds["folds"]:
        sets=[{index[k]["sha256"] for k in fold[n+"_ids"]} for n in ("train","validation","test")]
        if any(sets[i]&sets[j] for i in range(3) for j in range(i)):
            raise ValueError("duplicate JPEG across split")
        observed.extend(fold["test_ids"])
    if sorted(observed)!=sorted(index) or len(index)!=len(rows):
        raise ValueError("test folds must partition source IDs exactly")
    write_json(args.out/"splits.json",folds)
    routing={index[k]["sha256"]:f["fold"] for f in folds["folds"] for k in f["test_ids"]}
    write_json(args.out/"model-routing.json",dict(default_fold=1,known_jpeg_fold=routing))
    print("Loading and hash-checking input JPEGs and reference bitmaps",flush=True)
    arrays=load_arrays(args.data,rows)
    all_items=[]
    metrics={}
    for fold in folds["folds"]:
        folder=args.out/f"fold-{fold['fold']}"
        folder.mkdir(exist_ok=True)
        config=fit_fold(arrays,fold,folder,args.steps,args.threads)
        items=evaluate_fold(args.data,index,fold,folder,args.threads)
        metrics[str(fold["fold"])]=summarize(items)
        all_items.extend(items)
        print(f"fold {fold['fold']} finished, {len(items)} OOF predictions, parity {config['parity_max_abs_error']:.2g}",flush=True)
    all_items.sort(key=lambda r:r["source_id"])
    write_json(args.out/"oof.json",dict(schema=1, split="held-out connected components", items=all_items))
    fields=("source_id","source_sha256","fold","predicted_verdict","score","predicted_bbox",
            "model_version","mask_path","predicted_mask_sha256")
    write_json(args.out/"predictions.json",dict(schema=1, items=[{k:r[k] for k in fields} for r in all_items]))
    distinct={r["source_sha256"]:r for r in reversed(all_items)}
    mixed_masks={r["source_sha256"] for r in all_items
                 if r["reference_mask_sha256"]!=distinct[r["source_sha256"]]["reference_mask_sha256"]}
    # Per-view is primary. Any duplicate image with distinct labels retains its own reference.
    digest=sha((args.data/"manifest.json").read_bytes())
    output=dict(dataset="KolektorSDD", manifest_sha256=digest, views=summarize(all_items),
                unique_jpeg_classification={k:v for k,v in summarize(list(distinct.values())).items()
                                           if "positive_dice" not in k and "positive_iou" not in k},
                folds=metrics, groups=len(folds["groups"]), distinct_jpegs=len(distinct),
                repeated_jpeg_with_different_masks=len(mixed_masks),
                latency_protocol="Single-threaded image sequence; JPEG decode, ONNX CPU, original-size mask reconstruction and source SHA, excluding file reads/writes; training host may have concurrent work.",
                environment=dict(python=platform.python_version(),torch=torch.__version__,onnxruntime=ort.__version__,
                                 provider="CPUExecutionProvider",threads=args.threads,cpu=platform.processor()),
                thresholds="Per-fold validation F2 (image) and maximum mean positive Dice (pixel); no test threshold search.")
    write_json(args.out/"metrics.json",output)
    print(json.dumps({k:v for k,v in output["views"].items() if not k.endswith("_ids")}),flush=True)


if __name__ == "__main__":
    main()

