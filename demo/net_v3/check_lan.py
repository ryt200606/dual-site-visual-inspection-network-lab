"""Prove role ACLs and gateway takeover using real services in isolated lab namespaces."""
import argparse
import json
from pathlib import Path
import re
import signal
import subprocess
import time

DEMO = Path(__file__).resolve().parents[1]
RUNTIME = Path("/var/tmp/mvq-course-demo")
KEYS = RUNTIME / "operations-v3"


def run(args, timeout=6):
    return subprocess.run(args, cwd=DEMO, text=True, capture_output=True, timeout=timeout)


def request(ns, addr, path="/health", identity=None, method="GET"):
    args = ["ip", "netns", "exec", ns, "curl", "--noproxy", "*", "--cacert", str(RUNTIME / "tls.crt"),
            "--connect-timeout", ".45", "--max-time", ".8", "-sS", "-X", method, "-o", "/dev/null",
            "-w", "%{http_code} %{time_total}"]
    if identity:
        file, name = identity
        token = json.loads((KEYS / (file + ".json")).read_text())["tokens"][name]
        args.extend(["-H", "Authorization: Bearer " + token])
    if method == "POST":
        args.extend(["--data", "{}"])
    response = run([*args, "https://" + addr + path])
    code, _, elapsed = response.stdout.partition(" ")
    return {"code": int(code or 0), "elapsed_s": float(elapsed or 0), "curl_exit": response.returncode}


def denied(name):
    doc = json.loads(run(["ip", "netns", "exec", "mvq-br", "nft", "-j", "list", "counter", "inet", "mvq", name]).stdout)
    return next(row["counter"]["packets"] for row in doc["nftables"] if "counter" in row)


def roles():
    hq, op, qa = ("hq", "hq"), ("operator-b", "operator:B"), ("qa", "qa")
    cases = [
        ("hq.control", "mvq-supervisor", "10.10.50.13:8446", "/v3/state?site=B", hq, "GET", 200, None),
        ("hq.image_health", "mvq-supervisor", "10.10.50.12:8448", "/health", None, "GET", 200, None),
        ("operator.local", "mvq-operator", "10.20.20.10:8447", "/v3/state?site=B", op, "GET", 200, None),
        ("qa.read", "mvq-qa", "10.10.50.11:8449", "/v3/state?site=B", qa, "GET", 200, None),
        ("qa.cannot_write", "mvq-qa", "10.10.50.11:8449", "/v3/commands", qa, "POST", 403, None),
        ("qa.control_denied", "mvq-qa", "10.10.50.13:8446", "/health", None, "GET", 0, "denied_other"),
        ("operator.uplink_denied", "mvq-operator", "10.10.50.13:8446", "/health", None, "GET", 0, "denied_operator"),
        ("operator.camera_denied", "mvq-operator", "10.20.10.20:8090", "/health", None, "GET", 0, "denied_operator"),
    ]
    records = {}
    for label, ns, addr, path, role, method, code, counter in cases:
        before = denied(counter) if counter else None
        received = request(ns, addr, path, role, method)
        after = denied(counter) if counter else None
        records[label] = {**received, "namespace": ns, "destination": addr, "expected_http": code,
                          "counter": counter, "before": before, "after": after,
                          "pass": received["code"] == code and (not counter or after > before)}
    return records


def states():
    values = {}
    for ns in ("mvq-gw1", "mvq-gw2"):
        result = run(["ip", "netns", "exec", ns, "vtysh", "-N", ns, "-d", "vrrpd", "-c", "show vrrp"])
        values[ns] = re.findall(r"Status \(v4\)\s+(\w+)", result.stdout)
    return values


def test(out):
    out.mkdir(parents=True, exist_ok=False)
    captures = []
    for ns, dev in [("mvq-gw1","user0"), ("mvq-gw2","user0"), ("mvq-operator","eth0"),
                    ("mvq-hq","lan.30"), ("mvq-br","wg-a"), ("mvq-br","wg-b")]:
        captures.append(subprocess.Popen(["ip","netns","exec",ns,"tcpdump","-Z","root","-U","-s","128","-i",dev,
                                          "-w",str(out / (ns + "-" + dev + ".pcap")),"vrrp or arp or tcp"],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    try:
        time.sleep(.4)
        matrix = roles()
        primary = states()
        fail = run(["bash", "net_v3/gateway.sh", "failover"])
        fail.check_returncode()
        start = time.monotonic()
        probes = []
        win = None
        while time.monotonic() - start < 9:
            probe = request("mvq-operator", "10.20.20.10:8447")
            age = time.monotonic() - start
            probes.append({"after_s": round(age, 4), **probe})
            if probe["code"] == 200 and states().get("mvq-gw2") == ["Master", "Master"]:
                win = round(age, 4)
                break
            time.sleep(.12)
        secondary = states()
    finally:
        run(["bash", "net_v3/gateway.sh", "restore"])
        time.sleep(5)
        for proc in captures:
            proc.send_signal(signal.SIGINT)
        for proc in captures:
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(2)
    recovered = states()
    report = {"measurement": "active WSL2 netns, WireGuard, FRR VRRPv3, real TLS endpoints",
              "matrix": matrix, "before": primary, "after_primary_failure": secondary, "restored": recovered,
              "probes": probes, "first_success_with_secondary_master_s": win,
              "pass": all(t["pass"] for t in matrix.values()) and primary["mvq-gw1"] == ["Master","Master"]
                      and win is not None and win <= 5 and recovered["mvq-gw1"] == ["Master","Master"]}
    print(json.dumps(report))
    (out/"summary.json").write_text(json.dumps(report,indent=2)+"\n")
    return report["pass"]


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--out",type=Path,required=True)
    raise SystemExit(0 if test(parser.parse_args().out.resolve()) else 1)
