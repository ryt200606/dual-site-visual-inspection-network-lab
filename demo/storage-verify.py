"""Exercise both live iSCSI paths with continuous filesystem writes."""

import json
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path


SCRIPT = Path(__file__).with_name("storage.sh")
SAMPLE_INTERVAL_S = 0.15
TARGET_RECOVERY_S = 20.0

WRITER = r"""
import hashlib
import json
import os
import signal
import sys
import time
from pathlib import Path

base = Path(sys.argv[1])
base.mkdir()
running = True

def stop(_signal, _frame):
    global running
    running = False

signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)
i = 0
while running and i < 480:
    start = time.monotonic()
    data = hashlib.sha256(str(i).encode()).digest() * 1024
    dest = base / f"{i:04}.bin"
    with dest.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    dir_fd = os.open(base, os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    print(json.dumps({"sequence": i, "sha256": hashlib.sha256(data).hexdigest(),
                      "fsync_s": round(time.monotonic() - start, 6)}), flush=True)
    i += 1
    time.sleep(0.15)
"""

CHECKER = r"""
import hashlib
import json
import shutil
import sys
from pathlib import Path

src, backup, restored = map(Path, sys.argv[1:])
files = sorted(src.glob("*.bin"))
assert len(files) >= 10
checks = {}
for path in files:
    seed = str(int(path.stem)).encode()
    expected = hashlib.sha256(hashlib.sha256(seed).digest() * 1024).hexdigest()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == expected, path
    checks[path.name] = expected
shutil.copytree(src, backup)
shutil.copytree(backup, restored)
for name, expected in checks.items():
    assert hashlib.sha256((restored / name).read_bytes()).hexdigest() == expected, name
print(json.dumps({"verified_archive_files": len(checks), "verified_restored_files": len(checks),
                  "archive_and_backup_distinct_devices": src.stat().st_dev != backup.stat().st_dev}))
"""


def storage(*args, **kwargs):
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        text=True,
        check=True,
        timeout=kwargs.pop("timeout", 12),
        **kwargs,
    )


def paths():
    return json.loads(storage("status-json", capture_output=True).stdout)["paths"]


def healthy_paths():
    current = paths()
    return current if all(path["up"] for path in current.values()) else None


def wait_until(predicate, limit_s, description):
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(SAMPLE_INTERVAL_S)
    raise TimeoutError(description)


def capture_writer(stream, output, observations):
    with output.open("w", encoding="utf-8") as log:
        for line in stream:
            sample = json.loads(line)
            sample["host_received_monotonic_s"] = time.monotonic()
            log.write(json.dumps(sample) + "\n")
            log.flush()
            observations.append(sample)


def start_captures(output):
    captures = []
    for label in ("a", "b"):
        log = output / f"san-{label}-capture.log"
        with log.open("w", encoding="utf-8") as stderr:
            captures.append(
                subprocess.Popen(
                    ["tcpdump", "-Z", "root", "-i", f"mvq-san{label}", "-s", "192", "-U",
                     "-w", str(output / f"san-{label}.pcap"), "tcp port 3260"],
                    stdout=subprocess.DEVNULL, stderr=stderr,
                )
            )
    return captures


def verify(output):
    suffix = uuid.uuid4().hex[:12]
    archive = f"/srv/mvq/archive/.storage-verify-{suffix}"
    backup = f"/srv/mvq/backup/.storage-verify-{suffix}"
    restored = f"/home/mvqlab/.storage-verify-{suffix}"
    output.mkdir(parents=True, exist_ok=False)
    baseline = paths()
    if not all(path["up"] for path in baseline.values()):
        raise RuntimeError(f"Both paths must be healthy at start: {baseline}")
    (output / "topology.txt").write_text(
        storage("status", capture_output=True).stdout, encoding="utf-8"
    )
    (output / "environment.txt").write_text(
        Path("/var/cache/mvq-san/run/environment.log").read_text(), encoding="utf-8"
    )

    samples = []
    events = []
    captures = start_captures(output)
    writer = None
    reader = None
    try:
        writer = subprocess.Popen(
            ["bash", str(SCRIPT), "ssh", "app", "--",
             f"python3 -u - '{archive}'"],
            text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        assert writer.stdin is not None and writer.stdout is not None
        writer.stdin.write(WRITER)
        writer.stdin.close()
        reader = threading.Thread(
            target=capture_writer, args=(writer.stdout, output / "writes.jsonl", samples), daemon=True
        )
        reader.start()
        wait_until(lambda: len(samples) >= 5, 12, "No durable baseline writes")
        for label, other in (("a", "b"), ("b", "a")):
            # Record immediately before the synchronous host-side fault injection.
            injected = time.monotonic()
            storage("path", label, "down")

            def degraded():
                current = paths()
                if not current[label]["up"] and current[other]["up"]:
                    return current
                return None

            fault_state = wait_until(degraded, 22, f"Path {label} did not become degraded")
            detected = time.monotonic()
            first = wait_until(
                lambda: next((s for s in samples if s["host_received_monotonic_s"] > injected), None),
                4,
                "No durable write after injection",
            )
            on_remaining = wait_until(
                lambda: next((s for s in samples if s["host_received_monotonic_s"] > detected), None),
                8,
                "No durable write with one path confirmed failed",
            )
            event = {
                "path": label, "fault_monotonic_s": injected,
                "degraded_state_observed_s": round(detected - injected, 3),
                "first_durable_write_s": round(first["host_received_monotonic_s"] - injected, 3),
                "durable_write_after_degraded_s": round(
                    on_remaining["host_received_monotonic_s"] - injected, 3
                ),
                "sample": on_remaining, "fault_state": fault_state,
            }
            storage("path", label, "up")
            event["recovered_state"] = wait_until(
                healthy_paths,
                24,
                f"Path {label} did not recover",
            )
            event["pass"] = event["durable_write_after_degraded_s"] <= TARGET_RECOVERY_S
            events.append(event)
            print(json.dumps(event, ensure_ascii=False), flush=True)
        wait_until(lambda: len(samples) >= 10, 3, "Too few durable writes")
    finally:
        for label in ("a", "b"):
            storage("path", label, "up")
        if writer is not None:
            # SSH sessions here are non-interactive. Signal the writer by its unique path
            # inside the guest to let the current fsync finish before integrity checks.
            stop_pattern = f"^python3 -u - {archive}$"
            storage("ssh", "app", "--", f"pkill -TERM -f '{stop_pattern}' || true")
            try:
                writer.wait(timeout=10)
            except subprocess.TimeoutExpired:
                writer.kill()
                writer.wait(timeout=3)
        if reader is not None:
            reader.join(timeout=3)
        for capture in captures:
            if capture.poll() is None:
                capture.send_signal(signal.SIGINT)
                capture.wait(timeout=5)

    checked = storage(
        "ssh", "app", "--", f"python3 - '{archive}' '{backup}' '{restored}'",
        input=CHECKER, capture_output=True,
    )
    integrity = json.loads(checked.stdout)
    result = {"paths": events, "integrity": integrity,
              "max_guest_fsync_s": max(s["fsync_s"] for s in samples),
              "pass": all(item["pass"] for item in events)
              and integrity["archive_and_backup_distinct_devices"]}
    (output / "storage-result.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    storage("ssh", "app", "--", f"rm -rf -- '{archive}' '{backup}' '{restored}'")
    print(json.dumps(result, ensure_ascii=False))
    if not result["pass"]:
        raise SystemExit(1)


if __name__ == "__main__":
    output = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 and sys.argv[1] else (
        Path(tempfile.gettempdir()) / f"mvq-storage-verification-{int(time.time())}"
    )
    print(f"SAN verification evidence: {output}", flush=True)
    verify(output)
