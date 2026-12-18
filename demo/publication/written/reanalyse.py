"""Rebuild the report's post-hoc analysis from the frozen MVQ3C records.

python -X utf8 demo/publication/written/reanalyse.py
python -X utf8 demo/publication/written/reanalyse.py --check

Only drawing needs Pillow and Chinese fonts. The check is read-only.
The public checkout includes the frozen manifest. When JPEGs are missing
as a complete set, report the scope explicitly. --jpeg-root DIR requires
all 399 originals and checks every file before computing any result.
"""

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median


HERE = Path(__file__).resolve().parent
DEMO = HERE.parents[1]
V3 = DEMO / "evidence/v3"
RUN = V3 / "campaigns/MVQ3C"
DATA = DEMO / "data/kolektorsdd"
MANIFEST_SHA256 = "7330130c42f99cf07c15d576b980db0c6fd5ada5a30832f9b1522a0557036866"


def read(path):
    return json.loads(path.read_bytes())


def check(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def keyed(rows, field="id"):
    result = {row[field]: row for row in rows}
    check(len(rows) == len(result), f"Duplicate {field}")
    return result


def workload(jpeg_root):
    raw_manifest = (DATA / "manifest.json").read_bytes()
    check(digest(raw_manifest) == MANIFEST_SHA256, "Source manifest changed")
    images = keyed(json.loads(raw_manifest)["items"])
    scores = keyed(read(V3 / "vision/oof.json")["items"], "source_id")
    check(len(images) == 399 and images.keys() == scores.keys(), "Missing OOF views")
    directory = jpeg_root if jpeg_root is not None else DATA
    present = sum((directory / item["file"]).is_file() for item in images.values())
    if present or jpeg_root is not None:
        check(present == len(images), f"Expected 399 original JPEGs, found {present}")
    else:
        print("Manifest and OOF records only. Original JPEGs absent. Use --jpeg-root DIR for byte checks.")
    folds = {n: read(V3 / f"vision/fold-{n}/model.json")["score_threshold"] for n in (1, 2, 3)}
    for key, row in scores.items():
        image = images[key]
        check(image["bytes"] > 0 and image["sha256"] == row["source_sha256"], key)
        if present:
            raw = (directory / image["file"]).read_bytes()
            check(len(raw) == image["bytes"] and digest(raw) == image["sha256"], key)
        check(image["verdict"] == row["reference_verdict"], key)
        check((row["score"] >= folds[row["fold"]]) == (row["predicted_verdict"] == "NG"), key)

    if present:
        print("All 399 JPEG files passed byte length and SHA-256 checks.")

    def totals(delta):
        selected = [k for k, r in scores.items() if r["score"] >= folds[r["fold"]] + delta]
        tp = sum(images[k]["verdict"] == "NG" for k in selected)
        fn = sum(i["verdict"] == "NG" for i in images.values()) - tp
        return {"absolute_delta": delta, "n": len(scores), "tp": tp, "fp": len(selected) - tp,
                "fn": fn, "tn": len(scores) - len(selected) - fn, "images": len(selected),
                "jpeg_bytes": sum(images[k]["bytes"] for k in selected)}

    base, lower = totals(0), totals(-0.0005)
    metrics = read(V3 / "vision/metrics.json")["views"]
    check(all(base[k] == metrics[k] for k in ("n", "tp", "fp", "fn", "tn")), "Confusion matrix")
    return images, scores, {
        "scope": "按折外视图重选原 JPEG，保留同图不同视图。阈值变化未重训或复测网络。",
        "thresholds": {str(k): v for k, v in folds.items()}, "registered": base, "lowered": lower,
        "growth_pct": 100 * (lower["jpeg_bytes"] / base["jpeg_bytes"] - 1)}


def capacity(retained_fraction):
    # The production JPEG assumption is independent of the bytes in the replay.
    result = []
    for fraction in (0.01, 0.05, retained_fraction):
        rate = 60 * (512 + fraction * 500_000)
        shift = rate * 16 * 3600
        result.append({"fraction": fraction, "payload_Bps": rate,
                       "WAN_Mbps_margin20": rate * 8 * 1.2 / 1e6,
                       "cache_GB_margin20": shift * 1.2 / 1e9,
                       "both_sites_30days_TB_70pct_occupancy": shift * 2 * 30 / 0.7 / 1e12})
    return {"scope": "单站 60 帧/秒，每帧 512 B，每张留图 0.50 MB，16 小时。第三行是压力假设。",
            "design_scenarios": result}


def boundary(trace, name):
    # Independently identify the first qualifying policy sample, not the time of
    # a later FIB snapshot. Both the sampled state and the route lookup must agree.
    with_end = trace["phases"] + [{"start": trace["finish"]}]
    command, end = next((a, b["start"]) for a, b in zip(with_end, with_end[1:]) if a["name"] == name)
    path, main_bfd = ("b", "down") if name == "backup" else ("a", "up")
    roles = ("metadata", "image", "query")
    first = next(s["at"] for s in trace["samples"] if command["end"] <= s["at"] < end
                 and s["policy"]["business_paths"] == dict.fromkeys(roles, path)
                 and s["policy"]["bfd"] == {"a": main_bfd, "b": "up"})
    snap = next(s["lookups"] for s in trace["fib_snapshots"] if s["phase"] == name)
    check(all(snap[r][d]["path"] == path for r in roles for d in ("out", "back")), name)
    return command["end"], first, end


def window(edge, found, start, end):
    rows = [row for row in edge if start <= row["created"] < end][:30]
    check(len(rows) == 30, "Insufficient arrivals")
    latencies = [found[r["id"]]["at"] - r["created"] for r in rows]
    return {"seqs": [int(r["id"].split("/")[-1]) for r in rows],
            "branch_p95_s": sorted(latencies)[28], "above_2s": sum(x > 2 for x in latencies),
            "ack_p95_s": sorted(r["metadata_ack"] - r["created"] for r in rows)[28]}


def trial(folder, images, scores, arm):
    stamp, case, raw, plan = (read(folder / f"{name}.json") for name in ("trial", "result", "trace", "manifest"))
    input_hash = digest(json.dumps(plan["input"], ensure_ascii=False, separators=(",", ":")).encode())
    check(all(doc["input_hash"] == input_hash for doc in (plan, raw, case, stamp)), folder)
    check(raw["routing"] == arm["routing"] and raw["scheduler"] == arm["scheduler"], folder)
    acks = [d for d in raw["dispatch"] if d["kind"] == "ack" and d["part"] == "metadata"]
    check({d["transport"] for d in acks} == {arm["transport"]}, folder)
    edge, archive = keyed(raw["edge"]), keyed(raw["integrity"]["archive"])
    found = raw["observer"]["branch"]["found"]
    check(len(edge) == len(plan["input"]) == len(images), folder)
    check(edge.keys() == archive.keys() == found.keys() == raw["observer"]["hq"]["found"].keys(), folder)
    check({i["source"]["id"] for i in plan["input"]} == images.keys(), folder)
    for item in plan["input"]:
        key = f"B/{item['camera']}/{stamp['batch']}/{item['seq']}"
        source, archived = item["source"], archive[key]
        image = images[source["id"]]
        verdict = scores[source["id"]]["predicted_verdict"]
        check(verdict == source["verdict"] == archived["verdict"], key)
        check(image["sha256"] == source["sha256"] == archived["source"]["sha256"], key)
        expected_hash = image["sha256"] if verdict == "NG" else None
        check(archived["sha256"] == expected_hash == raw["integrity"]["origin_sha256"][key], key)
        check(archived["stage"] == "complete" and edge[key]["metadata_ack"] is not None, key)
        check(edge[key]["bytes"] == (image["bytes"] if expected_hash else 0), key)
        check(bool(edge[key]["image_ack"]) == bool(expected_hash), key)

    rows = sorted(edge.values(), key=lambda r: r["created"])
    change, fib, stop = boundary(raw, "backup")
    _, returned, finish = boundary(raw, "returned")
    old = [r for r in rows if r["created"] <= fib < r["metadata_ack"]]
    drain = max(max(r["metadata_ack"], r["image_ack"] or 0) for r in rows) - rows[-1]["created"]
    report = {
        "source_dir": folder.relative_to(DEMO).as_posix(), "trace_sha256": digest((folder / "trace.json").read_bytes()),
        "input_hash": input_hash, "seed": stamp["seed"], "arm": arm["id"],
        "records": len(edge), "images": sum(bool(r["image_ack"]) for r in rows),
        "jpeg_bytes": sum(r["bytes"] for r in rows),
        "command_to_fib_s": fib - change, "after_command": window(rows, found, change, stop),
        "after_fib": window(rows, found, fib, stop), "after_return_fib": window(rows, found, returned, finish),
        "old_count": len(old), "old_clear_s": max((r["metadata_ack"] - fib for r in old), default=0),
        "old_pending_at_return": sum(r["metadata_ack"] >= stop for r in old), "drain_s": drain,
        "business_congestion_event": any(e["reason"] == "business_queue_congestion" for e in raw["events"])}
    metrics = stamp["metrics"]
    check(abs(report["after_fib"]["branch_p95_s"] - metrics["branch_p95_s"]) < 1e-6, folder)
    check(abs(report["after_return_fib"]["branch_p95_s"] - metrics["returned_branch_p95_s"]) < 0.000051, folder)
    check(abs(report["old_clear_s"] - metrics["old_clear_s"]) < 1e-6, folder)
    check(len(old) == metrics["starting_backlog"] and round(drain, 3) == metrics["total_drain_s"], folder)
    for phase, time in (("backup", fib), ("returned", returned)):
        check(time == next(w["fib_at"] for w in case["windows"] if w["phase"] == phase), phase)
    if stamp["seed"] == 304 and arm["id"] == "slo":
        first = next(r for r in rows if r["created"] >= change)
        report["example"] = {
            "key": first["id"], "t0": "backup.change_end",
            "change_s": 0.0, "created_s": first["created"] - change, "fib_s": fib - change,
            "ack_s": first["metadata_ack"] - change, "branch_s": found[first["id"]]["at"] - change}
        report["return_outliers"] = []
        for r in [r for r in rows if returned <= r["created"] < finish][:30]:
            key = r["id"]
            if found[key]["at"] - r["created"] <= 2:
                continue
            events = [{"event": d["kind"], "after_created_s": d["at"] - r["created"],
                       "detail": d.get("detail"), "batch_size": d.get("batch_size")}
                      for d in raw["dispatch"] if d.get("id") == key and
                      (d["kind"] == "metadata_dispatch" or
                       (d.get("part") == "metadata" and d["kind"] in ("ack", "retry")))]
            report["return_outliers"].append({"key": key, "events": events,
                "ack_s": r["metadata_ack"] - r["created"], "branch_s": found[key]["at"] - r["created"]})
    return report


def analyse(jpeg_root=None):
    images, scores, sensitivity = workload(jpeg_root)
    spec_file = DEMO / "trials_v3/protocol.json"
    spec, summary = read(spec_file), read(RUN / "summary.json")
    check(summary["protocol_sha256"] == digest(spec_file.read_bytes()), "Protocol changed")
    arms = {row["id"]: row for row in spec["arms"]}
    trials, stats = [], {}
    for group in ("design", "holdout"):
        primary = []
        for block in summary["groups"][group]["blocks"]:
            folder = RUN / block["chosen"]
            names = arms.keys() if block["seed"] in spec["ablation_seeds"] else {spec["primary"]}
            check({f.parent.name for f in folder.glob("*/trial.json")} == set(names), folder)
            paired = [trial(folder / name, images, scores, arms[name]) for name in sorted(names)]
            check(len({r["input_hash"] for r in paired}) == 1, block["seed"])
            primary.extend(t for t in paired if t["arm"] == spec["primary"])
            trials.extend(paired)
        check([t["seed"] for t in primary] == spec[group + "_seeds"], group)
        stats[group] = {"median_postfib_p95_s": median(t["after_fib"]["branch_p95_s"] for t in primary),
                        "max_postfib_p95_s": max(t["after_fib"]["branch_p95_s"] for t in primary),
                        "median_old_clear_s": median(t["old_clear_s"] for t in primary)}
    base = sensitivity["registered"]
    check(len(trials) == 16 and all(t[k] == base[k] for t in trials for k in ("images", "jpeg_bytes")), "Workload")
    main = [t for t in trials if t["arm"] == spec["primary"]]
    spans = {}
    for field in ("command_to_fib_s", "after_command", "after_fib", "old_count", "drain_s"):
        xs = [t[field]["branch_p95_s"] if field.startswith("after_") else t[field] for t in main]
        spans[field] = [min(xs), max(xs)]
    return {
        "run": RUN.name, "method": [
            "每个窗口各取起点后首 30 条新入队记录。以分部首见减去该条入队时刻，排序取第 29 个值。",
            "after_command 为事后补充，仅 after_fib 对照备线首见 2 秒目标。两组样本不同。",
            "command_to_fib_s 由同轮两次观测时刻直接相减，含采样延迟。",
            "304 号示例的 ACK 与分部查询独立计时。回切异常保留重试轨迹，不推定底层原因。"],
        "vision_sensitivity": sensitivity, "capacity": capacity(base["images"] / base["n"]),
        "registered_groups": stats, "primary_ranges": spans, "cases": trials}


def plot(data):
    import os
    from functools import lru_cache
    from PIL import Image, ImageDraw, ImageFont

    # Coordinates in points at 14.45 x 4.75 cm, rendered at 576 dpi.
    scale = 8
    canvas = Image.new("RGB", (410 * scale, 135 * scale), "white")
    draw = ImageDraw.Draw(canvas)
    ink, blue, copper = "#152F45", "#00677D", "#AF450A"
    faint, mid = "#D4DFE4", "#506570"
    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"

    @lru_cache(None)
    def font(size, bold):
        default = fonts / ("msyhbd.ttc" if bold else "msyh.ttc")
        return ImageFont.truetype(os.environ.get("MVQ_BOLD" if bold else "MVQ_FONT", str(default)), round(size * scale))

    def text(x, y, s, size=9, bold=False, color=ink, align="lm"):
        f = font(size, bold)
        box = draw.textbbox((x * scale, y * scale), s, font=f, anchor=align)
        check(box[0] >= 0 and box[1] >= 0 and box[2] <= canvas.width and box[3] <= canvas.height, s)
        draw.text((x * scale, y * scale), s, font=f, anchor=align, fill=color)

    def line(x0, y0, x1, y1, color=faint, width=0.55):
        draw.line(tuple(v * scale for v in (x0, y0, x1, y1)), fill=color, width=round(width * scale))

    def point(x, y, before):
        radius = 2.95 if before else 2.7
        box = tuple(round(v * scale) for v in (x - radius, y - radius, x + radius, y + radius))
        if before:
            draw.rectangle(box, fill="white", outline=copper, width=round(1.4 * scale))
        else:
            draw.ellipse(box, fill=blue)

    main = [r for r in data["cases"] if r["arm"] == "slo"]
    def level(value):
        return 106 - 16.5 * value

    text(3, 8, "分部首见 P95（秒）", 10.6, True)
    point(9, 25, True)
    text(17, 25, "恢复命令完成后首 30 件", 9.0, color=copper)
    point(137, 25, False)
    text(145, 25, "FIB 就绪后首 30 件", 9.0, color=blue)
    for tick in range(5):
        text(10, level(tick), str(tick), 8.8, color=mid, align="rm")
        line(16, level(tick), 249, level(tick), mid if tick == 0 else faint)
    line(132.5, 37, 132.5, 121, faint, 0.65)
    for i, row in enumerate(main):
        x = 26.75 + i * 23.5
        point(x, level(row["after_command"]["branch_p95_s"]), True)
        point(x, level(row["after_fib"]["branch_p95_s"]), False)
        text(x, 114, str(row["seed"]), 8.6, align="mm")
    for x, title in ((73.75, "设计种子"), (191.25, "留出种子")):
        text(x, 128, title, 8.6, color=mid, align="mm")

    line(259.5, 3, 259.5, 132, faint, 0.85)
    one = next(t["example"] for t in main if t["seed"] == 304)
    seq = one["key"].rsplit("/", 1)[1]
    text(271, 8, f"种子 304 的第 {seq} 件", 10.6, True)
    text(271, 25, "相对时刻（秒）", 9.0, color=mid)
    line(271, 34, 407, 34, mid, 0.75)
    for i, (name, key) in enumerate((("备线恢复命令完成", "change_s"), ("边缘入队", "created_s"),
                                     ("双端 FIB 就绪", "fib_s"), ("边缘收到确认", "ack_s"),
                                     ("分部首次查见", "branch_s"))):
        y = 44 + 19 * i
        color = {"change_s": copper, "fib_s": blue}.get(key, ink)
        text(271, y, name, 9.5, color=color)
        text(405, y, f"{one[key]:.3f}", 9.7, True, color=color, align="rm")
        line(271, y + 9.5, 407, y + 9.5, mid if i == 4 else faint)
    canvas.save(HERE / "check-recovery.png", dpi=(576, 576))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Recompute and compare without writing")
    parser.add_argument("--jpeg-root", type=Path, help="Require a complete set of original JPEGs under DIR")
    args = parser.parse_args()
    result = analyse(args.jpeg_root)
    output = HERE / "reanalysis.json"
    if args.check:
        check(result == read(output), "Published reanalysis differs from raw traces")
    else:
        plot(result)
        output.write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    print(f"{result['run']}  {len(result['cases'])} cases checked")
    print(json.dumps(result["primary_ranges"], indent=2))
