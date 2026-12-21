#!/usr/bin/env python3
"""WSL lab: two HQ application endpoints on one three-voter etcd cluster.

Only a successful fenced transaction acknowledges a new critical fact.
Per-site SQLite is a disposable projection, never an authority. No photos,
user credentials or private keys are copied into the event history.
"""
import argparse
import base64
import contextlib
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit, urlencode

ROOT = Path("/var/tmp/mvq4")
IP = {k: f"10.4{i}.0.1" for i, k in enumerate("abc", 1)}
PREFIX = "/mqv4/"
MAX_REQUEST = 128 * 1024
LEASE = 3
EDGE = {"edge_fact", "edge_consent", "edge_proof"}
ORDERS = {"sample_order", "release_order", "hold_order", "maintain_order",
          "return_order", "test_order"}
START = time.monotonic


def dump(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def fingerprint(x):
    return hashlib.sha256(dump(x).encode()).hexdigest()


def prepare():
    """Generate local lab role tokens once, provisioning peers for validation."""
    for name in 'ab':
        target = ROOT / name / 'hq-roles.json'
        if not target.exists():
            with target.open("x") as fh:
                os.chmod(target, 0o600)
                json.dump({k: secrets.token_urlsafe(32)
                           for k in ("admin", "supervisor", "qa", "edge")}, fh)
    for name in 'ab':
        other = 'a' if name == 'b' else 'b'
        tokens = json.loads((ROOT / other / 'hq-roles.json').read_text())
        proof = {k: fingerprint(v) for k, v in tokens.items() if k != 'admin'}
        target = ROOT / name / "hq-peer.json"
        target.write_text(dump(proof))
        os.chmod(target, 0o600)


def tls(site, server=False):
    folder = ROOT / site
    context = ssl.create_default_context(
        ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH,
        cafile=str(folder / "ca.crt"))
    context.verify_mode = ssl.CERT_REQUIRED
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    label = "server" if server else "client"
    context.load_cert_chain(str(folder / (label + ".crt")), str(folder / (label + ".key")))
    return context


def request(local, target, role, path, document=None, timeout=2):
    """Use from the local site's network namespace. Ambiguous failure => query the same id."""
    local, target = local.lower(), target.lower()
    conn = None
    try:
        token = json.loads((ROOT / local / "hq-roles.json").read_text())[role]
        conn = http.client.HTTPSConnection(IP[target], 8449 if document is None else 8446,
                                           context=tls(local), timeout=timeout)
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        conn.request("GET" if document is None else "POST", path,
                     body=None if document is None else dump(document).encode(), headers=headers)
        r = conn.getresponse()
        return r.status, json.loads(r.read())
    except (OSError, http.client.HTTPException, ValueError) as e:
        return 503, {"error": "unavailable: " + type(e).__name__}
    finally:
        if conn:
            conn.close()


def encode(s):
    return base64.b64encode(s.encode()).decode()


def key(k):
    return encode(PREFIX + k)


def decode(obj):
    return json.loads(base64.b64decode(obj["value"]))


def match(k, v):
    base = {"key": key(k), "result": "EQUAL"}
    if v is None:
        return dict(base, target="VERSION", version="0")
    return dict(base, target="VALUE", value=encode(dump(v)))


def put(k, v, lease=None):
    item = {"key": key(k), "value": encode(dump(v))}
    if lease:
        item["lease"] = str(lease)
    return {"request_put": item}


class KV:
    """Only the local mTLS endpoint is reachable by this service."""
    def __init__(self, site):
        self.site = site
        self.tls = tls(site)

    def call(self, path, message, timeout=.9):
        conn = http.client.HTTPSConnection(IP[self.site], 2379, timeout=timeout, context=self.tls)
        try:
            conn.request("POST", "/v3/" + path, dump(message).encode(),
                         {"Content-Type": "application/json"})
            r = conn.getresponse()
            body = json.loads(r.read())
            if r.status != 200 or "error" in body:
                raise OSError(f"{path} {r.status} {body.get('error','')[:100]}")
            return body
        finally:
            conn.close()

    def read(self, *names):
        result = self.call("kv/txn", {"success": [
            {"request_range": {"key": key(n)}} for n in names]})
        vals = []
        for r in result["responses"]:
            items = r["response_range"].get("kvs", [])
            vals.append(decode(items[0]) if items else None)
        return vals

    def local(self, name):
        """Diagnostic only. Serializable reads never authorize an action."""
        rows = self.call("kv/range", {"key": key(name), "serializable": True}).get("kvs", [])
        return decode(rows[0]) if rows else None

    def txn(self, guards, changes):
        out = self.call("kv/txn", {"compare": guards, "success": changes})
        return int(out["header"]["revision"]) if out.get("succeeded") else None

    def lease(self):
        return self.call("lease/grant", {"TTL": LEASE})["ID"]


class Reject(Exception):
    def __init__(self, status, error):
        self.status, self.error = status, error


def check(test, status, error):
    if not test:
        raise Reject(status, error)


def valid(s):
    return isinstance(s, str) and re.fullmatch(r"[\w.:-]{1,160}", s) is not None


def slot(n):
    return f"log/{n:016}"


def sequence(head):
    return head['n'] if head else 0


def link(head, event):
    return {"n": sequence(head) + 1, "hash": fingerprint([head, event])}


def own(live, nonce):
    return live is not None and live["nonce"] == nonce


class View:
    """Apply a verified prefix. Never discard divergent rows automatically."""
    def __init__(self, folder, kv):
        self.kv = kv
        self.db = sqlite3.connect(folder / "hq-view.sqlite", check_same_thread=False,
                                  isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS records(n INTEGER PRIMARY KEY, "
                        "id TEXT UNIQUE NOT NULL, event TEXT NOT NULL, hash TEXT NOT NULL)")
        self.head = None
        for n, raw, digest in self.db.execute("SELECT n,event,hash FROM records ORDER BY n"):
            self.head = link(self.head, json.loads(raw))
            if self.head != {"n": n, "hash": digest}:
                raise ValueError("local projection damaged; preserve it and rebuild from certified history")

    def sync(self, head):
        while sequence(self.head) < sequence(head):
            lo = sequence(self.head) + 1
            hi = min(sequence(head) + 1, lo + 16)
            values = self.kv.read(*(slot(n) for n in range(lo, hi)))
            for item in values:
                check(item is not None, 503, "event missing")
                event = item["event"]
                new = link(self.head, event)
                check(new == item["head"], 503, "history conflict")
                self.db.execute("INSERT INTO records VALUES(?,?,?,?)",
                                (new["n"], event["id"], dump(event), new["hash"]))
                self.head = new
        check(self.head == head, 503, "projection diverged")

    def events(self, prefix):
        rows = self.db.execute("SELECT event FROM records WHERE substr(id,1,?)=? ORDER BY n",
                               (len(prefix), prefix))
        return [json.loads(row[0]) for row in rows]


class HQ:
    def __init__(self, site, hooks=False):
        self.site = site
        self.kv = KV(site)
        self.nonce = secrets.token_hex(16)
        self.view = View(ROOT / site, self.kv)
        self.lock = threading.RLock()
        self.online = None
        self.start = START()
        self.roles = json.loads((ROOT / site / "hq-roles.json").read_text())
        self.peer = json.loads((ROOT / site / "hq-peer.json").read_text())
        self.hooks = hooks
        self.staged = None

    def role(self, token):
        for name, secret in self.roles.items():
            if hmac.compare_digest(secret, token):
                return name
        for name, digest in self.peer.items():
            if hmac.compare_digest(digest, fingerprint(token)):
                return name
        raise Reject(403, "invalid credential")

    def heartbeat(self):
        """Renew via a new short lease and value-guarded replacement.

        The same random process nonce and monotonically increasing business
        epoch are kept for renewals. Previous leases expire detached. Failure
        to acquire never makes a stale projection writeable.
        """
        previous = None
        while True:
            try:
                live, last, head = self.kv.read("owner", "epoch", "head")
                if own(live, self.nonce):
                    self.kv.txn([match("owner", live)], [put("owner", live, self.kv.lease())])
                elif live is None and (last or self.site == "a" or START()-self.start > 2.5):
                    with self.lock:
                        self.view.sync(head)
                        proposal = dict(epoch=(last or 0) + 1, site=self.site, nonce=self.nonce)
                        self.kv.txn([match("owner", None), match("epoch", last),
                                     match("head", head)],
                                    [put("owner", proposal, self.kv.lease()),
                                     put("epoch", proposal["epoch"])])
                # No application writes are enabled without a fresh linearizable read.
                with self.lock:
                    current, head = self.kv.read("owner", "head")
                    self.view.sync(head)
                    if self.online is None:
                        self.online = START()
                    mark = (current or {}).get('epoch'), (current or {}).get('site')
                if mark != previous:
                    self.log("role", epoch=mark[0], owner=mark[1], head=sequence(head))
                    previous = mark
            except Exception as e:
                self.online = None
                if previous != "unavailable":
                    self.log("unavailable", why=type(e).__name__)
                    previous = "unavailable"
            time.sleep(.43)

    def log(self, what, **data):
        print(dump({"time": START(), "server": self.site, "kind": what, **data}), flush=True)

    def status(self):
        with self.lock:
            owner, head = self.kv.read("owner", "head")
            self.view.sync(head)
            return dict(site=self.site, ready=own(owner, self.nonce), nonce=self.nonce,
                        owner=(owner or {}).get('site'), epoch=(owner or {}).get("epoch", 0),
                        head=sequence(head), digest=(head or {}).get("hash"),
                        online_s=round(START()-self.online, 3) if self.online is not None else 0)

    def transfer(self, doc):
        """Human-initiated B -> A only. Pin final position to prevent raced handoff."""
        with self.lock:
            live, head, epoch = self.kv.read("owner", "head", "epoch")
            check(self.site == "b" and own(live, self.nonce), 503, "not active B")
            self.view.sync(head)
            check(doc.get("epoch") == epoch and doc.get("head") == sequence(head)
                  and doc.get("digest") == (head or {}).get("hash"), 409, "review is stale")
            check(doc.get("approve") is True and doc.get("risk_reconciled") is True
                  and doc.get("evidence_checked") is True, 409, "manual review required")
            code, a = request("b", "a", "qa", "/status", timeout=1)
            check(code == 200 and a['owner'] == 'b' and a["epoch"] == epoch
                  and a["online_s"] >= 1 and a["head"] == sequence(head)
                  and a["digest"] == (head or {}).get("hash"), 409, "A not reconciled")
            proposal = {"nonce": a["nonce"], "epoch": epoch+1, "site": "a"}
            revision = self.kv.txn([match("owner", live), match("epoch", epoch), match("head", head)],
                                   [put("owner", proposal, self.kv.lease()), put("epoch", epoch+1)])
            check(revision, 409, "handoff aborted")
            self.log("handoff", epoch=epoch + 1, head=sequence(head))
            return 200, {"site": "a", "epoch": epoch+1, "revision": revision}

    def query(self, path, params):
        if path == "/status":
            return 200, self.status()
        with self.lock:
            ident = params.get("id", [""])[0]
            prefix = params.get("prefix", [None])[0]
            check(valid(ident) or (path == "/event" and prefix is not None and
                                  (not prefix or valid(prefix))), 400, "bad id")
            field = "risk/" if path == "/risk" else "id/"
            live, head, ix = self.kv.read("owner", "head", field+ident)
            check(own(live, self.nonce), 503, "standby")
            self.view.sync(head)
            meta = {"epoch": live["epoch"], "site": self.site}
            if path == "/risk":
                return 200, dict(meta, risk=ix or 0)
            check(path == "/event", 404, "unknown endpoint")
            if prefix is not None:
                return 200, dict(meta, events=self.view.events(prefix))
            check(ix, 404, "no such event")
            row = self.view.db.execute("SELECT event FROM records WHERE n=?", (ix,)).fetchone()
            return 200, dict(meta, event=json.loads(row[0]), revision=ix)

    def commit(self, role, doc, stage=False):
        with self.lock:
            ident = doc.get("id")
            kind = doc.get("kind")
            risk_key = doc.get("risk_key")
            expected = doc.get("expected_risk")
            bump = doc.get("bump", False)
            check(valid(ident) and isinstance(doc.get('body'), dict), 400, "invalid envelope")
            check((role == "edge" and kind in EDGE) or (role == "supervisor" and kind in ORDERS),
                  403, "role cannot submit this type")
            check(type(bump) is bool and (not bump or role == "edge")
                  and (expected is None or (type(expected) is int and expected >= 0)), 400, "bad risk")
            check((risk_key is None and not bump and expected is None) or valid(risk_key), 400, "bad risk key")
            if kind in {"sample_order", "release_order"}:
                check(valid(risk_key) and expected is not None, 400, "risk evidence required")
            version_key = "risk/" + (risk_key or "")
            live, head, old, risk = self.kv.read("owner", "head", "id/"+ident, version_key)
            check(own(live, self.nonce), 503, "standby")
            self.view.sync(head)
            meta = {"site": self.site, "epoch": live['epoch']}
            intent = {k: doc[k] for k in ("id", "kind", "body", "risk_key", "bump", "expected_risk")
                      if k in doc}
            if old:
                raw = self.view.db.execute("SELECT event FROM records WHERE n=?", (old,)).fetchone()[0]
                prior = json.loads(raw)
                check(prior['intent'] == fingerprint(intent), 409, "duplicate id, different payload")
                return 200, dict(meta, event=prior, revision=old)
            if role == 'supervisor' or "epoch" in doc:
                check(doc.get("epoch") == live['epoch'], 409, "stale epoch")
            check(expected is None or expected == (risk or 0), 409, "stale risk")
            event = dict(intent, **meta, intent=fingerprint(intent), risk=(risk or 0) + int(bump))
            next_head = link(head, event)
            n = next_head["n"]
            checks = [match("owner", live), match("head", head), match("id/"+ident, None),
                      match(slot(n), None)]
            changes = [put("head", next_head), put("id/"+ident, n),
                       put(slot(n), dict(event=event, head=next_head))]
            if risk_key:
                checks.append(match(version_key, risk))
            if bump:
                changes.append(put(version_key, event["risk"]))
            if stage:
                self.staged = (checks, changes)
                return 200, dict(meta, staged=ident)
            rev = self.kv.txn(checks, changes)
            check(rev, 409, "transaction fenced; query id and refresh")
            self.log("commit", id=ident, epoch=live["epoch"], head=n, revision=rev)
            return 201, dict(meta, event=event, revision=n, etcd_revision=rev)

    def write(self, path, role, doc):
        if path == "/event":
            return self.commit(role, doc)
        check(role == "admin", 403, "local admin only")
        if path == "/handoff":
            return self.transfer(doc)
        check(self.hooks, 404, "unknown route")
        if path == "/test/stage":
            return self.commit("supervisor", doc, stage=True)
        if path == "/test/resume":
            with self.lock:
                check(self.staged is not None, 400, "nothing staged")
                checks, changes = self.staged
                self.staged = None
                rev = self.kv.txn(checks, changes)
                return (201 if rev else 409), {"applied": bool(rev)}
        raise Reject(404, "unknown route")


class Handler(BaseHTTPRequestHandler):
    def reply(self, writing):
        code, data = 500, {"error": "internal error"}
        try:
            check(writing == self.server.writing, 405, "wrong port")
            auth = self.headers.get("Authorization", "")
            check(auth.startswith("Bearer "), 403, "missing credential")
            role = self.server.hq.role(auth[7:])
            path = urlsplit(self.path)
            if writing:
                length = int(self.headers.get("Content-Length", "0"))
                check(0 < length <= MAX_REQUEST, 413, "invalid request size")
                doc = json.loads(self.rfile.read(length))
                check(isinstance(doc, dict), 400, "bad JSON")
                code, data = self.server.hq.write(path.path, role, doc)
            else:
                code, data = self.server.hq.query(path.path, parse_qs(path.query, keep_blank_values=True))
        except Reject as e:
            code, data = e.status, {"error": e.error}
        except (OSError, http.client.HTTPException, sqlite3.DatabaseError) as e:
            code, data = 503, {"error": "consensus or view unavailable"}
            self.server.hq.log("uncertain", reason=type(e).__name__)
        except (ValueError, KeyError, TypeError):
            code, data = 400, {"error": "malformed request"}
        except Exception as e:
            self.server.hq.log("internal error", reason=repr(e))
        payload = dump(data).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except OSError:
            pass

    def do_GET(self):
        self.reply(False)

    def do_POST(self):
        self.reply(True)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(3)
        return sock, addr


def serve(site, hooks):
    service = HQ(site, hooks)
    context = tls(site, server=True)
    listeners = []
    for port in (8446, 8449):
        server = Server((IP[site], port), Handler)
        server.hq = service
        server.writing = port == 8446
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        listeners.append(server)
    threading.Thread(target=service.heartbeat, daemon=True).start()
    for server in listeners:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    service.log("start", test_hooks=hooks)
    while True:
        time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="op", required=True)
    sub.add_parser("prepare")
    run = sub.add_parser("serve")
    run.add_argument("site", choices=["a", "b"])
    run.add_argument("--test-hooks", action="store_true")
    args = parser.parse_args()
    if args.op == "prepare":
        prepare()
    else:
        serve(args.site, args.test_hooks)

