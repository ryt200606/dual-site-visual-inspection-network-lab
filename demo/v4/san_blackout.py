#!/usr/bin/env python3
"""Two-second all-path fsync probe; only inside the private course mount ns.

Run an idle application guest with both paths healthy. The host never mounts
or modifies the LUN. Only one anonymous file created by this probe is used.
Leave storage.sh and the guest path-retry policy unmodified.
"""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import signal
import subprocess
import sys
import time

DEMO = Path(__file__).resolve().parents[1]
LAB = Path("/var/tmp/mvq-course-demo")
WATCH = Path("/var/tmp/mvq4/labstate")
STORAGE = DEMO / "storage.sh"
EVIDENCE = DEMO / "evidence/v4/san-blackout"
MONO = time.monotonic
HOLD = 2.0

GUEST = """
import hashlib, json, os, sys, tempfile, time, subprocess

mount = "/srv/mvq/archive"
desc = json.loads(subprocess.check_output(
    ["findmnt", "-J", "-T", mount, "-o", "TARGET,SOURCE,FSTYPE,MAJ:MIN"],
    timeout=5))["filesystems"][0]
if not (os.uname().nodename == "mvq-app" and desc["target"] == mount
        and desc["source"].startswith("/dev/mapper/") and desc["fstype"] == "ext4"):
    raise SystemExit("Unexpected guest or volume")
def send(**kw):
    print(json.dumps(kw),flush=True)

with tempfile.TemporaryFile(dir=mount,prefix=".mvq-io-check-") as f:
    fd = f.fileno()
    if os.fstat(fd).st_nlink != 0:
        raise SystemExit("probe is not anonymous")
    initial, changed = os.urandom(4096), os.urandom(4096)
    if os.pwrite(fd, initial, 0) != len(initial):
        raise OSError('short baseline write')
    t = time.monotonic()
    os.fsync(fd)
    elapsed = time.monotonic()-t
    if os.pread(fd, len(initial), 0) != initial:
        raise OSError('baseline comparison failed')
    send(phase="ready", healthy_fsync_s=elapsed, mount=desc,
         bytes=len(changed), digest=hashlib.sha256(changed).hexdigest(), links=0)
    if sys.stdin.readline().strip() != "issue":
        raise SystemExit("injection aborted")
    try:
        if os.pwrite(fd, changed, 0) != len(changed):
            raise OSError('short probe write')
        send(phase="before_fsync")
        t = time.monotonic()
        os.fsync(fd)
        elapsed = time.monotonic()-t
    except OSError as e:
        send(phase="error", errno=e.errno)
        raise
    send(phase="ack", elapsed_guest_s=elapsed)
    os.posix_fadvise(fd,0,len(changed),os.POSIX_FADV_DONTNEED)
    readback = os.pread(fd,len(changed),0)
    send(phase="readback", equal=(readback==changed),
         digest=hashlib.sha256(readback).hexdigest())
"""


def run(*args, timeout=8):
    p = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       timeout=timeout, check=True)
    return p.stdout


def path(which, state):
    run("bash", STORAGE, "path", which, state, timeout=7)


def paths():
    return json.loads(run("bash", STORAGE, "status-json", timeout=14))["paths"]


def interfaces():
    result = {}
    for tap in ("mvq-tgta", "mvq-tgtb"):
        link = json.loads(run("ip", "-j", "link", "show", "dev", tap, timeout=.25))[0]
        if Path(f"/sys/class/net/{tap}/ifalias").read_text().strip() != "mvq-san-managed":
            raise RuntimeError(f"not a managed test port: {tap}")
        result[tap] = {"admin_up": "UP" in link["flags"],
                       "operstate": link["operstate"], "index":link["ifindex"]}
    return result


def receive(proc, timeout):
    if not select.select([proc.stdout],[],[],timeout)[0]:
        raise TimeoutError("guest acknowledgement timeout")
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError("guest probe exited without the expected response")
    return json.loads(line)


def restore():
    failures = []
    for name in 'ab':
        try:
            path(name, "up")
        except Exception as exc:
            failures.append(repr(exc))
    if failures:
        raise RuntimeError("failed restoring SAN paths " + repr(failures))


def watchdog():
    # Independent recovery, even if the primary observer unexpectedly exits.
    # A pipe carries one byte only after both interfaces are restored.
    r, w = os.pipe()
    child = subprocess.Popen([sys.executable, "-B", "-c",
         "import sys,select,os; from san_blackout import restore;"
         "f=int(sys.argv[1]); ok=select.select([f],[],[],3.8)[0] and os.read(f,1)==b'1';"
         "ok or restore()",str(r)], pass_fds=(r,), start_new_session=True,
         cwd=Path(__file__).resolve().parent, stdin=subprocess.DEVNULL)
    os.close(r)
    return child,w


def check_guard():
    if __debug__ is False:
        raise SystemExit("Enable checks")
    pid = int(run("systemctl","show","mq4-lab","-p","MainPID","--value").strip())
    if pid < 2 or not LAB.samefile(WATCH) or not Path("/proc/self/ns/mnt").samefile(
            f"/proc/{pid}/ns/mnt"):
        raise SystemExit("Requires the live isolated mq4-lab mount namespace")
    if not all(i["admin_up"] for i in interfaces().values()):
        raise SystemExit("Both owned inputs must start up")


def probe(record):
    check_guard()
    record.update(initial=paths(),before=interfaces())
    assert len(record["initial"])==2 and all(v["up"] for v in record["initial"].values())
    cmd = "python3 -u -c " + shlex.quote(GUEST)
    p = subprocess.Popen(["bash", STORAGE,"ssh","app","--",cmd], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, bufsize=0, start_new_session=True)
    try:
        record["baseline"] = receive(p,20)
        assert record["baseline"]["phase"] == "ready"
        guard, done = watchdog()
        t0 = MONO()
        try:
            path("a","down")
            path("b","down")
            record["down"] = interfaces()
            assert all(not v["admin_up"] for v in record["down"].values())
            record["dual_down_s"] = MONO()-t0
            p.stdin.write(b"issue\n")
            record["issued"] = receive(p,.80)
            assert record["issued"]["phase"]=="before_fsync"
            issued = MONO()
            record["issued_s"] = issued-t0
            readable = select.select([p.stdout],[],[],HOLD)[0]
            record["wait_s"] = MONO()-issued
            record["early_response"] = receive(p,.1) if readable else None
            record["before_restore"] = interfaces()
            record["restore_start_s"] = MONO()-t0
        finally:
            try:
                restore()
                os.write(done,b"1")
            finally:
                os.close(done)
                record["watchdog_exit"] = guard.wait(timeout=18)
        record["restore_end_s"] = MONO()-t0
        record["after"] = interfaces()
        assert all(v["admin_up"] for v in record["after"].values())
        record["ack"] = record["early_response"] or receive(p,60)
        record["ack_seen_s"] = MONO()-t0
        assert record["ack"]["phase"]=="ack"
        record["readback"] = receive(p,10)
        assert p.wait(timeout=6)==0
        assert record["readback"]["phase"]=="readback" and record["readback"]["equal"]
        assert record["readback"]["digest"]==record["baseline"]["digest"]
        assert record["watchdog_exit"]==0
        assert all(not v["admin_up"] for v in record["before_restore"].values())
        assert not readable and record["wait_s"] >= HOLD and record["ack"]["elapsed_guest_s"]>=HOLD
        record["passed"] = True
    finally:
        if p.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid,signal.SIGTERM)
            p.wait(timeout=6)
        end=MONO()+35
        while True:
            record["final_paths"] = paths()
            if all(v["up"] for v in record["final_paths"].values()):
                break
            if MONO()>=end:
                record["passed"]=False
                raise TimeoutError("path recovery not confirmed")
            time.sleep(2)


if __name__ == "__main__":
    out = EVIDENCE/(time.strftime("%Y%m%dT%H%M%S")+".json")
    EVIDENCE.mkdir(exist_ok=True,parents=True)
    if out.exists():
        raise SystemExit("evidence file exists")
    observation = dict(passed=False,hold_s=HOLD,
        date_local=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        scope="QEMU guest fsync, two target TAP links interrupted briefly; "
              "no assertion about physical controller power loss or indefinite outages")
    try:
        probe(observation)
    except BaseException as exc:
        observation.update(passed=False,error=repr(exc))
        raise
    finally:
        with out.open("x") as fh:
            json.dump(observation,fh,indent=2)
            fh.write("\n")
        print(out, json.dumps(observation), flush=True)

