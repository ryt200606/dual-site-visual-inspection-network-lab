"""Repeatable packet, application, failover, and backup acceptance tests."""

import argparse
import base64
import contextlib
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import shlex
import signal
import ssl
import subprocess
import time
import urllib.error
import urllib.parse

from quality import db, json_bytes, request, stats


ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("MVQ_STATE", "/var/tmp/mvq-course-demo"))
ARCHIVE = "https://10.10.50.10:8445"
PROCESSES = []


def command(*args, timeout=35, check=True):
    return subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=timeout, check=check)


def script(name, *args, timeout=35):
    return command("bash", name + ".sh", *args, timeout=timeout).stdout


def network(*args):
    return script("network", *args)


def storage(*args, timeout=35):
    return script("storage", *args, timeout=timeout)


def remote(cmd, timeout=35):
    return storage("ssh", "app", "--", cmd, timeout=timeout)


def mark(detail, **extra):
    value = {"at": time.time(), "detail": detail, **extra}
    with (STATE / "events.jsonl").open("ab") as stream:
        stream.write(json_bytes(value) + b"\n")
    print(f"{datetime.now().strftime('%H:%M:%S')} {detail}", flush=True)
    return value["at"]


def wait_for(predicate, timeout, label, interval=0.15):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            value = predicate()
            if value:
                return value
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        time.sleep(interval)
    raise TimeoutError(label)


def status():
    return json.loads(network("status-json"))


def active(path):
    return status().get("active_path") == path


def get_archive(route):
    tls = ssl.create_default_context(cafile=str(STATE / "tls.crt"))
    return request(ARCHIVE + route, tls=tls, timeout=2)


def summary_for(batch, verify=True):
    query = urllib.parse.urlencode({"batch": batch, "verify": int(verify)})
    return json.loads(get_archive("/v1/stats?" + query))


def edge_data(name, batch):
    return stats(STATE / f"{name}.sqlite", batch)


def queue_rows(name, batch):
    with db(STATE / f"{name}.sqlite") as conn:
        return [dict(row) for row in conn.execute("""SELECT id,created,metadata_ack,image_ack,
            COALESCE(LENGTH(image),0) AS bytes,attempts FROM records WHERE batch=? ORDER BY created""", (batch,))]


def producer(site, batch, count, interval=.25, image_every=4, log=None):
    namespace, edge = ("mvq-camera", "10.20.10.20") if site == "B" else ("mvq-hqcam", "10.10.10.20")
    args = ["ip", "netns", "exec", namespace, "python3", str(ROOT / "quality.py"), "camera", "--site", site,
            "--batch", batch, "--edge", edge, "--count", str(count), "--interval", str(interval),
            "--image-every", str(image_every)]
    if log:
        with log.open("wb") as stream:
            process = subprocess.Popen(args, stdout=stream, stderr=subprocess.STDOUT)
    else:
        process = subprocess.Popen(args, stdout=subprocess.DEVNULL)
    PROCESSES.append(process)
    return process


def finish(process, timeout=50):
    code = process.wait(timeout=timeout)
    if code:
        raise RuntimeError(f"camera exited {code}")


def wait_drained(batch, expected, timeout=90):
    def done():
        archive = summary_for(batch)
        if archive["complete"] == expected and not any(edge_data(name, batch)["pending"] for name in ("branch", "hq")):
            return archive
        return None
    return wait_for(done, timeout, f"batch {batch} did not drain")


def reset_faults():
    for name in ("a", "b"):
        network("wan", name, "up")
        storage("path", name, "up")
    network("qos", "on")
    wait_for(lambda: active("a") and status()["paths"]["b"]["bfd"] == "up", 25, "WAN baseline did not converge")


def capture(out):
    targets = [("mvq-isp-a", "to-hq", "wan-a-outer", "udp"),
               ("mvq-isp-b", "to-hq", "wan-b-outer", "udp"),
               ("mvq-br", "wg-a", "wan-a-inner", ""), ("mvq-br", "wg-b", "wan-b-inner", ""),
               ("mvq-br", "lan.30", "qa-access", "tcp")]
    for ns, device, name, filt in targets:
        args = ["ip", "netns", "exec", ns, "tcpdump", "-Z", "root", "-U", "-s", "128", "-i", device,
                "-w", str(out / f"{name}.pcap")]
        with (out / f"{name}.log").open("wb") as stream:
            proc = subprocess.Popen(args + ([filt] if filt else []), stdout=stream, stderr=stream)
        PROCESSES.append(proc)
    return PROCESSES[-len(targets):]


def save_json(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def probe(namespace, url, ca=True):
    args = ["ip", "netns", "exec", namespace, "curl", "--noproxy", "*", "-fsS", "--max-time", "1.5"]
    if ca:
        args += ["--cacert", str(STATE / "tls.crt")]
    result = command(*args, url, timeout=3, check=False)
    return {"url": url, "code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}


def test_isolation(run_id, out):
    mark("T01：核对两站采集、跨站 HTTPS 和 VLAN 隔离")
    before = status()["qa_denied"]
    batch = run_id + "-lan"
    producers = [producer(site, batch, 8, log=out / f"camera-{site}.jsonl") for site in ("A", "B")]
    for process in producers:
        finish(process)
    result = wait_drained(batch, 16)
    qa = probe("mvq-qa", ARCHIVE + "/v1/stats?batch=" + batch)
    camera = probe("mvq-qa", "http://10.20.10.10:8090/health", ca=False)
    san = probe("mvq-qa", "http://10.110.10.20:3260/", ca=False)
    after = status()["qa_denied"]
    passed = (qa["code"] == 0 and json.loads(qa["stdout"])["complete"] == 16 and camera["code"] != 0
              and san["code"] != 0 and all(after[key] > before[key] for key in ("camera", "san")))
    return {"pass": passed, "detail": f"双站归档 {result['complete']} 条，QA 查询可达，两类禁止访问均命中计数器",
            "batch": batch, "qa": qa, "camera_probe": camera, "san_probe": san, "counters_before": before,
            "counters_after": after}


def after_ack(name, batch, injected):
    return next((row["metadata_ack"] for row in queue_rows(name, batch)
                 if row["created"] >= injected and row["metadata_ack"] is not None), None)


def percentile(values):
    return sorted(values)[math.ceil(len(values) * .95) - 1] if values else None


def test_wan(run_id, out):
    mark("T02：重复注入 10 次 WAN A 黑洞，记录业务确认时间")
    results = []
    for index in range(1, 11):
        batch = f"{run_id}-wan{index}"
        process = producer("B", batch, 33, .25, image_every=0, log=out / f"camera-wan{index}.jsonl")
        try:
            wait_for(lambda: after_ack("branch", batch, 0), 8, "pre-fault ack not observed")
            injected = time.time()
            network("wan", "a", "down")
            mark(f"WAN A 黑洞 {index}/10，物理接口保持 UP", test="wan", trial=index, injected_at=injected)
            wait_for(lambda: active("b"), 8, "backup tunnel did not become active")
            snapshot = status()
            ack = wait_for(lambda: after_ack("branch", batch, injected), 8, "post-fault business ACK missing")
            results.append({"trial": index, "injected_at": injected, "ack_at": ack, "recovery_s": round(ack - injected, 4),
                            "status_on_b": snapshot})
        finally:
            network("wan", "a", "up")
        wait_for(lambda: active("a"), 15, "WAN A did not regain preference")
        finish(process, 20)
        wait_drained(batch, 33, 25)
        save_json(out / "wan-trials.json", results)
    p95 = percentile([row["recovery_s"] for row in results])
    correct_route = all(row["status_on_b"]["paths"]["a"]["physical_up"] and row["status_on_b"]["paths"]["a"]["bfd"] == "down" for row in results)
    return {"pass": correct_route and p95 <= 5, "p95_s": p95, "trials": len(results), "max_s": max(row["recovery_s"] for row in results)}


def test_replay(run_id, out):
    batch = run_id + "-replay"
    mark("T03：WAN 双断，检查边缘队列增长并等待补传")
    try:
        network("wan", "a", "down")
        network("wan", "b", "down")
        process = producer("B", batch, 20, .18, 4, out / "camera-replay.jsonl")
        finish(process)
        queued = edge_data("branch", batch)["pending"]
        offline = summary_for(batch)
        mark(f"双 WAN 断开，边缘待传 {queued} 条", queued=queued)
    finally:
        network("wan", "b", "up")
        network("wan", "a", "up")
    wait_for(lambda: active("a"), 15, "primary tunnel did not recover")
    final = wait_drained(batch, 20, 45)
    duplicate = producer("B", batch, 20, .04, 4, out / "camera-replay-duplicate.jsonl")
    finish(duplicate)
    # Repeat one identical HTTPS metadata upload on the wire and one corrupted image payload.
    with db(STATE / "branch.sqlite") as conn:
        row = conn.execute("SELECT id,metadata,image FROM records WHERE batch=? AND image IS NOT NULL LIMIT 1", (batch,)).fetchone()
    args = ["ip", "netns", "exec", "mvq-edge", "curl", "--noproxy", "*", "-sS", "--max-time", "4",
            "--cacert", str(STATE / "tls.crt"), "-H", "@" + str(STATE / "auth.header"), "-o", "/dev/null",
            "-w", "%{http_code}"]
    (STATE / "auth.header").write_text("Authorization: Bearer " + (STATE / "upload.token").read_text().strip() + "\n")
    resent = command(*args, "-X", "POST", "--data-binary", row["metadata"], "https://10.10.50.10:8443/v1/records").stdout
    corrupt = command(*args, "-X", "PUT", "--data-binary", "corrupt", "https://10.10.50.10:8444/v1/image?" +
                      urllib.parse.urlencode({"id": row["id"]})).stdout
    result = summary_for(batch)
    record_keys = compare_replay_keys(batch)
    save_json(out / "replay-keys.json", record_keys)
    mark(f"补传完成，{result['complete']} 条唯一记录，{result['hash_ok']} 张图像校验通过")
    return {"pass": queued == 20 and offline["total"] == 0 and final == result and result["total"] == 20
            and result["hash_ok"] == result["images"] == 5 and resent == "200" and corrupt == "422" and record_keys["match"],
            "sent": 20, "archived": result["total"], "hash_ok": result["hash_ok"], "images": result["images"],
            "offline_pending": queued, "duplicate_http": resent, "corrupt_image_http": corrupt, "batch": batch}


def compare_replay_keys(batch):
    sql = "SELECT id,sha FROM records WHERE batch=? ORDER BY id"
    with db(STATE / "branch.sqlite") as conn:
        origin = [list(row) for row in conn.execute(sql, (batch,))]
    remote_code = "\n".join(("import json, sqlite3, sys", "conn = sqlite3.connect(sys.argv[1])",
                            f"print(json.dumps(conn.execute({sql!r}, (sys.argv[2],)).fetchall()))"))
    archived = json.loads(remote("sudo python3 -c " + shlex.quote(remote_code) +
                                 " /srv/mvq/archive/quality.sqlite " + shlex.quote(batch)))
    return {"batch": batch, "match": bool(origin) and origin == archived, "edge_keys_and_expected_sha256": origin,
            "archive_keys_and_expected_sha256": archived}


def test_qos(run_id, out):
    mark("T04：相同备线和图像负载，对照 QoS 开关")
    trials = {}
    try:
        network("wan", "a", "down")
        wait_for(lambda: active("b"), 15, "QoS test did not select B")
        for mode in ("off", "on"):
            network("qos", mode)
            batch = f"{run_id}-qos{mode}"
            process = producer("B", batch, 96, .22, 2, out / f"camera-qos-{mode}.jsonl")
            finish(process, 42)
            pending = edge_data("branch", batch)["pending"]
            tc = command("ip", "netns", "exec", "mvq-br", "tc", "-s", "class", "show", "dev", "wg-b").stdout
            wait_drained(batch, 96, 100)
            rows = queue_rows("branch", batch)
            start = rows[0]["created"] + 4
            end = rows[-1]["created"] - 1
            images = sum(row["bytes"] for row in rows if row["image_ack"] and start <= row["image_ack"] <= end)
            lag_ms = [(row["metadata_ack"] - row["created"]) * 1000 for row in rows
                      if row["metadata_ack"] and start <= row["created"] <= end]
            (out / f"qos-{mode}-tc.txt").write_text(tc, encoding="utf-8")
            save_json(out / f"qos-{mode}-rows.json", rows)
            trials[mode] = {"p95_ms": round(percentile(lag_ms), 2), "image_mbps": round(images * 8 / (end-start) / 1e6, 3),
                            "pending_at_producer_end": pending, "metadata_samples": len(lag_ms), "window_s": round(end-start, 2)}
            mark(f"QoS {mode}：确认 P95 {trials[mode]['p95_ms']:.0f} ms，图像 {trials[mode]['image_mbps']:.2f} Mb/s")
    finally:
        network("qos", "on")
        network("wan", "a", "up")
    return {"pass": trials["on"]["p95_ms"] < trials["off"]["p95_ms"] and trials["on"]["image_mbps"] > 0,
            "baseline_p95_ms": trials["off"]["p95_ms"], "qos_p95_ms": trials["on"]["p95_ms"],
            "qos_image_mbps": trials["on"]["image_mbps"], "trials": trials}


def test_san(run_id, out):
    mark("T05：归档写入期间分别断开 iSCSI 路径 A 和 B")
    times = {}
    for path in ("a", "b"):
        batch = f"{run_id}-san{path}"
        process = producer("B", batch, 88, .25, 5, out / f"camera-san-{path}.jsonl")
        try:
            wait_for(lambda: summary_for(batch)["images"] >= 1, 12, "baseline archive image unavailable")
            injected = time.time()
            storage("path", path, "down")
            mark(f"切断 SAN {path.upper()}，检查同一 LUN 的剩余路径", injected_at=injected)
            snapshot = wait_for(lambda: san_degraded(path), 20, "multipath did not report the failed path")
            degraded = time.time()
            ack = wait_for(lambda: after_ack("branch", batch, degraded), max(2, injected + 20 - degraded),
                           "no new archive write after DM reported the failed path")
            save_json(out / f"san-{path}-degraded.json", {"multipath": snapshot, "injected_at": injected,
                      "degraded_at": degraded, "new_record_ack_at": ack})
            finish(process, 30)
            data = wait_drained(batch, 88, 30)
            times[path] = {"seconds": round(ack - injected, 4), "archived": data["complete"],
                           "hash_ok": data["hash_ok"], "images": data["images"],
                           "first_ack_s": round(after_ack("branch", batch, injected) - injected, 4)}
        finally:
            storage("path", path, "up")
        wait_for(san_ready, 25, "both SAN paths not ready after repair")
    return {"pass": all(value["seconds"] <= 20 and value["hash_ok"] == value["images"] == 17 for value in times.values()),
            "a_s": times["a"]["seconds"], "b_s": times["b"]["seconds"], "paths": times}


def san_snapshot():
    return json.loads(storage("status-json"))


def san_ready():
    paths = san_snapshot()["paths"]
    return all(paths[p]["up"] for p in ("a", "b"))


def san_degraded(path):
    snapshot = san_snapshot()
    paths = snapshot["paths"]
    return snapshot if not paths[path]["up"] and paths["b" if path == "a" else "a"]["up"] else None


def test_backup(run_id, batch, out):
    mark("T06：独立备份卷生成一致性快照并恢复到另一个文件")
    backup = shlex.quote(f"/srv/mvq/backup/{run_id}.sqlite")
    restored = shlex.quote(f"/tmp/{run_id}-restored.sqlite")
    quality = "sudo python3 /opt/mvq/quality.py"
    result = remote(f"findmnt -no SOURCE /srv/mvq/archive && findmnt -no SOURCE /srv/mvq/backup && "
                    f"{quality} backup /srv/mvq/archive/quality.sqlite {backup} && "
                    f"{quality} backup {backup} {restored} && {quality} stats {restored} --batch {shlex.quote(batch)} --verify", timeout=180)
    (out / "backup-restore.log").write_text(result, encoding="utf-8")
    lines = result.splitlines()
    snapshot = json.loads(lines[-1])
    live = summary_for(batch)
    return {"pass": lines[0] != lines[1] and snapshot["complete"] == live["complete"] == 20
            and snapshot["hash_ok"] == live["images"] == 5,
            "restored": snapshot["complete"], "hash_ok": snapshot["hash_ok"], "images": snapshot["images"],
            "archive_source": lines[0], "backup_source": lines[1]}


def clean_processes(items):
    for process in items:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def verify(run_id):
    evidence = ROOT / "evidence"
    out = evidence / "runs" / run_id
    out.mkdir(parents=True)
    mark(f"开始验收 {run_id}")
    reset_faults()
    captures = capture(out)
    results = {"run_id": run_id, "tests": {}, "evidence_dir": f"runs/{run_id}"}
    tests = {"isolation": test_isolation, "wan": test_wan, "replay": test_replay, "qos": test_qos, "san": test_san,
             "backup": lambda identifier, folder: test_backup(identifier, identifier + "-replay", folder)}
    try:
        (out / "versions.txt").write_text(command("uname", "-r").stdout + command("python3", "--version").stdout +
                                            command("dpkg-query", "-W", "frr", "wireguard-tools", "nftables", "qemu-system-x86").stdout,
                                            encoding="utf-8")
        for name, test in tests.items():
            try:
                results["tests"][name] = test(run_id, out)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                results["tests"][name] = {"pass": False, "detail": str(exc)}
                mark(f"{name} 失败：{exc}")
            save_json(out / "summary.json", results)
        save_json(out / "network-final.json", status())
        (out / "storage-final.txt").write_text(storage("status"), encoding="utf-8")
    finally:
        clean_processes(captures)
        clean_processes(PROCESSES)
        reset_faults()
    results["pass"] = all(test["pass"] for test in results["tests"].values())
    save_json(out / "summary.json", results)
    save_json(evidence / "summary.json", results)
    mark(f"验收结束，{sum(test['pass'] for test in results['tests'].values())}/{len(tests)} 项通过")
    return 0 if results["pass"] else 1


def record_demo(run_id):
    from dashboard import live_state

    output = ROOT / "evidence" / "replay" / run_id
    output.mkdir(parents=True)
    batch = run_id + "-show"
    frames = []
    image_cache = {}

    def snapshot(label):
        state = live_state(batch)
        state.update(mode="replay", run_id=run_id, stage=label, captured_at=time.time())
        state["events"] = [item for item in state["events"] if item.get("batch") == batch]
        for row in state["recent"]:
            if row["has_image"]:
                if row["id"] not in image_cache:
                    path = "/v1/image?" + urllib.parse.urlencode({"id": row["id"]})
                    image_cache[row["id"]] = "data:image/bmp;base64," + base64.b64encode(get_archive(path)).decode()
                row["frame_url"] = row["id"]
        frames.append(state)

    reset_faults()
    mark("演示批次启动，先观察主路和双存储路径", batch=batch)
    process = producer("B", batch, 50, .38, 7, output / "camera.jsonl")
    try:
        wait_for(lambda: summary_for(batch)["images"] > 0, 12, "demo image not available")
        snapshot("正常归档")
        network("wan", "a", "down")
        mark("注入 WAN A 黑洞，网口保持 UP", batch=batch)
        wait_for(lambda: active("b"), 10, "demo WAN B did not take over")
        mark("BFD 检出主路故障，WAN B 接管", batch=batch)
        snapshot("广域网备线接管")
        storage("path", "a", "down")
        mark("切断 SAN A，等待多路径收敛", batch=batch)
        wait_for(lambda: san_degraded("a"), 20, "demo SAN path did not degrade")
        mark("SAN B 保持同一 LUN 可达", batch=batch)
        snapshot("存储路径 B 继续服务")
        finish(process, 28)
        final = wait_drained(batch, 50, 45)
        if final["images"] != final["hash_ok"] or final["images"] != 7:
            raise ValueError("demo archive integrity mismatch")
        mark(f"批次完成：{final['complete']} 条记录、{final['hash_ok']} 张图像校验一致", batch=batch)
        snapshot("完整批次通过校验")
    finally:
        clean_processes([process])
        reset_faults()
    mark("恢复 WAN A 和 SAN A，回到正常双路径", batch=batch)
    wait_for(san_ready, 25, "SAN paths did not both return")
    snapshot("链路恢复")
    save_json(output / "frames.json", {"run_id": run_id, "frames": frames, "images": image_cache, "batch": batch})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("verify", "sample", "record-demo", "compare-replay"))
    parser.add_argument("--run-id", default=datetime.now(timezone.utc).strftime("run%Y%m%dT%H%M%SZ"))
    options = parser.parse_args()
    if not options.run_id.isascii() or not options.run_id.isalnum() or len(options.run_id) > 28:
        parser.error("run identifier must be alphanumeric ASCII, at most 28 characters")
    if options.command == "verify":
        raise SystemExit(verify(options.run_id))
    if options.command == "record-demo":
        record_demo(options.run_id)
    if options.command == "compare-replay":
        result = compare_replay_keys(options.run_id + "-replay")
        out = ROOT / "evidence" / "runs" / options.run_id / "replay-keys.json"
        save_json(out, result)
        print(json.dumps({"match": result["match"], "records": len(result["archive_keys_and_expected_sha256"])}))
        raise SystemExit(0 if result["match"] else 1)
    if options.command == "sample":
        mark(f"启动样本批次 {options.run_id}", batch=options.run_id)
        processes = [producer(site, options.run_id, 16, .35, 4) for site in ("A", "B")]
        try:
            for process in processes:
                finish(process)
            print(json.dumps(wait_drained(options.run_id, 32), indent=2))
        finally:
            clean_processes(processes)


if __name__ == "__main__":
    main()
