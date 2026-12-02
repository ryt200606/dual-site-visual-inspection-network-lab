"""Exercise real SQLITE_FULL on a private 8 MiB mounted filesystem and restart the camera sender."""
import argparse
import base64
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from service import Remote
from verify_operations import DEMO, HERE, Instance, certificate, cli


def run(out):
    if sys.platform!="linux" or os.geteuid()!=0:
        raise RuntimeError("run as root in an isolated Linux mount namespace")
    with tempfile.TemporaryDirectory(prefix="mvq-capacity-") as d:
        base=Path(d); volume=base/"bounded"; volume.mkdir()
        subprocess.run(["mount","-t","tmpfs","-o","size=8M,mode=0700","mvq-intake-proof",str(volume)],
                       check=True,timeout=10)
        try:
            with contextlib.ExitStack() as stack:
                cert,key=certificate(base); keys=base/"keys.json"; cli("init-keys","--keys",keys)
                item=next((DEMO/"data/kolektorsdd").rglob("*.jpg"))
                payload={"id":"B/CAM01/CAPACITY/1","lot":"LIMITED","supplier_lot":"SUP-CAP",
                         "image_b64":base64.b64encode(item.read_bytes()).decode()}
                incoming=base/"capture.json"; incoming.write_text(json.dumps(payload),encoding="utf-8")
                spool=base/"camera.sqlite"
                edge=Instance(stack,base,0,"--role","edge","--site","B","--db",volume/"edge.sqlite",
                              "--keys",keys,"--cert",cert,"--key",key,"--predictor-fixture")
                who=json.loads(keys.read_text())["tokens"]["operator:B"]
                remote=Remote(edge.url,who,cert)
                def camera(*args):
                    r=subprocess.run([sys.executable,str(HERE/"camera_outbox.py"),*map(str,args)],
                                     capture_output=True,text=True,timeout=14,check=True)
                    return json.loads(r.stdout)
                camera("enqueue","--db",spool,"--payload",incoming)
                def deliver():
                    return camera("deliver","--db",spool,"--edge-url",edge.url,"--keys",keys,
                                  "--site","B","--ca",cert,"--retry-s","0.1")
                filesystem=os.statvfs(volume)
                # WAL may need 32 KiB of shm during the attempt; leave room for that but not the JPEG pages.
                remaining=48*1024
                filler=volume/"occupancy.bin"
                with filler.open("wb") as handle:
                    os.posix_fallocate(handle.fileno(),0,filesystem.f_bavail*filesystem.f_frsize-remaining)
                limited=os.statvfs(volume)
                rejected=deliver()
                assert rejected[0]["http"]==507 and rejected[0]["state"]=="pending",rejected
                assert not remote.call("/v3/state")["inspections"]
                filler.unlink()
                time.sleep(.15)
                repaired=deliver()
                assert repaired[0]["http"]==200 and repaired[0]["state"]=="sent",repaired
                assert camera("enqueue","--db",spool,"--payload",incoming)["state"]=="sent"
                assert deliver()==[]
                receipts=remote.call("/v3/state")["inspections"]
                assert len(receipts)==1 and receipts[0]["id"]==payload["id"]
                value={"passed":True,"storage":"private mounted tmpfs with kernel-enforced limit",
                       "capacity_bytes":filesystem.f_blocks*filesystem.f_frsize,
                       "free_at_first_request":limited.f_bavail*limited.f_frsize,"jpeg_bytes":item.stat().st_size,
                       "retained":rejected,"retried_after_restart":repaired,"durable_keys":[r["id"] for r in receipts],
                       "model_scope":"fixture-only; test exercises physical storage limit and delivery"}
                out.parent.mkdir(parents=True,exist_ok=True)
                out.write_text(json.dumps(value,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
                print(json.dumps(value))
        finally:
            subprocess.run(["umount",str(volume)],check=True,timeout=10)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__); p.add_argument("--out",type=Path,required=True)
    run(p.parse_args().out)
