"""Start one clean 3-pair campaign using a monotonic clock in the WSL lab processes.
The outer python process records the unmodified wall clock and the monotonic time base.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

HERE = Path(__file__).resolve().parent


def launch(base):
    base.mkdir(exist_ok=False)
    # The WSL test toolchain uses time.time() consistently in its policy, endpoint and poller.
    # Pin its epoch only in these child processes. No change to the guest, kernel, or host.
    offset = time.time()-time.monotonic()
    env = dict(os.environ, PYTHONPATH=str(HERE/"paired_clock"),
               PYTHONDONTWRITEBYTECODE="1", MVQ_PAIR_TIME_ORIGIN=repr(offset))
    source = {p.name:hashlib.sha256(p.read_bytes()).hexdigest()
              for p in (Path(__file__), HERE/"paired_clock/sitecustomize.py", HERE/"paired_protocol.json")}
    provenance={"source":source, "monotonic_epoch_shift_s":offset,
                "reason":"Full campaign repeated after a WSL wall-clock step caused negative durations. All first-attempt inputs and observations kept separately.",
                "policy":"Fixed three paired seeds. No selection by performance. Input and fault protocol unchanged. Every timing endpoint except guest metadata_received_at uses the WSL monotonic clock.",
                "pcap":"Original PCAP kernel timestamps use wall time. Do not compare raw packets.json time windows to monotonic times. audit_paired.py validates packet direction over each separate whole-phase capture."}
    (base/"clock.json").write_text(json.dumps(provenance,indent=2)+"\n")
    with (base/"clock.csv").open("w") as out:
        print("measurement_s,wall_s,monotonic_s",file=out)
        proc=subprocess.Popen(["bash","net_v3/paired_lab.sh",str(base/"campaign")],cwd=HERE.parent,env=env)
        while proc.poll() is None:
            mono=time.monotonic()
            print(f"{mono+offset:.6f},{time.time():.6f},{mono:.6f}",file=out)
            time.sleep(.05)
    raise SystemExit(proc.returncode)


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("output",type=Path)
    launch(p.parse_args().output.resolve())
