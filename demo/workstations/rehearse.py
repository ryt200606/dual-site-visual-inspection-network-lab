"""Run local workstations without the network emulator; replication advances on request."""
import argparse
from contextlib import ExitStack
from pathlib import Path
import json
import signal
import subprocess
import sys
import time
from urllib.request import urlopen

HERE=Path(__file__).resolve().parent
SERVICE=HERE.parent/"operations"/"service.py"


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory",type=Path)
    cli.add_argument("--port",type=int,default=8971)
    cfg=cli.parse_args()
    folder=cfg.directory.resolve()
    folder.mkdir(parents=True,exist_ok=True)
    keys=folder/"keys.json"
    db=folder/"HQ.sqlite"
    fence=folder/"authority.sqlite"
    models=HERE.parent/"evidence"/"v3"/"vision"
    def admin(*args):
        subprocess.run([sys.executable,str(SERVICE),*map(str,args)],check=True,timeout=20)
    if not keys.exists():admin("init-keys","--keys",keys)
    if not fence.exists():admin("fence-init","--db",db,"--fence",fence,"--writer","primary")
    procs=[]
    def stop(proc):
        if proc.poll() is None:
            proc.terminate()
            try:proc.wait(5)
            except subprocess.TimeoutExpired:proc.kill();proc.wait(5)
    with ExitStack() as stack:
        def spawn(file,*args):
            log=stack.enter_context((folder/(str(args[-1])+"-service.log")).open("a",encoding="utf-8"))
            proc=subprocess.Popen([sys.executable,str(file),*map(str,args)],stdout=log,stderr=log)
            procs.append(proc);stack.callback(stop,proc)
        spawn(SERVICE,"serve","--role","hq","--keys",keys,"--db",db,"--fence",fence,"--writer","primary","--port",9891)
        spawn(SERVICE,"serve","--role","edge","--site","B","--keys",keys,"--db",folder/"B.sqlite","--model-dir",models,"--port",9892)
        for offset,(role,identity,upstream) in enumerate([("branch","operator:B",9892),("hq","hq",9891),("observer","qa",9891)]):
            spawn(HERE/"console.py","--role",role,"--identity",identity,"--keys",keys,"--model-dir",models,
                "--upstream","http://127.0.0.1:"+str(upstream),"--run-id","本地服务联调","--port",cfg.port+offset)
        for _ in range(50):
            if any(p.poll() is not None for p in procs):raise RuntimeError("A local service exited; check run logs")
            try:
                for port in [9891,9892]: urlopen(f"http://127.0.0.1:{port}/health",timeout=1).close()
                print("READY",flush=True);break
            except OSError:time.sleep(.2)
        else:raise RuntimeError("startup timeout")
        while not (folder/"finish").exists():
            if any(p.poll() is not None for p in procs):raise RuntimeError("A local service exited")
            time.sleep(.4)


if __name__=="__main__":main()

