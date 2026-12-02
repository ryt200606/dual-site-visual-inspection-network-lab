"""Bounded live tests of class-only impairment and a stalled HQ archive."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

DEMO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEMO))
import acceptance as lab

STATE = Path("/run/mvq-network")


def shell(*args, timeout=12):
    return subprocess.run(args, capture_output=True, check=True, text=True, timeout=timeout, cwd=DEMO)


def phase_qdisc(active):
    for ns in ("mvq-br","mvq-hq"):
        for band in (20,30):
            params = ["netem","delay","245ms","limit","256"] if active else ["pfifo","limit","128"]
            if active and band == 30:
                params += ["rate","2mbit"]
            shell("ip","netns","exec",ns,"tc","qdisc","replace","dev","wg-a","parent",f"1:{band}",
                  "handle",f"{100 + band if active else band}:",*params)


def collect(seconds):
    start = time.monotonic()
    samples = []
    while time.monotonic() - start < seconds:
        samples.append(json.loads((STATE/"policy.json").read_text()))
        time.sleep(.21)
    return samples


def primary_healthy(sample):
    a = sample.get("paths",{}).get("a",{})
    return (sample.get("bfd")=={"a":"up","b":"up"} and a.get("received")==5
            and (a.get("rtt_ms") or 1000)<80)


def test(out, batch, mode):
    out.mkdir(parents=True,exist_ok=False)
    marks = {}
    running = None
    paused = False
    valid = {}
    try:
        shell("bash","lab.sh","policy",mode)
        shell("bash","lab.sh","transport","persistent")
        shell("bash","lab.sh","image-policy","fixed")
        shell("bash","lab.sh","scheduler","fifo")
        marks["start"] = time.time()
        running = lab.producer("B",batch,130,.10,1,out/"producer.jsonl")
        time.sleep(2.8)
        baseline=collect(2)
        marks["congestion_start"]=time.time()
        phase_qdisc(True)
        impairment=collect(15)
        marks["congestion_end"]=time.time()
        phase_qdisc(False)
        # When the entire archive is slow, the two paths share the same cause.
        # Wait for real traffic to drain before establishing a second observation.
        lab.finish(running)
        running=None
        lab.wait_drained(batch,130)
        shell("bash","lab.sh","policy","static")
        shell("bash","lab.sh","policy",mode)
        second=batch+"H"
        running=lab.producer("B",second,36,.16,4,out/"hq-producer.jsonl")
        time.sleep(1.7)
        marks["archive_stall_start"]=time.time()
        shell("bash","storage.sh","ssh","app","--","sudo systemctl kill -s STOP mvq-archive")
        paused=True
        hq_stall=collect(5)
        shell("bash","storage.sh","ssh","app","--","sudo systemctl kill -s CONT mvq-archive")
        paused=False
        marks["archive_stall_end"]=time.time()
        lab.finish(running)
        running=None
        complete=lab.wait_drained(second,36)
        selected=any(x.get("reason")=="business_queue_congestion" and primary_healthy(x) for x in impairment)
        valid={"icmp_and_bfd_healthy":any(map(primary_healthy,impairment)),
               "detect_class_congestion":selected if mode=="slo" else not selected,
               "archive_stall_without_wan_change":all(x["business_paths"]["metadata"]=="a" for x in hq_stall),
               "archive_progress_after_resume":complete["complete"]==36}
        (out/"observations.json").write_text(json.dumps({"baseline":baseline,"class_impairment":impairment,
                                                       "hq_archive_stall":hq_stall},indent=2)+"\n")
    finally:
        if paused:
            shell("bash","storage.sh","ssh","app","--","sudo systemctl kill -s CONT mvq-archive")
        if running:
            lab.clean_processes([running])
        phase_qdisc(False)
        shell("bash","lab.sh","transport","legacy")
        shell("bash","lab.sh","policy","static")
        shell("bash","lab.sh","image-policy","fixed")
    result={"batch":batch,"mode":mode,"measurement":"real WSL/Linux netns and QEMU archive; synthetic inspection workload",
            "checks":valid,"marks":marks,"pass":all(valid.values())}
    (out/"summary.json").write_text(json.dumps(result,indent=2)+"\n")
    print(json.dumps(result))
    return result["pass"]


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--batch",required=True)
    parser.add_argument("--mode",choices=("split","slo"),required=True)
    a=parser.parse_args()
    raise SystemExit(0 if test(a.out.resolve(),a.batch,a.mode) else 1)
