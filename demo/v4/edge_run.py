"""Lifecycle for the local station and evidence vaults. Does not manage HQ, WAN or data."""
import argparse
import contextlib
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time

from edge import RUNTIME
from edge_net import process, SITE_PY

HERE=Path(__file__).resolve().parent
PORT=8894


def ensure(ok,message):
    if not ok:
        raise SystemExit(message)


def pid_path(site):
    return RUNTIME/"edge-desk.pid" if site=="desk" else RUNTIME/site/"edge.pid"


def identify(site):
    """Reject unowned pid files including those from another checkout."""
    file=pid_path(site)
    if not file.exists():
        return None
    pid=int(file.read_text().strip())
    ensure(pid>1 and not file.is_symlink(),"invalid PID file")
    root=Path("/proc")/str(pid)
    if not root.exists():
        return None
    args=root.joinpath("cmdline").read_bytes().decode().split("\0")
    if len(args)<2 and not args[0]:
        return None
    ensure(len(args)>=4 and args[1]=="-B","unexpected launcher")
    script=(root/"cwd"/args[2]).resolve()
    if site=="desk":
        ensure(script==HERE/"edge_desk.py","desk belongs to a different checkout")
    else:
        ensure(script==HERE/"edge_net.py" and args[3:5]==["serve",site],"unexpected edge process")
        actual=subprocess.check_output(["ip","netns","identify",str(pid)],timeout=3).strip()
        ensure(actual==("mq4"+site).encode(),"unexpected network namespace")
    return pid


def reachable():
    try:
        with socket.create_connection(("127.0.0.1",PORT),timeout=.4):
            return True
    except OSError:
        return False


def private_link(site,role):
    ensure(identify("desk") and reachable(),"Start the desk first")
    path=RUNTIME/"edge-desk-access.txt"
    ensure(path.stat().st_mode & 0o077==0 and not path.is_symlink(),"role file must be private")
    links=dict(line.split() for line in path.read_text().splitlines())
    value=links[site+"-"+role]
    ensure(re.fullmatch(r"http://127\.0\.0\.1:8894/#[A-Za-z0-9_-]{32}",value),"unexpected link")
    return value


def stop(site):
    pid=identify(site)
    if not pid:
        return
    os.kill(pid,signal.SIGTERM)
    for _ in range(50):
        time.sleep(.08)
        if not identify(site):
            pid_path(site).unlink(missing_ok=True)
            if site=="desk":
                (RUNTIME/"edge-desk-access.txt").unlink(missing_ok=True)
            return
    raise SystemExit("SIGTERM did not stop "+site+" within 4 s")


def begin_desk():
    ensure(not reachable(),"127.0.0.1:8894 is in use by a different process")
    file=RUNTIME/"edge-desk-access.txt"
    ensure(not file.is_symlink(),"bad role file path")
    with file.open("w") as links, (RUNTIME/"edge-desk-err.log").open("a") as logs:
        os.chmod(file,0o600)
        proc=subprocess.Popen([sys.executable,"-B",str(HERE/"edge_desk.py")],cwd=HERE,
                   start_new_session=True,stdin=subprocess.DEVNULL,stdout=links,stderr=logs)
    pid_path("desk").write_text(str(proc.pid))
    for _ in range(30):
        time.sleep(.1)
        if proc.poll() is not None:
            raise RuntimeError("desk startup failed")
        if reachable() and len(file.read_text().splitlines())==6:
            return
    raise RuntimeError("desk did not become ready")


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action",choices=["up","down","status","link"])
    cli.add_argument("--site",choices=["a","b"],default="b")
    cli.add_argument("--role",choices=["viewer","supervisor","operator"],default="viewer")
    args=cli.parse_args()
    ensure(os.name=="posix" and os.geteuid()==0,"Run from a root shell in the lab WSL distribution")
    os.umask(0o077)
    if args.action=="link":
        print(private_link(args.site,args.role))
        return
    initial={s:identify(s) for s in ("a","b","c","desk")}
    if args.action=="up":
        ensure(SITE_PY.exists(),"Install the V3 vision runtime first")
        for site in "abc":
            ensure((Path("/var/run/netns")/("mq4"+site)).exists() and (RUNTIME/site/"server.crt").exists(),
                   "Missing lab namespace. Prepare the lab using net.sh and hq_run.sh first")
            if initial[site]:
                argv=Path(f"/proc/{initial[site]}/cmdline").read_bytes().split(b"\0")
                ensure(b"--live" in argv,"Cannot silently change an existing replay service")
        started=[]
        try:
            for site in "abc":
                if not initial[site]:
                    started.append(site)
                    process(site,True,True)
            if not initial["desk"]:
                started.append("desk")
                begin_desk()
            private_link(args.site,args.role)
        except BaseException:
            for s in reversed(started):
                with contextlib.suppress(Exception,SystemExit):
                    stop(s)
            raise
    elif args.action=="down":
        for site in reversed(initial):
            stop(site)
    for site in initial:
        print(site,"running" if identify(site) else "stopped")


if __name__=="__main__":
    main()
