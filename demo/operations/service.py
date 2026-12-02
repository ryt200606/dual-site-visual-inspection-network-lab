"""Headquarters, site and replication agent for the industrial operations exercise."""
import argparse
import base64
import binascii
import contextlib
import errno
import hmac
import http.client
import json
import os
import secrets
import sqlite3
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import actions
from store import (Problem, adopt_stream, append, attach_fence, authority, bootstrap_fence, connect, digest, encoded,
                   enable_journal, event_id, events, existing, freeze_writer, head, initialize, journal_enabled, name, promote, require, site, snapshot,
                   state, transaction)

IDENTITIES = ("hq","qa","operator:A","operator:B","edge:A","edge:B")


def save_keys(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, separators=(",",":"))


def init_keys(path):
    tokens = {k:secrets.token_urlsafe(32) for k in IDENTITIES}
    save_keys(path, {"tokens":tokens,"verifiers":{k:digest(v.encode()) for k,v in tokens.items()}})


def export_keys(source, dest, identities, server):
    keys = json.loads(source.read_text(encoding="utf-8"))
    require(all(k in IDENTITIES for k in identities), "unknown identity")
    field = "verifiers" if server else "tokens"
    require(identities or server,"select a client identity")
    save_keys(dest,{field:{key:keys[field][key] for key in (identities or IDENTITIES)}})


def checkpoint(c, key):
    row = c.execute("SELECT v FROM checkpoints WHERE k=?", (key,)).fetchone()
    return row[0] if row else 0


def set_checkpoint(c,key,value):
    c.execute("INSERT INTO checkpoints VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key,value))


def validate_edge_event(c,s,e):
    k,d,ref,lot = e["kind"],e["detail"],name(e["ref"]),name(e["lot"],"lot")
    permitted = {"inspection","review","receipt","shipped","shipment_blocked"}
    require(k in permitted and e["origin"]=="edge:"+s and e["site"]==s and d["site"]==s and d["lot"]==lot
            and d["id"]==ref and e["id"]==event_id("edge:"+s,k,ref), "event identity differs",403)
    if k=="inspection":
        require(ref.startswith(s+"/") and d["predicted_verdict"] in ("OK","NG") and
                len(d["source_sha256"])==64 and all(ch in "0123456789abcdef" for ch in d["source_sha256"]),
                "invalid inspection evidence")
    elif k=="receipt":
        cmd = existing(c,"hq","command",d["command_id"])
        require(cmd and cmd["site"]==s and cmd["lot"]==lot and cmd["detail"]["version"]==d["version"] and
                cmd["detail"]["action"]==d["action"],"receipt has no matching command",409)
    elif k=="review":
        rec = existing(c,"edge:"+s,"inspection",d["record_id"])
        require(rec and rec["lot"]==lot and d["verdict"] in ("OK","NG"),"review has no matching inspection",409)


def record_delivery(c,view,role):
    confirmed = checkpoint(c,"hq-confirmed")
    for d in view["inspections"]:
        n = c.execute("SELECT n FROM ledger WHERE eid=?",
                      (event_id("edge:"+d["site"],"inspection",d["id"]),)).fetchone()[0]
        blob = c.execute("SELECT 1 FROM blobs WHERE sha=?",(d["source_sha256"],)).fetchone()
        archived = (existing(c,"archive:"+d["site"],"blob_saved",d["id"]) is not None
                    if role=="hq" else bool(checkpoint(c,"blob:"+d["id"])))
        d.update(local_saved=True,hq_confirmed=role=="hq" or confirmed>=n,
                 image_archived=archived,image_available=bool(blob))
        review = next((r for r in view["reviews"] if r["record_id"]==d["id"]),None)
        d["review_verdict"] = review["verdict"] if review else None
    return view


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MVQOperations/3"

    def log_message(self,*args):
        pass

    def send_value(self, status, value):
        raw = isinstance(value, bytes)
        payload = value if raw else encoded(value).encode()
        self.send_response(status)
        self.send_header("Content-Type","image/jpeg" if raw else "application/json; charset=utf-8")
        self.send_header("Content-Length",str(len(payload)))
        self.send_header("Cache-Control","no-store")
        self.end_headers()
        self.wfile.write(payload)

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def body(self, limit):
        size = int(self.headers.get("Content-Length","-1"))
        require(0 <= size <= limit,"invalid body size",413)
        data = self.rfile.read(size)
        require(len(data)==size,"truncated body")
        return data

    def identity(self):
        header = self.headers.get("Authorization","")
        require(header.startswith("Bearer "),"credential required",401)
        fingerprint = digest(header[7:].encode())
        for who, value in self.server.verifiers.items():
            if hmac.compare_digest(value,fingerprint):
                return who
        raise Problem(401,"unknown credential")

    def dispatch(self):
        cfg = self.server.cfg
        uri = urlsplit(self.path)
        path = uri.path
        q = {k:v[-1] for k,v in parse_qs(uri.query).items()}
        post = self.command=="POST"
        if not post and path=="/health":
            if cfg.role=="hq":
                with contextlib.closing(connect(cfg.db)) as c:
                    attach_fence(c,cfg.fence)
                    c.execute("BEGIN")
                    a = authority(c,cfg.writer)
                    return 200,{"ready":True,"role":"hq","epoch":a["epoch"],"watermark":a["n"],
                                "incremental_recovery":journal_enabled(c)}
            return 200,{"ready":True,"role":"edge","site":cfg.site}
        who = self.identity()
        if cfg.plane=="image":
            require((path=="/v3/blobs" and post) or (path=="/v3/image" and not post),"image-plane endpoint only",404)
        elif cfg.plane=="control":
            require(path not in ("/v3/blobs","/v3/image"),"use the image endpoint",404)
        elif cfg.plane=="readonly":
            require(not post and path in ("/v3/state","/v3/trace"),"read-only QA endpoint",403)
            require(who=="qa","QA viewer credential required",403)
        if path in ("/v3/state","/v3/trace","/v3/image") and not post:
            require(who in ("qa","hq") or who=="operator:"+str(cfg.site),"query permission required",403)
            s = site(q["site"]) if q.get("site") else None
            if cfg.role=="edge":
                require(not s or s==cfg.site,"other site denied",403)
                s = cfg.site
            with contextlib.closing(connect(cfg.db)) as c:
                if cfg.role=="hq": attach_fence(c,cfg.fence)
                c.execute("BEGIN")
                if cfg.role=="hq": authority(c,cfg.writer)
                if path=="/v3/state":
                    return 200,record_delivery(c,state(events(c,s),cfg.role,s),cfg.role)
                key = name(q["id"])
                if path=="/v3/trace":
                    try:
                        return 200,record_delivery(c,actions.trace(c,key,s),cfg.role)
                    except Problem as exc:
                        if exc.status!=404 or not cfg.legacy_db or cfg.role!="hq": raise
                        old = actions.legacy(cfg.legacy_db,key)
                        require(not s or old["legacy_metadata"]["site"]==s,"other site",404)
                        return 200,old
                record_site = key.split("/")[0]
                require(not s or s==record_site,"other site",404)
                e = existing(c,"edge:"+record_site,"inspection",key)
                require(e,"unknown image key",404)
                row = c.execute("SELECT body FROM blobs WHERE sha=?", (e["detail"]["source_sha256"],)).fetchone()
                require(row,"image awaiting transfer or pruned",404)
                return 200,row[0]
        if cfg.role=="edge":
            require(post and path in ("/v3/inspection","/v3/reviews","/v3/shipments"),"unknown edge endpoint",404)
            require(who=="operator:"+cfg.site,"site operator required",403)
            data = json.loads(self.body(3_000_000))
            if path=="/v3/inspection":
                image = base64.b64decode(data["image_b64"],validate=True)
                require(4<=len(image)<=2_000_000 and image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9"),
                        "expected original JPEG",422)
                # Repeat checks inside the write transaction as another request can win the race.
                with contextlib.closing(connect(cfg.db)) as c:
                    old = existing(c,"edge:"+cfg.site,"inspection",name(data["id"]))
                prediction = old["detail"] if old else self.server.vision.predict(image,data.get("source_id"))
                with transaction(cfg.db) as c:
                    return 200, actions.inspection(c,cfg,data,image,prediction)
            with transaction(cfg.db) as c:
                if path=="/v3/reviews":
                    return 200,actions.review(c,cfg,data)
                return actions.shipment(c,cfg,data)
        if post and path in ("/v3/commands","/v3/returns"):
            require(who=="hq","HQ operator required",403)
            data = json.loads(self.body(16000))
            with transaction(cfg.db,cfg.fence,cfg.writer) as c:
                return 200,actions.issue(c,data) if path=="/v3/commands" else actions.return_shipment(c,data)
        require(path in ("/v3/pull","/v3/events","/v3/blobs"),"unknown headquarters endpoint",404)
        require(who in ("edge:A","edge:B"),"site equipment identity required",403)
        s = who.split(":")[1]
        if path=="/v3/pull" and not post:
            with contextlib.closing(connect(cfg.db)) as c:
                attach_fence(c,cfg.fence)
                c.execute("BEGIN")
                auth = authority(c,cfg.writer)
                es = events(c,s)
                received = {e["detail"]["command_id"] for e in es if e["kind"]=="receipt"}
                commands = [e["detail"] for e in es if e["kind"]=="command" and e["ref"] not in received]
                backed = [json.loads(r[0])["sha"] for r in c.execute(
                    "SELECT data FROM ledger WHERE kind='blob_saved' AND site=? AND n<=?",(s,auth["backup_n"]))]
                stream = c.execute("SELECT n,chain FROM streams WHERE site=?",(s,)).fetchone()
                cursor=checkpoint(c,"edge:"+s)
                require(not cursor or stream,"legacy station cursor requires verified adopt-stream migration",409)
                return 200,{"commands":commands,"checkpoint":cursor,"backed":backed,
                            "edge_chain":stream["chain"] if stream else "0"*64,"epoch":auth["epoch"]}
        require(post,"POST required",405)
        if path=="/v3/blobs":
            image = self.body(2_000_000)
            ref,sha = name(q["id"]),digest(image)
            with transaction(cfg.db,cfg.fence,cfg.writer) as c:
                e = existing(c,"edge:"+s,"inspection",ref)
                require(e and e["detail"]["source_sha256"] == sha,"image key or digest mismatch",422)
                c.execute("INSERT OR IGNORE INTO blobs VALUES(?,?)",(sha,image))
                append(c,"archive:"+s,s,e["lot"],"blob_saved",ref,{"id":ref,"sha":sha})
            return 200,{"id":ref,"sha":sha}
        require(path=="/v3/events","unknown data endpoint",404)
        payload = json.loads(self.body(600_000))
        lo, hi, batch = payload["after"],payload["through"],payload["events"]
        require(type(lo) is int and type(hi) is int and 0<=lo<hi<=lo+64 and isinstance(batch,list)
                and len(batch)<=hi-lo,"invalid replication window")
        with transaction(cfg.db,cfg.fence,cfg.writer) as c:
            require(checkpoint(c,"edge:"+s)==lo,"replication cursor changed; re-pull",409)
            prev=c.execute("SELECT chain FROM streams WHERE site=?",(s,)).fetchone()
            require(payload["before_chain"]==(prev[0] if prev else "0"*64),"edge history diverges",409)
            chain=payload["through_chain"]
            require(isinstance(chain,str) and len(chain)==64 and all(x in "0123456789abcdef" for x in chain),
                    "invalid source chain")
            for e in batch:
                validate_edge_event(c,s,e)
                append(c,e["origin"],s,e["lot"],e["kind"],e["ref"],e["detail"],e["at"])
            set_checkpoint(c,"edge:"+s,hi)
            c.execute("INSERT OR REPLACE INTO streams VALUES(?,?,?)",(s,hi,chain))
        return 200,{"checkpoint":hi}

    def run_request(self):
        try:
            status,value = self.dispatch()
        except Problem as exc:
            status,value=exc.status,{"error":str(exc)}
        except (KeyError,TypeError,ValueError,binascii.Error,UnicodeError) as exc:
            status,value=400,{"error":"invalid request: "+str(exc)}
        except (sqlite3.Error,OSError) as exc:
            full=getattr(exc,"sqlite_errorcode",0) & 255 == sqlite3.SQLITE_FULL
            if full or getattr(exc,"errno",None)==errno.ENOSPC:
                status,value=507,{"error":"storage capacity exhausted","reason":"sqlite_full" if full else "filesystem_enospc"}
            else:
                status,value=503,{"error":"dependency unavailable: "+str(exc)}
        except (ImportError,RuntimeError) as exc:
            status,value=503,{"error":"dependency unavailable: "+str(exc)}
        try:
            self.send_value(status,value)
        except (BrokenPipeError,ConnectionResetError,ssl.SSLError):
            pass

    do_GET = do_POST = run_request


class OperationsServer(ThreadingHTTPServer):
    """Complete each TLS handshake in its own bounded worker before HTTP processing."""
    tls = None

    def process_request_thread(self, request, client_address):
        if self.tls:
            request.settimeout(8)
            try:
                request=self.tls.wrap_socket(request,server_side=True)
            except OSError:
                self.shutdown_request(request)
                return
        super().process_request_thread(request,client_address)


def serve(cfg):
    require(cfg.role!="edge" or cfg.site,"edge site required")
    require(cfg.role!="hq" or cfg.fence and cfg.writer,"HQ requires a shared fence and writer ID")
    require(not cfg.writer or not cfg.writer.startswith("fenced:"),"reserved inactive writer identity")
    initialize(cfg.db,cfg.role)
    if cfg.role=="hq":
        with contextlib.closing(connect(cfg.db)) as c:
            attach_fence(c,cfg.fence)
            c.execute("BEGIN")
            authority(c,cfg.writer)
    keys=json.loads(cfg.keys.read_text(encoding="utf-8"))
    require(keys.get("verifiers"),"server verifier keys missing")
    if cfg.role=="edge":
        with transaction(cfg.db) as c:
            c.execute("INSERT OR IGNORE INTO identity VALUES('site',?)",(cfg.site,))
            require(c.execute("SELECT v FROM identity WHERE k='site'").fetchone()[0]==cfg.site,
                    "edge database belongs to another site")
    server=OperationsServer((cfg.bind,cfg.port),Handler)
    server.cfg,server.verifiers=cfg,keys["verifiers"]
    server.vision=actions.Vision(cfg.model_dir,cfg.predictor_fixture)
    require(bool(cfg.cert)==bool(cfg.key),"TLS requires both certificate and key")
    if cfg.cert:
        tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version=ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(cfg.cert,cfg.key)
        server.tls=tls
    print(encoded({"role":cfg.role,"site":cfg.site,"bind":cfg.bind,"port":server.server_port}),flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


class Remote:
    def __init__(self,url,token,ca=None,source=None):
        self.url,self.token,self.source=urlsplit(url),token,source
        require(self.url.scheme in ("http","https") and self.url.hostname and self.url.path in ("","/"),
                "invalid service URL")
        self.tls=ssl.create_default_context(cafile=str(ca) if ca else None) if self.url.scheme=="https" else None

    def call(self,route,data=None):
        args={"timeout":8}
        if self.source:
            args["source_address"]=(self.source,0)
        if self.tls:
            conn=http.client.HTTPSConnection(self.url.hostname,self.url.port,context=self.tls,**args)
        else:
            conn=http.client.HTTPConnection(self.url.hostname,self.url.port,**args)
        with contextlib.closing(conn):
            body=data if isinstance(data,bytes) else encoded(data).encode() if data is not None else None
            conn.request("GET" if body is None else "POST",route,body=body,headers={"Authorization":"Bearer "+self.token,
                         "Content-Type":"application/octet-stream" if isinstance(data,bytes) else "application/json"})
            res=conn.getresponse()
            payload=res.read()
            if res.status>=400:
                raise Problem(res.status,payload.decode()[:500])
            if res.getheader("Content-Type","").startswith("image/"):
                return payload
            return json.loads(payload)


def sync_control(db,s,remote):
    counters={"events":0,"commands":0}
    for iteration in range(2):
        reply=remote.call("/v3/pull")
        after=reply["checkpoint"]
        with transaction(db) as c:
            require(c.execute("SELECT v FROM identity WHERE k='site'").fetchone()[0]==s,"incorrect site database")
            require(head(c)[0]>=after,"HQ cursor exceeds local history; reconcile site",409)
            boundary=c.execute("SELECT chain FROM ledger WHERE n=?",(after,)).fetchone()
            before_chain=boundary[0] if boundary else "0"*64
            require(before_chain==reply["edge_chain"],"edge ledger origin diverges from headquarters",409)
            set_checkpoint(c,"hq-confirmed",after)
            for sha in reply["backed"]:
                c.execute("INSERT OR IGNORE INTO backed VALUES(?)",(sha,))
            for cmd in reply["commands"]:
                actions.apply_command(c,s,cmd)
                counters["commands"]+=1
        for _ in range(16):
            with contextlib.closing(connect(db)) as c:
                rows=c.execute("SELECT * FROM ledger WHERE n>? ORDER BY n LIMIT 64",(after,)).fetchall()
            if not rows: break
            from store import row_event
            batch=[row_event(r) for r in rows if r["origin"]=="edge:"+s]
            end=rows[-1]["n"]
            ack=remote.call("/v3/events",{"after":after,"through":end,"events":batch,
                                         "before_chain":before_chain,"through_chain":rows[-1]["chain"]})
            require(ack["checkpoint"]==end,"HQ confirmation mismatch",503)
            with transaction(db) as c: set_checkpoint(c,"hq-confirmed",end)
            counters["events"]+=len(batch)
            after=end
            before_chain=rows[-1]["chain"]
    return counters


def sync_images(db,images):
    count=0
    with contextlib.closing(connect(db)) as c:
        rows=c.execute("""SELECT l.ref,l.data,b.body FROM ledger l JOIN blobs b
             ON b.sha=json_extract(l.data,'$.source_sha256')
             LEFT JOIN checkpoints p ON p.k='blob:'||l.ref
             WHERE l.kind='inspection' AND p.k IS NULL AND l.n<=? ORDER BY l.n LIMIT 4""",
             (checkpoint(c,"hq-confirmed"),)).fetchall()
    for row in rows:
        sha=json.loads(row["data"])["source_sha256"]
        reply=images.call("/v3/blobs?"+urlencode({"id":row["ref"]}),row["body"])
        require(reply=={"id":row["ref"],"sha":sha},"invalid image receipt",503)
        with transaction(db) as c: set_checkpoint(c,"blob:"+row["ref"],1)
        count+=1
    return {"images":count}


def sync_once(db,s,remote,images):
    counts=sync_control(db,s,remote)
    return {**counts,**sync_images(db,images)}


def repeat_sync(action,interval):
    while True:
        try:
            print(encoded(action()),flush=True)
        except (Problem,OSError,http.client.HTTPException,sqlite3.Error) as exc:
            print(encoded({"pending":True,"error":str(exc)}),flush=True)
        time.sleep(interval)


def prune(path, limit):
    require(1<=limit<=1000,"invalid prune limit")
    with transaction(path) as c:
        require(c.execute("SELECT v FROM identity WHERE k='role'").fetchone()[0]=="edge","edge database required")
        rows=c.execute("""SELECT b.sha FROM blobs b JOIN backed a ON a.sha=b.sha WHERE NOT EXISTS
            (SELECT 1 FROM ledger l WHERE l.kind='inspection' AND json_extract(l.data,'$.source_sha256')=b.sha
             AND NOT EXISTS(SELECT 1 FROM checkpoints p WHERE p.k='blob:'||l.ref))
            LIMIT ?""",(limit,)).fetchall()
        c.executemany("DELETE FROM blobs WHERE sha=?",[(r["sha"],) for r in rows])
        return {"pruned":len(rows)}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="command",required=True)
    def patharg(parser,field,required=True):
        parser.add_argument("--"+field,type=Path,required=required)
    k=sub.add_parser("init-keys"); patharg(k,"keys")
    k=sub.add_parser("export-keys"); patharg(k,"keys"); patharg(k,"out")
    k.add_argument("--server",action="store_true"); k.add_argument("--identity",action="append",default=[])
    k=sub.add_parser("fence-init"); patharg(k,"db"); patharg(k,"fence"); k.add_argument("--writer",required=True)
    k=sub.add_parser("enable-recovery"); patharg(k,"db"); patharg(k,"fence"); k.add_argument("--writer",required=True)
    k=sub.add_parser("fence-writer"); patharg(k,"fence"); k.add_argument("--expected",required=True)
    k=sub.add_parser("adopt-stream"); patharg(k,"db"); patharg(k,"fence"); patharg(k,"edge-copy")
    k.add_argument("--writer",required=True); k.add_argument("--site",choices=("A","B"),required=True)
    k=sub.add_parser("reconcile"); patharg(k,"snapshot"); patharg(k,"out"); patharg(k,"fence")
    k.add_argument("--expected",required=True); k.add_argument("--image-db",type=Path,action="append",default=[])
    k.add_argument("--site-url",action="append",default=[],metavar="SITE=https://HOST:PORT")
    patharg(k,"qa-keys",False); patharg(k,"ca",False)
    k=sub.add_parser("serve"); patharg(k,"db"); patharg(k,"keys")
    for f in ("cert","key","fence","model-dir","legacy-db"): patharg(k,f,False)
    k.add_argument("--role",choices=("edge","hq"),required=True); k.add_argument("--site",choices=("A","B"))
    k.add_argument("--plane",choices=("all","control","image","readonly"),default="all")
    k.add_argument("--catalog",type=Path,default=HERE.parent/"data"/"kolektorsdd"/"manifest.json")
    k.add_argument("--writer"); k.add_argument("--bind",default="127.0.0.1"); k.add_argument("--port",type=int,required=True)
    k.add_argument("--predictor-fixture",action="store_true",help="protocol regressions only; emits fixture-only model version")
    k=sub.add_parser("sync"); patharg(k,"edge-db"); patharg(k,"keys"); patharg(k,"ca",False)
    k.add_argument("--site",choices=("A","B"),required=True); k.add_argument("--hq-url",required=True)
    k.add_argument("--image-url"); k.add_argument("--source"); k.add_argument("--image-source")
    k.add_argument("--watch",action="store_true"); k.add_argument("--interval",type=float,default=1)
    k=sub.add_parser("backup"); patharg(k,"db"); patharg(k,"out"); patharg(k,"fence"); k.add_argument("--writer",required=True)
    k=sub.add_parser("promote"); patharg(k,"db"); patharg(k,"fence")
    k.add_argument("--expected",required=True); k.add_argument("--writer",required=True)
    k=sub.add_parser("prune"); patharg(k,"db"); k.add_argument("--limit",type=int,default=100)
    cfg=p.parse_args()
    if cfg.command=="init-keys": return init_keys(cfg.keys)
    if cfg.command=="export-keys": return export_keys(cfg.keys,cfg.out,cfg.identity,cfg.server)
    if cfg.command=="fence-init": return bootstrap_fence(cfg.fence,cfg.writer,cfg.db)
    if cfg.command=="enable-recovery": return enable_journal(cfg.db,cfg.fence,cfg.writer)
    if cfg.command=="fence-writer": return freeze_writer(cfg.fence,cfg.expected)
    if cfg.command=="adopt-stream": return adopt_stream(cfg.db,cfg.fence,cfg.writer,cfg.site,cfg.edge_copy)
    if cfg.command=="reconcile":
        from reconcile import reconcile
        fetch={}
        if cfg.site_url:
            require(cfg.qa_keys,"QA-scoped client credentials required for remote repair")
            token=json.loads(cfg.qa_keys.read_text(encoding="utf-8"))["tokens"]["qa"]
            for address in cfg.site_url:
                s,sep,url=address.partition("=")
                require(sep and urlsplit(url).scheme=="https","use an authenticated HTTPS site URL")
                fetch[site(s)]=Remote(url,token,cfg.ca)
        return reconcile(cfg.snapshot,cfg.out,cfg.fence,cfg.expected,cfg.image_db,fetch)
    if cfg.command=="serve": return serve(cfg)
    if cfg.command=="backup": return snapshot(cfg.db,cfg.out,cfg.fence,cfg.writer)
    if cfg.command=="promote": return promote(cfg.db,cfg.fence,cfg.expected,cfg.writer)
    if cfg.command=="prune": return prune(cfg.db,cfg.limit)
    token=json.loads(cfg.keys.read_text(encoding="utf-8"))["tokens"]["edge:"+cfg.site]
    remote=Remote(cfg.hq_url,token,cfg.ca,cfg.source)
    images=Remote(cfg.image_url or cfg.hq_url,token,cfg.ca,cfg.image_source or cfg.source)
    require(cfg.interval>=0.1,"sync interval must be at least 0.1s")
    if not cfg.watch: return sync_once(cfg.edge_db,cfg.site,remote,images)
    # A slow image upload must never delay the next command pull or receipt.
    threading.Thread(target=repeat_sync,args=(lambda:sync_images(cfg.edge_db,images),cfg.interval),
                     daemon=True).start()
    repeat_sync(lambda:sync_control(cfg.edge_db,cfg.site,remote),cfg.interval)


if __name__=="__main__":
    try:
        output=main()
        if output is not None: print(encoded(output))
    except (Problem,ValueError,OSError,sqlite3.Error) as exc:
        sys.exit(str(exc))
