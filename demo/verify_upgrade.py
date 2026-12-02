"""Run the upgraded cross-layer experiments and preserve their raw observations."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
from statistics import median
import subprocess
import threading
import time
import urllib.parse

import acceptance as lab


EVIDENCE = lab.ROOT / "evidence"
POLICY_LOG = Path("/run/mvq-network/policy-events.jsonl")
ARCHIVE_DB = "/srv/mvq/archive/quality.sqlite"


def policy():
    return json.loads(lab.network("policy-json"))


def wait_path(path, timeout=20):
    def settled():
        value = policy()
        expected = {"mvq-br": ("10.10.50.0/24",), "mvq-hq": ("10.20.20.0/24", "10.20.30.0/24")}
        fib = value.get("fib", {})
        settled = all(fib.get(router, {}).get(prefix) == path
                      for router, prefixes in expected.items() for prefix in prefixes)
        return value if value.get("active_path") == path and settled else None

    return lab.wait_for(settled, timeout, f"FIB did not converge to {path}", .10)


def modes(route, upload):
    lab.network("policy", route)
    lab.script("lab", "image-policy", upload)
    lab.wait_for(lambda: policy().get("mode") == route, 10, f"route mode did not become {route}")


def reset():
    modes("static", "fixed")
    lab.reset_faults()
    wait_path("a")


def archive_batch(batch):
    query = urllib.parse.urlencode({"batch": batch, "limit": 200})
    return json.loads(lab.get_archive("/v2/batch?" + query))


def check_complete(batch, count, images, local="branch"):
    stats = lab.wait_drained(batch, count, 125)
    rows = archive_batch(batch)["records"]
    edge = lab.edge_data(local, batch)
    sql = "SELECT id,sha FROM records WHERE batch=? ORDER BY id"
    with lab.db(lab.STATE / f"{local}.sqlite") as conn:
        expected = [[row["id"], row["sha"]] for row in conn.execute(sql, (batch,))]
    received = sorted([row["id"], row["sha256"]] for row in rows)
    return {"pass": len(expected) == count and expected == received and edge["pending"] == 0
            and stats["total"] == count and stats["images"] == stats["hash_ok"] == images
            and all(row["stage"] == "complete" for row in rows),
            "archived": stats["complete"], "hash_ok": stats["hash_ok"], "keys_match": expected == received}


def phase(batch, detail, **extra):
    return lab.mark(detail, batch=batch, **extra)


def events_since(start):
    events = []
    for line in POLICY_LOG.read_text().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("at", 0) >= start:
            events.append(event)
    return events


def path_trace(batch, injected, ack, transitions):
    return {"batch": batch, "injected_at": injected, "application_ack_at": ack,
            "observations": transitions}


def hard_test(run_id, out):
    phase(run_id, "U1：10 次 WAN 主路黑洞，记录路由和业务确认")
    modes("adaptive", "adaptive")
    trials = []
    for index in range(1, 11):
        batch = f"{run_id}-h{index}"
        process = lab.producer("B", batch, 24, .25, 0, out / f"hard-{index}-producer.jsonl")
        try:
            lab.wait_for(lambda: lab.after_ack("branch", batch, 0), 8, "no initial ACK")
            injected = time.time()
            lab.network("wan", "a", "down")
            observed = wait_path("b", 8)
            ack = lab.wait_for(lambda: lab.after_ack("branch", batch, injected), 10, "no backup ACK")
            trials.append({"trial": index, "recovery_s": round(ack - injected, 4),
                           "active_path": observed.get("active_path"),
                           **path_trace(batch, injected, ack, events_since(injected))})
        finally:
            lab.network("wan", "a", "up")
        wait_path("a")
        lab.finish(process, 20)
        lab.wait_drained(batch, 24, 20)
        lab.save_json(out / "hard-trials.json", trials)
    p95 = lab.percentile([row["recovery_s"] for row in trials])
    return {"pass": p95 <= 5, "trials": len(trials), "p95_s": p95}


def soft_test(run_id, out):
    phase(run_id, "U2：核对持续时延劣化、尖峰、备路硬故障及防抖回切")
    modes("adaptive", "adaptive")
    rows = []
    for index in range(1, 4):
        start = time.time()
        lab.network("wan", "a", "degraded")
        try:
            observed = wait_path("b", 16)
            switched = time.time()
            bfd_up = observed["paths"]["a"]["bfd"] == "up"
            fallback = True
            if index == 3:
                lab.network("wan", "b", "down")
                fallback = wait_path("a", 10)["paths"]["b"]["bfd"] == "down"
                lab.network("wan", "b", "up")
        finally:
            recovered = time.time()
            lab.network("wan", "a", "up")
            lab.network("wan", "b", "up")
        wait_path("a", 28)
        # On the backup-fault trial A may already forward traffic while B reconverges.
        lab.wait_for(lambda: policy().get("preferred_path") == "a", 30, "policy did not restore preference")
        returned = time.time()
        rows.append({"trial": index, "switch_s": round(switched - start, 3), "return_s": round(returned - recovered, 3),
                     "bfd_up": bfd_up, "fallback": fallback, "observations": events_since(start)})
    spike_start = time.time()
    try:
        lab.network("wan", "a", "degraded")
        time.sleep(.75)
    finally:
        lab.network("wan", "a", "up")
    time.sleep(4)
    spike = events_since(spike_start)
    spike_pass = policy()["active_path"] == "a" and all(row.get("preferred_path") != "b" for row in spike)
    lab.save_json(out / "soft-trials.json", {"trials": rows, "spike_observations": spike})
    return {"pass": all(row["bfd_up"] and row["fallback"] for row in rows) and spike_pass
            and all(row["return_s"] >= 5 for row in rows[:2]),
            "trials": len(rows), "switch_s": [row["switch_s"] for row in rows], "spike_pass": spike_pass,
            "fallback_pass": rows[-1]["fallback"]}


def observe_qa(batch, stop, found, queries):
    url = lab.ARCHIVE + "/v2/batch?" + urllib.parse.urlencode({"batch": batch})
    while not stop.is_set():
        start = time.time()
        observation = lab.probe("mvq-qa", url)
        end = time.time()
        if observation["code"] == 0:
            for row in json.loads(observation["stdout"])["records"]:
                found.setdefault(row["id"], {"at": end, "stage": row["stage"]})
        queries.append({"start": start, "end": end, "code": observation["code"], "seen": len(found)})
        stop.wait(max(.01, .20 - (end - start)))


def run_factorial_round(run_id, out, routing, upload, repeat):
    batch = f"{run_id}-f{repeat}{routing[0]}{upload[0]}"
    modes(routing, upload)
    wait_path("a")
    # Let the pressure controller return to its nominal budget between conditions.
    time.sleep(5.2)
    phase(run_id, f"U3：对照第 {repeat} 轮，选路 {routing}，上传 {upload}", trial=batch)
    process = lab.producer("B", batch, 44, .35, 2, out / f"{batch}-producer.jsonl")
    samples = []
    time_table = []
    scenario_start = time.monotonic()
    wall_start = time.time()
    schedule = [(3, "a", "degraded"), (8, "a", "down"), (8, "b", "down"), (12, "b", "up"), (17, "a", "up")]
    stop = threading.Event()
    found, queries = {}, []
    with ThreadPoolExecutor(max_workers=1) as pool:
        observer = pool.submit(observe_qa, batch, stop, found, queries)
        try:
            for seconds, path, state in schedule:
                while time.monotonic() < scenario_start + seconds:
                    snapshot = lab.edge_data("branch", batch)
                    try:
                        adaptive = json.loads((lab.STATE / "branch.policy-state.json").read_text())
                    except (ValueError, OSError):
                        adaptive = {}
                    samples.append({"at": time.time(), "pending": snapshot["pending"], "admission": adaptive, "wan": policy()})
                    time.sleep(min(.24, max(0, scenario_start + seconds - time.monotonic())))
                started = time.time()
                lab.network("wan", path, state)
                time_table.append({"planned_s": seconds, "path": path, "state": state, "start": started, "end": time.time()})
            lab.finish(process, 30)
            check = check_complete(batch, 44, 22)
            lab.wait_for(lambda: len(found) == 44, 15, "QA did not observe all metadata")
        finally:
            stop.set()
        observer.result(timeout=4)
    edge = lab.queue_rows("branch", batch)
    archive = archive_batch(batch)["records"]
    dual_start, dual_end = time_table[2]["end"], time_table[3]["end"]
    latencies, offline = [], []
    for row in edge:
        elapsed = (found[row["id"]]["at"] - row["created"]) * 1000
        (offline if dual_start <= row["created"] < dual_end else latencies).append(elapsed)
    end_production = max(row["created"] for row in edge)
    last_image = max(row["image_ack"] for row in edge if row["image_ack"])
    drain = max(0, last_image - max(end_production, dual_end))
    active_elapsed = max(.01, last_image - wall_start - (dual_end - dual_start))
    summary = {"pass": check["pass"] and drain <= 120 and bool(latencies),
               "routing": routing, "upload": upload, "repeat": repeat,
               "visible_p95_ms": round(lab.percentile(latencies), 2),
               "late_pct": round(100 * sum(value > 2000 for value in latencies) / len(latencies), 2),
               "image_mbps": round(sum(row["bytes"] for row in edge) * 8 / active_elapsed / 1e6, 3),
               "peak_pending": max(row["pending"] for row in samples), "drain_s": round(drain, 3),
               "connected_samples": len(latencies), "outage_samples": len(offline),
               "outage_visible_p95_ms": round(lab.percentile(offline), 2) if offline else None,
               "pending_images_observed": sum(row["stage"] == "metadata_ready" for row in found.values()),
               **{k: v for k, v in check.items() if k != "pass"}}
    lab.save_json(out / f"{batch}.json", {"summary": summary, "schedule": time_table, "samples": samples,
                 "edge_rows": edge, "archive_rows": archive, "qa_observed": found,
                 "qa_queries": queries, "transitions": events_since(wall_start)})
    return summary


def factorial_test(run_id, out):
    conditions = [("static", "fixed"), ("adaptive", "adaptive"), ("static", "adaptive"), ("adaptive", "fixed")]
    orders = [[0, 1, 2, 3], [2, 3, 1, 0], [3, 2, 0, 1]]
    rounds = []
    for repeat, order in enumerate(orders, 1):
        for index in order:
            try:
                result = run_factorial_round(run_id, out, *conditions[index], repeat)
                rounds.append(result)
                phase(run_id, f"U3：判定 P95 {result['visible_p95_ms']:.0f} ms，图像队列 {result['drain_s']:.1f} s 清空")
                lab.save_json(out / "factorial-rounds.json", rounds)
            finally:
                lab.network("wan", "a", "up")
                lab.network("wan", "b", "up")
    fields = ("visible_p95_ms", "late_pct", "image_mbps", "peak_pending", "drain_s")
    groups = []
    for routing, upload in conditions:
        rows = [row for row in rounds if row["routing"] == routing and row["upload"] == upload]
        groups.append({"routing": routing, "upload": upload, **{key: round(median(row[key] for row in rows), 3) for key in fields}})
    return {"pass": len(rounds) == 12 and all(row["pass"] for row in rounds), "rounds": rounds, "groups": groups}


def fault_control(command, record=None, part=None):
    args = ["sudo", "python3", "/opt/mvq/quality.py", command, "--db", ARCHIVE_DB]
    if record:
        args += ["--id", record]
    if part:
        args += ["--part", part]
    return lab.remote(shlex.join(args))


def integrity_test(run_id, out):
    batch = run_id + "-replay"
    metadata_key = f"B/CAM01/{batch}/1"
    image_key = f"B/CAM04/{batch}/4"
    fault_control("fault-arm", metadata_key, "metadata")
    fault_control("fault-arm", image_key, "image")
    pidfile = lab.STATE / "branch.pid"
    before_pid = int(pidfile.read_text())
    try:
        modes("static", "adaptive")
        lab.network("wan", "a", "down")
        lab.network("wan", "b", "down")
        process = lab.producer("B", batch, 20, .12, 4, out / "integrity-producer.jsonl")
        lab.finish(process)
        before = lab.edge_data("branch", batch)["pending"]
        lab.script("lab", "restart-edge")
        after_pid = int(pidfile.read_text())
        after = lab.edge_data("branch", batch)["pending"]
        offline = archive_batch(batch)["total"]
        phase(run_id, f"U4：双线中断时重启边缘进程，待传 {before} → {after} 条")
    finally:
        lab.network("wan", "a", "up")
        lab.network("wan", "b", "up")
    result = check_complete(batch, 20, 5)
    rows = lab.queue_rows("branch", batch)
    attempts = {row["id"]: row["attempts"] for row in rows}
    ledger = json.loads(fault_control("fault-ledger"))["faults"]
    ledger = [row for row in ledger if row["id"] in (metadata_key, image_key)]
    dropped = {part: sum(row["part"] == part and row["fired_at"] is not None for row in ledger) == 1 for part in ("metadata", "image")}
    retries = {"metadata": False, "image": False}
    relevant = {metadata_key: "metadata", image_key: "image"}
    for line in (lab.STATE / "branch.jsonl").read_text().splitlines():
        try:
            logged = json.loads(line)
        except ValueError:
            continue
        part = relevant.get(logged.get("id"))
        if part and logged.get("part") == part and logged.get("kind") == "retry":
            if "closed connection without response" in logged.get("detail", "").lower():
                retries[part] = True
    keys = lab.compare_replay_keys(batch)
    lab.save_json(out / "integrity.json", {"ledger": ledger, "edge_rows": rows, "archive": archive_batch(batch),
                 "keys": keys, "offline_archive_count": offline, "before_restart": before, "after_restart": after,
                 "before_pid": before_pid, "after_pid": after_pid, "response_disconnect_retried": retries})
    return {**result, "pass": result["pass"] and offline == 0 and before == after == 20 and keys["match"]
            and before_pid != after_pid and all(dropped.values()) and all(retries.values())
            and all(attempts.get(key, 0) > 0 for key in (metadata_key, image_key)),
            "restart_pending": after, "metadata_drop": dropped["metadata"], "image_drop": dropped["image"]}


def align_pcap(out):
    """Join packet timestamps with host-side fault and ACK observations."""
    trials = json.loads((out / "hard-trials.json").read_text())
    datasets = {}
    for key, file, expression in [
        ("bfd_down", "wan-a-inner.pcap", "bfd.sta == 1 && ip.src == 10.255.1.2"),
        ("backup_syn", "wan-b-inner.pcap", "tcp.dstport == 8443 && tcp.flags.syn == 1 && tcp.flags.ack == 0 && (ip.src == 10.20.20.10 || ip.src == 10.20.20.11)"),
    ]:
        payload = lab.command("tshark", "-r", str(out / file), "-Y", expression, "-T", "fields",
                              "-e", "frame.number", "-e", "frame.time_epoch", timeout=40).stdout
        datasets[key] = [(int(number), float(timestamp)) for number, timestamp in (line.split() for line in payload.splitlines())]
    for row in trials:
        start = row["injected_at"]
        for key, packets in datasets.items():
            packet = next(((frame, stamp) for frame, stamp in packets if start <= stamp <= row["application_ack_at"]), None)
            row[key] = None if packet is None else {"frame": packet[0], "seconds": round(packet[1] - start, 4)}
        row["observed_both_fibs_s"] = next((round(event["at"] - start, 4) for event in row["observations"]
                 if event.get("active_path") == "b" and event.get("reason") != "route_transition"
                 and event.get("fib") and all(path == "b" for prefixes in event["fib"].values() for path in prefixes.values())), None)
    lab.save_json(out / "hard-trials.json", trials)
    return sum(row["bfd_down"] is not None and row["backup_syn"] is not None for row in trials)


def verify(run_id, recovery_only=False):
    out = EVIDENCE / "runs" / run_id
    out.mkdir(parents=True)
    started = time.time()
    reset()
    captures = lab.capture(out)
    for router in ("mvq-br", "mvq-hq"):
        with (out / f"{router}-fib.log").open("wb") as stream:
            process = subprocess.Popen(["ip", "netns", "exec", router, "stdbuf", "-oL", "ip", "-ts", "monitor", "route"],
                                       stdout=stream, stderr=subprocess.STDOUT)
        captures.append(process)
        lab.PROCESSES.append(process)
    result = {"run_id": run_id, "baseline": "MVQFinal", "tests": {}, "evidence_dir": f"runs/{run_id}"}
    jobs = [("isolation", lab.test_isolation), ("integrity", integrity_test), ("san", lab.test_san),
            ("backup", lambda identifier, folder: lab.test_backup(identifier, identifier + "-replay", folder)),
            ("hard", hard_test), ("soft", soft_test), ("factorial", factorial_test)]
    if recovery_only:
        jobs = [job for job in jobs if job[0] in {"integrity", "san", "backup"}]
    try:
        (out / "versions.txt").write_text(lab.command("uname", "-r").stdout + lab.command("python3", "--version").stdout +
             lab.command("dpkg-query", "-W", "frr", "wireguard-tools", "nftables", "qemu-system-x86", "tshark").stdout)
        for key, job in jobs:
            try:
                reset()
                result["tests"][key] = job(run_id, out)
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                detail = getattr(exc, "stderr", "") or str(exc)
                result["tests"][key] = {"pass": False, "detail": detail[-2400:]}
                phase(run_id, f"{key} 未通过：{detail[-400:]}")
            finally:
                lab.clean_processes([proc for proc in lab.PROCESSES if proc not in captures])
            lab.save_json(out / "summary.json", result)
    finally:
        lab.clean_processes(captures)
        reset()
        if POLICY_LOG.is_file():
            lab.save_json(out / "policy-events.json", events_since(started))
    if result["tests"].get("hard", {}).get("pass"):
        result["tests"]["hard"]["pcap_correlated"] = align_pcap(out)
    result["pass"] = all(value["pass"] for value in result["tests"].values())
    lab.save_json(out / "summary.json", result)
    if not recovery_only:
        lab.save_json(EVIDENCE / "upgrade-summary.json", result)
    phase(run_id, f"升级验收结束，{sum(value['pass'] for value in result['tests'].values())}/{len(jobs)} 项通过")
    return 0 if result["pass"] else 1


def publish_retest(run_id, recovery_run):
    network_dir = EVIDENCE / "runs" / run_id
    recovery_dir = EVIDENCE / "runs" / recovery_run
    original = json.loads((network_dir / "summary.json").read_text())
    recovery = json.loads((recovery_dir / "summary.json").read_text())
    recovery_tests = {"integrity", "san", "backup"}
    if set(recovery["tests"]) != recovery_tests or not recovery["pass"]:
        raise ValueError("recovery input must be a complete successful recovery-only run")
    if original["tests"].get("hard", {}).get("pass"):
        original["tests"]["hard"]["pcap_correlated"] = align_pcap(network_dir)
    tests = {}
    for name in ("isolation", "hard", "soft", "factorial", "integrity", "san", "backup"):
        source = recovery if name in recovery_tests else original
        outcome = source["tests"][name]
        if not outcome["pass"]:
            raise ValueError(f"cannot publish an incomplete test: {name}")
        tests[name] = {**outcome, "source_run": source["run_id"], "evidence_dir": source["evidence_dir"]}
    combined = {**original, "tests": tests, "pass": True, "recovery_run": recovery_run}
    lab.save_json(EVIDENCE / "upgrade-summary.json", combined)
    print(f"published {run_id} and {recovery_run}", flush=True)


def record(run_id):
    import base64
    from dashboard import live_state

    out = EVIDENCE / "replay" / run_id
    out.mkdir(parents=True)
    batch = run_id + "-show"
    frames = []
    images = {}

    def capture(stage):
        state = live_state(batch)
        state.update(mode="replay", run_id=run_id, stage=stage, captured_at=time.time())
        for row in state["recent"]:
            if row["has_image"]:
                key = row["id"]
                if key not in images:
                    data = lab.get_archive("/v1/image?" + urllib.parse.urlencode({"id": key}))
                    images[key] = "data:image/bmp;base64," + base64.b64encode(data).decode()
                row["frame_url"] = key
        frames.append(state)

    reset()
    modes("adaptive", "adaptive")
    process = lab.producer("B", batch, 45, .55, 3, out / "producer.jsonl")
    try:
        phase(batch, "演示批次开始，判定与留样经主路上传")
        lab.wait_for(lambda: archive_batch(batch)["complete"] >= 4, 12, "missing baseline archive")
        capture("主路稳定 · 判定与留样陆续归档")
        lab.network("wan", "a", "degraded")
        phase(batch, "主路时延升高，物理口与 BFD 保持可用")
        wait_path("b", 18)
        phase(batch, "质量策略选用 WAN B，边缘降低图像提交预算")
        lab.wait_for(lambda: archive_batch(batch)["pending_images"] > 0, 5, "no partial archive observed")
        capture("备路接管 · 判定先可查，留样继续排队")
        lab.storage("path", "a", "down")
        phase(batch, "注入 SAN A 路径故障，等待 MPIO 确认")
        lab.wait_for(lambda: lab.san_degraded("a"), 20, "SAN A did not degrade")
        capture("SAN B 继续访问同一 LUN")
        lab.finish(process, 35)
        final = check_complete(batch, 45, 15)
        if not final["pass"]:
            raise RuntimeError("final archive differs from source")
        phase(batch, "批次完成：45 条判定、15 张图像校验一致")
        capture("批次完整 · 图像 SHA-256 全部通过")
    finally:
        lab.clean_processes([process])
        reset()
    lab.wait_for(lab.san_ready, 30, "SAN did not recover")
    wait_path("a")
    phase(batch, "恢复 WAN A 和 SAN A，双路径可用")
    capture("链路恢复 · 批次证据可追溯")
    lab.save_json(out / "frames.json", {"run_id": run_id, "batch": batch, "frames": frames, "images": images})


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("command", choices=("verify-upgrade", "record-upgrade", "publish-retest"))
    cli.add_argument("--run-id", default=datetime.now(timezone.utc).strftime("U%y%m%dT%H%M%S"))
    cli.add_argument("--recovery-only", action="store_true", help="run restart, SAN path and backup checks independently")
    cli.add_argument("--recovery-run")
    args = cli.parse_args()
    if not args.run_id.isascii() or not args.run_id.isalnum() or len(args.run_id) > 24:
        cli.error("run identifier must be alphanumeric ASCII, at most 24 characters")
    if args.command == "verify-upgrade":
        raise SystemExit(verify(args.run_id, args.recovery_only))
    if args.command == "record-upgrade":
        record(args.run_id)
    elif args.command == "publish-retest":
        if not args.recovery_run or not args.recovery_run.isascii() or not args.recovery_run.isalnum():
            cli.error("provide an alphanumeric --recovery-run")
        publish_retest(args.run_id, args.recovery_run)
