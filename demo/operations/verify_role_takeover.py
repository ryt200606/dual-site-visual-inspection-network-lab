"""Exclusive-window rehearsal on the actual three role endpoints, using isolated data and temporary credentials."""
import argparse
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlencode

from service import Remote, sync_once
from store import Problem, verify_database
from verify_operations import HERE, DEMO, Instance, certificate, cli

PLANES={"control":("10.10.50.13",8446),"image":("10.10.50.12",8448),"read":("10.10.50.11",8449)}
WORKERS={"hq":"mvq-supervisor","qa":"mvq-qa"}
RUN=Path("/var/tmp/mvq-course-demo")
PROD_CERT=Path("/opt/mvq/tls.crt")
PROD_KEY=Path("/opt/mvq/tls.key")
LIVE_DB="/srv/mvq/archive/ops-v3/hq.sqlite"
SOURCE_KEY="B/CAM01/ROLE-FIXTURE/1"
WORK_ID="ROLE-HQ-HOLD"
BEFORE_RETURN="ROLE-RET-PRIOR"
NEW_RETURN="ROLE-RET-SUCCESSOR"


def command(argv,timeout=18):
    r=subprocess.run(list(map(str,argv)),capture_output=True,text=True,timeout=timeout)
    if r.returncode: raise RuntimeError(r.stderr.strip() or r.stdout.strip() or f"command failed: {argv[0]}")
    return r.stdout.strip()


def proc_identity(pid):
    proc=Path(f"/proc/{pid}")
    try:
        start=proc.joinpath("stat").read_text().split(") ")[-1].split()[19]
        args=[os.fsdecode(x) for x in proc.joinpath("cmdline").read_bytes().split(b"\x00") if x]
        return {"pid":pid,"start":start,"args":args}
    except (OSError,IndexError):
        return None


def capture_units():
    result={}
    for plane,(address,port) in PLANES.items():
        unit="mvq-ops-"+plane+".service"
        pid=int(command(["systemctl","show","-p","MainPID","--value",unit]))
        identity=proc_identity(pid)
        if not identity: raise RuntimeError(f"production unit is not active: {unit}")
        args=identity["args"]
        if "/opt/mvq/operations/service.py" not in args or LIVE_DB not in args or str(port) not in args or address not in args:
            raise RuntimeError("unexpected original unit command for "+unit)
        result[unit]={"args":args,"restart":command(["systemctl","show","-p","Restart","--value",unit])}
    return result


def write_spec(path,data):
    temporary=path.with_suffix(".partial")
    temporary.write_text(json.dumps(data),encoding="utf-8"); temporary.chmod(0o600); os.replace(temporary,path)


def rollback(path):
    if not path.is_file(): return
    value=json.loads(path.read_text())
    if not value["armed"]: return
    for saved in value["test_processes"]:
        current=proc_identity(saved["pid"])
        if current and current==saved and str(HERE/"service.py") in current["args"]:
            os.kill(saved["pid"],signal.SIGTERM)
    for _ in range(24):
        if not any(proc_identity(p["pid"])==p for p in value["test_processes"]): break
        time.sleep(.1)
    for unit,spec in value["units"].items():
        def property_value(prop):
            r=subprocess.run(["systemctl","show","-p",prop,"--value",unit],capture_output=True,text=True,timeout=5)
            return r.stdout.strip()
        state=property_value("ActiveState")
        if state=="active": continue
        loaded=property_value("LoadState")
        if loaded=="loaded":
            command(["systemctl","start",unit])
        else:
            command(["systemd-run","--quiet","--collect","--unit",unit,
                     "--property=Restart="+spec["restart"],*spec["args"]])
    for _ in range(30):
        try:
            now=capture_units()
            if all(now[k]["args"]==s["args"] for k,s in value["units"].items()): break
        except (RuntimeError,ValueError): pass
        time.sleep(.2)
    else: raise RuntimeError("original headquarters units did not resume their saved commands")
    value["armed"]=False; write_spec(path,value)


def handshake(msg,expected):
    print(json.dumps(msg),flush=True)
    readable,_,_=select.select([sys.stdin],[],[],32)
    if not readable or sys.stdin.readline().strip()!=expected:
        raise RuntimeError("controller disconnected; restoring original service")


def guest():
    staging=HERE
    spec_path=staging/"rollback.json"
    with contextlib.ExitStack() as stack:
        root=Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ops-role-",dir="/srv/mvq/archive")))
        vault=Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ops-role-",dir="/srv/mvq/backup")))
        temp=Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ops-role-")))
        live,restored,fence,old=root/"source.sqlite",vault/"successor.sqlite",vault/"authority.sqlite",vault/"old.sqlite"
        seed_cert,seed_key=certificate(temp)
        keys=staging/"test-keys.json"; tokens=json.loads(keys.read_text())["tokens"]
        cli("fence-init","--db",live,"--fence",fence,"--writer","p")
        test_args=("--keys",keys,"--fence",fence,"--role","hq")
        # Build a genuine business history on the mounted SAN, independent from the live database.
        baseline=Instance(stack,temp,0,*test_args,"--db",live,"--writer","p","--cert",seed_cert,"--key",seed_key)
        edge_db=temp/"branch.sqlite"
        edge=Instance(stack,temp,0,"--role","edge","--site","B","--db",edge_db,"--keys",keys,
                      "--cert",seed_cert,"--key",seed_key,"--predictor-fixture")
        op=Remote(edge.url,tokens["operator:B"],seed_cert)
        sender=Remote(baseline.url,tokens["edge:B"],seed_cert)
        hq=Remote(baseline.url,tokens["hq"],seed_cert)
        image=(staging/"source.jpg").read_bytes()
        op.call("/v3/inspection",{"id":SOURCE_KEY,"lot":"ROLE-LOT","supplier_lot":"ROLE-SUP",
                                 "image_b64":base64.b64encode(image).decode()})
        op.call("/v3/shipments",{"id":"ROLE-SHIP","lot":"ROLE-LOT","destination":"role test dock"})
        sync_once(edge_db,"B",sender,sender)
        hq.call("/v3/commands",{"id":WORK_ID,"site":"B","lot":"ROLE-LOT","action":"hold","note":"exercise command"})
        sync_once(edge_db,"B",sender,sender); baseline.stop(); edge.stop()
        snapshot=json.loads(cli("backup","--db",live,"--fence",fence,"--writer","p","--out",old).stdout)
        specs={"armed":True,"units":capture_units(),"test_processes":[]}
        def install(database,writer):
            instances=[]
            for plane,(address,port) in PLANES.items():
                p=Instance(stack,temp,port,*test_args,"--db",database,"--writer",writer,"--cert",PROD_CERT,
                           "--key",PROD_KEY,"--plane","readonly" if plane=="read" else plane,"--bind",address)
                identity=proc_identity(p.process.pid)
                if not identity: raise RuntimeError("test service stopped during installation")
                instances.append(p); specs["test_processes"].append(identity); write_spec(spec_path,specs)
            return instances
        handshake({"stage":"prepared","initial":snapshot,"sha":hashlib.sha256(image).hexdigest()},"install")
        write_spec(spec_path,specs)
        def interrupted(_number,_frame):
            raise RuntimeError("guest interrupted")
        signal.signal(signal.SIGTERM,interrupted); signal.signal(signal.SIGHUP,interrupted)
        try:
            command(["systemctl","stop",*specs["units"]])
            first=install(live,"p")
            handshake({"stage":"primary"},"freeze")
            boundary=verify_database(live)
            revoked=json.loads(cli("fence-writer","--fence",fence,"--expected","p").stdout)
            handshake({"stage":"fenced","revoked":revoked},"takeover")
            for p in first: p.stop()
            live.rename(root/"unavailable-primary.sqlite")
            rebuilt=json.loads(cli("reconcile","--snapshot",old,"--out",restored,"--fence",fence,
                                    "--expected",revoked["writer"]).stdout)
            lease=json.loads(cli("promote","--db",restored,"--fence",fence,"--expected",revoked["writer"],"--writer","s").stdout)
            second=install(restored,"s")
            handshake({"stage":"successor","baseline":boundary,"rebuilt":rebuilt,"lease":lease,
                       "archive_device":root.stat().st_dev,"successor_device":vault.stat().st_dev},"restore")
            for p in second: p.stop()
        finally:
            rollback(spec_path)
        print(json.dumps({"stage":"restored"}),flush=True)


def pause_sync():
    paused=[]
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit(): continue
            item=proc_identity(int(entry.name))
            if not item: continue
            argv=item["args"]
            if "sync" in argv and "--watch" in argv and "--edge-db" in argv and any(
                a.endswith("/operations/service.py") for a in argv):
                path=Path(argv[argv.index("--edge-db")+1])
                if not path.is_relative_to(RUN): continue
                current=proc_identity(item["pid"])
                if item==current:
                    os.kill(item["pid"],signal.SIGSTOP); paused.append(item)
        return paused
    except BaseException:
        resume_sync(paused)
        raise


def resume_sync(paused):
    for s in paused:
        if proc_identity(s["pid"])==s: os.kill(s["pid"],signal.SIGCONT)


def role_probe(identity,endpoint,route,keys,body=None):
    host,port=PLANES[endpoint]; namespace=WORKERS[identity]
    args=["ip","netns","exec",namespace,sys.executable,str(Path(__file__).resolve()),"probe","--url",f"https://{host}:{port}",
          "--identity",identity,"--keys",str(keys),"--route",route]
    if body is not None: args+=["--body",json.dumps(body,ensure_ascii=False)]
    return json.loads(command(args,timeout=15))


def inventory(keys):
    reply=role_probe("qa","read","/v3/state",keys)
    if reply["status"]!=200: raise RuntimeError("actual QA endpoint unavailable")
    return {e["id"] for e in reply["body"]["events"]}


def host(out):
    storage=DEMO/"storage.sh"
    def remote(*args): return command(["bash",storage,*args],timeout=30)
    def stage(f,d): remote("put","app",f,remote_dir+"/"+d)
    assert os.geteuid()==0
    role_dir=RUN/"operations-v3"
    original_keys=role_dir/"qa.json"
    # Exclusive use is scheduled by the operator. Preserve existing service data and sync processes.
    initial=inventory(original_keys)
    remote_dir=remote("ssh","app","--","mktemp -d /tmp/mvq-roles.XXXXXXXX")
    assert re.fullmatch(r"/tmp/mvq-roles\.[A-Za-z0-9]+",remote_dir)
    files=["verify_role_takeover.py","verify_operations.py","reconcile.py","actions.py","store.py","service.py"]
    remote_cmd="cd "+shlex.quote(remote_dir)+" && sudo env PYTHONDONTWRITEBYTECODE=1 python3 -u verify_role_takeover.py "
    paused=[]; proc=None; result=None; restored=False
    with tempfile.TemporaryDirectory(prefix="mvq-role-client-") as t:
        tmp=Path(t); keys=tmp/"test-keys.json"; cli("init-keys","--keys",keys)
        for identity in ("qa","hq"):
            cli("export-keys","--keys",keys,"--out",tmp/(identity+".json"),"--identity",identity)
        captures=[]
        try:
            for f in files: stage(HERE/f,f)
            stage(keys,"test-keys.json"); stage(DEMO/"data/kolektorsdd/kos01/Part0.jpg","source.jpg")
            err=(tmp/"guest.log").open("w+")
            proc=subprocess.Popen(["bash",str(storage),"ssh","app","--",remote_cmd+"guest"],stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE,stderr=err,text=True)
            stream=queue.Queue()
            def reader():
                for line in proc.stdout: stream.put(line)
                stream.put(None)
            threading.Thread(target=reader,daemon=True).start()
            def take(stage_name):
                line=stream.get(timeout=45)
                if not line: err.seek(0); raise RuntimeError(err.read())
                item=json.loads(line)
                assert item["stage"]==stage_name,item
                return item
            def reply(msg):
                proc.stdin.write(msg+"\n"); proc.stdin.flush()
            receipt=take("prepared")
            paused=pause_sync()
            original=inventory(original_keys)
            out.mkdir(parents=True,exist_ok=True)
            for who in ("qa","hq"):
                cap=out/(who+"-tls.pcap")
                captures.append(subprocess.Popen(["ip","netns","exec",WORKERS[who],"tcpdump","-Z","root","-U","-n",
                              "-i","any","-s","96","-w",str(cap),"tcp and (port 8446 or port 8448 or port 8449)"],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL))
            reply("install"); take("primary")
            rows=[]
            def check(identity,plane,route,body=None,code=200):
                start=time.monotonic()
                r=role_probe(identity,plane,route,tmp/(identity+".json"),body)
                rows.append({"role":identity,"namespace":WORKERS[identity],"destination":PLANES[plane],
                             "route":route,"status":r["status"],"duration_s":round(time.monotonic()-start,5)})
                assert r["status"]==code,(route,r)
                return r.get("body",{})
            cmd=check("qa","read","/v3/trace?id="+WORK_ID)
            assert any(x["id"]==WORK_ID for x in cmd["commands"])
            original_image=check("hq","image","/v3/image?"+urlencode({"id":SOURCE_KEY}))
            assert original_image["sha256"]==receipt["sha"]
            check("hq","control","/v3/returns",{"id":BEFORE_RETURN,"shipment_id":"ROLE-SHIP","note":"persist before fault"})
            fault=time.monotonic(); reply("freeze"); revoked=take("fenced")
            check("hq","control","/v3/returns",{"id":"ROLE-GHOST","shipment_id":"ROLE-SHIP","note":"fenced writer"},503)
            reply("takeover"); promoted=take("successor")
            trace=check("qa","read","/v3/trace?id="+BEFORE_RETURN)
            assert any(x["id"]==BEFORE_RETURN for x in trace["returns"]) and any(x["id"]==WORK_ID for x in trace["commands"])
            qa_rto=time.monotonic()-fault
            hq_trace=check("hq","control","/v3/trace?id="+WORK_ID)
            assert any(x["id"]==WORK_ID for x in hq_trace["commands"])
            recovered_image=check("hq","image","/v3/image?"+urlencode({"id":SOURCE_KEY}))
            assert recovered_image==original_image
            rto=time.monotonic()-fault
            check("hq","control","/v3/returns",{"id":NEW_RETURN,"shipment_id":"ROLE-SHIP","note":"successor authorized write"})
            viewed=check("qa","read","/v3/trace?id="+NEW_RETURN)
            assert any(x["id"]==NEW_RETURN for x in viewed["returns"]) and not any(x["id"]=="ROLE-GHOST" for x in viewed["returns"])
            write_rto=time.monotonic()-fault
            reply("restore"); take("restored"); proc.wait(timeout=8)
            deadline=time.monotonic()+12
            while True:
                try:
                    after=inventory(original_keys)
                    break
                except (RuntimeError,AssertionError):
                    if time.monotonic()>deadline: raise
                    time.sleep(.2)
            assert original==after and initial.issubset(after)
            restored_health={}
            for plane,identity in (("read","qa"),("control","hq"),("image","hq")):
                health=role_probe(identity,plane,"/health",role_dir/(identity+".json"))
                assert health["status"]==200 and health["body"]["ready"]
                restored_health[plane]=health["body"]
            actual_hq=role_probe("hq","control","/v3/state",role_dir/"hq.json")
            assert actual_hq["status"]==200
            originals=[r for r in actual_hq["body"]["inspections"]
                       if r.get("image_archived",True) and r.get("image_available",True)]
            original_media=None
            for observed in originals:
                media=role_probe("hq","image","/v3/image?"+urlencode({"id":observed["id"]}),role_dir/"hq.json")
                if media["status"]==404: continue
                assert media["status"]==200 and media["body"]["sha256"]==observed["source_sha256"]
                original_media={"id":observed["id"],**media["body"]}
                break
            assert promoted["archive_device"]!=promoted["successor_device"]
            assert promoted["baseline"]==promoted["rebuilt"]["reconciled"]
            result={"passed":True,"scope":"isolated test databases and credentials; real pre-existing gateway, TLS certificate,"
                    " supervisor and QA namespaces, unchanged VIPs and ports, iSCSI to independent virtio volume",
                    "old_writer":revoked,"takeover":promoted,"original_image":original_image,"requests":rows,
                    "rto_qa_trace_s":round(qa_rto,4),"rto_hq_and_qa_trace_and_original_s":round(rto,4),
                    "time_to_new_write_visible_at_qa_s":round(write_rto,4),"rpo_confirmed_events":0,
                    "original_ledger_unchanged":True,"original_event_count":len(after),"sync_processes_resumed":len(paused),
                    "restored_production_health":restored_health,"restored_production_jpeg":original_media}
            restored=True
        finally:
            cleanup_allowed=False
            try:
                if proc and proc.poll() is None:
                    proc.stdin.close()
                    try: proc.wait(12)
                    except subprocess.TimeoutExpired: proc.terminate(); proc.wait(5)
                if proc and not restored:
                    remote("ssh","app","--",remote_cmd+"rollback")
                cleanup_allowed=True
            finally:
                resume_sync(paused)
                for cap in captures:
                    if cap.poll() is None: cap.send_signal(signal.SIGINT); cap.wait(timeout=6)
                if cleanup_allowed:
                    # Remove only the files uploaded into the unique validated staging directory.
                    cleanup="cd "+shlex.quote(remote_dir)+" && sudo rm -f -- "+" ".join([*files,"test-keys.json","source.jpg","rollback.json"])+" && rmdir "+shlex.quote(remote_dir)
                    remote("ssh","app","--",cleanup)
                else:
                    print("Retained rollback specification: "+remote_dir+"/rollback.json",file=sys.stderr)
        result["pcaps"]={p.name:p.stat().st_size for p in out.glob("*-tls.pcap")}
        assert len(result["pcaps"])==2 and all(v>100 for v in result["pcaps"].values())
        on_wire=[]
        for identity,planes in (("qa",("read",)),("hq",("control","image"))):
            for plane in planes:
                ip,port=PLANES[plane]
                lines=command(["tshark","-n","-r",out/(identity+"-tls.pcap"),"-Y",
                    f"ip.dst=={ip} && tcp.dstport=={port} && tcp.len>0","-T","fields","-e","frame.number","-e","ip.src"]).splitlines()
                assert lines,"no captured payload frames on required role plane"
                on_wire.append({"role":identity,"plane":plane,"destination":ip,"port":port,
                                "payload_frames":len(lines),"first_frame":lines[0].split()[0],
                                "sources":sorted({line.split()[1] for line in lines})})
        result["captured_paths"]=on_wire
        (out/"summary.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
        print(json.dumps(result))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__); sub=p.add_subparsers(dest="op",required=True)
    h=sub.add_parser("host"); h.add_argument("--out",type=Path,required=True)
    sub.add_parser("guest"); sub.add_parser("rollback")
    c=sub.add_parser("probe"); c.add_argument("--url",required=True); c.add_argument("--identity",required=True)
    c.add_argument("--keys",type=Path,required=True); c.add_argument("--route",required=True); c.add_argument("--body")
    a=p.parse_args()
    if a.op=="guest": guest()
    elif a.op=="host": host(a.out)
    elif a.op=="rollback": rollback(HERE/"rollback.json")
    else:
        token=json.loads(a.keys.read_text())["tokens"][a.identity]
        try:
            data=Remote(a.url,token,RUN/"tls.crt").call(a.route,json.loads(a.body) if a.body else None)
            if isinstance(data,bytes): data={"sha256":hashlib.sha256(data).hexdigest(),"bytes":len(data)}
            print(json.dumps({"status":200,"body":data}))
        except Problem as exc: print(json.dumps({"status":exc.status,"error":str(exc)}))
