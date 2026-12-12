"""Offline cross-check of both paired campaigns. Python 3.10+, standard library only."""
import argparse
from collections import Counter
import csv
from hashlib import sha256
import json
import math
import socket
import struct

import paired_policy as trial

BASE = trial.ROOT / "evidence/v3/paired"
PLAN = trial.SPEC
FLOWS = {
    "metadata": ("10.20.20.11", "10.10.50.11", 8443),
    "query": ("10.20.30.10", "10.10.50.11", 8445),
    "image": ("10.20.20.12", "10.10.50.12", 8444),
}


def check(ok, context):
    if not ok:
        raise ValueError(f"Evidence mismatch: {context}")


def load(p):
    return json.loads(p.read_bytes())


def gaps(times):
    return [b-a for a,b in zip(times, times[1:])]


def timing(t, calls):
    rows = t["edge"]
    durations = {
        "metadata": [r["metadata_ack"]-r["created"] for r in rows],
        "image": [r["image_ack"]-r["created"] for r in rows if r["image_ack"]],
        "first_seen": [t["found"][r["id"]]["at"]-r["created"] for r in rows],
        "producer": [c["end"]-c["start"] for c in calls],
        "poll": [q["end"]-q["start"] for q in t["queries"]],
    }
    series = {
        "sampling": [s["at"] for s in t["samples"]],
        "policy": [s["policy"]["updated_at"] for s in t["samples"]],
        "poll": [q["start"] for q in t["queries"]],
        "producer": [c["start"] for c in calls],
    }
    return {
        "negative_durations": {k:sum(x<0 for x in v) for k,v in durations.items()},
        "backsteps": {k:sum(x<0 for x in gaps(v)) for k,v in series.items()},
        "max_gap_s": {k:round(max(gaps(v)),6) for k,v in series.items()},
        "max_poll_clock_disagreement_s": round(max(abs(q["end"]-q["start"]-q["duration"])
                                                    for q in t["queries"]),6),
        "poll_codes": dict(Counter(str(q["code"]) for q in t["queries"])),
    }


def traffic(p):
    # Classic little-endian PCAP, raw IPv4. Use the separate capture for each stage.
    # Do not mix kernel wall timestamps with CLOCK_MONOTONIC timestamps.
    data = p.read_bytes()
    magic,_,_,_,_,_,link = struct.unpack_from("<IHHIIII", data)
    check(magic == 0xa1b2c3d4 and link == 101,p)
    frames = {k:{"out":0, "back":0} for k in FLOWS}
    pos = 24
    while pos < len(data):
        size = struct.unpack_from("<I", data, pos+8)[0]
        pos += 16
        packet = data[pos:pos+size]
        pos += size
        check(len(packet) == size,p)
        if packet[0]>>4 != 4 or packet[9]!=6:
            continue
        h = (packet[0]&15)*4
        length = int.from_bytes(packet[2:4],"big")-h-(packet[h+12]>>4)*4
        if length <= 0:
            continue
        sp,dp = struct.unpack_from(">HH", packet, h)
        src,dst = socket.inet_ntoa(packet[12:16]), socket.inet_ntoa(packet[16:20])
        for name, endpoints in FLOWS.items():
            if (src,dst,dp) == endpoints:
                frames[name]["out"] += 1
            if (dst,src,sp) == endpoints:
                frames[name]["back"] += 1
    return frames


def routes(p,t):
    frames = {k:traffic(p/f"wg-{k}.pcap") for k in "ab"}
    fib = {}
    for window,snapshot in t["fibs"].items():
        fib[window] = {}
        for stream, directions in snapshot["lookups"].items():
            path = directions["out"]["path"]
            check(path in frames and directions["back"]["path"] == path, (p,window,stream))
            for way in ("out","back"):
                check(directions[way]["route"]["dev"] == "wg-"+path,(p,window,way))
            fib[window][stream] = path
            if window == "fault":
                check(min(frames[path][stream].values())>0,(p,stream,"missing two-way payload"))
    check(all(path=="a" for path in fib["baseline"].values()),p)
    return {"fib":fib, "tcp_payload_packets":frames}


def policy_events(t):
    marks = t["marks"]
    policies = {s["policy"]["updated_at"]:s["policy"] for s in t["samples"]}
    active = [p for ts,p in policies.items() if marks["injection"]<=ts<marks["recovery"]]
    first_bad = next((p["updated_at"] for p in active if p["business_bad_cycles"]>0),None)
    switch = next((p["last_switch_at"] for p in active if p["last_switch_at"]),None)
    for p in active:
        f = p["service_fib"]
        out = f["mvq-br"]["10.10.50.11/32"]
        back = f["mvq-hq"]["10.20.20.11/32"]
        check(out==back==p["business_paths"]["metadata"],t["batch"])
    reset = []
    for before,now in zip(active,active[1:]):
        if before["business_bad_cycles"] and not now["business_bad_cycles"] and not now["last_switch_at"]:
            b = now["business_observation"]
            reset.append({"seconds":round(now["updated_at"]-marks["injection"],6),
                          "count_before":before["business_bad_cycles"],"ack_ms":b.get("ack_ms"),
                          "queue_bytes":b.get("primary_queue_bytes"),"hq_health_ms":b.get("hq_health_ms")})
    return {"first_bad_count_s":None if not first_bad else round(first_bad-marks["injection"],6),
            "switch_returned_s":None if not switch else round(switch-marks["injection"],6),
            "counter_resets_before_switch":reset,
            "all_bgp_up":all(p["bgp"]=={"a":"Established","b":"Established"} for p in active),
            "max_A_loss_pct":max(p["paths"]["a"]["loss_pct"] for p in active)}


def inputs(p,t,manifest,calls):
    cfg = PLAN["tests"][t["test"]]
    expected = trial.vs.input_rows("kolektorsdd-oof",t["seed"],cfg["count"],cfg["every"],
                                   "recovery",PLAN["interval_s"])
    check(expected==manifest and trial.quality.digest(trial.quality.json_bytes(manifest))==t["input_hash"],p)
    check(calls[0]["hashes"]==[r["source"]["sha256"] for r in expected],p)
    keys = [f"B/{r['camera']}/{t['batch']}/{r['seq']}" for r in expected]
    archive = t["integrity"]["archive"]
    for rows in (calls[1:],archive,t["edge"]):
        check(Counter(v["id"] for v in rows)==Counter(keys),(p,"key completeness"))
    by_key = {r["id"]:r for r in archive}
    edge = {r["id"]:r for r in t["edge"]}
    for key,row in zip(keys,expected):
        src = row["source"]
        a,e = by_key[key],edge[key]
        check(a["stage"]=="complete" and a["verdict"]==src["verdict"],key)
        check(all(a["source"][k]==src[k] for k in ("id","sha256","mask_sha256")),key)
        img = src["verdict"]=="NG"
        check(a["sha256"]==t["integrity"]["origin_sha256"][key]==(src["sha256"] if img else None),key)
        check(e["bytes"]==(src["bytes"] if img else 0) and bool(e["image_ack"])==img,key)
    events = t["dispatch"]
    for d in events:
        if d["kind"]=="metadata_dispatch":
            check(d["scheduler"]==PLAN["scheduler"],p)
        if d["kind"]=="ack" and d["part"]=="metadata":
            check(d["transport"]==PLAN["transport"],p)
        if d["kind"]=="image_admission":
            check(d["mode"]=="constant" and d["rate_mbps"]==PLAN["image_budget_Mbps"],p)
    check({d["id"] for d in events if d["kind"]=="metadata_dispatch"}==set(keys),p)
    check({d["id"] for d in events if d["kind"]=="ack" and d["part"]=="metadata"}==set(keys),p)


def phase(p,rec,name,final):
    cfg = PLAN["tests"][name]
    t = load(p/"trace.json")
    calls = [json.loads(s) for s in (p/"producer.jsonl").read_bytes().splitlines()]
    check((t["seed"],t["mode"],t["test"])==(rec["seed"],rec["mode"],name),p)
    inputs(p,t,load(p/"manifest.json"),calls)
    result = trial.metrics(t)
    check(result==rec[name]==load(p/"result.json") and result["integrity"],p)
    info = timing(t,calls[1:])
    info.update(routes(p,t))
    if final:
        check(not any(info["negative_durations"].values()) and not any(info["backsteps"].values()),p)
        check(info["max_poll_clock_disagreement_s"] < .01 and info["max_gap_s"]["sampling"] < .5,p)
        check(abs(result["duration_s"]-cfg["duration_s"]) < .1,p)
        marks = t["marks"]
        rows = [r for r in t["edge"] if marks["on"]<=r["created"]<marks["recovery"]]
        for key,value in (("ack_p95_s",lambda r:r["metadata_ack"]),
                          ("branch_p95_s",lambda r:t["found"][r["id"]]["at"])):
            times = sorted(value(r)-r["created"] for r in rows)
            check(round(times[math.ceil(.95*len(times))-1],6)==result[key],(p,key))
        samples = [s for s in t["samples"] if marks["on"]+.3<s["at"]<marks["recovery"]-.3]
        for sample in samples:
            check(sample["policy"]["mode"]==rec["mode"],p)
            for ns in ("mvq-br","mvq-hq"):
                queues = {q["parent"]:q["options"] for q in sample["queues"][ns] if q["kind"]=="netem"}
                if name=="queue":
                    check(all(queues[k]["delay"]["delay"]==.245 for k in ("1:20","1:30"))
                          and queues["1:30"]["rate"]["rate"]==250000,(p,ns))
                else:
                    check(not queues,(p,ns))
        ok_queries = {q["end"] for q in t["queries"] if q["code"]==0}
        check(all(v["at"] in ok_queries for v in t["found"].values()),p)
        info["queue_samples"] = len(samples)
        info["policy"] = policy_events(t)
        seq = sorted(int(r["id"].rsplit("/",1)[1]) for r in rows)
        check(seq==list(range(seq[0],seq[-1]+1)),p)
        info["active_seq_inclusive"] = [seq[0],seq[-1]]
    return info


def audit_campaign(folder,final):
    print("Included (monotonic)" if final else "Excluded (wall clock)")
    print("Seed-policy stage ACK_P95_s first_seen_P95_s observed_B_s")
    records = load(folder/"summary.json")
    check(load(folder/"protocol.json")==PLAN,folder)
    for path,signature in load(folder/"environment.json")["source"].items():
        check(sha256((trial.ROOT/path).read_bytes().replace(b"\r\n",b"\n")).hexdigest()==signature,path)
    order = [(int(k),mode) for k,modes in PLAN["orders"].items() for mode in modes]
    check([(r["seed"],r["mode"]) for r in records]==order,folder)
    output,hashes = {},{}
    for rec in records:
        arm = f'{rec["seed"]}-{rec["mode"]}'
        check(0<rec["finished"]-rec["started"]<=PLAN["timeout_s_per_arm"],arm)
        for name in PLAN["tests"]:
            output[arm+"/"+name] = phase(folder/arm/name,rec,name,final)
            key = str(rec["seed"])+"-"+name
            check(hashes.setdefault(key,rec[name]["input_hash"])==rec[name]["input_hash"],key)
            print(arm,name,rec[name]["ack_p95_s"],rec[name]["branch_p95_s"],rec[name]["to_b_s"])
    return output,hashes


def clock_info(folder):
    clock = load(folder/"clock.json")
    for name,signature in clock["source"].items():
        source = trial.PLAN.parent / ("paired_clock" if name=="sitecustomize.py" else "") / name
        check(sha256(source.read_bytes().replace(b"\r\n",b"\n")).hexdigest()==signature,source)
    with (folder/"clock.csv").open() as stream:
        values = list(csv.DictReader(stream))
    mono = [float(v["monotonic_s"]) for v in values]
    measured = [float(v["measurement_s"]) for v in values]
    wall = [float(v["wall_s"]) for v in values]
    check(min(gaps(measured))>0 and max(abs(m+clock["monotonic_epoch_shift_s"]-a)
          for m,a in zip(mono,measured)) < 5e-6,folder)
    return {"samples":len(mono),"max_gap_s":round(max(gaps(mono)),6),
            "wall_backsteps":sum(x<0 for x in gaps(wall)),
            "largest_wall_minus_monotonic_step_s":round(min(a-b for a,b in zip(gaps(wall),gaps(mono))),6)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write",action="store_true",help="refresh the derived audit only")
    args = parser.parse_args()
    excluded,original = audit_campaign(BASE,False)
    verified,records = audit_campaign(BASE/"monotonic/campaign",True)
    check(original==records,"changed inputs across campaigns")
    output = {"clock":clock_info(BASE/"monotonic"),"inputs":records,
              "excluded_wall_clock_campaign":excluded,"monotonic_campaign":verified}
    path = BASE/"verified.json"
    if args.write:
        path.write_text(json.dumps(output,indent=2)+"\n",encoding="utf-8")
    if path.exists():
        check(load(path)==output,path)
    print("Verified both campaigns. Only monotonic/campaign/summary.json is used for timing.")
    print(output["clock"])


if __name__=="__main__":
    main()
