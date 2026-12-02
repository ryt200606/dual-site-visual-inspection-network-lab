"""Run actual business writes on the QEMU iSCSI mount and recover onto the independent guest volume."""
import argparse
import base64
import contextlib
import hashlib
import json
from pathlib import Path
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from service import Remote, sync_once
from store import Problem, verify_database
from verify_operations import HERE, DEMO, Instance, certificate, cli


def mount_info(path):
    p=subprocess.run(["findmnt","-J","-T",str(path),"-o","TARGET,SOURCE,FSTYPE,MAJ:MIN"],
                     capture_output=True,text=True,timeout=8,check=True)
    return json.loads(p.stdout)["filesystems"][0]


def guest(image_path,cuts):
    primary_mount=Path("/srv/mvq/archive"); spare_mount=Path("/srv/mvq/backup")
    a,b=mount_info(primary_mount),mount_info(spare_mount)
    assert a["target"]==str(primary_mount) and b["target"]==str(spare_mount) and a["maj:min"]!=b["maj:min"]
    raw=image_path.read_bytes(); sha=hashlib.sha256(raw).hexdigest()
    def control(path,status):
        print(json.dumps({"request":status,"path":path}),flush=True)
        response=json.loads(sys.stdin.readline())
        assert response["path"]==path and response["status"]==status
        return response
    with contextlib.ExitStack() as stack:
        primary=Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ops-proof-",dir=primary_mount)))
        recovery=Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ops-proof-",dir=spare_mount)))
        tmp=Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ops-lease-")))
        db=primary/"live.sqlite"; edge_db=tmp/"edge.sqlite"; fence=recovery/"writer.sqlite"
        cert,key=certificate(tmp); keys=tmp/"keys.json"; cli("init-keys","--keys",keys)
        tokens=json.loads(keys.read_text())["tokens"]
        cli("fence-init","--db",db,"--fence",fence,"--writer","primary")
        common=("--keys",keys,"--cert",cert,"--key",key)
        hqargs=("--role","hq","--fence",fence,*common)
        main=Instance(stack,tmp,0,*hqargs,"--db",db,"--writer","primary")
        still_live=Instance(stack,tmp,0,*hqargs,"--db",db,"--writer","primary")
        edge=Instance(stack,tmp,0,"--role","edge","--site","B","--db",edge_db,"--predictor-fixture",*common)
        remote=Remote(main.url,tokens["edge:B"],cert)
        ops=Remote(edge.url,tokens["operator:B"],cert)
        manager=Remote(main.url,tokens["hq"],cert)
        record="B/CAM01/SAN/1"
        ops.call("/v3/inspection",{"id":record,"lot":"SAN-LOT","supplier_lot":"SUP-SAN",
                                   "image_b64":base64.b64encode(raw).decode()})
        ops.call("/v3/shipments",{"id":"SAN-SHIP","lot":"SAN-LOT","destination":"quality-probe"})
        sync_once(edge_db,"B",remote,remote)
        first=recovery/"early.sqlite"
        cli("backup","--db",db,"--fence",fence,"--writer","primary","--out",first)
        path_evidence=[]
        if cuts:
            for path in ("a","b"):
                result=control(path,"down")
                started=time.monotonic()
                r=manager.call("/v3/returns",{"id":"RET-"+path,"shipment_id":"SAN-SHIP","note":"confirmed degraded path"})
                result.update(guest_api_write_s=round(time.monotonic()-started,5),new_return=r["id"])
                result["recovered"]=control(path,"up")["paths"]
                path_evidence.append(result)
        manager.call("/v3/returns",{"id":"RET-RECOVER","shipment_id":"SAN-SHIP","note":"QEMU replacement test"})
        before=manager.call("/v3/trace?id=RET-RECOVER")
        stale=cli("promote","--db",first,"--fence",fence,"--expected","primary","--writer","bad",check=False)
        assert stale.returncode and "diverges" in stale.stderr
        verified=recovery/"verified.sqlite"
        backup=json.loads(cli("backup","--db",db,"--fence",fence,"--writer","primary","--out",verified).stdout)
        sync_once(edge_db,"B",remote,remote)
        assert json.loads(cli("prune","--db",edge_db).stdout)["pruned"]==1
        restored_db=recovery/"restored.sqlite"
        shutil.copyfile(verified,restored_db)
        start=time.monotonic(); port=main.port; main.stop()
        promoted=json.loads(cli("promote","--db",restored_db,"--fence",fence,"--expected","primary","--writer","successor").stdout)
        try:
            Remote(still_live.url,tokens["hq"],cert).call("/v3/returns",{"id":"BAD","shipment_id":"SAN-SHIP","note":"fenced"})
            raise AssertionError("old writer accepted a mutation")
        except Problem as exc:
            assert exc.status==503
        replacement=Instance(stack,tmp,port,*hqargs,"--db",restored_db,"--writer","successor")
        assert replacement.url==manager.url.geturl()
        after=manager.call("/v3/trace?id=RET-RECOVER"); rto=time.monotonic()-start
        assert before==after and hashlib.sha256(manager.call("/v3/image?id="+record)).hexdigest()==sha
        reach=verify_database(restored_db)
        assert reach==backup
        manager.call("/v3/returns",{"id":"RET-AFTER","shipment_id":"SAN-SHIP","note":"successor healthy"})
        assert manager.call("/v3/trace?id=RET-AFTER")["key"]=="RET-AFTER"
        value={"passed":True,"storage":a,"independent_backup_and_replacement":b,
               "database_mounts_distinct":True,"retained_source_jpeg_sha256":sha,
               "transport":"real HTTPS in the initiator guest, real iSCSI primary, separate virtio backup",
               "model_scope":"protocol fixture; independent ONNX business suite covers real model",
               "paths_exercised":path_evidence,"snapshot":backup,"replacement_at_first_read":reach,
               "rpo_events":backup["events"]-reach["events"],"rto_same_https_service_s":round(rto,4),
               "verified_return":"RET-RECOVER","successor_write":"RET-AFTER","old_writer_http":503,
               "stale_snapshot_refused":True,"epoch":promoted["epoch"],
               "limits":"single guest and host; fresh validated backup with matched ledger head; fail closed on divergence"}
        print(json.dumps({"result":value}),flush=True)


def host(out,cuts):
    script=DEMO/"storage.sh"
    def storage(*args,timeout=20):
        result=subprocess.run(["bash",str(script),*map(str,args)],capture_output=True,text=True,timeout=timeout)
        if result.returncode: raise RuntimeError(result.stderr+result.stdout)
        return result.stdout.strip()
    def paths(): return json.loads(storage("status-json"))["paths"]
    assert all(p["up"] for p in paths().values())
    remote=storage("ssh","app","--","mktemp -d /tmp/mvq-ops-proof.XXXXXXXX")
    assert re.fullmatch(r"/tmp/mvq-ops-proof\.[A-Za-z0-9]+",remote)
    files=["verify_san.py","verify_operations.py","service.py","actions.py","store.py"]
    image=DEMO/"data/kolektorsdd/kos01/Part0.jpg"
    dirty=set()
    try:
        for f in files: storage("put","app",HERE/f,remote+"/"+f)
        storage("put","app",image,remote+"/source.jpg")
        cmd="cd "+shlex.quote(remote)+" && PYTHONDONTWRITEBYTECODE=1 python3 -u verify_san.py guest --image source.jpg"
        if cuts: cmd+=" --cut-paths"
        with tempfile.TemporaryFile(mode="w+",encoding="utf-8") as err:
            proc=subprocess.Popen(["bash",str(script),"ssh","app","--",cmd],stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE,stderr=err,text=True)
            q=queue.Queue()
            def lines():
                for line in proc.stdout: q.put(line)
                q.put(None)
            threading.Thread(target=lines,daemon=True).start()
            try:
                result=None
                while True:
                    line=q.get(timeout=75)
                    if line is None: break
                    message=json.loads(line)
                    if "result" in message:
                        result=message["result"]
                        continue
                    require_cuts=cuts and message["request"] in ("down","up") and message["path"] in ("a","b")
                    assert require_cuts
                    path,status=message["path"],message["request"]
                    other="b" if path=="a" else "a"
                    start=time.monotonic()
                    if status=="down": dirty.add(path)
                    storage("path",path,status)
                    while time.monotonic()-start<30:
                        snapshot=paths()
                        if snapshot[path]["up"]==(status=="up") and snapshot[other]["up"]: break
                        time.sleep(.3)
                    else: raise RuntimeError("SAN multipath did not reach expected state")
                    if status=="up": dirty.discard(path)
                    reply={"path":path,"status":status,"paths":snapshot,"detection_s":round(time.monotonic()-start,4)}
                    proc.stdin.write(json.dumps(reply)+"\n"); proc.stdin.flush()
                ret=proc.wait(timeout=8)
                if ret or not result:
                    err.seek(0)
                    raise RuntimeError(err.read())
                out.parent.mkdir(parents=True,exist_ok=True)
                out.write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
                print(json.dumps(result))
            finally:
                if proc.poll() is None: proc.kill(); proc.wait(timeout=5)
    finally:
        for path in dirty: storage("path",path,"up")
        # Remove just the staged files in the unique directory we created.
        cleanup="cd "+shlex.quote(remote)+" && rm -f -- "+" ".join([*files,"source.jpg"])+" && rmdir "+shlex.quote(remote)
        storage("ssh","app","--",cleanup)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__); p.add_argument("where",choices=("guest","host"))
    p.add_argument("--out",type=Path); p.add_argument("--image",type=Path); p.add_argument("--cut-paths",action="store_true")
    args=p.parse_args()
    if args.where=="guest": guest(args.image,args.cut_paths)
    else: host(args.out,args.cut_paths)
