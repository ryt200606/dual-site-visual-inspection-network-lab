"""Local workstation UI. A fixed workstation identity calls the real operations API."""
import argparse
import base64
import functools
import io
import http.client
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import ssl
import subprocess
import sys
from urllib.parse import parse_qs, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
ACTIONS = {
    "branch": {"inspection", "reviews", "shipments"},
    "hq": {"commands", "returns"},
    "observer": set(),
}
ASSETS = {"/": ("index.html","text/html; charset=utf-8"), "/app.js":("app.js","text/javascript; charset=utf-8"),
          "/style.css":("style.css","text/css; charset=utf-8")}
READ = {"state","trace","image"}


@functools.lru_cache(maxsize=1)
def routed_model(directory):
    sys.path.insert(0, str(HERE.parent))
    from vision.infer import RoutedPredictor
    return RoutedPredictor(directory, threads=2)


def overlay(args, query):
    if not args.model_dir:
        raise ValueError("workstation model not configured")
    from PIL import Image
    parts=parse_qs(query)
    key=parts["id"][0]
    status, mime, original=proxy(args,"GET","/v3/image?"+urlencode({"id":key}),b"")
    if status!=200: return status,mime,original
    prediction,mask=routed_model(args.model_dir).predict_with_mask(original)
    if prediction["model_version"]!=parts["model"][0] or prediction["source_sha256"]!=parts["sha"][0]:
        return 409,"application/json",b'{"error":"model or image differs"}'
    rgba=Image.new("RGBA",mask.size,(255,134,48,0))
    rgba.putalpha(mask.point(lambda x: min(160,x)))
    out=io.BytesIO();rgba.save(out,format="PNG")
    return 200,"image/png",out.getvalue()


def send_upstream(req):
    uri=urlsplit(req["base"])
    if uri.scheme == "https":
        conn=http.client.HTTPSConnection(uri.hostname,uri.port,timeout=45,
              context=ssl.create_default_context(cafile=req["ca"]))
    elif uri.scheme == "http" and uri.hostname in ("127.0.0.1","::1","localhost"):
        conn=http.client.HTTPConnection(uri.hostname,uri.port,timeout=45)
    else:
        raise ValueError("Use HTTPS for routed connections")
    try:
        content=base64.b64decode(req["body"])
        conn.request(req["method"],req["path"],body=content if req["method"]=="POST" else None,
            headers={"Authorization":"Bearer "+req["token"],"Content-Type":"application/json","Connection":"close"})
        response=conn.getresponse()
        return response.status,response.getheader("Content-Type","application/json"),response.read()
    finally:
        conn.close()


def inner_call():
    try:
        status,mime,body=send_upstream(json.load(sys.stdin))
        print(json.dumps([status,mime,base64.b64encode(body).decode("ascii")]))
    except (ValueError,OSError,http.client.HTTPException) as exc:
        print(str(exc),file=sys.stderr)
        sys.exit(1)


def proxy(args, method, path, body):
    keys=json.loads(args.keys.read_text(encoding="utf-8-sig"))
    token=keys.get("tokens",keys)[args.identity]
    if isinstance(token,dict): token=token["token"]
    base = args.image_upstream if urlsplit(path).path == "/v3/image" and args.image_upstream else args.upstream
    req={"base":base,"ca":str(args.ca) if args.ca else None,"method":method,
         "path":path,"body":base64.b64encode(body).decode("ascii"),"token":token}
    if not args.namespace: return send_upstream(req)
    out=subprocess.run(["ip","netns","exec",args.namespace,sys.executable,str(Path(__file__).resolve()),"request"],
        input=json.dumps(req).encode(),capture_output=True,timeout=50,check=True)
    status,mime,encoded=json.loads(out.stdout)
    return status,mime,base64.b64decode(encoded)


def serve(args):
    class Handler(BaseHTTPRequestHandler):
        def emit(self,status,mime,body):
            self.send_response(status)
            self.send_header("Content-Type",mime)
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Content-Security-Policy","default-src 'self'; img-src 'self' data: blob:; style-src 'self'; frame-ancestors 'none'")
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def value(self,data,status=200):
            self.emit(status,"application/json; charset=utf-8",json.dumps(data,ensure_ascii=False).encode())

        def route(self):
            host=self.headers.get("Host","")
            if host not in {f"localhost:{self.server.server_port}",f"127.0.0.1:{self.server.server_port}"}:
                return self.value({"error":"本机地址无效"},403)
            parts=urlsplit(self.path); route=parts.path
            if self.command=="GET":
                if route=="/mask":
                    try:
                        return self.emit(*overlay(args,parts.query))
                    except (ImportError,KeyError,ValueError,OSError,subprocess.SubprocessError):
                        return self.value({"error":"无法核实原图或模型"},404)
                if route in ASSETS:
                    name,mime=ASSETS[route]
                    return self.emit(200,mime,(HERE/name).read_bytes())
                if route=="/context":return self.value({"role":args.role,"site":args.site,"namespace":args.namespace,"run_id":args.run_id})
                if route=="/telemetry":
                    if not args.policy or not args.policy.is_file():return self.value({"available":False})
                    try: state=json.loads(args.policy.read_text(encoding="utf-8"))
                    except (OSError,ValueError):return self.value({"available":False})
                    return self.value({"available":True,"mtime":args.policy.stat().st_mtime,"state":state})
            name=route.removeprefix("/v3/")
            if not route.startswith("/v3/") or (name not in READ if self.command=="GET" else name not in ACTIONS[args.role]):
                return self.value({"error":"该岗位无此操作权限"},403)
            body=b""
            if self.command=="POST":
                if self.headers.get("Origin") not in {f"http://{host}"} or self.headers.get("X-Workstation")!="1":
                    return self.value({"error":"请从当前岗位页面提交"},403)
                size=int(self.headers.get("Content-Length","0"))
                if not 0<size<=4*1024*1024:return self.value({"error":"请求大小超出实验限额"},413)
                body=self.rfile.read(size)
            try:
                status,mime,result=proxy(args,self.command,self.path,body)
                self.emit(status,mime,result)
            except (OSError,ValueError,KeyError,subprocess.SubprocessError,http.client.HTTPException):
                self.value({"error":"岗位暂时无法联系服务，请检查链路和服务日志。"},503)
        do_GET=do_POST=route
        def log_message(self,*args): pass
    server=ThreadingHTTPServer(("127.0.0.1",args.port),Handler)
    print(f"{args.role} http://127.0.0.1:{server.server_port}/",flush=True)
    server.serve_forever()


if __name__=="__main__":
    if sys.argv[1:]==["request"]: inner_call()
    else:
        p=argparse.ArgumentParser(description=__doc__)
        p.add_argument("--role",choices=ACTIONS,required=True)
        p.add_argument("--identity",required=True)
        p.add_argument("--upstream",required=True)
        p.add_argument("--keys",type=Path,required=True)
        p.add_argument("--ca",type=Path)
        p.add_argument("--model-dir",type=Path)
        p.add_argument("--image-upstream",help="Dedicated bulk HTTPS endpoint for archived JPEGs")
        p.add_argument("--namespace",help="Run upstream requests in this Linux workstation namespace")
        p.add_argument("--policy",type=Path)
        p.add_argument("--site",default="B")
        p.add_argument("--port",type=int,required=True)
        p.add_argument("--run-id",default="现场运行")
        serve(p.parse_args())

