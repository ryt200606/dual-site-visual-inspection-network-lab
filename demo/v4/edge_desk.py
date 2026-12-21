"""Open a local classroom station. Assign each printed URL to the correct role.

Run inside Ubuntu in WSL after 'edge_net.py up --live'. This forwards role-scoped
requests into a site's network namespace; all service calls still use mTLS.
"""
import argparse
import contextlib
import hmac
import ipaddress
import json
import os
import secrets
import socket
import subprocess
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit,parse_qs

from edge import Refusal, check, picture, encode, tag
from edge_net import relay,SERVICES


class Desk(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def send(self,code,body,content_type="application/json; charset=utf-8"):
        data=body if isinstance(body,bytes) else encode(body).encode()
        self.send_response(code)
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Content-Security-Policy","default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'")
        self.send_header("Content-Type",content_type)
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        with contextlib.suppress(OSError):
            self.wfile.write(data)

    def do_GET(self):
        path=urlsplit(self.path)
        if path.path=="/":
            self.send(200,Path(__file__).with_name("edge_ui.html").read_bytes(),"text/html; charset=utf-8")
        elif path.path=="/sample":
            try:
                source=parse_qs(path.query)["source"][0]
                self.send(200,picture(source),"image/jpeg")
            except (Refusal,KeyError,IndexError):
                self.send(404,{"error":"unknown_picture"})
        else:
            self.send(404,{"error":"bad_route"})

    def do_POST(self):
        try:
            check(self.path=="/call","unknown_route",404)
            check(self.headers.get("Origin")==self.server.origin,"local_origin_required",403)
            size=int(self.headers.get("Content-Length","0"))
            check(0<size<4096,"invalid_request_size",400)
            token=self.headers.get("Authorization","")
            role=next((k for k,v in self.server.roles.items() if hmac.compare_digest("Bearer "+v,token)),None)
            check(role,"role_link_required",403)
            data=json.loads(self.rfile.read(size))
            site=role[0]
            person=role[2:]
            run=tag(data["run"])
            op=data["op"]
            if op=="identity":
                self.send(200,dict(site=site,role=person))
                return
            check(op in SERVICES and (SERVICES[op]=="viewer" or person==SERVICES[op]),"role_mismatch",403)
            result=relay(site,run,op,data["args"],person)
            self.send(200,dict(result=result))
        except Refusal as e:
            self.send(e.status,dict(error=e.reason))
        except (ValueError,KeyError,TypeError,IndexError):
            self.send(400,dict(error="malformed_request"))
        except (RuntimeError,OSError,subprocess.TimeoutExpired):
            self.send(503,dict(error="local_station_down"))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port",type=int,default=8894)
    port=parser.parse_args().port
    server=ThreadingHTTPServer(("127.0.0.1",port),Desk)
    server.origin=f"http://127.0.0.1:{port}"
    server.roles={f"{s}-{r}":secrets.token_urlsafe(24) for s in "ab" for r in ("operator","supervisor","viewer")}
    for role,secret in server.roles.items():
        print(role,server.origin+"/#"+secret,flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()

