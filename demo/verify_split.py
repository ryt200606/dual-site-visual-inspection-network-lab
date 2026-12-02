"""Measure route choice, metadata scheduling and two real QA observation points."""

import argparse
import base64
import csv
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
from pathlib import Path
import random
import re
import shlex
import sqlite3
from statistics import median
import subprocess
import sys
import threading
import time
import urllib.parse

import acceptance as lab
import quality
import verify_upgrade as original

POLICY = Path("/run/mvq-network/policy.json")
LIVE = lab.STATE / "split-observation.json"
QA_URL = "https://10.10.50.11:8445/v2/batch?"
ROLES = ("metadata", "image", "query")
MODES = (("adaptive", "fifo"), ("split", "weighted"), ("adaptive", "weighted"), ("split", "fifo"))
# Balanced Latin square for the first four blocks, fifth is a seeded permutation.
ORDERS = ((0, 1, 3, 2), (1, 2, 0, 3), (2, 3, 1, 0), (3, 0, 2, 1), (2, 1, 3, 0))
INTERVAL = 0.18
ROUND_COUNT = 340
ROUND_FAULTS = [
    (6.4, "delay", [("a", "degraded")]),
    (19.5, "blackout", [("a", "down"), ("b", "down")]),
    (26.2, "backup", [("b", "up")]),
    (41.2, "returned", [("a", "up")]),
]
DELAY_FAULTS = [(6.4, "delay", [("a", "degraded")]), (23.0, "returned", [("a", "up")])]
HARD_FAULTS = [
    (3.0, "a_down", [("a", "down")]),
    (12, "a_up", [("a", "up")]),
    (25, "b_down", [("b", "down")]),
    (34, "b_up", [("b", "up")]),
    (40, "lossy", [("a", "lossy")]),
    (53, "returned", [("a", "up")]),
]


def read_policy():
    try:
        return json.loads(POLICY.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def select_modes(routing, scheduler):
    for path in "ab":
        lab.network("wan", path, "up")
    lab.network("qos", "on")
    lab.network("policy", routing)
    lab.script("lab", "scheduler", scheduler)
    lab.script("lab", "image-policy", "constant")

    def ready():
        state = read_policy()
        return (
            state.get("mode") == routing
            and state.get("business_paths") == dict.fromkeys(ROLES, "a")
            and all(state.get("bfd", {}).get(path) == "up" for path in "ab")
        )

    lab.wait_for(ready, 35, "did not establish healthy two-router business FIBs")

    def constant():
        state = json.loads((lab.STATE / "branch.policy-state.json").read_text())
        return state.get("mode") == "constant" and state.get("rate_mbps") == 8 and state.get("limit") == 6

    lab.wait_for(constant, 10, "image sender did not adopt the common 8 Mb/s budget")
    # Previous runs must leave no in-flight work; budgets and RTT windows must settle.
    lab.wait_for(lambda: lab.edge_data("branch", None)["pending"] == 0, 120, "previous outbox not drained")
    time.sleep(2.6)


def make_workload(seed, count, every):
    rng = random.Random(seed)
    positions = {rng.randrange(i, min(i + every, count)) for i in range(0, count, every)}
    return [
        {
            "seq": i + 1,
            "offset": round(i * INTERVAL, 3),
            "camera": f"CAM{1+i%4:02}",
            "image": rng.randrange(4) if i in positions else None,
        }
        for i in range(count)
    ]


def input_rows(dataset, seed, count, every, profile="normal", interval=INTERVAL):
    if dataset == "synthetic":
        return make_workload(seed, count, every)
    import industrial_workload

    if profile == "normal":
        return industrial_workload.make_workload(seed, count, interval, dataset == "kolektorsdd-oof")
    full = industrial_workload.make_workload(seed, 399, interval, dataset == "kolektorsdd-oof")
    by_verdict = {v: [r for r in full if r["source"]["verdict"] == v] for v in ("NG", "OK")}
    used = {"NG": 0, "OK": 0}
    output = []
    for i in range(count):
        seq = i + 1
        ng = (i % 3 != 2) if profile == "stress" else bool(every and seq % every == 0)
        verdict = "NG" if ng else "OK"
        index = used[verdict] % len(by_verdict[verdict])
        row = {
            **by_verdict[verdict][index],
            "seq": seq,
            "offset": round(i * interval, 3),
            "camera": f"CAM{1+i%4:02}",
            "image": i if ng else None,
        }
        used[verdict] += 1
        output.append(row)
    return output


def produce(args):
    # All four treatments in a block replay the same arrival offsets, content and sizes.
    if args.dataset in ("kolektorsdd", "kolektorsdd-oof"):
        import industrial_workload

        workload = input_rows(args.dataset, args.seed, args.count, args.every, args.profile, args.interval)
        payloads, hashes, sizes = industrial_workload.prepare_batch(workload, args.batch)
        return send_paced(args, workload, payloads, hashes, sizes)
    workload = make_workload(args.seed, args.count, args.every)
    images = [quality.defect_image(args.seed * 4 + i) for i in range(4)]
    encoded = [base64.b64encode(blob).decode() for blob in images]
    hashes = [quality.digest(blob) for blob in images]
    if args.strict_source:
        return produce_paced(args, workload, encoded, hashes, list(map(len, images)))
    print(json.dumps({"kind": "ready", "hashes": hashes, "bytes": list(map(len, images))}), flush=True)
    start_line = sys.stdin.readline()
    if not start_line:
        raise RuntimeError("no input epoch")
    epoch = float(start_line)
    for row in workload:
        time.sleep(max(0, epoch + row["offset"] - time.monotonic()))
        i = row["image"]
        meta = {
            "site": "B",
            "camera": row["camera"],
            "batch": args.batch,
            "seq": row["seq"],
            "sha256": hashes[i] if i is not None else None,
        }
        body = {
            "metadata": meta,
            "contrast": 190 if i is not None else 70,
            "image": encoded[i] if i is not None else None,
        }
        start = time.time()
        reply = json.loads(
            quality.request(
                "http://10.20.10.20:8090/camera/frame", quality.json_bytes(body), "POST", timeout=5
            )
        )
        if not reply.get("queued"):
            raise ValueError(f"new camera key did not enter the outbox: {meta}")
        print(json.dumps({"id": reply["id"], "start": start, "end": time.time()}), flush=True)


def produce_paced(args, workload, encoded, hashes, sizes):
    """Independent, bounded open-loop offers; SQLite ingestion remains observable."""
    payloads = []
    for row in workload:
        i = row["image"]
        meta = {
            "site": "B",
            "camera": row["camera"],
            "batch": args.batch,
            "seq": row["seq"],
            "sha256": hashes[i] if i is not None else None,
        }
        payloads.append(
            quality.json_bytes(
                {
                    "metadata": meta,
                    "contrast": 190 if i is not None else 70,
                    "image": encoded[i] if i is not None else None,
                }
            )
        )

    return send_paced(args, workload, payloads, hashes, sizes)


def send_paced(args, workload, payloads, hashes, sizes):
    slots = 32 if args.profile == "stress" else 16

    def send(body):
        start = time.time()
        reply = json.loads(quality.request("http://10.20.10.20:8090/camera/frame", body, "POST", timeout=15))
        if not reply.get("queued"):
            raise ValueError("source did not receive a durable local receipt")
        return {"id": reply["id"], "start": start, "end": time.time()}

    with ThreadPoolExecutor(max_workers=slots) as pool:
        print(
            json.dumps(
                {"kind": "ready", "hashes": hashes, "bytes": sizes, "source": "paced", "concurrency": slots}
            ),
            flush=True,
        )
        if args.immediate:
            epoch = time.monotonic() + 0.05
        else:
            line = sys.stdin.readline()
            if not line:
                raise RuntimeError("no input epoch")
            epoch = float(line)
        jobs = []
        for row, body in zip(workload, payloads, strict=True):
            time.sleep(max(0, epoch + row["offset"] - time.monotonic()))
            if sum(not job.done() for job in jobs) >= slots:
                raise RuntimeError(f"camera source saturated all {slots} in-flight slots")
            jobs.append(pool.submit(send, body))
        for job in jobs:
            print(json.dumps(job.result()), flush=True)


class Observer:
    """Poll a real service from one vantage. Keep failures and successful empty pages."""

    def __init__(self, batch, branch):
        self.batch, self.branch = batch, branch
        self.found, self.queries = {}, []

    def run(self, stop):
        cursor = 0
        while not stop.is_set():
            started, mono = time.time(), time.monotonic()
            url = QA_URL + urllib.parse.urlencode({"batch": self.batch, "after_rowid": cursor, "limit": 200})
            args = (["ip", "netns", "exec", "mvq-qa"] if self.branch else []) + [
                "curl",
                "--noproxy",
                "*",
                "-fsS",
                "--cacert",
                str(lab.STATE / "tls.crt"),
                "--max-time",
                "1.4",
                url,
            ]
            response = lab.command(*args, timeout=2.5, check=False)
            end = time.time()
            item = {
                "start": started,
                "end": end,
                "duration": time.monotonic() - mono,
                "code": response.returncode,
                "bytes": len(response.stdout.encode()),
                "cursor": cursor,
            }
            if not response.returncode:
                page = json.loads(response.stdout)
                if "next_cursor" not in page:
                    raise RuntimeError("archive has no incremental batch cursor")
                for row in page["records"]:
                    self.found.setdefault(row["id"], {"at": end, "stage": row["stage"]})
                cursor = page["next_cursor"]
                item["count"] = len(page["records"])
            else:
                item["error"] = response.stderr[-200:]
            self.queries.append(item)
            stop.wait(max(0.01, 0.2 - (time.monotonic() - mono)))


def publish_live(batch, run_id, scene, phase, routing, scheduler, state, hq, branch):
    current = dict(list(hq.found.items())[-100:])
    current.update(dict(list(branch.found.items())[-100:]))
    entries = {
        k: {"hq_seen": hq.found.get(k, {}).get("at"), "branch_seen": branch.found.get(k, {}).get("at")}
        for k in current
    }
    last_key = next(reversed(branch.found), None)
    qa = dict(branch.found[last_key], id=last_key) if last_key else None
    lab.save_json(
        LIVE,
        {
            "run_id": run_id,
            "batch": batch,
            "scenario": scene,
            "phase": phase,
            "route_mode": routing,
            "scheduler": scheduler,
            "first_qa": qa,
            "observed_records": len(branch.found),
            "record_times": entries,
            "updated_at": time.time(),
            "policy": state,
        },
    )


def fib_snapshot():
    lookups = {
        "metadata": ("10.20.20.11", "10.10.50.11", "lan.20"),
        "query": ("10.20.30.10", "10.10.50.11", "lan.30"),
        "image": ("10.20.20.12", "10.10.50.12", "lan.20"),
    }
    result = {}
    for role, (client, server, lan) in lookups.items():
        entry = {}
        for direction, ns, dest, src, interface in (
            ("out", "mvq-br", server, client, lan),
            ("back", "mvq-hq", client, server, "svc"),
        ):
            out = lab.command(
                "ip", "-n", ns, "-j", "route", "get", dest, "from", src, "iif", interface, check=False
            )
            if out.returncode:
                entry[direction] = {"path": "none", "message": out.stderr.strip()}
            else:
                route = json.loads(out.stdout)[0]
                entry[direction] = {
                    "path": {"wg-a": "a", "wg-b": "b"}.get(route.get("dev"), "none"),
                    "route": route,
                }
        result[role] = entry
    return {"at": time.time(), "lookups": result}


def capture_inner(folder):
    procs = []
    for name in "ab":
        args = [
            "ip",
            "netns",
            "exec",
            "mvq-br",
            "tcpdump",
            "-Z",
            "root",
            "-U",
            "-s",
            "112",
            "-i",
            "wg-" + name,
            "-w",
            str(folder / f"wg-{name}.pcap"),
            "tcp and (port 8443 or port 8444 or port 8445)",
        ]
        with (folder / f"capture-{name}.log").open("wb") as log:
            procs.append(subprocess.Popen(args, stdout=log, stderr=log))
    return procs


def packet_evidence(folder, start, end):
    ips = {
        "metadata": ("10.20.20.11", "10.10.50.11", "8443"),
        "image": ("10.20.20.12", "10.10.50.12", "8444"),
        "query": ("10.20.30.10", "10.10.50.11", "8445"),
    }
    result = {}
    for path in "ab":
        fields = [
            "frame.number",
            "frame.time_epoch",
            "ip.src",
            "ip.dst",
            "tcp.srcport",
            "tcp.dstport",
            "tcp.len",
        ]
        args = [flag for field in fields for flag in ("-e", field)]
        output = lab.command(
            "tshark",
            "-r",
            str(folder / f"wg-{path}.pcap"),
            "-Y",
            f"frame.time_epoch >= {start:.6f} && frame.time_epoch < {end:.6f} && tcp.len > 0",
            "-T",
            "fields",
            *args,
            timeout=90,
        ).stdout
        evidence = {role: {d: {"frames": 0, "first": None} for d in ("out", "back")} for role in ips}
        for line in output.splitlines():
            fields = line.split("\t")
            if len(fields) != 7:
                continue
            frame, stamp, src, dst, sp, dp, _ = fields
            for role, (client, vip, port) in ips.items():
                if (src, dst, dp) == (client, vip, port):
                    direction = "out"
                elif (src, dst, sp) == (vip, client, port):
                    direction = "back"
                else:
                    continue
                item = evidence[role][direction]
                item["frames"] += 1
                if item["first"] is None:
                    item["first"] = {"number": int(frame), "at": float(stamp)}
        result[path] = evidence
    return {"start": start, "end": end, "tunnels": result}


def expected_paths(name, routing):
    expected = dict.fromkeys(ROLES, "a")
    if name == "delay":
        expected = dict.fromkeys(ROLES, "b")
        if routing in ("split", "slo"):
            expected["image"] = "a"
    elif name == "blackout":
        expected = dict.fromkeys(ROLES, "none")
    elif name in ("backup", "a_down", "lossy"):
        expected = dict.fromkeys(ROLES, "b")
    return expected


def matches_phase(name, state, expected):
    if state.get("business_paths") != expected:
        return False
    bfd = state.get("bfd", {})
    if name in ("healthy", "delay", "returned", "a_up", "b_up"):
        return bfd.get("a") == bfd.get("b") == "up"
    if name == "b_down":
        return bfd.get("b") == "down" and bfd.get("a") == "up"
    if name in ("backup", "a_down"):
        return bfd.get("a") == "down" and bfd.get("b") == "up"
    if name == "blackout":
        return bfd.get("a") == bfd.get("b") == "down"
    return True


def phase_windows(raw):
    windows = []
    for i, event in enumerate(raw["phases"]):
        name = event["name"]
        stop = raw["phases"][i + 1]["start"] if i + 1 < len(raw["phases"]) else raw["finish"]
        expected = expected_paths(name, raw["routing"])
        stable = next(
            (
                s
                for s in raw["samples"]
                if event["end"] <= s["at"] < stop and matches_phase(name, s["policy"], expected)
            ),
            None,
        )
        windows.append(
            {
                "phase": name,
                "change_start": event["start"],
                "change_end": event["end"],
                "end": stop,
                "fib_at": stable["at"] if stable else None,
                "expected": expected,
                "bfd_at_fib": stable["policy"].get("bfd") if stable else None,
            }
        )
    return windows


def stat(v):
    return {
        "n": len(v),
        "p50_ms": round(median(v), 1) if v else None,
        "p95_ms": round(lab.percentile(v), 1) if v else None,
        "gt2s_pct": round(100 * sum(x > 2000 for x in v) / len(v), 2) if v else None,
        "max_ms": round(max(v), 1) if v else None,
    }


def summarize(raw):
    rows = raw["edge"]
    windows = phase_windows(raw)
    pristine = bool(rows) and len(rows) == raw["count"]
    keys = {r["id"] for r in rows}
    times = {name: raw["observer"][name]["found"] for name in ("hq", "branch")}
    pristine &= all(set(point) == keys for point in times.values())
    evidence = raw["integrity"]
    pristine &= evidence["keys_and_digests"] and evidence["verified"] == evidence["expected_images"]
    case = {
        "pass": bool(pristine),
        "batch": raw["batch"],
        "seed": raw["seed"],
        "routing": raw["routing"],
        "scheduler": raw["scheduler"],
        "scenario": raw["scenario"],
        "dataset": raw.get("dataset", "synthetic"),
        "industrial_sources_matched": evidence.get("industrial_sources_matched"),
        "source_views": evidence.get("source_views"),
        "original_camera_bytes": evidence.get("original_camera_bytes"),
        "retained_payload_bytes": sum(r["bytes"] for r in rows),
        "records": len(rows),
        "hashes": evidence["verified"],
        "windows": windows,
        "phases": {},
        "input_hash": raw["input_hash"],
    }

    def measure(cohort):
        value = {
            name: stat([(points[r["id"]]["at"] - r["created"]) * 1000 for r in cohort if r["id"] in points])
            for name, points in times.items()
        }
        value["ack"] = stat([(r["metadata_ack"] - r["created"]) * 1000 for r in cohort if r["metadata_ack"]])
        return value

    for w in windows:
        physical = [r for r in rows if w["change_end"] <= r["created"] < w["end"]]
        cohort = [r for r in physical if w["fib_at"] is not None and r["created"] >= w["fib_at"]]
        image_bytes = sum(
            r["bytes"]
            for r in rows
            if w["fib_at"] and r["image_ack"] and w["fib_at"] <= r["image_ack"] < w["end"]
        )
        case["phases"][w["phase"]] = {
            "from_link": measure(physical),
            "from_fib": measure(cohort),
            "first30_after_fib": measure(cohort[:30]),
            "images_acked_mbps": (
                round(image_bytes * 8 / (w["end"] - w["fib_at"]) / 1e6, 3) if w["fib_at"] else None
            ),
        }
        if not w["fib_at"]:
            case["pass"] = False
        if raw["scenario"] in ("factorial", "sensitivity") and (
            not cohort or (w["phase"] in ("backup", "returned") and len(cohort) < 30)
        ):
            case["pass"] = False
        if w["phase"] == "backup" and w["fib_at"]:
            old = [r for r in rows if r["created"] <= w["fib_at"] < r["metadata_ack"]]
            case["catch_up"] = {
                "older_pending_at_observation": len(old),
                "older_confirmed": len(old),
                "last_older_ack_s": round(max((r["metadata_ack"] - w["fib_at"] for r in old), default=0), 3),
                "oldest_total_wait_s": round(
                    max((r["metadata_ack"] - r["created"] for r in old), default=0), 3
                ),
            }
    case["drain_s"] = round(
        max(
            0,
            max(max(r["image_ack"] or 0, r["metadata_ack"]) for r in rows) - max(r["created"] for r in rows),
        ),
        3,
    )
    case["pass"] &= case["drain_s"] <= 120
    return case


def excluded_power_batches(out):
    review = out / "power-case-review.json"
    return json.loads(review.read_text())["excluded_batches"] if review.exists() else {}


def compact_summary(out, run_id, *, publish=True):
    cases, attempts = [], []
    excluded = excluded_power_batches(out)
    for path in sorted(out.glob("cases/*/attempt-*/result.json")):
        row = json.loads(path.read_text())
        item = {**row, "evidence": str(path.parent.relative_to(out))}
        reason = excluded.get(item["batch"])
        attempts.append(
            {
                "case": path.parent.parent.name,
                "batch": item["batch"],
                "pass": item["pass"],
                "included": bool(item["pass"] and not reason),
                "power_exclusion": reason,
                "evidence": item["evidence"],
            }
        )
        if item["pass"] and not reason:
            cases.append(item)
    if len({Path(x["evidence"]).parent for x in cases}) != len(cases):
        raise ValueError("more than one eligible passing attempt for a case; check the run review")
    groups = []
    for route, scheduler in MODES:
        rounds = [
            r
            for r in cases
            if r["scenario"] == "factorial" and r["routing"] == route and r["scheduler"] == scheduler
        ]
        if not rounds:
            continue

        def describe(values):
            return {
                "median": round(median(values), 3),
                "min": min(values),
                "max": max(values),
                "rounds": values,
            }

        result = {
            "routing": route,
            "scheduler": scheduler,
            "rounds": len(rounds),
            "archived": sum(r["records"] for r in rounds),
            "hashes": sum(r["hashes"] for r in rounds),
            "input_hashes": [r["input_hash"] for r in rounds],
            "drain_s": describe([r["drain_s"] for r in rounds]),
            "phases": {},
        }
        for phase in ("healthy", "delay", "blackout", "backup", "returned"):
            result["phases"][phase] = {
                who: {
                    metric: describe([r["phases"][phase]["first30_after_fib"][who][metric] for r in rounds])
                    for metric in ("p95_ms", "gt2s_pct")
                }
                for who in ("hq", "branch", "ack")
            }
            result["phases"][phase]["image_mbps"] = describe(
                [r["phases"][phase]["images_acked_mbps"] for r in rounds]
            )
        result["old_ack_after_fib_s"] = describe([r["catch_up"]["last_older_ack_s"] for r in rounds])
        groups.append(result)
    complete = len(groups) == 4 and all(row["rounds"] == 5 for row in groups)
    paired = (
        all(
            len({r["input_hash"] for r in cases if r["scenario"] == "factorial" and r["seed"] == 201 + i})
            == 1
            for i in range(5)
        )
        if complete
        else None
    )
    paths = [r for r in cases if r["scenario"] in ("delay", "hardloss")]
    sensitivity = [r for r in cases if r["scenario"] == "sensitivity"]
    source_file = out / "recovery-source.json"
    source = json.loads(source_file.read_text())["run_id"] if source_file.exists() else run_id + "Recovery"
    recovery_path = out.parent / source / "summary.json"
    recovery = json.loads(recovery_path.read_text()) if recovery_path.exists() else None
    result = {
        "run_id": run_id,
        "dataset": next(iter({r.get("dataset", "synthetic") for r in cases}), None),
        "factorial": {"pass": complete and paired, "paired_hashes": paired, "groups": groups},
        "paths": {"pass": len(paths) == 3, "cases": paths},
        "sensitivity": {
            "pass": len(sensitivity) == 2 and len({r["input_hash"] for r in sensitivity}) == 1,
            "cases": sensitivity,
        },
        "recovery": recovery,
        "attempts": attempts,
        "completed": [
            {
                "batch": r["batch"],
                "scenario": r["scenario"],
                "routing": r["routing"],
                "scheduler": r["scheduler"],
                "seed": r["seed"],
                "evidence": r["evidence"],
            }
            for r in cases
        ],
    }
    result["pass"] = bool(
        complete and paired and result["paths"]["pass"] and recovery and recovery.get("pass")
    )
    acl_file = out / "qa-vip-access.json"
    if acl_file.is_file():
        result["lan"] = {"evidence": acl_file.name, "pass": json.loads(acl_file.read_text())["pass"]}
    link_file = out / "link-checks.json"
    if link_file.is_file():
        result["link_checks"] = json.loads(link_file.read_text())
        result["pass"] &= result["link_checks"]["pass"]
    if result["dataset"] == "kolektorsdd":
        result["pass"] &= bool(
            result.get("lan", {}).get("pass") and result.get("link_checks", {}).get("pass")
        )
    if cases and all(r["scenario"] == "sensitivity" for r in cases):
        result["scope"] = "paced-source paired sensitivity"
        result["pass"] = result["sensitivity"]["pass"]
    if cases and all(r["scenario"] == "demo" for r in cases):
        result["scope"] = "continuous industrial demonstration"
        result["pass"] = len(cases) == 1 and bool(cases[0].get("san", {}).get("pass"))
    if complete and result["dataset"] == "synthetic" and not paths and not recovery:
        result["scope"] = "fixed-size paired factorial benchmark"
        result["pass"] = bool(paired)
        for unused in ("paths", "sensitivity", "recovery"):
            result.pop(unused)
    if publish:
        lab.save_json(out / "summary.json", result)
    return result


def dataset_producer(
    site, batch, count, interval=0.25, image_every=4, log=None, *, seed=None, profile="recovery"
):
    if site != "B" or log is None:
        raise ValueError("industrial recovery sender requires a B-site evidence log")
    seed = seed if seed is not None else sum(ord(c) for c in batch)
    workload = input_rows("kolektorsdd", seed, count, image_every, profile, interval)
    lab.save_json(
        log.with_suffix(".source.json"),
        {
            "dataset": "kolektorsdd",
            "batch": batch,
            "selection": "seeded stratified genuine views",
            "input": workload,
            "input_hash": quality.digest(quality.json_bytes(workload)),
        },
    )
    args = [
        "ip",
        "netns",
        "exec",
        "mvq-camera",
        "python3",
        str(Path(__file__).resolve()),
        "producer",
        "--dataset",
        "kolektorsdd",
        "--profile",
        profile,
        "--immediate",
        "--batch",
        batch,
        "--every",
        str(image_every),
        "--interval",
        str(interval),
        "--seed",
        str(seed),
        "--count",
        str(count),
    ]
    with log.open("wb") as output:
        process = subprocess.Popen(args, stdout=output, stderr=subprocess.STDOUT)
    lab.PROCESSES.append(process)
    return process


def verify_link_checks(out, run_id):
    """Repeat hard cuts, and isolate the HTB metadata class while the real B path is saturated."""
    pointer = out / "link-checks.json"
    if pointer.is_file() and json.loads(pointer.read_text()).get("pass"):
        return
    trial = 1
    while (out / f"link-checks-{trial}").exists():
        trial += 1
    folder = out / f"link-checks-{trial}"
    folder.mkdir()
    route_run = f"{run_id}-link{trial}"
    result = {
        "run_id": route_run,
        "dataset": "kolektorsdd",
        "folder": folder.name,
        "start": time.time(),
        "pass": False,
    }

    def hard_sender(site, batch, count, interval=0.25, image_every=4, log=None):
        # Four original NG frames in each 24-view trial, twenty normal frames.
        return dataset_producer(site, batch, count, interval, 6, log)

    select_modes("adaptive", "fifo")
    cameras = lab.producer
    caps = lab.capture(folder)
    try:
        lab.producer = hard_sender
        result["hard10"] = original.hard_test(route_run, folder)
    finally:
        lab.producer = cameras
        lab.clean_processes(caps)
        for path in "ab":
            lab.network("wan", path, "up")
    hard = result["hard10"]
    hard["pcap_correlated"] = original.align_pcap(folder)
    checks = []
    for file in sorted(folder.glob("hard-*-producer.source.json")):
        m = json.loads(file.read_text())
        check = check_archive(m["batch"], lab.queue_rows("branch", m["batch"]), m["input"])
        checks.append(
            {
                "batch": m["batch"],
                "count": len(check["archive"]),
                "hashes": check["verified"],
                "source_and_keys_match": check["keys_and_digests"] and check["industrial_sources_matched"],
            }
        )
    hard["source_checks"] = checks
    hard["pass"] &= hard["pcap_correlated"] == len(checks) == 10 and all(
        x["source_and_keys_match"] and x["count"] == 24 and x["hashes"] == 4 for x in checks
    )
    lab.save_json(folder / "checks.json", result)
    select_modes("adaptive", "fifo")
    lab.network("wan", "a", "down")
    records = []
    try:
        lab.wait_for(
            lambda: read_policy().get("business_paths") == dict.fromkeys(ROLES, "b"),
            15,
            "backup did not converge",
        )
        for seed, modes in ((271, ("off", "on")), (272, ("on", "off"))):
            for mode in modes:
                batch = f"{route_run}-q{seed}{mode}"
                path = folder / f"{batch}.jsonl"
                lab.network("qos", mode)
                time.sleep(1)

                def counters():
                    return lab.command(
                        "ip", "netns", "exec", "mvq-br", "tc", "-s", "class", "show", "dev", "wg-b"
                    ).stdout

                before = counters()
                started = time.time()
                sender = dataset_producer("B", batch, 96, 0.18, 3, path, seed=seed, profile="stress")
                lab.finish(sender, 42)
                pending = lab.edge_data("branch", batch)["pending"]
                lab.wait_drained(batch, 96, 105)
                rows = lab.queue_rows("branch", batch)
                check = check_archive(
                    batch, rows, json.loads(path.with_suffix(".source.json").read_text())["input"]
                )
                start, end = rows[0]["created"] + 3, rows[-1]["created"] - 1
                cohort = [r for r in rows if start <= r["created"] < end]
                p95 = stat([(r["metadata_ack"] - r["created"]) * 1000 for r in cohort])["p95_ms"]
                image_rate = (
                    sum(r["bytes"] for r in rows if r["image_ack"] and start <= r["image_ack"] < end)
                    * 8
                    / (end - start)
                    / 1e6
                )
                after = counters()

                def meta_bytes(data):
                    found = re.search(r"^class htb 1:20 [^\n]*\n\s*Sent (\d+) bytes", data, re.MULTILINE)
                    if found is None:
                        raise ValueError("missing HTB 1:20 byte counter")
                    return int(found[1])

                class_bytes = meta_bytes(after) - meta_bytes(before)
                passed = (
                    check["keys_and_digests"]
                    and check["industrial_sources_matched"]
                    and check["verified"] == 64
                    and (class_bytes > 0 if mode == "on" else class_bytes == 0)
                )
                row = {
                    "batch": batch,
                    "seed": seed,
                    "mode": mode,
                    "start": started,
                    "end": time.time(),
                    "n_window": len(cohort),
                    "meta_p95_ms": p95,
                    "image_mbps": round(image_rate, 4),
                    "pending_at_sender_end": pending,
                    "meta_class_bytes": class_bytes,
                    "hashes": check["verified"],
                    "pass": bool(passed),
                }
                records.append(row)
                lab.save_json(
                    folder / f"{batch}-result.json",
                    {
                        **row,
                        "measurement_window": [start, end],
                        "before_tc": before,
                        "after_tc": after,
                        "rows": rows,
                        "source_labels_and_keys": check["keys_and_digests"],
                    },
                )
                lab.mark(f"QoS {mode} 工业批次 {batch} 通过源数据校验，元数据 P95 {p95:.0f} ms", batch=batch)
    finally:
        lab.network("qos", "on")
        lab.network("wan", "a", "up")
    qgroups = {
        mode: {
            field: median([r[field] for r in records if r["mode"] == mode])
            for field in ("meta_p95_ms", "image_mbps", "pending_at_sender_end", "meta_class_bytes")
        }
        for mode in ("off", "on")
    }
    result["qos"] = {
        "pass": len(records) == 4 and all(r["pass"] for r in records),
        "rounds": records,
        "groups": qgroups,
        "target_lower_p95_and_images_flow": qgroups["on"]["meta_p95_ms"] < qgroups["off"]["meta_p95_ms"]
        and qgroups["on"]["image_mbps"] > 0,
    }
    result["pass"] = bool(hard["pass"] and result["qos"]["pass"])
    result["end"] = time.time()
    lab.save_json(folder / "checks.json", result)
    lab.save_json(pointer, result)
    if not result["pass"]:
        raise RuntimeError(f"hard-cut or traffic-class functional check incomplete: {folder}")


def verify_recovery(out, run_id, dataset):
    attempt = 1
    while True:
        recovery = run_id + "Recovery" + (str(attempt) if attempt > 1 else "")
        previous = out.parent / recovery
        if not previous.exists():
            break
        summary = previous / "summary.json"
        previous_summary = json.loads(summary.read_text()) if summary.is_file() else {}
        if previous_summary.get("pass") and previous_summary.get("dataset", "synthetic") == dataset:
            lab.save_json(out / "recovery-source.json", {"run_id": recovery})
            return
        attempt += 1
    lab.save_json(out / "recovery-source.json", {"run_id": recovery})
    # Reuse the real power/path/transaction checks and swap only the camera input.
    original_camera = lab.producer
    try:
        if dataset == "kolektorsdd":
            lab.producer = dataset_producer
        status = original.verify(recovery, True)
    finally:
        lab.producer = original_camera
    if not status and dataset == "kolektorsdd":
        checks = []
        for path in sorted((out.parent / recovery).glob("*.source.json")):
            manifest = json.loads(path.read_text())
            batch = manifest["batch"]
            outcome = check_archive(batch, lab.queue_rows("branch", batch), manifest["input"])
            checks.append(
                {
                    "batch": batch,
                    "source_manifest": path.name,
                    "pass": outcome["keys_and_digests"] and outcome["industrial_sources_matched"],
                    "archived": len(outcome["archive"]),
                    "hashes": outcome["verified"],
                }
            )
            if batch == recovery + "-replay":
                code = (
                    "import json,sqlite3,sys; "
                    "c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True); "
                    "print(json.dumps(c.execute('SELECT id,metadata,sha FROM records WHERE batch=? ORDER BY id',"
                    "(sys.argv[2],)).fetchall()))"
                )
                restored = json.loads(
                    lab.remote(
                        shlex.join(["sudo", "python3", "-c", code, f"/tmp/{recovery}-restored.sqlite", batch])
                    )
                )
                projection = {r["id"]: (r["source"], r["verdict"], r["sha256"]) for r in outcome["archive"]}
                snapshot = {}
                for key, metadata, sha in restored:
                    record = json.loads(metadata)
                    snapshot[key] = (record["source"], record["verdict"], sha)
                checks[-1]["restored_labels_keys_and_hashes"] = snapshot == projection
                checks[-1]["pass"] &= bool(snapshot) and snapshot == projection
                lab.save_json(out.parent / recovery / "restored-industrial-keys.json", snapshot)
        source_summary = out.parent / recovery / "summary.json"
        verified = json.loads(source_summary.read_text())
        verified.update(
            {
                "dataset": dataset,
                "industrial_checks": checks,
                "pass": len(checks) == 3 and all(c["pass"] for c in checks),
            }
        )
        lab.save_json(source_summary, verified)
        status = 0 if verified["pass"] else 1
    compact_summary(out, run_id)
    if status:
        raise RuntimeError(f"recovery tests incomplete: {recovery}")


def verify_qa_acl(out, run_id):
    file = out / "qa-vip-access.json"
    review = out / "power-case-review.json"
    repeat = review.exists() and json.loads(review.read_text()).get("repeat_lan")
    folder = out / ("lan-power-recheck-01" if repeat else "lan")
    capture = folder / "qa-vip-access.pcap"
    relative_capture = capture.relative_to(out).as_posix()
    existing = json.loads(file.read_text()) if file.exists() else {}
    if existing.get("pass") and existing.get("pcap") == relative_capture:
        return
    started = time.time()
    folder.mkdir(exist_ok=True)
    with (folder / "capture.log").open("wb") as log:
        proc = subprocess.Popen(
            [
                "ip",
                "netns",
                "exec",
                "mvq-br",
                "tcpdump",
                "-Z",
                "root",
                "-U",
                "-s",
                "128",
                "-i",
                "lan.30",
                "-w",
                str(capture),
                "tcp",
            ],
            stdout=log,
            stderr=log,
        )
    time.sleep(0.15)
    checks = {}
    try:
        for role, url, counter in (
            ("query", QA_URL + urllib.parse.urlencode({"batch": run_id, "after_rowid": 0}), None),
            ("metadata", "https://10.10.50.11:8443/health", "other"),
            ("image", "https://10.10.50.12:8444/health", "other"),
            ("camera", "http://10.20.10.10:8090/health", "camera"),
            ("storage", "http://10.110.10.20:3260/", "san"),
        ):
            before = lab.status()["qa_denied"]
            result = lab.probe("mvq-qa", url)
            after = lab.status()["qa_denied"]
            passed = (
                result["code"] == 0
                if counter is None
                else result["code"] != 0 and after[counter] > before[counter]
            )
            checks[role] = {"pass": passed, "url": url, "curl": result, "before": before, "after": after}
    finally:
        lab.clean_processes([proc])
    result = {
        "pass": all(r["pass"] for r in checks.values()),
        "checks": checks,
        "pcap": relative_capture,
        "start": started,
        "end": time.time(),
    }
    lab.save_json(file, result)
    if not result["pass"]:
        raise RuntimeError(f"ACL acceptance incomplete: {file}")


def retain_observation(raw):
    if os.name != "posix" or not lab.STATE.is_dir():
        return
    folder = lab.STATE / "observations"
    folder.mkdir(exist_ok=True)
    hq = raw["observer"]["hq"]["found"]
    branch = raw["observer"]["branch"]["found"]
    lab.save_json(
        folder / (raw["batch"] + ".json"),
        {
            "batch": raw["batch"],
            "scheduler": raw["scheduler"],
            "record_times": {
                key: {"hq_seen": hq.get(key, {}).get("at"), "branch_seen": branch.get(key, {}).get("at")}
                for key in sorted(hq.keys() | branch.keys())
            },
        },
    )


def analyze_completed(out, run_id):
    """Derive paired effects and queue/request timings exclusively from saved traces."""
    result = compact_summary(out, run_id, publish=False)
    controls = defaultdict(dict)
    events = lab.STATE / "events.jsonl"
    if events.is_file():
        for line in events.read_text(errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            batch = event.get("batch") or ""
            if not batch.startswith(run_id + "-"):
                continue
            detail = event.get("detail", "")
            if detail.startswith("实测 "):
                controls[batch]["control_start"] = event["at"]
            elif re.fullmatch(r"\S+ 归档 \d+ 条，校验 \d+ 张", detail):
                controls[batch]["control_end"] = event["at"]
    pairs = defaultdict(dict)
    timing = []
    inputs = []
    intervals = []
    for item in result["completed"]:
        folder = out / item["evidence"]
        raw = json.loads((folder / "trace.json").read_text())
        retain_observation(raw)
        case = json.loads((folder / "result.json").read_text())
        control_file = folder / "control-window.json"
        if not control_file.exists() and len(controls[case["batch"]]) == 2:
            lab.save_json(control_file, controls[case["batch"]])
        control = json.loads(control_file.read_text()) if control_file.exists() else {}
        queries = [q for observer in raw["observer"].values() for q in observer["queries"]]
        intervals.append(
            {
                "batch": case["batch"],
                "scenario": case["scenario"],
                **control,
                "first_query_start": min(q["start"] for q in queries),
                "first_planned_offer": raw["phases"][0]["start"],
                "last_enqueue": max(r["created"] for r in raw["edge"]),
                "last_durable_ack": max(max(r["metadata_ack"], r["image_ack"] or 0) for r in raw["edge"]),
                "last_query_end": max(q["end"] for q in queries),
            }
        )
        manifest = json.loads((folder / "manifest.json").read_text())["input"]
        produced = [json.loads(s) for s in (folder / "producer.jsonl").read_text().splitlines()]
        digests = produced[0]["hashes"]
        source = raw["integrity"]["origin_sha256"]
        canonical = []
        jitter = []
        ingress = []
        planned = {}
        actual_enqueues = {row["id"]: row["created"] for row in raw["edge"]}
        for item, sent in zip(manifest, produced[1:], strict=True):
            key = f"B/{item['camera']}/{case['batch']}/{item['seq']}"
            expected_sha = digests[item["image"]] if item["image"] is not None else None
            if sent["id"] != key or source[key] != expected_sha:
                raise ValueError(f"input replay differs for {key}")
            canonical.append([item["seq"], item["offset"], item["camera"], expected_sha, item.get("source")])
            planned[key] = raw["phases"][0]["start"] + item["offset"]
            jitter.append(1000 * (sent["start"] - planned[key]))
            ingress.append(1000 * (actual_enqueues[key] - planned[key]))
        inputs.append(
            {
                "batch": case["batch"],
                "seed": case["seed"],
                "scenario": case["scenario"],
                "actual_input_hash": quality.digest(quality.json_bytes(canonical)),
                "dispatch_jitter_p95_ms": round(lab.percentile(jitter), 2),
                "dispatch_jitter_max_ms": round(max(jitter), 2),
                "enqueue_lag_p95_ms": round(lab.percentile(ingress), 2),
                "enqueue_lag_max_ms": round(max(ingress), 2),
            }
        )
        if case["scenario"] == "factorial":
            pairs[case["seed"]][(case["routing"], case["scheduler"])] = case
        dispatch = defaultdict(list)
        image_keys = set()
        for event in raw["dispatch"]:
            if event.get("kind") == "metadata_dispatch":
                if event["scheduler"] != case["scheduler"]:
                    raise ValueError(f"wrong metadata scheduler observed for {event['id']}")
                dispatch[event["id"]].append(event)
            elif event.get("kind") == "image_admission":
                if event["mode"] != "constant" or event["rate_mbps"] != 8.0:
                    raise ValueError(f"wrong image admission budget observed for {event['id']}")
                image_keys.add(event["id"])
        if image_keys != {k for k, v in source.items() if v is not None} or set(dispatch) != set(source):
            raise ValueError(f"incomplete admission or dispatch evidence for {case['batch']}")
        inputs[-1]["image_admission_keys_8mbps"] = len(image_keys)
        inputs[-1]["dispatch_keys_in_selected_scheduler"] = len(dispatch)
        hq = raw["observer"]["hq"]["found"]
        br = raw["observer"]["branch"]["found"]
        timeline = []
        for row in raw["edge"]:
            key = row["id"]
            attempts = [e for e in dispatch[key] if e["at"] <= row["metadata_ack"]]
            first = attempts[0] if attempts else {}
            last = attempts[-1] if attempts else {}
            timeline.append(
                {
                    "id": key,
                    "planned": planned[key],
                    "enqueue": row["created"],
                    "first_dispatch": first.get("at"),
                    "last_dispatch": last.get("at"),
                    "metadata_ack": row["metadata_ack"],
                    "hq_first_seen": hq[key]["at"],
                    "branch_first_seen": br[key]["at"],
                    "image_ack": row["image_ack"],
                    "attempts_observed": len(attempts),
                    "final_queue": last.get("cohort"),
                    "scheduler_cutoff": last.get("cutoff"),
                }
            )
        with (folder / "record-timeline.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(timeline[0]))
            writer.writeheader()
            writer.writerows(timeline)
        w = next((w for w in case["windows"] if w["phase"] == "backup"), None)
        if not w:
            continue
        relevant = [r for r in timeline if w["fib_at"] <= r["enqueue"] < w["end"]][:30]
        by_offer = sorted(
            (r for r in timeline if w["fib_at"] <= r["planned"] < w["end"]), key=lambda r: r["planned"]
        )[:30]

        def duration(x, y):
            return stat([(r[y] - r[x]) * 1000 for r in relevant if r[x] is not None and r[y] is not None])

        timing.append(
            {
                "batch": case["batch"],
                "seed": case["seed"],
                "routing": case["routing"],
                "scheduler": case["scheduler"],
                "n_first_dispatch_seen": sum(r["first_dispatch"] is not None for r in relevant),
                "queue_to_first_dispatch": duration("enqueue", "first_dispatch"),
                "last_dispatch_to_ack": duration("last_dispatch", "metadata_ack"),
                "hq_minus_ack": duration("metadata_ack", "hq_first_seen"),
                "branch_minus_hq": duration("hq_first_seen", "branch_first_seen"),
                "backup_enqueues_per_second": round(
                    sum(w["fib_at"] <= r["enqueue"] < w["end"] for r in timeline) / (w["end"] - w["fib_at"]),
                    3,
                ),
                "backup_metadata_acks_per_second": round(
                    sum(w["fib_at"] <= r["metadata_ack"] < w["end"] for r in timeline)
                    / (w["end"] - w["fib_at"]),
                    3,
                ),
                "planned_to_hq_same_enqueued_cohort": duration("planned", "hq_first_seen"),
                "planned_to_branch_same_enqueued_cohort": duration("planned", "branch_first_seen"),
                "planned_to_hq_first30_offered": stat(
                    [(r["hq_first_seen"] - r["planned"]) * 1000 for r in by_offer]
                ),
                "planned_to_branch_first30_offered": stat(
                    [(r["branch_first_seen"] - r["planned"]) * 1000 for r in by_offer]
                ),
            }
        )
    contrasts = []
    queue_costs = []
    for name, base, new in (
        ("combined", ("adaptive", "fifo"), ("split", "weighted")),
        ("split_with_fifo", ("adaptive", "fifo"), ("split", "fifo")),
        ("split_with_weighted", ("adaptive", "weighted"), ("split", "weighted")),
        ("weighted_on_single", ("adaptive", "fifo"), ("adaptive", "weighted")),
        ("weighted_on_split", ("split", "fifo"), ("split", "weighted")),
    ):
        cost = []
        for seed, group in sorted(pairs.items()):
            if base in group and new in group:
                b, n = group[base], group[new]
                cost.append(
                    {
                        "seed": seed,
                        "last_old_ack_delta_s": round(
                            n["catch_up"]["last_older_ack_s"] - b["catch_up"]["last_older_ack_s"], 3
                        ),
                        "drain_delta_s": round(n["drain_s"] - b["drain_s"], 3),
                    }
                )
        if cost:
            queue_costs.append(
                {
                    "contrast": name,
                    "paired": cost,
                    **{
                        k: {
                            "median": median(x[k] for x in cost),
                            "min": min(x[k] for x in cost),
                            "max": max(x[k] for x in cost),
                        }
                        for k in ("last_old_ack_delta_s", "drain_delta_s")
                    },
                }
            )
        for phase in ("delay", "backup", "returned"):
            for observer in ("hq", "branch", "ack"):
                diffs = []
                for seed, group in sorted(pairs.items()):
                    if base not in group or new not in group:
                        continue

                    def read(mode):
                        return group[mode]["phases"][phase]["first30_after_fib"][observer]

                    b, n = read(base), read(new)
                    diffs.append(
                        {
                            "seed": seed,
                            "p95_delta_ms": round(n["p95_ms"] - b["p95_ms"], 1),
                            "gt2s_delta_pp": round(n["gt2s_pct"] - b["gt2s_pct"], 2),
                        }
                    )
                if diffs:
                    contrasts.append(
                        {
                            "contrast": name,
                            "phase": phase,
                            "observer": observer,
                            "paired": diffs,
                            "median_p95_delta_ms": median(d["p95_delta_ms"] for d in diffs),
                            "p95_delta_range_ms": [
                                min(d["p95_delta_ms"] for d in diffs),
                                max(d["p95_delta_ms"] for d in diffs),
                            ],
                            "median_gt2s_delta_pp": median(d["gt2s_delta_pp"] for d in diffs),
                        }
                    )
    lab.save_json(
        out / "paired-analysis.json",
        {
            "definition": "new minus baseline within the same input seed",
            "contrasts": contrasts,
            "recovery_timing": timing,
            "queue_costs": queue_costs,
            "replayed_workloads": inputs,
            "same_payload_and_arrival_plan_within_each_block": all(
                len(
                    {
                        r["actual_input_hash"]
                        for r in inputs
                        if r["scenario"] == "factorial" and r["seed"] == seed
                    }
                )
                == 1
                for seed in pairs
            ),
        },
    )
    lab.save_json(
        out / "measurement-windows.json",
        {
            "run_id": run_id,
            "clock": "WSL host Unix seconds; all clients share this clock",
            "cases": intervals,
        },
    )
    return result


def verify_case(out, run_id, scenario, tag, route, scheduler, seed, dataset="synthetic"):
    dest = out / "cases" / tag
    dest.mkdir(exist_ok=True, parents=True)
    excluded = excluded_power_batches(out)
    for prior in dest.glob("attempt-*/result.json"):
        previous = json.loads(prior.read_text())
        if previous.get("dataset", "synthetic") != dataset:
            raise ValueError("use a different run ID for a different input dataset")
        if previous.get("pass") and previous.get("batch") not in excluded:
            return
    attempt = 1 + max((int(p.name.split("-")[-1]) for p in dest.glob("attempt-*")), default=0)
    folder = dest / f"attempt-{attempt:02}"
    folder.mkdir()
    batch = f"{run_id}-{tag}-{attempt}"
    lab.mark(f"实测 {tag} · {route}/{scheduler}", batch=batch)
    try:
        result = run_case(folder, run_id, batch, route, scheduler, scenario, seed, dataset)
    except Exception as exc:
        result = {
            "batch": batch,
            "scenario": scenario,
            "routing": route,
            "scheduler": scheduler,
            "seed": seed,
            "pass": False,
            "dataset": dataset,
            "error": str(exc),
            "stderr": str(getattr(exc, "stderr", ""))[-1200:],
        }
        lab.save_json(folder / "result.json", result)
        compact_summary(out, run_id)
        raise
    lab.save_json(folder / "result.json", result)
    compact_summary(out, run_id)
    if not result["pass"]:
        raise RuntimeError(f"acceptance assertions failed in {folder/'result.json'}")
    lab.mark(f"{tag} 归档 {result['records']} 条，校验 {result['hashes']} 张", batch=batch)


def dataset_fingerprint(dataset):
    if dataset == "kolektorsdd-oof":
        import industrial_workload
        return quality.digest(industrial_workload.MANIFEST.read_bytes() + industrial_workload.PREDICTIONS.read_bytes())
    if dataset == "kolektorsdd":
        return quality.digest((Path(__file__).parent / "data" / "kolektorsdd" / "manifest.json").read_bytes())
    return quality.digest(quality.json_bytes([make_workload(201, ROUND_COUNT, 8), INTERVAL]))


def ingress_environment():
    with sqlite3.connect(f"file:{lab.STATE / 'branch.sqlite'}?mode=ro", uri=True) as db:
        schema = db.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE tbl_name='records' AND sql IS NOT NULL ORDER BY type,name"
        ).fetchall()
        query = (
            "SELECT COALESCE(SUM(LENGTH(image)),0) FROM records WHERE sha IS NOT NULL AND image_ack IS NULL"
        )
        plan = db.execute("EXPLAIN QUERY PLAN " + query).fetchall()
    return {
        "schema_sha256": quality.digest(quality.json_bytes(schema)),
        "records_schema": schema,
        "pending_bytes_plan": plan,
        "source_slots": {"normal": 16, "stress": 32},
        "warm_up": "both BFD sessions up; paired service FIBs on A; empty edge outbox; image budget settled at 8 Mb/s; 2.6 s quiet period; both QA readers complete HTTPS before first scheduled frame",
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command", choices=["run", "producer"], nargs="?", default="run")
    cli.add_argument("--run-id")
    cli.add_argument(
        "--suite",
        choices=["factorial", "paths", "recovery", "all", "summary", "demo", "sensitivity", "linkchecks"],
        default="all",
    )
    cli.add_argument("--blocks", type=int, nargs="+", choices=range(1, 6), default=range(1, 6))
    cli.add_argument("--batch")
    cli.add_argument("--count", type=int)
    cli.add_argument("--every", type=int)
    cli.add_argument("--seed", type=int)
    cli.add_argument("--strict-source", action="store_true")
    cli.add_argument("--dataset", choices=("synthetic", "kolektorsdd", "kolektorsdd-oof"))
    cli.add_argument("--profile", choices=("normal", "stress", "recovery"), default="normal")
    cli.add_argument("--interval", type=float, default=INTERVAL)
    cli.add_argument("--immediate", action="store_true")
    args = cli.parse_args()
    # Old camera invocations did not pass a dataset. The public verifier defaults to industrial input.
    args.dataset = args.dataset or ("synthetic" if args.command == "producer" else "kolektorsdd")
    if args.command == "producer":
        produce(args)
        return
    if args.dataset == "kolektorsdd-oof":
        cli.error("use trials_v3/campaign.py for registered prediction replay")
    if not args.run_id:
        if args.suite == "summary":
            args.run_id = "MVQPowerIndexed" if args.dataset == "kolektorsdd" else "MVQClassFinal"
        else:
            args.run_id = time.strftime("MVQ%Y%m%dT%H%M%S") + f"-{time.time_ns() // 1_000_000 % 1000:03d}"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,27}", args.run_id):
        cli.error("run-id must be 1–27 ASCII letters, digits, _ or -")
    out = original.EVIDENCE / "runs" / args.run_id
    out.mkdir(exist_ok=True, parents=True)
    if args.suite == "summary":
        result = analyze_completed(out, args.run_id)
        if result.get("pass"):
            lab.save_json(out / "summary.json", result)
        print(json.dumps({"cases": len(result["completed"]), "pass": result["pass"]}))
        return
    if os.geteuid():
        cli.error("run as root in the isolated WSL lab")
    env = out / "measurement-environment.json"
    ingress = ingress_environment()
    fingerprint = dataset_fingerprint(args.dataset)
    if env.exists():
        saved = json.loads(env.read_text())
        if (
            saved.get("dataset") != args.dataset
            or saved.get("dataset_fingerprint") != fingerprint
            or saved.get("edge_ingress", {}).get("schema_sha256") != ingress["schema_sha256"]
        ):
            cli.error(
                "existing measurements use a different or unrecorded edge schema or dataset; use a new run-id or the read-only summary"
            )
    else:
        lab.save_json(
            env,
            {
                "observed_at": time.time(),
                "edge_ingress": ingress,
                "dataset_fingerprint": fingerprint,
                "kernel": lab.command("uname", "-r").stdout.strip(),
                "versions": lab.command(
                    "dpkg-query", "-W", "frr", "wireguard-tools", "nftables", "tcpdump", "tshark"
                ).stdout,
                "hq_route": json.loads(lab.command("ip", "-j", "route", "get", "10.10.50.11").stdout),
                "branch_route": json.loads(
                    lab.command("ip", "-n", "mvq-qa", "-j", "route", "get", "10.10.50.11").stdout
                ),
                "htb": {
                    router: {
                        n: lab.command(
                            "ip", "netns", "exec", router, "tc", "class", "show", "dev", "wg-" + n
                        ).stdout
                        for n in "ab"
                    }
                    for router in ("mvq-br", "mvq-hq")
                },
                "clock": "edge sqlite, curl start/end and network observations all use the same WSL host wall clock",
                "qa_poll_target_s": 0.2,
                "qa_timeout_s": 1.4,
                "image_budget_mbps": 8.0,
                "image_workers": 6,
                "metadata_workers": 1,
                "arrival_interval_s": INTERVAL,
                "factorial_count": 399 if args.dataset == "kolektorsdd" else ROUND_COUNT,
                "dataset": args.dataset,
                "factorial_fault_schedule": ROUND_FAULTS,
                "first30": "first 30 new records by enqueue time after an observed valid service FIB",
                "image_window_rate": "sum of source image payloads with durable ACK in the observed phase / phase duration",
                "observed_commands": "provider update start and end are retained; route confirmation uses recorded kernel lookup",
            },
        )
    if args.suite == "demo":
        verify_case(out, args.run_id, "demo", "show", "split", "weighted", 201, args.dataset)
        return
    if args.suite == "sensitivity":
        for route, scheduler in (("adaptive", "fifo"), ("split", "weighted")):
            verify_case(
                out,
                args.run_id,
                "sensitivity",
                f"pace-{route[0]}{scheduler[0]}",
                route,
                scheduler,
                206,
                args.dataset,
            )
        analyze_completed(out, args.run_id)
        return
    if args.suite in ("factorial", "all"):
        for block in args.blocks:
            for index in ORDERS[block - 1]:
                route, scheduler = MODES[index]
                verify_case(
                    out,
                    args.run_id,
                    "factorial",
                    f"b{block}-{route[0]}{scheduler[0]}",
                    route,
                    scheduler,
                    200 + block,
                    args.dataset,
                )
    if args.suite in ("paths", "all"):
        verify_qa_acl(out, args.run_id)
        for route in ("adaptive", "split"):
            verify_case(out, args.run_id, "delay", "delay-" + route, route, "fifo", 177, args.dataset)
        verify_case(out, args.run_id, "hardloss", "path-faults", "split", "weighted", 188, args.dataset)
    if args.suite in ("recovery", "all"):
        verify_recovery(out, args.run_id, args.dataset)
    if args.suite in ("linkchecks", "all") and args.dataset == "kolektorsdd":
        verify_link_checks(out, args.run_id)
    result = analyze_completed(out, args.run_id)
    if args.suite in ("all", "linkchecks"):
        lab.save_json(out / "summary.json", result)
    print(
        json.dumps({"run_id": args.run_id, "cases": len(result["completed"]), "pass": result["pass"]}),
        flush=True,
    )


def check_archive(batch, rows, expected):
    # Read-only control-plane verification happens after timed data collection.
    url = "/v2/batch?" + urllib.parse.urlencode({"batch": batch, "limit": 500})
    received = json.loads(lab.get_archive(url))["records"]
    with quality.db(lab.STATE / "branch.sqlite") as db:
        origin = {r["id"]: r["sha"] for r in db.execute("SELECT id,sha FROM records WHERE batch=?", (batch,))}
    archived = {r["id"]: r["sha256"] for r in received}
    stats = lab.summary_for(batch, verify=True)
    expected_images = sum(row["image"] is not None for row in expected)
    labels_match = None
    if expected and "source" in expected[0]:
        expected_source = {f"B/{r['camera']}/{batch}/{r['seq']}": r["source"] for r in expected}
        labels_match = len(received) == len(expected_source)
        for row in received:
            source = expected_source.get(row["id"], {})
            stored = row.get("source", {})
            labels_match &= (
                bool(source)
                and stored.get("dataset") == "KolektorSDD"
                and row["verdict"] == source["verdict"]
                and all(stored.get(field) == source.get(field) for field in ("id", "sha256", "mask_sha256"))
                and row["sha256"] == (source["sha256"] if source["verdict"] == "NG" else None)
            )
    return {
        "keys_and_digests": origin == archived
        and len(origin) == len(expected) == len(rows)
        and len(received) == len(archived)
        and all(r["stage"] == "complete" for r in received)
        and labels_match is not False,
        "industrial_sources_matched": labels_match,
        "source_views": len({r["source"]["id"] for r in expected}) if labels_match is not None else None,
        "original_camera_bytes": (
            sum(r["source"]["bytes"] for r in expected) if labels_match is not None else None
        ),
        "expected_images": expected_images,
        "verified": stats["hash_ok"],
        "archive": received,
        "origin_sha256": origin,
    }


def trimmed_state(policy):
    return {
        k: policy.get(k)
        for k in (
            "mode",
            "reason",
            "active_path",
            "business_paths",
            "bfd",
            "bgp",
            "paths",
            "metadata_recovered_at",
            "updated_at",
        )
    }


def demo_san(batch, folder):
    before = lab.san_snapshot()
    fault = time.time()
    evidence = {"injected_at": fault, "before": before, "pass": False}
    try:
        lab.storage("path", "a", "down")
        lab.mark("现场切断 SAN A，观察同一批次从 SAN B 写入", batch=batch)
        evidence["degraded"] = lab.wait_for(
            lambda: lab.san_degraded("a"), 25, "SAN A did not report degraded"
        )
        degraded = time.time()
        evidence["degraded_at"] = degraded

        def durable():
            return next(
                (
                    r
                    for r in lab.queue_rows("branch", batch)
                    if r["created"] >= degraded and r["metadata_ack"]
                ),
                None,
            )

        row = lab.wait_for(durable, 35, "no post-degradation new record received durable confirmation")
        evidence["new_record"] = row
        evidence["new_ack_after_fault_s"] = round(row["metadata_ack"] - fault, 4)
        lab.mark(f"SAN B 在单路径期间确认新记录 {row['id']}", batch=batch)
        # Give the projector several frames of the verified one-path state.
        time.sleep(4)
    finally:
        evidence["repair_at"] = time.time()
        lab.storage("path", "a", "up")
        lab.wait_for(lab.san_ready, 25, "SAN did not return to two ready paths")
        evidence["restored"] = lab.san_snapshot()
        evidence["restored_at"] = time.time()
        evidence["pass"] = "new_record" in evidence and all(
            p["up"] for p in evidence["restored"]["paths"].values()
        )
        lab.save_json(folder / "san-live.json", evidence)
        lab.mark("SAN A/B 两条路径恢复就绪", batch=batch)
    return evidence


def run_case(folder, run_id, batch, routing, scheduler, scenario, seed, dataset):
    count, every, faults = {
        "factorial": (ROUND_COUNT, 8, ROUND_FAULTS),
        "sensitivity": (ROUND_COUNT, 8, ROUND_FAULTS),
        "delay": (232, 3, DELAY_FAULTS),
        "hardloss": (394, 8, HARD_FAULTS),
        "demo": (399, 8, ROUND_FAULTS),
    }[scenario]
    if dataset in ("kolektorsdd", "kolektorsdd-oof") and scenario in ("factorial", "sensitivity"):
        count = 399
    profile = "stress" if dataset == "kolektorsdd" and scenario == "delay" else "normal"
    interval = 0.24 if scenario == "demo" else INTERVAL
    if len(batch) > 48:
        raise ValueError("batch exceeds the existing 48-character API limit")
    select_modes(routing, scheduler)
    hq, branch = Observer(batch, False), Observer(batch, True)
    workload = input_rows(dataset, seed, count, every, profile, interval)
    raw = {
        "batch": batch,
        "routing": routing,
        "scheduler": scheduler,
        "scenario": scenario,
        "dataset": dataset,
        "input_profile": profile,
        "seed": seed,
        "count": count,
        "image_every": every,
        "interval": interval,
        "input_hash": quality.digest(quality.json_bytes(workload)),
        "phases": [],
        "samples": [],
        "fib_snapshots": [],
    }
    lab.save_json(folder / "manifest.json", {"input": workload, "input_hash": raw["input_hash"]})
    captures = (
        capture_inner(folder) if scenario != "factorial" or (routing == "split" and seed == 201) else []
    )
    cmds = [
        "ip",
        "netns",
        "exec",
        "mvq-camera",
        "python3",
        str(Path(__file__).resolve()),
        "producer",
        "--batch",
        batch,
        "--count",
        str(count),
        "--every",
        str(every),
        "--seed",
        str(seed),
        "--dataset",
        dataset,
        "--profile",
        profile,
        "--interval",
        str(interval),
    ]
    if scenario == "sensitivity":
        cmds.append("--strict-source")
    stop = threading.Event()
    pool = ThreadPoolExecutor(max_workers=3 if scenario == "demo" else 2)
    san_job = None
    futures = [pool.submit(o.run, stop) for o in (hq, branch)]
    log_file = folder / "producer.jsonl"
    time_start = time.time()
    log = (lab.STATE / "branch.jsonl").open()
    log.seek(0, 2)
    try:
        with log_file.open("w", encoding="utf-8") as output:
            camera = subprocess.Popen(cmds, stdin=subprocess.PIPE, stdout=output, stderr=output, text=True)
        try:
            lab.wait_for(
                lambda: '"ready"' in log_file.read_text(errors="replace") or camera.poll() is not None,
                60 if dataset != "synthetic" else 15,
                "camera did not prepare deterministic input",
            )
            if camera.poll() is not None:
                raise RuntimeError(log_file.read_text()[-1200:])
            for future in futures:
                if future.done():
                    future.result()
            # Prewarm TLS and validate both independent readers before the timed input.
            lab.wait_for(
                lambda: all(o.queries and o.queries[-1]["code"] == 0 for o in (hq, branch)),
                10,
                "one QA observer cannot query the VIP",
            )
            epoch = time.monotonic() + 0.3
            start = time.time() + epoch - time.monotonic()
            camera.stdin.write(f"{epoch}\n")
            camera.stdin.close()
            raw["phases"].append({"name": "healthy", "start": start, "end": start})
            pos = 0
            phase = "healthy"
            snap_at = start + 2
            next_live = 0
            done_at = None
            while time.monotonic() < epoch + (count - 1) * interval + 130:
                for future in futures:
                    if future.done():
                        future.result()
                now = time.monotonic()
                if pos < len(faults) and now >= epoch + faults[pos][0]:
                    _, phase, updates = faults[pos]
                    begin = time.time()
                    commands = []
                    for path, state in updates:
                        begin_cmd = time.time()
                        lab.network("wan", path, state)
                        commands.append(
                            {"path": path, "state": state, "start": begin_cmd, "end": time.time()}
                        )
                    raw["phases"].append(
                        {"name": phase, "start": begin, "end": time.time(), "commands": commands}
                    )
                    if scenario == "demo":
                        action = {
                            "delay": "A 线已注入持续时延",
                            "blackout": "A、B 双线已注入黑洞",
                            "backup": "已解除 B 线黑洞",
                            "returned": "已解除 A 线黑洞",
                        }[phase]
                        lab.mark(action, batch=batch)
                    pos += 1
                    snap_at = time.time() + 0.25
                latest = read_policy()
                if (
                    scenario == "demo"
                    and san_job is None
                    and phase == "returned"
                    and now >= epoch + 54
                    and matches_phase("returned", latest, expected_paths("returned", routing))
                ):
                    san_job = pool.submit(demo_san, batch, folder)
                if san_job is not None and san_job.done():
                    raw["san"] = san_job.result()
                if time.time() >= snap_at and matches_phase(phase, latest, expected_paths(phase, routing)):
                    raw["fib_snapshots"].append({"phase": phase, **fib_snapshot()})
                    snap_at = float("inf")
                at = time.time()
                raw["samples"].append({"at": at, "mono": time.monotonic(), "policy": trimmed_state(latest)})
                if at >= next_live:
                    publish_live(batch, run_id, scenario, phase, routing, scheduler, latest, hq, branch)
                    next_live = at + 0.42
                if camera.poll() is not None:
                    if camera.returncode:
                        raise RuntimeError(log_file.read_text()[-1500:])
                    if done_at is None:
                        done_at = time.time()
                    if (
                        len(hq.found) == len(branch.found) == count
                        and lab.edge_data("branch", batch)["pending"] == 0
                        and (scenario != "demo" or "san" in raw)
                    ):
                        break
                time.sleep(0.13)
            else:
                raise TimeoutError(
                    f"not drained: HQ/B QA saw {len(hq.found)}/{len(branch.found)} out of {count}"
                )
            raw["finish"] = done_at or time.time()
        finally:
            if camera.poll() is None:
                camera.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    camera.wait(timeout=3)
            if camera.poll() is None:
                camera.kill()
                camera.wait()
    finally:
        stop.set()
        pool.shutdown(wait=True)
        lab.clean_processes(captures)
        raw["observer"] = {
            name: {"found": o.found, "queries": o.queries} for name, o in (("hq", hq), ("branch", branch))
        }
        raw["edge"] = lab.queue_rows("branch", batch)
        raw["dispatch"] = []
        for text in log:
            try:
                row = json.loads(text)
            except ValueError:
                continue
            if (
                row.get("id", "").split("/")[2:3] == [batch]
                or row.get("kind") == "metadata_recovery_boundary"
            ):
                raw["dispatch"].append(row)
        log.close()
        lab.save_json(folder / "trace.json", raw)
        for path in "ab":
            lab.network("wan", path, "up")
    raw["integrity"] = check_archive(batch, raw["edge"], workload)
    raw["events"] = original.events_since(time_start)
    lab.save_json(folder / "trace.json", raw)
    retain_observation(raw)
    case = summarize(raw)
    if scenario == "demo":
        case["san"] = raw["san"]
        case["pass"] &= raw["san"]["pass"]
    if captures and any(w["phase"] == "delay" for w in case["windows"]):
        soft = next(w for w in case["windows"] if w["phase"] == "delay")
        if soft["fib_at"]:
            sample = packet_evidence(folder, soft["fib_at"] + 0.1, soft["end"])
            lab.save_json(folder / "packets.json", sample)
            dirs = sample["tunnels"]
            case["pcap_matching"] = all(
                dirs[path][role][d]["frames"] > 0
                for role, path in soft["expected"].items()
                for d in ("out", "back")
            )
            case["pcap_exclusive"] = all(
                dirs["a" if path == "b" else "b"][role][d]["frames"] == 0
                for role, path in soft["expected"].items()
                for d in ("out", "back")
            )
            probes = [
                s
                for s in raw["fib_snapshots"]
                if s["phase"] == "delay" and soft["change_end"] <= s["at"] < soft["end"]
            ]
            case["fib_lookup_matching"] = any(
                all(
                    s["lookups"][role][d]["path"] == path
                    for role, path in soft["expected"].items()
                    for d in ("out", "back")
                )
                for s in probes
            )
            case["pass"] &= case["pcap_matching"] and case["fib_lookup_matching"]
    if scenario == "hardloss":
        proof = {}
        for w in case["windows"]:
            phase = w["phase"]
            if phase not in ("a_down", "b_down", "lossy") or not w["fib_at"]:
                continue
            packet = packet_evidence(folder, w["fib_at"] + 0.1, w["end"])
            evidence = packet["tunnels"]
            matched = all(
                evidence[path][role][d]["frames"] > 0
                for role, path in w["expected"].items()
                for d in ("out", "back")
            )
            snapshots = [s for s in raw["fib_snapshots"] if s["phase"] == phase]
            fib = any(
                all(
                    s["lookups"][role][d]["path"] == path
                    for role, path in w["expected"].items()
                    for d in ("out", "back")
                )
                for s in snapshots
            )
            proof[phase] = {
                "both_directions_with_payload": matched,
                "fib_lookup_matching": fib,
                "bfd_at_observation": w["bfd_at_fib"],
                "packets": packet,
            }
            case["pass"] &= matched and fib
        lab.save_json(folder / "fault-packets.json", proof)
        case["fault_evidence"] = {
            phase: {k: v for k, v in p.items() if k != "packets"} for phase, p in proof.items()
        }
    return case


if __name__ == "__main__":
    main()
