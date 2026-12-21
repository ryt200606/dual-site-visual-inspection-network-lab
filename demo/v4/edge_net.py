"""HTTPS interfaces for teaching edge stations (8447) and vault nodes (8448)."""
import argparse
import contextlib
import hmac
import http.client
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from edge import Edge, Vault, Refusal, check, tag, digest, encode, NODES, RUNTIME
from hq import request, tls

SITE_PY = Path("/var/cache/mvq-v3-vision/bin/python")
SERVICES = {
    "state": "viewer", "facts":"viewer", "capture":"operator", "review":"operator",
    "sync":"operator", "archive":"operator", "apply":"operator", "ship":"operator",
    "freeze":"supervisor", "sample_order":"supervisor", "authorize":"supervisor",
}


def endpoint(site, target, port, method, path, value=None, token="", timeout=4):
    try:
        with contextlib.closing(http.client.HTTPSConnection(
                NODES[target],port,context=tls(site),timeout=timeout)) as conn:
            conn.request(method,path,body=value,headers={"Authorization":"Bearer "+token})
            res=conn.getresponse()
            content=res.read()
            if res.getheader("Content-Type")=="image/jpeg":
                return content
            data=json.loads(content)
            if res.status>=400:
                raise Refusal(data["error"],res.status)
            return data
    except (OSError, http.client.HTTPException, ValueError):
        raise Refusal("peer_unreachable",503) from None


class Network:
    def __init__(self,site,run):
        self.site,self.run,self.last=site,run,site

    def hq(self,path,doc=None,role="edge"):
        for target in (self.last, "a" if self.last=="b" else "b"):
            code,data=request(self.site,target,role,path,doc,timeout=1.2)
            if code in (200,201):
                self.last=target
                return data
            if code!=503:
                raise Refusal(data.get("error","request_refused"),code)
        raise Refusal("hq_unreachable",503)

    def post(self,doc,supervisor=False):
        try:
            rec=self.hq("/event",doc,"supervisor" if supervisor else "edge")
        except Refusal as e:
            if e.status!=503:
                raise
            try:
                rec=self.hq("/event?id="+doc["id"])
            except Refusal:
                raise Refusal("commit_unknown",503) from None
        intent={k:doc[k] for k in ("id","kind","body","risk_key","bump","expected_risk") if k in doc}
        check(rec["event"]["intent"]==digest(intent),"different_content_same_key")
        return rec

    def get(self,key):
        return self.hq("/event?id="+key)["event"]

    def risk(self,key):
        return self.hq("/risk?id="+key)

    def peer(self,other,run,lot):
        return endpoint(self.site,other,8448,"GET","/peer?"+urlencode(dict(run=run,lot=lot)),timeout=.55)

    def read(self,node,sha):
        return endpoint(self.site,node,8448,"GET","/image?"+urlencode(dict(run=self.run,sha=sha)),timeout=1.2)

    def put(self,node,sha,data,kind):
        return endpoint(self.site,node,8448,"POST","/image?"+urlencode(dict(run=self.run,sha=sha,kind=kind)),data)


def local(site,run,op,args,role=None):
    creds=json.loads((RUNTIME/site/"edge-access.json").read_text())
    body=encode(dict(run=run,op=op,args=args)).encode()
    return endpoint(site,site,8447,"POST","/action",body,creds[role or SERVICES[op]],timeout=20)


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def operation(self,site):
        token=self.headers.get("Authorization","")
        role=next((k for k,v in self.server.keys.items()
                   if hmac.compare_digest(token,"Bearer "+v)),None)
        check(role,"role_required",403)
        check(self.command=="POST" and self.path=="/action","invalid_method",405)
        size=int(self.headers.get("Content-Length","0"))
        check(0<size<16384,"invalid_length",413)
        doc=json.loads(self.rfile.read(size))
        op=doc["op"]
        run=tag(doc["run"])
        check(op in SERVICES and (role==SERVICES[op] or SERVICES[op]=="viewer"),"role_mismatch",403)
        worker=instance(site,run,self.server.live)
        return getattr(worker,op)(**doc.get("args",{}))

    def vault(self,site):
        query=urlsplit(self.path)
        params=parse_qs(query.query)
        run=tag(params["run"][0])
        if query.path=="/peer":
            check(site in "ab" and self.command=="GET","not_an_edge",404)
            state=instance(site,run,self.server.live).state(tag(params["lot"][0]))
            return {key:state[key] for key in ("run","site","manifest","head","chain","pending")} | {
                "state":{key:state["state"][key] for key in ("held","hazard")}}
        check(query.path=="/image","unknown_route",404)
        sha=params["sha"][0]
        vault=container(site,run)
        if self.command=="POST":
            size=int(self.headers.get("Content-Length","0"))
            check(0<size<=2_000_000,"invalid_length",413)
            return vault.put(sha,self.rfile.read(size),params["kind"][0])
        return vault.read(sha)

    def do_POST(self):
        code=200
        try:
            site=self.server.site
            names=dict(sum(self.connection.getpeercert()["subject"],()))
            principal=names["commonName"]
            if self.server.server_port==8447:
                check(principal=="mq4-"+site+"-client","local_identity_required",403)
                data=self.operation(site)
            else:
                check(principal in ("mq4-a-client","mq4-b-client"),"edge_identity_required",403)
                data=self.vault(site)
        except Refusal as e:
            code,data=e.status,{"error":e.reason}
        except (ValueError,KeyError,IndexError,TypeError):
            code,data=400,{"error":"malformed_request"}
        except Exception:
            import traceback
            traceback.print_exc()
            code,data=500,{"error":"station_fault"}
        output=data if isinstance(data,bytes) else encode(data).encode()
        self.send_response(code)
        self.send_header("Content-Type","image/jpeg" if isinstance(data,bytes) else "application/json")
        self.send_header("Content-Length",str(len(output)))
        self.end_headers()
        with contextlib.suppress(OSError):
            self.wfile.write(output)

    do_GET=do_POST


instances={}
vaults={}
guard=threading.RLock()


def instance(site,run,live):
    with guard:
        if run not in instances:
            instances[run]=Edge(RUNTIME/site,site,run,Network(site,run),live=live)
        return instances[run]


def container(site,run):
    with guard:
        if run not in vaults:
            vaults[run]=Vault(RUNTIME/site/f"vault-{run}.db",site)
        return vaults[run]


def serve(site,live):
    if site in "ab":
        file=RUNTIME/site/"edge-access.json"
        if not file.exists():
            with file.open("x") as f:
                os.chmod(file,0o600)
                json.dump({role:secrets.token_urlsafe(32) for role in set(SERVICES.values())},f)
        keys=json.loads(file.read_text())
    context=tls(site,server=True)
    listeners=[]
    for port in ([8448] if site=="c" else [8447,8448]):
        svc=ThreadingHTTPServer((NODES[site],port),Handler)
        svc.site,svc.live=site,live
        if port==8447:
            svc.keys=keys
        svc.socket=context.wrap_socket(svc.socket,server_side=True,do_handshake_on_connect=False)
        listeners.append(svc)
        threading.Thread(target=svc.serve_forever,daemon=True).start()
    signal.pause()


def process(site,up,live):
    path=RUNTIME/site
    pidfile=path/"edge.pid"
    if pidfile.exists():
        pid=int(pidfile.read_text())
        proc=Path("/proc")/str(pid)/"cmdline"
        if proc.exists():
            cmd=proc.read_bytes().split(b"\0")
            check(len(cmd)>=5 and cmd[2].endswith(b"edge_net.py") and cmd[3]==b"serve" and cmd[4]==site.encode(),
                  "edge_pid_mismatch")
            namespace=subprocess.check_output(["ip","netns","identify",str(pid)],timeout=3).strip()
            check(namespace==("mq4"+site).encode(),"edge_namespace_mismatch")
            if up:
                return
            os.kill(pid,signal.SIGTERM)
        pidfile.unlink()
    if up:
        with (path/"edge.log").open("a") as out:
            exe=str(SITE_PY if live else sys.executable)
            cmd=["ip","netns","exec","mq4"+site,exe,"-B",str(Path(__file__).resolve()),"serve",site]
            if live:
                cmd.append("--live")
            proc=subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=out,stderr=out,start_new_session=True)
            time.sleep(.33)
            check(proc.poll() is None,"service_start_failed")
            pidfile.write_text(str(proc.pid))


def relay(site,run,op,args,role=None):
    """For same-host observers only. The actual API always uses the site's mTLS endpoint."""
    cmd=["ip","netns","exec","mq4"+site,sys.executable,"-B",str(Path(__file__).resolve()),"call",site]
    proc=subprocess.run(cmd,input=encode([run,op,args,role]).encode(),capture_output=True,timeout=26)
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode())
    result=json.loads(proc.stdout)
    if not result["ok"]:
        raise Refusal(result["message"],result["code"])
    return result["data"]


if __name__=="__main__":
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action",choices=["serve","up","down","call"])
    cli.add_argument("site",choices=list("abc"),nargs="?")
    cli.add_argument("--live",action="store_true",help="run frozen ONNX model instead of replaying OOF output")
    args=cli.parse_args()
    if args.action=="serve":
        serve(args.site,args.live)
    elif args.action=="call":
        try:
            data=local(args.site,*json.loads(sys.stdin.buffer.read()))
            msg=dict(ok=True,data=data)
        except Refusal as e:
            msg=dict(ok=False,code=e.status,message=e.reason)
        print(encode(msg))
    else:
        for node in (args.site or "abc"):
            process(node,args.action=="up",args.live)

