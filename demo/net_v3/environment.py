"""Collect a scoped environment lock and read-only deployment receipt from the Windows workspace."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import sqlite3
import ssl
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
HOST = ("frr", "iproute2", "nftables", "wireguard-tools", "iputils-ping", "tcpdump", "tshark",
        "qemu-system-x86", "qemu-utils", "cloud-image-utils", "ovmf", "python3", "python3.12",
        "libsqlite3-0", "openssl", "curl", "openssh-client", "util-linux")
APP = ("cloud-init", "open-iscsi", "multipath-tools", "libsqlite3-0", "openssl", "python3", "python3.12",
       "iproute2", "systemd", "linux-image-virtual")
SAN = ("cloud-init", "targetcli-fb", "python3-rtslib-fb", "systemd", "iproute2", "linux-image-virtual")


def command(*args, timeout=12):
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed with {result.returncode}: {result.stderr[-400:]}")
    return result.stdout.strip()


def package_rows(names, role):
    # Read only package metadata for the components used by this project.
    fmt = "${binary:Package}\t${Version}\t${Architecture}\n"
    args = ["dpkg-query", "-W", "-f=" + fmt, *names]
    if role != "host":
        raw = command("bash", "storage.sh", "ssh", role, "--", shlex.join(args) + " 2>/dev/null || true")
    else:
        raw = command("bash", "-c", shlex.join(args) + " 2>/dev/null || true")
    versions = {}
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            name, version, arch = parts
            if version:
                versions[name] = {"version": version, "architecture": arch}
    return versions


def linux():
    package = {role: package_rows(names, role) for role,names in (("host",HOST),("app",APP),("san",SAN))}
    script = (ROOT / "storage.sh").read_text()
    base = Path("/var/cache/mvq-san/noble-server-cloudimg-amd64.img")
    image = {"url": re.search("^image_url=(.+)$",script,re.M)[1],
             "sha256": re.search("^image_sha=(.+)$",script,re.M)[1],
             "bytes": base.stat().st_size,
             "verification": "storage.sh verified the downloaded bytes before provisioning; baseline bootstrap.log records OK"}
    vm = {}
    for name in ("app","san"):
        pid = int(Path(f"/var/cache/mvq-san/run/{name}.pid").read_text())
        argv = [x.decode() for x in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") if x]
        vm[name] = {opt: argv[argv.index(opt)+1] for opt in ("-machine","-cpu","-smp","-m")}
        vm[name]["kernel"] = command("bash","storage.sh","ssh",name,"--","uname -r")
    venv = Path("/var/cache/mvq-v3-vision/bin/python")
    vision = {}
    if venv.is_file():
        prog = "import importlib.metadata as m,json; print(json.dumps({p:m.version(p) for p in ('numpy','Pillow','onnxruntime')}))"
        vision = json.loads(command(str(venv),"-c",prog))
    components = {str(f.relative_to(ROOT)):hashlib.sha256(f.read_bytes()).hexdigest()
                  for f in [ROOT/x for x in ("network.sh","lab.sh","storage.sh","storage-guest.sh","quality.py",
                                             "wan_policy.py","net_v3/gateway.sh","net_v3/operations.sh",
                                             "net_v3/site_a.sh","net_v3/deploy_guest.py","operations/service.py",
                                             "operations/actions.py","operations/store.py","operations/reconcile.py",
                                             "operations/camera_outbox.py")]}
    topology = {}
    for ns,ifaces in (("mvq-br",("wg-a","wg-b","lan.40","gw-transit")),("mvq-hq",("wg-a","wg-b","lan.30","svc"))):
        topology[ns] = {}
        for iface in ifaces:
            dev = json.loads(command("ip","-n",ns,"-j","address","show","dev",iface))[0]
            topology[ns][iface] = {"mtu":dev["mtu"],"addresses":[a["local"]+"/"+str(a["prefixlen"]) for a in dev["addr_info"] if a["family"]=="inet"]}
    mounts = command("bash","storage.sh","ssh","app","--",
                     "findmnt -n -o TARGET,SOURCE,FSTYPE -T /srv/mvq/archive && findmnt -n -o TARGET,SOURCE,FSTYPE -T /srv/mvq/backup")
    return {"runtime":{"kernel":platform.release(),"python":platform.python_version(),"openssl":ssl.OPENSSL_VERSION,
                       "sqlite":sqlite3.sqlite_version,"packages":package,"base_image":image,"guests":vm,
                       "edge_inference":vision},
            "deployment":{"topology":topology,"namespaces":sorted(x.split()[0] for x in command("ip","netns","list").splitlines()
                                                                   if x.startswith("mvq-")),
                          "archive_and_backup_mounts":mounts.splitlines(),"source_sha256_at_collection":components}}


def windows():
    script = """$os=Get-CimInstance Win32_OperatingSystem; $cpu=Get-CimInstance Win32_Processor | Select-Object -First 1; $pc=Get-CimInstance Win32_ComputerSystem; [pscustomobject]@{os=$os.Caption;build=$os.BuildNumber;cpu=$cpu.Name;physical_cores=$cpu.NumberOfCores;logical_cpus=$cpu.NumberOfLogicalProcessors;memory_bytes=$pc.TotalPhysicalMemory}|ConvertTo-Json -Compress"""
    info = json.loads(command("powershell","-NoProfile","-NonInteractive","-Command",script))
    info["evidence_python"]=platform.python_version()
    data = json.loads(command("wsl","-d","Ubuntu-24.04","-u","root","--","nice","-n","15",
                              "/usr/bin/python3","net_v3/environment.py","--linux",timeout=60))
    data["runtime"]["windows"]=info
    data["runtime"]["wsl_distribution"]="Ubuntu-24.04"
    return data


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--linux",action="store_true")
    p.add_argument("--out",type=Path)
    p.add_argument("--check-lock",type=Path)
    p.add_argument("--require-source-match",action="store_true")
    p.add_argument("--install-args",choices=("host","app","san"))
    p.add_argument("--from-lock",type=Path)
    a=p.parse_args()
    if a.install_args:
        if not a.from_lock:
            p.error("--install-args requires --from-lock")
        entries=json.loads(a.from_lock.read_bytes())["runtime"]["packages"][a.install_args]
        print(shlex.join(["sudo","apt-get","install","--no-install-recommends",
                          *(name+"="+ver["version"] for name,ver in sorted(entries.items()))]))
        sys.exit(0)
    if a.linux:
        print(json.dumps(linux()))
        sys.exit(0)
    if not a.out and not a.check_lock:
        p.error("use --out or --check-lock from Windows")
    doc=windows() if os.name=="nt" else linux()
    doc["at_utc"]=datetime.now(timezone.utc).isoformat()
    if a.out:
        a.out.parent.mkdir(parents=True,exist_ok=True)
        a.out.write_text(json.dumps(doc,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    if a.check_lock:
        snapshot=json.loads(a.check_lock.read_bytes())
        expected=snapshot["runtime"]
        drift=[key for key,value in expected.items() if doc["runtime"].get(key)!=value]
        ref=snapshot["deployment"]["source_sha256_at_collection"]
        observed=doc["deployment"]["source_sha256_at_collection"]
        changes=[k for k,val in ref.items() if observed.get(k)!=val]
        match=not drift and (not changes or not a.require_source_match)
        print(json.dumps({"match":match,"changed_runtime_sections":drift,"changed_source_files":changes,
                          "source_match_required":a.require_source_match}))
        sys.exit(0 if match else 1)
