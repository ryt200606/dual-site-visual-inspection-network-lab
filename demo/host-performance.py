"""Record the Windows host's AC supply and *effective* power mode during a lab campaign."""
import argparse
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
from hashlib import sha256
import time
import uuid
from bisect import bisect_left, bisect_right

BEST = "ded574b5-45a0-4f42-8737-46345c09c238"


class PowerStatus(ctypes.Structure):
    _fields_ = [("ac", wintypes.BYTE), ("battery", wintypes.BYTE), ("percent", wintypes.BYTE),
                ("saving", wintypes.BYTE), ("remaining", wintypes.DWORD), ("full", wintypes.DWORD)]


def snapshot():
    power = ctypes.WinDLL("powrprof")
    def guid(call):
        value = (ctypes.c_ubyte * 16)()
        status = call(ctypes.byref(value))
        if status:
            raise OSError(status, call.__name__)
        return str(uuid.UUID(bytes_le=bytes(value)))

    supply = PowerStatus()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(supply)):
        raise ctypes.WinError()
    effective = guid(power.PowerGetEffectiveOverlayScheme)
    configured = guid(power.PowerGetUserConfiguredACPowerMode)
    return dict(at=time.time(), ac=int(supply.ac), effective=effective, configured_ac=configured,
                battery_pct=int(supply.percent), valid=(supply.ac==1 and effective==BEST and configured==BEST))


def monitor(folder):
    folder.mkdir(parents=True, exist_ok=True)
    samples = folder / "power-samples.jsonl"
    control = folder / "finish"
    if samples.exists() or control.exists():
        raise ValueError("Choose a fresh monitoring directory.")
    state = snapshot()
    if not state["valid"]:
        raise RuntimeError(f"AC Best Performance is required: {state}")
    # Keep the host awake during measurement. This thread-scoped request is released on exit.
    kernel = ctypes.WinDLL("kernel32")
    kernel.SetThreadExecutionState.argtypes = [wintypes.DWORD]
    kernel.SetThreadExecutionState.restype = wintypes.DWORD
    if not kernel.SetThreadExecutionState(0x80000001):
        raise ctypes.WinError()
    try:
        with samples.open("x", encoding="utf-8", buffering=1) as out:
            deadline = time.monotonic()
            while True:
                try:
                    state = snapshot()
                except OSError as exc:
                    state = dict(at=time.time(),valid=False,error=str(exc))
                out.write(json.dumps(state,separators=(",",":"))+"\n")
                if control.exists():
                    break
                deadline += 1
                time.sleep(max(0,deadline-time.monotonic()))
    finally:
        kernel.SetThreadExecutionState(0x80000000)


def sample_log(file):
    rows=[json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]
    stamps=[row["at"] for row in rows]
    if len(rows)<2 or stamps!=sorted(stamps):
        raise ValueError("Missing samples or a nonmonotonic host clock.")
    def coverage(label, start, end):
        if end < start:
            raise ValueError(f"Negative measurement window: {label}")
        left=bisect_right(stamps,start)-1
        right=bisect_left(stamps,end)
        if left<0 or right>=len(rows):
            raise ValueError(f"Uncovered measurement window: {label}")
        window=rows[left:right+1]
        gap=max((b["at"]-a["at"] for a,b in zip(window,window[1:])), default=0)
        valid=all(r.get("valid") and r["ac"]==1 and r["effective"]==BEST and r["configured_ac"]==BEST for r in window)
        return dict(window=label,start=start,end=end,samples=len(window),max_gap_s=round(gap,4),
                    passed=bool(valid and gap<=3))
    return stamps[0],stamps[-1],coverage


def verify(folder, demonstration, measured_run=None):
    _,last_sample,coverage=sample_log(folder/"power-samples.jsonl")
    run=measured_run or folder.parent
    windows=json.loads((run/"measurement-windows.json").read_text(encoding="utf-8"))["cases"]
    checks=[coverage(x["batch"],x["first_query_start"],max(x["last_durable_ack"],x["last_query_end"])) for x in windows]
    demo=json.loads((demonstration/"dashboard-samples.json").read_text(encoding="utf-8"))
    start=json.loads((run/"measurement-environment.json").read_text(encoding="utf-8"))["observed_at"]
    checks.append(coverage("continuous demonstration",min(d["captured_at"] for d in demo),max(d["captured_at"] for d in demo)))
    stage_file=run/"stage-windows.json"
    if stage_file.exists():
        for stage in json.loads(stage_file.read_text(encoding="utf-8")):
            if stage.get("code") != 0 or "end" not in stage:
                raise ValueError(f"Measurement stage did not finish successfully: {stage['suite']}")
            checks.append(coverage(stage["suite"],stage["start"],stage["end"]))
    campaign_start=min(start,min(check["start"] for check in checks))
    checks.append(coverage("entire campaign including functional regressions",campaign_start,last_sample))
    report=dict(passed=all(c["passed"] for c in checks),sample_interval_s=1,maximum_accepted_gap_s=3,
                effective_guid=BEST,ac_required=True,windows=checks)
    (folder/"power-verification.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(checks[-1]))
    if not report["passed"]:
        raise ValueError("One or more windows lost AC, Best Performance, or sampler coverage.")


def verify_accepted(run, demonstration):
    """Verify every accepted case against an uninterrupted monitor, retaining rejected attempts."""
    def read(file):
        return json.loads(file.read_bytes())
    summary=read(run/"summary.json")
    review=read(run/"power-case-review.json")
    sources=[review[k] for k in ("initial_samples","replacement_samples")]
    logs={name:sample_log(run/name) for name in sources}
    checks=[]
    def check(label,start,end):
        for name,(first,last,measure) in logs.items():
            if first<=start<=end<=last:
                checks.append(dict(**measure(label,start,end),source=name))
                return
        raise ValueError(f"No continuous log covers {label}")
    intervals={w["batch"]:w for w in read(run/"measurement-windows.json")["cases"]}
    rejected=set(review["excluded_batches"])
    selected=set()
    for item in summary["completed"]:
        folder=run/item["evidence"]
        result_file=folder/"result.json"
        batch=read(result_file)["batch"]
        if batch in rejected or batch in selected:
            raise ValueError(f"Invalid selection: {batch}")
        selected.add(batch)
        window=intervals[batch]
        # The controller markers include setup and the final consistency checks.
        # Observer timestamps independently bound polling and durable confirmation.
        start=min(window["control_start"],window["first_query_start"])
        end=max(window["control_end"],window["last_durable_ack"],window["last_query_end"])
        check(batch,start,end)
    if selected!=set(intervals) or len(selected)!=23 or not summary["pass"]:
        raise ValueError("Incomplete accepted experiment set.")
    stages=read(run/"stage-windows.json")
    for stage in stages:
        if stage["suite"] in {"recovery","linkchecks"} or stage["suite"].startswith("power_recheck_"):
            if stage.get("code")!=0:
                raise ValueError(f"Unfinished stage {stage['suite']}")
            check(stage["suite"],stage["start"],stage["end"])
    # The dedicated recording includes lead-in and closing frames outside the dashboard snapshots.
    video=read(demonstration/"video-power-coverage.json")
    check("continuous recorded demonstration",video["recording_begin"],video["recording_end"])
    names={c["window"] for c in checks}
    if not {"recovery","linkchecks","power_recheck_factorial","power_recheck_paths"}<=names:
        raise ValueError("Dedicated regression or replacement stage missing.")
    acl=read(run/"qa-vip-access.json")
    if not acl["pass"]:
        raise ValueError("ACL checks failed.")
    if not acl.get("pcap") or not (run/acl["pcap"]).exists():
        raise ValueError("Missing ACL capture.")
    check("authorized query and isolation tests",acl["start"],acl["end"])
    report=dict(passed=all(c["passed"] for c in checks),accepted_cases=len(selected),
                rejected_batches=sorted(rejected),sample_interval_s=1,maximum_accepted_gap_s=3,
                windows=checks,source_sha256={n:sha256((run/n).read_bytes()).hexdigest() for n in logs},
                sampled_run=run.name,original_review=review["power_audit"],effective_guid=BEST,ac_required=True)
    (run/"qualified-power.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(dict(passed=report["passed"],cases=len(selected),windows=len(checks),
                         maximum_gap_s=max(c["max_gap_s"] for c in checks))))
    if not report["passed"]:
        raise ValueError("Accepted measurement lost effective power mode or monitor coverage.")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",nargs="?",type=Path)
    parser.add_argument("--verify",metavar="DEMO_RUN_DIR",type=Path)
    parser.add_argument("--measured-run",type=Path,help="Formal evidence folder when the host sampling spans multiple runs")
    parser.add_argument("--reviewed",action="store_true",help="Check all selected attempts against the retained logs of a power-qualified rerun")
    args=parser.parse_args()
    if args.reviewed and args.folder and args.verify:
        verify_accepted(args.folder,args.verify)
    elif args.verify and args.folder:
        verify(args.folder,args.verify,args.measured_run)
    elif args.folder:
        monitor(args.folder)
    else:
        print(json.dumps(snapshot()))
