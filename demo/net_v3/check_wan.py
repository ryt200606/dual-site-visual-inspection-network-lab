"""Observe actual ISP egress parameters, active tunnel probes and FIB under four isolated faults."""
import argparse
import json
from pathlib import Path
import subprocess
import time

ROOT=Path(__file__).resolve().parents[1]


def run(*cmd,timeout=8):
    return subprocess.run(cmd,cwd=ROOT,capture_output=True,text=True,check=True,timeout=timeout).stdout


def main(out):
    results=[]
    try:
        run("bash","lab.sh","policy","split")
        for change in ("upstream-delay","downstream-delay","bandwidth","jitter"):
            run("bash","network.sh","wan","a",change)
            queues={nic:json.loads(run("ip","netns","exec","mvq-isp-a","tc","-j","qdisc","show","dev",nic))
                    for nic in ("to-hq","to-br")}
            probes=run("ip","netns","exec","mvq-br","env","LC_ALL=C","ping","-I","wg-a","-c","6","-i",".20","-W","1","10.255.1.1")
            samples=[]
            for _ in range(6):
                samples.append(json.loads(Path("/run/mvq-network/policy.json").read_text()))
                time.sleep(.55)
            last=samples[-1]
            options={nic:queues[nic][0]["options"] for nic in queues}
            rate_ok=all((v.get("rate",{}).get("rate",0)==250000 if change=="bandwidth"
                         else not v.get("rate")) for v in options.values())
            results.append({"fault":change,"egress":queues,"probe":probes,"observations":samples,
                            "pass":last["error"] is None and last["bfd"]=={"a":"up","b":"up"}
                                   and rate_ok and all(q and q[0]["kind"]=="netem" for q in queues.values())})
            run("bash","network.sh","wan","a","up")
            run("bash","lab.sh","policy","static")
            if change!="jitter": run("bash","lab.sh","policy","split")
    finally:
        run("bash","network.sh","wan","a","up")
        run("bash","lab.sh","policy","static")
    restored={nic:json.loads(run("ip","netns","exec","mvq-isp-a","tc","-j","qdisc","show","dev",nic))[0]
              for nic in ("to-hq","to-br")}
    clean=all(not q["options"].get("rate") and q["options"]["delay"]["delay"]==.008
              and not q["options"]["delay"]["jitter"] for q in restored.values())
    doc={"measurement":"real netem parameters, ping RTT, BFD and FIB samples; bandwidth setting is configured capacity",
         "trials":results,"post_restore":restored,"pass":clean and all(row["pass"] for row in results)}
    out.write_text(json.dumps(doc,indent=2)+"\n")
    return doc["pass"]


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--out",type=Path,required=True)
    raise SystemExit(0 if main(p.parse_args().out) else 1)
