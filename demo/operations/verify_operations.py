"""Run the real model, three HTTPS services, two durable agents and a fenced replacement."""
import argparse
import base64
import contextlib
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import queue
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode

from service import Remote, sync_once
from store import Problem, verify_database

HERE=Path(__file__).resolve().parent
DEMO=HERE.parent


def cli(*args, check=True):
    proc=subprocess.run([sys.executable,str(HERE/"service.py"),*map(str,args)],text=True,
                        capture_output=True,timeout=45,check=False)
    if check and proc.returncode: raise RuntimeError(proc.stderr)
    return proc


def certificate(directory):
    openssl=shutil.which("openssl")
    if not openssl and os.name=="nt":
        openssl=str(Path(os.environ["ProgramFiles"])/"Git/usr/bin/openssl.exe")
    cert,key=directory/"test.crt",directory/"test.key"
    cfg=directory/"openssl.conf"
    cfg.write_text("[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n[dn]\nCN=127.0.0.1\n"
                   "[ext]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n"
                   "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign\n",encoding="ascii")
    subprocess.run([openssl,"req","-x509","-newkey","rsa:2048","-nodes","-days","2","-config",str(cfg),
                    "-keyout",str(key),"-out",str(cert)],check=True,timeout=20,capture_output=True)
    return cert,key


class Instance:
    def __init__(self,stack,folder,port,*args):
        self.log=stack.enter_context((folder/("svc-"+str(time.time_ns())+".log")).open("w+"))
        self.process=subprocess.Popen([sys.executable,"-u",str(HERE/"service.py"),"serve","--port",str(port),
                                       *map(str,args)],stdout=subprocess.PIPE,stderr=self.log,text=True)
        stack.callback(self.stop)
        ready=queue.Queue()
        t=threading.Thread(target=lambda:ready.put(self.process.stdout.readline()),daemon=True)
        t.start()
        try: line=ready.get(timeout=20)
        except queue.Empty: raise RuntimeError("service readiness timed out")
        if not line:
            self.log.seek(0)
            raise RuntimeError(self.log.read())
        self.port=json.loads(line)["port"]
        self.url=f"https://127.0.0.1:{self.port}"

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try: self.process.wait(5)
            except subprocess.TimeoutExpired: self.process.kill(); self.process.wait(5)
        if self.process.stdout: self.process.stdout.close()


def run(folder, out):
    checks=[]
    def ok(label, condition, **evidence):
        if not condition: raise AssertionError(label)
        checks.append(dict(check=label,**evidence))
    def denied(label, op, code):
        try: op()
        except Problem as e: ok(label,e.status==code,status=e.status); return
        raise AssertionError(label)
    cert,key=certificate(folder)
    keys=folder/"keys.json"
    cli("init-keys","--keys",keys)
    tokens=json.loads(keys.read_text())["tokens"]
    hq,backup,fence=folder/"hq.sqlite",folder/"backup",folder/"authority.sqlite"
    cli("fence-init","--db",hq,"--fence",fence,"--writer","primary")
    verify_keys=folder/"hq-server.json"
    cli("export-keys","--keys",keys,"--out",verify_keys,"--server","--identity","hq","--identity","qa",
        "--identity","edge:A","--identity","edge:B")
    ok("headquarters verifier contains no reusable credentials","tokens" not in json.loads(verify_keys.read_text()))
    tls=("--cert",cert,"--key",key)
    hq_args=("--role","hq","--keys",verify_keys,"--fence",fence,*tls)
    model=DEMO/"evidence/v3/vision"
    images=json.loads((model/"predictions.json").read_text(encoding="utf-8"))["items"]
    ng=[r for r in images if r["predicted_verdict"]=="NG"]
    good=[r for r in images if r["predicted_verdict"]=="OK"]
    legacy=folder/"legacy.sqlite"
    with contextlib.closing(sqlite3.connect(legacy)) as old:
        old.execute("CREATE TABLE records(id TEXT PRIMARY KEY,metadata TEXT,sha TEXT,image BLOB)")
        old.execute("INSERT INTO records VALUES(?,?,NULL,NULL)",("B/OLD/HIST/7",json.dumps({"site":"B","verdict":"OK"})))
        old.commit()
    legacy_hash=hashlib.sha256(legacy.read_bytes()).hexdigest()
    with contextlib.ExitStack() as stack:
        master=Instance(stack,folder,0,*hq_args,"--writer","primary","--db",hq,"--legacy-db",legacy)
        old_writer=Instance(stack,folder,0,*hq_args,"--writer","primary","--db",hq)
        readonly=Instance(stack,folder,0,*hq_args,"--writer","primary","--db",hq,"--plane","readonly")
        control=Instance(stack,folder,0,*hq_args,"--writer","primary","--db",hq,"--plane","control")
        media=Instance(stack,folder,0,*hq_args,"--writer","primary","--db",hq,"--plane","image")
        db={s:folder/(s+".sqlite") for s in ("A","B")}
        edge_keys={}
        for s in db:
            path=folder/(s+"-server.json")
            cli("export-keys","--keys",keys,"--out",path,"--server","--identity","qa","--identity","operator:"+s)
            edge_keys[s]=path
        def launch(s,port):
            return Instance(stack,folder,port,"--role","edge","--site",s,"--db",db[s],"--keys",edge_keys[s],
                            "--model-dir",model,*tls)
        edges={s:launch(s,0) for s in db}
        def remote(url,who): return Remote(url,tokens[who],cert)
        def ask(url,who,route,data=None): return remote(url,who).call(route,data)
        def local(s,route,data=None): return ask(edges[s].url,"operator:"+s,route,data)
        def central(route,data=None,who="hq"): return ask(master.url,who,route,data)
        def sync(s):
            target=remote(master.url,"edge:"+s)
            return sync_once(db[s],s,target,target)
        def payload(s,index,source,lot=None,extra=None):
            sample=DEMO/"data/kolektorsdd"/(source["source_id"]+".jpg")
            return dict(id=f"{s}/CAM01/OPS/{index}",lot=lot or ("LOT-"+s),supplier_lot="SUP-EXERCISE-1",
                        image_b64=base64.b64encode(sample.read_bytes()).decode(),source_id=source["source_id"],
                        **({"sample_for":extra} if extra else {}))
        def inspect(s,index,src,extra=None):
            request=payload(s,index,src,extra=extra)
            result=local(s,"/v3/inspection",request)
            assert result["predicted_verdict"]==src["predicted_verdict"] and result["source_sha256"]==src["source_sha256"]
            return request
        def review(s,rec,verdict,label):
            return local(s,"/v3/reviews",dict(id=label,record_id=rec["id"],verdict=verdict,note="record reviewed"))
        def issue(action,ref):
            return central("/v3/commands",dict(id=ref,action=action,site="B",lot="LOT-B",note="quality disposition"))
        def hs(): return central("/v3/state?site=B",who="qa")
        a=inspect("A",1,good[0])
        b=inspect("B",1,ng[0])
        review("B",b,"OK","review-B")
        held=local("B","/v3/state")
        ok("manual OK over a predicted NG records the disagreement and retains quarantine",
           held["lots"][0]["status"]=="held" and held["inspections"][0]["review_verdict"]=="OK"
           and held["inspections"][0]["predicted_verdict"]=="NG")
        denied("other site operator denied",lambda:ask(edges["B"].url,"operator:A","/v3/shipments",{}),401)
        denied("read-only QA cannot sign commands",lambda:central("/v3/commands",{},who="qa"),403)
        denied("site identity cannot sign headquarters commands",lambda:central("/v3/commands",{},who="edge:B"),403)
        denied("source ID must match actual image digest",
               lambda:local("A","/v3/inspection",dict(a,id="A/CAM01/OPS/80",source_id=good[1]["source_id"])),422)
        denied("duplicate key cannot switch lot",lambda:local("B","/v3/inspection",dict(b,lot="LOT-OTHER")),409)
        denied("duplicate key cannot switch supplier",lambda:local("B","/v3/inspection",dict(b,supplier_lot="SUP-2")),409)
        denied("duplicate key cannot switch JPEG",lambda:local("B","/v3/inspection",
               dict(b,image_b64=a["image_b64"])),409)
        ok("duplicate inspection preserves original model result",
           local("B","/v3/inspection",b)["model_version"]==ng[0]["model_version"])
        denied("held lot durably rejects shipment",lambda:local("B","/v3/shipments",
               dict(id="blocked-B",lot="LOT-B",destination="dock")),409)
        ok("blocked shipment event survives request error",local("B","/v3/state")["shipments"][0]["status"]=="blocked")
        sh=local("A","/v3/shipments",dict(id="ship-A",lot="LOT-A",destination="Customer A"))
        ok("normal lot shipped",sh["status"]=="shipped")
        with ThreadPoolExecutor(max_workers=3) as pool:
            repeated=list(pool.map(lambda _:local("A","/v3/shipments",
                       dict(id="ship-A",lot="LOT-A",destination="Customer A")),range(3)))
        ok("concurrent retried shipment has one durable action",len(repeated)==3 and len(local("A","/v3/state")["shipments"])==1)
        old=edges["B"]; port=old.port; old.stop(); edges["B"]=launch("B",port)
        pre=local("B","/v3/state")
        ok("disconnected edge restart retains gate and unconfirmed inspection",
           pre["lots"][0]["status"]=="held" and not pre["inspections"][0]["hq_confirmed"]
           and pre["inspections"][0]["local_saved"] and not pre["inspections"][0]["image_archived"]
           and len(hs()["lots"])==0)
        sync("A")
        # Keep the TLS image request open while a newly issued command independently completes.
        busy,release=threading.Event(),threading.Event()
        class DelayedImage(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                busy.set(); release.wait(7)
                with contextlib.suppress(OSError):
                    self.send_response(503); self.send_header("Content-Length","0"); self.end_headers()
        server=ThreadingHTTPServer(("127.0.0.1",0),DelayedImage)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(cert,key)
        server.socket=context.wrap_socket(server.socket,server_side=True)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        watcher=subprocess.Popen([sys.executable,str(HERE/"service.py"),"sync","--edge-db",str(db["B"]),
            "--site","B","--keys",str(keys),"--hq-url",master.url,"--ca",str(cert),"--watch","--interval","0.1",
            "--image-url",f"https://127.0.0.1:{server.server_port}"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            assert busy.wait(10),"image upload never began"
            start=time.monotonic()
            issue("hold","hold-while-image-busy")
            deadline=start+4
            while time.monotonic()<deadline:
                if any(r["command_id"]=="hold-while-image-busy" for r in hs()["receipts"]): break
                time.sleep(.04)
            else: raise AssertionError("control blocked behind image transfer")
            row=local("B","/v3/state")["inspections"][0]
            ok("command persisted while image TLS request remained blocked",
               row["hq_confirmed"] and not row["image_archived"],seconds=round(time.monotonic()-start,4))
        finally:
            watcher.terminate(); watcher.wait(timeout=5)
            release.set(); server.shutdown(); server.server_close()
        sync("B")
        denied("read-only QA port denies supervisor writes",lambda:ask(readonly.url,"hq","/v3/commands",{}),403)
        ok("read-only QA port shows persisted site",ask(readonly.url,"qa","/v3/state?site=B")["lots"][0]["status"]=="held")
        denied("control port rejects original JPEG retrieval",
               lambda:ask(control.url,"qa","/v3/image?"+urlencode({"id":b["id"]})),404)
        denied("image port rejects command reads",lambda:ask(media.url,"edge:B","/v3/pull"),404)
        received=ask(media.url,"qa","/v3/image?"+urlencode({"id":b["id"]}))
        ok("image plane returns original JPEG for QA",hashlib.sha256(received).hexdigest()==ng[0]["source_sha256"])
        denied("site A cannot read site B edge state",lambda:local("A","/v3/state?site=B"),403)
        ok("edge has separate HQ metadata and image confirmation",
           all(local("B","/v3/state")["inspections"][0][k] for k in ("local_saved","hq_confirmed","image_archived")))
        denied("release without extra sample denied",lambda:issue("release","release-incomplete"),409)
        issue("sample","sample-B")
        class Drop:
            def __init__(self,delegate): self.delegate,self.dropped=delegate,False
            def call(self,route,data=None):
                value=self.delegate.call(route,data)
                if route=="/v3/events" and not self.dropped:
                    self.dropped=True
                    raise ConnectionError("test discarded actual committed HQ receipt reply")
                return value
        drop=Drop(remote(master.url,"edge:B"))
        try: sync_once(db["B"],"B",drop,drop)
        except ConnectionError: pass
        sync("B")
        receipts=[r for r in hs()["receipts"] if r["command_id"]=="sample-B"]
        ok("lost response after HQ commit replays without duplicate execution",drop.dropped and len(receipts)==1
           and receipts[0]["status"]=="awaiting_sample",command="sample-B")
        denied("same physical image cannot satisfy extra sampling",lambda:local("B","/v3/inspection",
               dict(b,id="B/CAM01/OPS/22",sample_for="sample-B")),409)
        b2=inspect("B",2,good[1],"sample-B"); review("B",b2,"OK","review-extra-1"); sync("B")
        issue("release","release-stale")
        b3=inspect("B",3,ng[1])
        review("B",b3,"NG","review-confirmed-NG")
        sync("B")
        ok("new offline defect vetoes stale headquarters release",
           hs()["lots"][0]["status"]=="held" and any(r["status"]=="rejected_stale" for r in hs()["receipts"]))
        issue("maintain","maintain-B"); sync("B")
        issue("sample","sample-B2"); sync("B")
        b4=inspect("B",4,good[2],"sample-B2"); review("B",b4,"OK","review-extra-2"); sync("B")
        issue("release","release-B"); sync("B")
        ok("reviewed independent OK sample permits explicit HQ release",
           hs()["lots"][0]["status"]=="open" and local("B","/v3/state")["lots"][0]["status"]=="open")
        local("B","/v3/shipments",dict(id="ship-B",lot="LOT-B",destination="Customer B")); sync("B")
        stale=backup/"initial.sqlite"
        cli("backup","--db",hq,"--fence",fence,"--writer","primary","--out",stale)
        central("/v3/returns",dict(id="return-B",shipment_id="ship-B",note="customer quality review"))
        traced=central("/v3/trace?id=return-B",who="qa")
        ok("return traces shipped lot, independent images, supplier and both sites",
           {r["site"] for r in traced["lots"]}=={"A","B"} and len(traced["inspections"])==5
           and len(traced["returns"])==1 and len(traced["root_lots"])==1)
        ok("supplier query spans both factories",len(central("/v3/trace?id=SUP-EXERCISE-1",who="qa")["lots"])==2)
        ok("legacy key stays readable with unregistered distribution",
           central("/v3/trace?id=B%2FOLD%2FHIST%2F7",who="qa")["distribution"]=="historical_not_registered"
           and hashlib.sha256(legacy.read_bytes()).hexdigest()==legacy_hash)
        old_promotion=cli("promote","--db",stale,"--fence",fence,"--expected","primary","--writer","stale",check=False)
        ok("stale recovery point denied promotion",old_promotion.returncode!=0 and "diverges" in old_promotion.stderr)
        no_prune=json.loads(cli("prune","--db",db["B"]).stdout)
        ok("archive ACK alone cannot prune site image",no_prune["pruned"]==0)
        fresh=backup/"verified.sqlite"
        receipt=json.loads(cli("backup","--db",hq,"--fence",fence,"--writer","primary","--out",fresh).stdout)
        incomplete=backup/"missing-image.sqlite"; shutil.copyfile(fresh,incomplete)
        with contextlib.closing(sqlite3.connect(incomplete)) as damaged, damaged:
            damaged.execute("DELETE FROM blobs WHERE sha=?",(ng[0]["source_sha256"],))
        denied("verified snapshot requires bytes for every durable image acknowledgement",
               lambda:verify_database(incomplete),409)
        sync("B")
        pruned=json.loads(cli("prune","--db",db["B"]).stdout)
        ok("only a verified backup permits site image pruning",pruned["pruned"]==4,pruned=pruned["pruned"])
        denied("pruned site image absent locally",lambda:local("B","/v3/image?"+urlencode({"id":b["id"]})),404)
        original=verify_database(hq)
        replacement=folder/"replacement"/"hq.sqlite"
        replacement.parent.mkdir()
        shutil.copyfile(fresh,replacement)
        old_port=master.port
        inject=time.monotonic()
        master.stop()
        promoted=json.loads(cli("promote","--db",replacement,"--fence",fence,"--expected","primary","--writer","standby").stdout)
        denied("forgotten old live process cannot mutate after fencing",
               lambda:ask(old_writer.url,"hq","/v3/returns",dict(id="ghost",shipment_id="ship-B",note="stale")),503)
        master=Instance(stack,folder,old_port,*hq_args,"--writer","standby","--db",replacement)
        restored=central("/v3/trace?id=return-B",who="qa")
        elapsed=time.monotonic()-inject
        new=verify_database(replacement)
        ok("same HTTPS endpoint serves independent restored instance",restored==traced and original==new,
           same_service_port=True,watermark=new["events"],rpo_events=original["events"]-new["events"],
           rto_seconds=round(elapsed,4),epoch=promoted["epoch"])
        central("/v3/returns",dict(id="post-recovery",shipment_id="ship-A",note="write on successor"))
        ok("restored service accepts a new authorized write",
           any(r["id"]=="post-recovery" for r in central("/v3/state",who="qa")["returns"]))
        evidence={"schema":1,"passed":True,"transport":"real TLS + HTTP, per-role credentials; Windows/Linux loopback",
                  "recovery_scope":"single host, independent service processes and files, same authority and endpoint; operator-triggered",
                  "model":"live ONNX CPU inference; test JPEGs selected by frozen predictions without reference labels",
                  "inputs":[{"record":a["id"],"source":good[0]["source_id"]},{"record":b["id"],"source":ng[0]["source_id"]},
                            {"record":b2["id"],"source":good[1]["source_id"]},{"record":b3["id"],"source":ng[1]["source_id"]},
                            {"record":b4["id"],"source":good[2]["source_id"]}],"checks":checks,
                  "snapshot":receipt,"recovered":new,"takeover":promoted}
        out.mkdir(exist_ok=True,parents=True)
        (out/"acceptance.json").write_text(json.dumps(evidence,ensure_ascii=False,indent=2)+"\n",encoding="utf-8",newline="\n")
        (out/"return-trace.json").write_text(json.dumps(traced,ensure_ascii=False,indent=2)+"\n",encoding="utf-8",newline="\n")
        print(json.dumps({"passed":True,"checks":len(checks),"rto_s":round(elapsed,4),"images":new["images"]}))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,required=True)
    args=p.parse_args()
    with tempfile.TemporaryDirectory(prefix="mvq-operations-") as tmp:
        run(Path(tmp),args.out)
