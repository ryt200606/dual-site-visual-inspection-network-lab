"""Synthetic inspection producer, durable edge queue, and HTTPS archive."""

import argparse
import base64
import contextlib
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import random
import re
import shutil
import sqlite3
import socket
import ssl
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


MAX_IMAGE = 1_000_000
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,48}\Z")
HEX_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
RECORD_FIELDS = {"site", "camera", "batch", "seq", "verdict", "sha256"}
FAULT_PARTS = ("metadata", "image")
OUTBOX_RESERVE_BYTES = 128 * 1024 * 1024
OUTBOX_IMAGE_BUDGET_BYTES = 128_000_000_000
CONSTANT_IMAGE_MBPS = 8.0


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def event(kind, **fields):
    print(json_bytes({"at": time.time(), "kind": kind, **fields}).decode(), flush=True)


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def image_mime(blob):
    if blob.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if blob.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if blob.startswith(b"BM"):
        return "image/bmp"
    return "application/octet-stream"


def record_id(metadata):
    if not isinstance(metadata, dict) or (metadata.keys() - {"source"}) != RECORD_FIELDS:
        raise ValueError("invalid metadata fields")
    parts = [metadata[k] for k in ("site", "camera", "batch")]
    if any(not isinstance(part, str) or not IDENTIFIER.fullmatch(part) for part in parts):
        raise ValueError("invalid record key")
    if type(metadata["seq"]) is not int or not 1 <= metadata["seq"] <= 1_000_000:
        raise ValueError("invalid sequence")
    image_sha = metadata["sha256"]
    if image_sha is not None and (not isinstance(image_sha, str) or not HEX_SHA256.fullmatch(image_sha)):
        raise ValueError("invalid SHA-256")
    if metadata["verdict"] not in ("OK", "NG"):
        raise ValueError("invalid verdict")
    if "source" in metadata:
        source = metadata["source"]
        if (not isinstance(source, dict) or source.keys() != {"dataset", "id", "sha256", "mask_sha256"}
                or source["dataset"] != "KolektorSDD" or not isinstance(source["id"], str)
                or not re.fullmatch(r"kos\d{2}/Part\d+", source["id"])
                or any(not isinstance(source[k], str) or not HEX_SHA256.fullmatch(source[k])
                       for k in ("sha256", "mask_sha256"))
                or image_sha != (source["sha256"] if metadata["verdict"] == "NG" else None)):
            raise ValueError("invalid industrial source reference")
    return "/".join(parts + [str(metadata["seq"])])


@contextlib.contextmanager
def db(path):
    with contextlib.closing(sqlite3.connect(path, timeout=12)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA synchronous=FULL")
        with connection:
            yield connection


def init_db(path, edge=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with db(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""CREATE TABLE IF NOT EXISTS records (
            id TEXT PRIMARY KEY, batch TEXT NOT NULL, metadata TEXT NOT NULL,
            image BLOB, sha TEXT, created REAL NOT NULL,
            metadata_ack REAL, image_ack REAL, attempts INTEGER NOT NULL DEFAULT 0
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS by_batch ON records(batch, id)")
        if edge:
            conn.execute("CREATE INDEX IF NOT EXISTS queue_order ON records(metadata_ack, image_ack, created)")
            conn.execute("""CREATE INDEX IF NOT EXISTS pending_metadata_by_time ON records(created,id)
                WHERE metadata_ack IS NULL""")
            conn.execute("""CREATE INDEX IF NOT EXISTS pending_images_by_time ON records(created,LENGTH(image))
                WHERE sha IS NOT NULL AND image_ack IS NULL""")
            conn.execute("""CREATE TABLE IF NOT EXISTS metadata_scheduler (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                mode TEXT NOT NULL, recovered_at REAL NOT NULL, fresh_served INTEGER NOT NULL
            )""")
            conn.execute("INSERT OR IGNORE INTO metadata_scheduler VALUES(1,'fifo',0,0)")
        else:
            conn.execute("""CREATE TABLE IF NOT EXISTS response_faults (
                id TEXT NOT NULL, part TEXT NOT NULL CHECK(part IN ('metadata', 'image')),
                armed_at REAL NOT NULL, fired_at REAL, PRIMARY KEY (id, part)
            )""")


def canonical_metadata(metadata):
    return json.dumps(metadata, sort_keys=True, separators=(",", ":"))


def store_metadata(conn, metadata, blob=None):
    key = record_id(metadata)
    serialized = canonical_metadata(metadata)
    cursor = conn.execute("""INSERT OR IGNORE INTO records(id,batch,metadata,image,sha,created)
        VALUES (?,?,?,?,?,?)""", (key, metadata["batch"], serialized, blob, metadata["sha256"], time.time()))
    previous = conn.execute("SELECT metadata FROM records WHERE id=?", (key,)).fetchone()
    if previous["metadata"] != serialized:
        raise ValueError("same key with different metadata")
    return key, cursor.rowcount == 1


def stats(path, batch=None, verify=False):
    where, args = ("WHERE batch=?", (batch,)) if batch else ("", ())
    with db(path) as conn:
        if verify:
            conn.execute("BEGIN")
        count = conn.execute(f"""SELECT COUNT(*) AS total,
          COUNT(CASE WHEN sha IS NULL OR image IS NOT NULL OR image_ack IS NOT NULL THEN 1 END) AS complete,
          COUNT(image) AS images, COALESCE(SUM(LENGTH(image)),0) AS image_bytes,
          COUNT(CASE WHEN metadata_ack IS NULL OR (sha IS NOT NULL AND image_ack IS NULL) THEN 1 END) AS pending
          FROM records {where}""", args).fetchone()
        result = dict(count)
        if verify:
            rows = conn.execute(f"SELECT image,sha FROM records {where}", args)
            result["hash_ok"] = sum(row["image"] is not None and digest(row["image"]) == row["sha"] for row in rows)
        return result


def batch_records(path, batch, offset, limit):
    if not IDENTIFIER.fullmatch(batch):
        raise ValueError("invalid batch")
    if offset < 0 or not 1 <= limit <= 500:
        raise ValueError("invalid pagination")
    with db(path) as conn:
        conn.execute("BEGIN")
        counts = conn.execute("""SELECT COUNT(*) AS total,
            COUNT(CASE WHEN sha IS NULL OR image IS NOT NULL THEN 1 END) AS complete
            FROM records WHERE batch=?""", (batch,)).fetchone()
        records = conn.execute("""SELECT id,metadata,created,image IS NOT NULL AS has_image,
            sha IS NULL OR image IS NOT NULL AS complete
            FROM records WHERE batch=? ORDER BY id LIMIT ? OFFSET ?""", (batch, limit, offset)).fetchall()
    return {"batch": batch, "total": counts["total"], "complete": counts["complete"],
            "pending_images": counts["total"] - counts["complete"], "offset": offset,
            "records": [dict(id=row["id"], has_image=bool(row["has_image"]),
                             stage="complete" if row["complete"] else "metadata_ready",
                             metadata_received_at=row["created"], **json.loads(row["metadata"])) for row in records]}


def new_batch_records(path, batch, after_rowid, limit):
    """Observe first visibility without repeatedly transferring previously seen rows."""
    if not IDENTIFIER.fullmatch(batch) or not 0 <= after_rowid <= 2**63 - 1 or not 1 <= limit <= 500:
        raise ValueError("invalid batch cursor or limit")
    with db(path) as conn:
        rows = conn.execute("""SELECT rowid AS cursor,id,
            sha IS NULL OR image IS NOT NULL AS complete FROM records
            WHERE batch=? AND rowid>? ORDER BY rowid LIMIT ?""", (batch, after_rowid, limit)).fetchall()
    return {"batch": batch, "next_cursor": rows[-1]["cursor"] if rows else after_rowid,
            "records": [{"id": row["id"], "cursor": row["cursor"],
                         "stage": "complete" if row["complete"] else "metadata_ready"} for row in rows]}


def pending_image_bytes(conn):
    return conn.execute("""SELECT COALESCE(SUM(LENGTH(image)),0) FROM records
        WHERE sha IS NOT NULL AND image_ack IS NULL""").fetchone()[0]


def outbox_warning(pending, budget):
    if 100 * pending >= 85 * budget:
        return "high"
    if 100 * pending >= 70 * budget:
        return "warning"
    return "normal"


def outbox_metrics(path, reserve=OUTBOX_RESERVE_BYTES, budget=OUTBOX_IMAGE_BUDGET_BYTES):
    with db(path) as conn:
        pending = pending_image_bytes(conn)
    files = {}
    for key, suffix in (("main", ""), ("wal", "-wal"), ("shm", "-shm")):
        try:
            files[key] = Path(str(path) + suffix).stat().st_size
        except FileNotFoundError:
            files[key] = 0
    free = shutil.disk_usage(path.parent).free
    return {"pending_image_bytes": pending, "sqlite_bytes": sum(files.values()), "sqlite_files": files,
            "filesystem_free_bytes": free, "reserve_bytes": reserve, "logical_budget_bytes": budget,
            "warning": outbox_warning(pending, budget), "below_reserve": free <= reserve}


def enqueue_frame(path, metadata, image, reserve, budget):
    key = record_id(metadata)
    image_size = len(image) if image is not None else 0
    with db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute("SELECT metadata FROM records WHERE id=?", (key,)).fetchone()
        if previous is not None:
            # A retry requires no new payload allocation and must work when admissions are blocked.
            if previous["metadata"] != canonical_metadata(metadata):
                raise ValueError("same key with different metadata")
            return key, False
        free = shutil.disk_usage(path.parent).free
        # Leave space for the payload, metadata, and SQLite page/WAL overhead.
        estimate = 2 * image_size + 64 * 1024
        if free < reserve + estimate:
            event("outbox_backpressure", id=key, reason="filesystem_reserve", filesystem_free_bytes=free,
                  reserve_bytes=reserve, estimated_write_bytes=estimate)
            raise HttpError(507, "edge outbox filesystem reserve reached")
        changed_warning = None
        if image is not None:
            pending = pending_image_bytes(conn)
            if pending + image_size > budget:
                event("outbox_backpressure", id=key, reason="pending_image_budget", pending_image_bytes=pending,
                      requested_image_bytes=image_size, logical_budget_bytes=budget)
                raise HttpError(507, "edge outbox pending image budget reached")
            previous_warning = outbox_warning(pending, budget)
            next_warning = outbox_warning(pending + image_size, budget)
            if previous_warning != next_warning:
                changed_warning = next_warning
        result = store_metadata(conn, metadata, image)
    if changed_warning:
        event("outbox_watermark", id=key, level=changed_warning, pending_image_bytes=pending + image_size,
              logical_budget_bytes=budget)
    return result


def prune_confirmed(path, limit):
    """Discard edge payloads only after the archive acknowledged completed image storage."""
    if not path.is_file():
        raise ValueError("edge database does not exist")
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be in 1..1000")
    with db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='queue_order'").fetchone():
            raise ValueError("confirmed payload pruning requires an edge database")
        rows = conn.execute("""SELECT id,LENGTH(image) AS bytes FROM records
            WHERE image_ack IS NOT NULL AND metadata_ack IS NOT NULL AND sha IS NOT NULL AND image IS NOT NULL
            ORDER BY image_ack,id LIMIT ?""", (limit,)).fetchall()
        conn.executemany("UPDATE records SET image=NULL WHERE id=?", ((row["id"],) for row in rows))
    return {"records_pruned": len(rows), "payload_bytes_removed": sum(row["bytes"] for row in rows)}


def add_outbox_limits(parser):
    parser.add_argument("--reserve-bytes", type=int, default=OUTBOX_RESERVE_BYTES)
    parser.add_argument("--logical-budget-bytes", type=int, default=OUTBOX_IMAGE_BUDGET_BYTES)


def fault_id(value):
    match = value.split("/")
    if len(match) != 4:
        raise argparse.ArgumentTypeError("expected site/camera/batch/sequence")
    site, camera, batch, seq = match
    try:
        key = record_id(dict(site=site, camera=camera, batch=batch, seq=int(seq), verdict="OK", sha256=None))
    except (ValueError, TypeError) as exc:
        raise argparse.ArgumentTypeError("invalid fault record key") from exc
    if value != key:
        raise argparse.ArgumentTypeError("fault record key must use its canonical sequence")
    return key


def manage_faults(args):
    # An operator must point this command at an existing archive mounted by the lab.
    if not args.db.is_file():
        raise ValueError("archive database does not exist")
    with db(args.db) as conn:
        if args.mode == "fault-arm":
            conn.execute("BEGIN IMMEDIATE")
            record = conn.execute("SELECT sha,image IS NOT NULL AS has_image FROM records WHERE id=?", (args.id,)).fetchone()
            if record and (args.part == "metadata" or record["sha"] is None or record["has_image"]):
                raise ValueError("selected part already committed or has no image")
            result = conn.execute("INSERT OR IGNORE INTO response_faults(id,part,armed_at) VALUES(?,?,?)",
                                  (args.id, args.part, time.time()))
            if not result.rowcount:
                raise ValueError("selected part already armed or fired")
        if args.mode == "fault-clear":
            conn.execute("DELETE FROM response_faults WHERE id=? AND part=? AND fired_at IS NULL", (args.id, args.part))
        rows = conn.execute("""SELECT id,part,armed_at,fired_at FROM response_faults
            WHERE (? IS NULL OR id=?) ORDER BY id,part""", (args.id, args.id)).fetchall()
    return {"faults": [dict(row) for row in rows]}


def consume_response_fault(conn, key, part, created):
    if not created:
        return False
    result = conn.execute("UPDATE response_faults SET fired_at=? WHERE id=? AND part=? AND fired_at IS NULL",
                          (time.time(), key, part))
    return result.rowcount == 1


class HttpError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


class Api(http.server.BaseHTTPRequestHandler):
    server_version = "MVQ/1"

    def log_message(self, *_args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def send(self, value, status=200, mime="application/json; charset=utf-8"):
        body = value if isinstance(value, bytes) else json_bytes(value)
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self, limit):
        size = int(self.headers.get("Content-Length", "-1"))
        if not 0 <= size <= limit:
            raise HttpError(413, "invalid request body size")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise HttpError(400, "truncated request")
        return raw

    def dispatch(self):
        try:
            if self.headers.get("X-MVQ-Transport") == "persistent" and self.request_version == "HTTP/1.1":
                self.protocol_version = "HTTP/1.1"
                self.close_connection = self.headers.get("Connection", "").lower() == "close"
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            url = urllib.parse.urlsplit(self.path)
            params = dict(urllib.parse.parse_qsl(url.query))
            self.server.handler(self, url.path, params)
        except HttpError as exc:
            self.send_error_value(exc.status, str(exc))
        except (KeyError, TypeError, ValueError) as exc:
            self.send_error_value(400, str(exc))
        except (OSError, sqlite3.Error) as exc:
            event("server_error", port=self.server.server_port, detail=str(exc))
            self.send_error_value(503, "service temporarily unavailable")

    def send_error_value(self, status, message):
        self.close_connection = True
        with contextlib.suppress(OSError):
            self.send({"error": message}, status)

    def disconnect(self):
        self.close_connection = True
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    do_GET = do_POST = do_PUT = dispatch


class TlsServer(http.server.ThreadingHTTPServer):
    def __init__(self, address, tls):
        self.tls = tls
        super().__init__(address, Api)

    def process_request_thread(self, request_socket, client_address):
        try:
            request_socket.settimeout(8)
            secured = self.tls.wrap_socket(request_socket, server_side=True)
        except OSError:
            self.shutdown_request(request_socket)
            return
        super().process_request_thread(secured, client_address)


def listener(address, port, handler, tls=None):
    server = TlsServer((address, port), tls) if tls else http.server.ThreadingHTTPServer((address, port), Api)
    server.handler = handler
    return server


def archive_handler(path, port, token):
    def handle(req, route, query):
        if req.command == "GET" and route == "/health":
            req.send({"ready": True})
            return
        if port in (8443, 8444) and req.headers.get("Authorization") != f"Bearer {token}":
            raise HttpError(401, "upload authentication failed")
        if port == 8443 and req.command == "POST" and route == "/v3/records":
            items = json.loads(req.body(8 * 4096))
            if not isinstance(items, list) or not 1 <= len(items) <= 8:
                raise HttpError(400, "expected one to eight records")
            ids = [record_id(item) for item in items]
            if len(set(ids)) != len(ids):
                raise HttpError(400, "duplicate record in batch")
            confirmations = []
            fault = False
            with db(path) as conn:
                for item in items:
                    key, created = store_metadata(conn, item)
                    fault = consume_response_fault(conn, key, "metadata", created) or fault
                    confirmations.append({"id": key, "complete": item["sha256"] is None})
            event("metadata_batch_commit", count=len(items), ids=ids)
            if fault:
                req.disconnect()
                event("response_lost_after_commit", ids=ids, part="metadata")
                return
            req.send({"records": confirmations})
            return
        if port == 8443 and req.command == "POST" and route == "/v1/records":
            metadata = json.loads(req.body(4096))
            with db(path) as conn:
                key, created = store_metadata(conn, metadata)
                fault = consume_response_fault(conn, key, "metadata", created)
            event("metadata_commit", id=key, created=created)
            if fault:
                req.disconnect()
                event("response_lost_after_commit", id=key, part="metadata")
                return
            req.send({"id": key, "complete": metadata["sha256"] is None})
            return
        if port == 8444 and req.command == "PUT" and route == "/v1/image":
            blob = req.body(MAX_IMAGE)
            key = query["id"]
            with db(path) as conn:
                row = conn.execute("SELECT sha FROM records WHERE id=?", (key,)).fetchone()
                if row is None:
                    raise HttpError(404, "metadata missing")
                if digest(blob) != row["sha"]:
                    raise HttpError(422, "image SHA-256 mismatch")
                changed = conn.execute("UPDATE records SET image=? WHERE id=? AND image IS NULL", (blob, key)).rowcount == 1
                fault = consume_response_fault(conn, key, "image", changed)
            event("image_commit", id=key, bytes=len(blob), created=changed)
            if fault:
                req.disconnect()
                event("response_lost_after_commit", id=key, part="image")
                return
            req.send({"id": key, "complete": True})
            return
        if port == 8445 and req.command == "GET":
            if route == "/v2/record":
                with db(path) as conn:
                    row = conn.execute("""SELECT id,metadata,created,image IS NOT NULL AS has_image,
                        sha IS NULL OR image IS NOT NULL AS complete FROM records WHERE id=?""",
                                       (query["id"],)).fetchone()
                if row is None:
                    raise HttpError(404, "record not found")
                req.send({"id": row["id"], "stage": "complete" if row["complete"] else "metadata_ready",
                          "metadata_received_at": row["created"], "has_image": bool(row["has_image"]),
                          **json.loads(row["metadata"])})
                return
            if route == "/v2/batch":
                limit = int(query.get("limit", "200"))
                if "after_rowid" in query:
                    if "offset" in query:
                        raise ValueError("use one pagination mechanism per request")
                    req.send(new_batch_records(path, query["batch"], int(query["after_rowid"]), limit))
                else:
                    req.send(batch_records(path, query["batch"], int(query.get("offset", "0")), limit))
                return
            if route == "/v1/stats":
                value = stats(path, query.get("batch"), query.get("verify") == "1")
                value.pop("pending")
                req.send(value)
                return
            if route == "/v1/recent":
                with db(path) as conn:
                    recent = conn.execute("""SELECT id,metadata,image IS NOT NULL AS has_image FROM records
                        WHERE (sha IS NULL OR image IS NOT NULL) AND (?='' OR batch=?)
                        ORDER BY (image IS NOT NULL) DESC,created DESC LIMIT 12""",
                        (query.get("batch", ""), query.get("batch", ""))).fetchall()
                req.send([dict(id=row["id"], has_image=bool(row["has_image"]), **json.loads(row["metadata"])) for row in recent])
                return
            if route == "/v1/image":
                with db(path) as conn:
                    row = conn.execute("SELECT image FROM records WHERE id=?", (query["id"],)).fetchone()
                if row and row["image"] is not None:
                    req.send(row["image"], mime=image_mime(row["image"]))
                    return
        raise HttpError(404, "route unavailable")

    return handle


def archive(args):
    init_db(args.db)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(args.cert, args.key)
    token = args.token.read_text().strip()
    endpoints = [(args.bind, port) for port in (8443, 8444, 8445)]
    if args.metadata_bind:
        endpoints.extend((args.metadata_bind, port) for port in (8443, 8445))
    if args.image_bind:
        endpoints.append((args.image_bind, 8444))
    servers = [listener(address, port, archive_handler(args.db, port, token), tls)
               for address, port in dict.fromkeys(endpoints)]
    for server in servers[:-1]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    event("archive_ready", db=str(args.db))
    servers[-1].serve_forever()


def request(url, data=None, method=None, tls=None, token=None, timeout=2.0, source=None):
    headers = {"Content-Type": "application/octet-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if source:
        target = urllib.parse.urlsplit(url)
        if target.scheme != "https":
            raise ValueError("source-bound archive requests require HTTPS")
        connection = http.client.HTTPSConnection(target.hostname, target.port, timeout=timeout,
                                                 context=tls, source_address=(source, 0))
        with contextlib.closing(connection):
            resource = urllib.parse.urlunsplit(("", "", target.path or "/", target.query, ""))
            connection.request(method or ("POST" if data is not None else "GET"), resource, data, headers)
            response = connection.getresponse()
            body = response.read()
            if not 200 <= response.status < 300:
                raise urllib.error.HTTPError(url, response.status, response.reason, response.headers, None)
            return body
    # Use the experiment's routing table directly, including on hosts with a system HTTP proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=tls))
    with opener.open(urllib.request.Request(url, data, headers, method=method), timeout=timeout) as response:
        return response.read()


class ImageAdmission:
    """One byte-rate budget shared by all image workers at this site."""

    def __init__(self, args):
        self.path = args.db
        self.archive = args.image_archive or args.archive
        self.namespace = args.router_namespace or ("mvq-br" if args.site == "B" else None)
        self.control_path = self.path.with_suffix(".policy.json")
        self.state_path = self.path.with_suffix(".policy-state.json")
        self.default_mode = args.image_policy
        self.mode = self.default_mode
        self.max_workers = args.lanes
        self.route = "unknown" if self.namespace else "local"
        self.rate = 0.0 if self.mode == "adaptive" else None
        self.reduction = 1.0
        self.last_reduction = None
        self.recover_since = None
        self.last_recovery = None
        self.last_admission = None
        self.last_size = 0
        self.in_flight = 0
        self.waiters = []
        self.condition = threading.Condition()

    def read_mode(self):
        try:
            mode = json.loads(self.control_path.read_text(encoding="utf-8"))["mode"]
            if mode in ("fixed", "adaptive", "constant"):
                return mode
        except FileNotFoundError:
            return self.default_mode
        except (OSError, ValueError, KeyError, TypeError):
            pass
        # A malformed update cannot silently disable throttling.
        return self.mode

    def fib_path(self):
        if self.namespace is None:
            return "local"
        try:
            route = subprocess.run(["ip", "-n", self.namespace, "-j", "route", "get", self.archive],
                                   text=True, capture_output=True, timeout=0.5)
            if route.returncode:
                if "Network is unreachable" in route.stderr or "No route to host" in route.stderr:
                    return "none"
                return "unknown"
            entries = json.loads(route.stdout)
            device = entries[0].get("dev") if entries else None
            return {"wg-a": "a", "wg-b": "b"}.get(device, "none")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return "unknown"

    def sample(self, mode, route, age_ms, now):
        with self.condition:
            if mode != self.mode:
                self.reduction = 1.0
                self.last_reduction = self.recover_since = self.last_recovery = None
            self.mode, self.route = mode, route
            if self.mode == "fixed":
                self.rate, reason = None, "fixed"
            elif self.mode == "constant":
                self.rate, reason = CONSTANT_IMAGE_MBPS, "constant_budget"
            elif self.route not in ("a", "b", "local"):
                self.rate, reason = 0.0, "no_route" if self.route == "none" else "route_unknown"
                self.recover_since = None
            else:
                nominal = 2.5 if self.route == "b" else 10.0
                if age_ms >= 1000:
                    self.recover_since = None
                    if self.last_reduction is None or now - self.last_reduction >= 1.0:
                        self.reduction = max(0.625 / nominal, self.reduction / 2.0)
                        self.last_reduction = now
                elif age_ms < 500:
                    if self.recover_since is None:
                        self.recover_since = now
                    elif (self.reduction < 1.0 and now - self.recover_since >= 5.0 and
                          (self.last_recovery is None or now - self.last_recovery >= 1.0)):
                        self.reduction = min(1.0, self.reduction * 2)
                        self.last_reduction = None
                        self.last_recovery = now
                else:
                    self.recover_since = None
                self.rate = max(0.625, nominal * self.reduction)
                reason = "metadata_pressure" if self.reduction < 1.0 else "path_budget"
            self.condition.notify_all()
            return {"mode": self.mode, "path": self.route, "oldest_metadata_ms": round(age_ms, 3),
                    "rate_mbps": self.rate, "in_flight": self.in_flight, "limit": self.max_workers,
                    "reason": reason, "at": time.time()}

    def run(self):
        last_transition = None
        while True:
            started = time.monotonic()
            try:
                with db(self.path) as conn:
                    oldest = conn.execute("SELECT MIN(created) FROM records WHERE metadata_ack IS NULL").fetchone()[0]
                age_ms = max(0, (time.time() - oldest) * 1000) if oldest is not None else 0
                state = self.sample(self.read_mode(), self.fib_path(), age_ms, time.monotonic())
                temporary = self.state_path.with_suffix(".tmp")
                temporary.write_bytes(json_bytes(state) + b"\n")
                temporary.replace(self.state_path)
                transition = (state["mode"], state["path"], state["rate_mbps"], state["reason"])
                if transition != last_transition:
                    event("image_policy", **{key: value for key, value in state.items() if key != "at"})
                    last_transition = transition
            except (OSError, sqlite3.Error) as exc:
                event("image_policy_error", detail=str(exc))
            time.sleep(max(0.03, 0.2 - (time.monotonic() - started)))

    @contextlib.contextmanager
    def slot(self, size, key):
        waiter = object()
        with self.condition:
            self.waiters.append(waiter)
            try:
                while True:
                    now = time.monotonic()
                    if self.rate is None:
                        delay = 0
                    elif self.rate == 0:
                        delay = 0.2
                    else:
                        interval = 8 * self.last_size / (self.rate * 1_000_000)
                        delay = 0 if self.last_admission is None else self.last_admission + interval - now
                    if self.waiters[0] is waiter and delay <= 0:
                        self.in_flight += 1
                        self.last_admission = now
                        self.last_size = size
                        mode, route, rate = self.mode, self.route, self.rate
                        break
                    self.condition.wait(min(delay, 0.2) if delay > 0 else 0.2)
            finally:
                self.waiters.remove(waiter)
                self.condition.notify_all()
        try:
            event("image_admission", id=key, bytes=size, mode=mode, path=route, rate_mbps=rate)
            yield
        finally:
            with self.condition:
                self.in_flight -= 1
                self.condition.notify_all()


class MetadataScheduler:
    """A single sender preserves FIFO within each cohort. Only an ACK earns a turn."""

    def __init__(self, path, network_state=None):
        self.control = path.with_suffix(".scheduler.json")
        self.network_state = network_state

    def select(self, conn, excluded=(), planned_fresh=None):
        state = conn.execute("SELECT mode,recovered_at,fresh_served FROM metadata_scheduler WHERE singleton=1").fetchone()
        mode, cutoff, served = state
        try:
            control = json.loads(self.control.read_text(encoding="utf-8"))["mode"]
            if control in ("fifo", "weighted"):
                mode = control
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if self.network_state is not None:
            try:
                network = json.loads(self.network_state.read_text(encoding="utf-8"))
                recovered = network.get("metadata_recovered_at")
                if isinstance(recovered, (float, int)) and recovered > cutoff:
                    cutoff = recovered
            except (OSError, ValueError, AttributeError):
                pass
        if mode != state["mode"] or cutoff != state["recovered_at"]:
            served = 0
            conn.execute("UPDATE metadata_scheduler SET mode=?,recovered_at=?,fresh_served=0 WHERE singleton=1",
                         (mode, cutoff))
            if cutoff != state["recovered_at"]:
                event("metadata_recovery_boundary", cutoff=cutoff, scheduler=mode)

        if planned_fresh is not None:
            served = planned_fresh
        select = "SELECT id,metadata,created FROM records WHERE metadata_ack IS NULL"
        if excluded:
            select += " AND id NOT IN (" + ",".join("?" for _ in excluded) + ")"
        order = " ORDER BY created,id LIMIT 1"
        if mode == "weighted" and cutoff:
            # An unused share is immediately available to the other cohort.
            cohorts = (("new", ">"), ("old", "<=")) if served < 3 else (("old", "<="), ("new", ">"))
            for cohort, operator in cohorts:
                row = conn.execute(select + " AND created " + operator + " ?" + order, (*excluded, cutoff)).fetchone()
                if row is not None:
                    return row, mode, cutoff, cohort
            return None, mode, cutoff, None
        row = conn.execute(select + order, excluded).fetchone()
        cohort = ("old" if row["created"] <= cutoff else "new") if row is not None and cutoff else "normal"
        return row, mode, cutoff, cohort

    @staticmethod
    def acknowledged(conn, mode, cutoff, cohort):
        if mode == "weighted" and cutoff:
            conn.execute("""UPDATE metadata_scheduler SET fresh_served=
                CASE WHEN ?='new' THEN min(3,fresh_served+1) ELSE 0 END
                WHERE singleton=1 AND mode=? AND recovered_at=?""", (cohort, mode, cutoff))


class MetadataConnection:
    def __init__(self, archive, source, tls, token, port=8443):
        self.archive, self.source, self.tls, self.token = archive, source, tls, token
        self.port = port
        self.conn = None

    def close(self):
        if self.conn:
            self.conn.close()
            self.conn = None

    def send(self, items, mode):
        batch = mode == "batch"
        route = "/v3/records" if batch else "/v1/records"
        payload = json_bytes([json.loads(x[0]["metadata"]) for x in items]) if batch else items[0][0]["metadata"].encode()
        if mode == "legacy":
            raw = request(f"https://{self.archive}:{self.port}{route}", payload, "POST", self.tls,
                          self.token, source=self.source)
        else:
            if self.conn is None:
                self.conn = http.client.HTTPSConnection(self.archive, self.port, context=self.tls, timeout=2,
                                                       source_address=(self.source, 0) if self.source else None)
            self.conn.request("POST", route, payload, {"Authorization": "Bearer " + self.token,
                              "Content-Type": "application/json", "X-MVQ-Transport": "persistent"})
            response = self.conn.getresponse()
            raw = response.read()
            if not 200 <= response.status < 300:
                raise urllib.error.HTTPError(route, response.status, response.reason, response.headers, None)
        decoded = json.loads(raw)
        replies = decoded.get("records") if batch and isinstance(decoded, dict) else [decoded]
        if (not isinstance(replies, list) or len(replies) != len(items) or
                any(not isinstance(reply, dict) or reply.get("id") != item[0]["id"]
                    or type(reply.get("complete")) is not bool for reply, item in zip(replies, items))):
            raise ValueError("archive did not confirm every metadata key")


def metadata_worker(path, archive, source, token, tls, scheduler):
    client = MetadataConnection(archive, source, tls, token)
    fallback_until = 0
    previous = None
    while True:
        items = []
        try:
            try:
                requested = json.loads(path.with_suffix(".transport.json").read_text())["mode"]
            except (FileNotFoundError, KeyError, ValueError):
                requested = "legacy"
            if requested != previous:
                fallback_until = 0
                client.close()
                previous = requested
            mode = requested if requested in ("persistent", "batch") and time.monotonic() >= fallback_until else "legacy"
            with db(path) as conn:
                first = scheduler.select(conn)
            if first[0] is None:
                time.sleep(0.03)
                continue
            items = [first]
            if mode == "batch":
                # Flush immediately when full; under light load gather for at most 20 ms.
                with db(path) as conn:
                    queued = conn.execute("SELECT count(*) FROM (SELECT 1 FROM records WHERE metadata_ack IS NULL LIMIT 8)").fetchone()[0]
                if queued < 8:
                    time.sleep(0.02)
                with db(path) as conn:
                    items, selected = [], []
                    served = None
                    while len(items) < 8:
                        item = scheduler.select(conn, selected, served)
                        if item[0] is None:
                            break
                        if served is None:
                            served = conn.execute("SELECT fresh_served FROM metadata_scheduler WHERE singleton=1").fetchone()[0]
                        served = min(3, served + 1) if item[3] == "new" else 0
                        items.append(item)
                        selected.append(item[0]["id"])
            if not items:
                continue
            started = time.monotonic()
            for row, policy, cutoff, cohort in items:
                event("metadata_dispatch", id=row["id"], created=row["created"], scheduler=policy, cutoff=cutoff, cohort=cohort)
            client.send(items, mode)
            now = time.time()
            elapsed = (time.monotonic() - started) * 1000
            with db(path) as conn:
                for row, policy, cutoff, cohort in items:
                    conn.execute("UPDATE records SET metadata_ack=? WHERE id=? AND metadata_ack IS NULL", (now, row["id"]))
                    scheduler.acknowledged(conn, policy, cutoff, cohort)
            sample = path.with_suffix(".ack.json")
            temporary = sample.with_suffix(".tmp")
            temporary.write_bytes(json_bytes({"at": now, "ack_ms": elapsed, "count": len(items)}))
            temporary.replace(sample)
            for row, _, _, _ in items:
                event("ack", id=row["id"], part="metadata", request_ms=elapsed, queue_ms=(now-row["created"])*1000,
                      transport=mode, batch_size=len(items))
        except (OSError, sqlite3.Error, http.client.HTTPException, ValueError) as err:
            client.close()
            if isinstance(err, urllib.error.HTTPError) and err.code in (404, 405, 501):
                fallback_until = time.monotonic() + 60
                event("transport_fallback", requested=requested, reason="unsupported_endpoint")
            if items:
                with contextlib.suppress(sqlite3.Error), db(path) as conn:
                    conn.executemany("UPDATE records SET attempts=attempts+1 WHERE id=?", [(r[0]["id"],) for r in items])
                event("retry", id=items[0][0]["id"], part="metadata", detail=str(err))
            time.sleep(0.15)


def image_worker(path, archive_host, source, token, tls, lane, lanes, admission):
    # Images are assigned by record insertion order. A lane has one outstanding HTTP request.
    part = "image"
    while True:
        try:
            with db(path) as conn:
                row = conn.execute("""SELECT id,image,created FROM records WHERE metadata_ack IS NOT NULL
                    AND sha IS NOT NULL AND image_ack IS NULL AND rowid % ? = ? ORDER BY created LIMIT 1""",
                    (lanes, lane)).fetchone()
        except sqlite3.Error as exc:
            event("queue_read_error", part=part, detail=str(exc))
            time.sleep(0.15)
            continue
        if row is None:
            time.sleep(0.03)
            continue
        key = row["id"]
        try:
            qs = urllib.parse.urlencode({"id": key})
            with admission.slot(len(row["image"]), key):
                started = time.monotonic()
                response = json.loads(request(f"https://{archive_host}:8444/v1/image?{qs}", row["image"], "PUT",
                                              tls, token, timeout=12, source=source))
                if not isinstance(response, dict) or response.get("id") != key or response.get("complete") is not True:
                    raise ValueError("archive did not confirm the image payload")
            at = time.time()
            with db(path) as conn:
                conn.execute("UPDATE records SET image_ack=? WHERE id=?", (at, key))
            event("ack", id=key, part=part, request_ms=(time.monotonic() - started) * 1000,
                  queue_ms=(at - row["created"]) * 1000)
        except (OSError, urllib.error.URLError, http.client.HTTPException, sqlite3.Error, ValueError) as exc:
            try:
                with db(path) as conn:
                    conn.execute("UPDATE records SET attempts=attempts+1 WHERE id=?", (key,))
            except sqlite3.Error as counter_error:
                event("queue_retry_count_error", id=key, part=part, detail=str(counter_error))
            event("retry", id=key, part=part, detail=str(exc))
            time.sleep(0.15)


def edge_handler(args):
    def handle(req, route, _query):
        if route == "/ready" and req.command == "GET":
            req.send({"ready": True})
            return
        if route == "/health" and req.command == "GET":
            req.send({"ready": True, **stats(args.db)})
            return
        if route == "/v1/outbox" and req.command == "GET":
            req.send(outbox_metrics(args.db, args.reserve_bytes, args.logical_budget_bytes))
            return
        if route != "/camera/frame" or req.command != "POST":
            raise HttpError(404, "unknown camera endpoint")
        payload = json.loads(req.body(1_500_000))
        metadata = payload["metadata"]
        if metadata["site"] != args.site:
            raise HttpError(400, "frame site does not match edge node")
        blob = base64.b64decode(payload["image"], validate=True) if payload.get("image") else None
        if blob is not None and len(blob) > MAX_IMAGE:
            raise HttpError(413, "camera image exceeds archive limit")
        if payload.get("dataset") in ("KolektorSDD", "KolektorSDD-OOF"):
            from industrial_workload import decision_catalog
            items = decision_catalog(payload["dataset"] == "KolektorSDD-OOF")
            item = items.get(payload.get("source_id"))
            if (not item or blob is None or len(blob) != item["bytes"] or digest(blob) != item["sha256"]
                    or image_mime(blob) != "image/jpeg"):
                raise HttpError(422, "original camera JPEG and industrial source reference do not match")
            # Formal trials replay a frozen decision; the operations service runs live inference.
            metadata["verdict"] = item["verdict"]
            metadata["source"] = {"dataset": "KolektorSDD", "id": item["id"], "sha256": item["sha256"],
                                  "mask_sha256": item["mask_sha256"]}
            if metadata["sha256"] != (item["sha256"] if item["verdict"] == "NG" else None):
                raise HttpError(422, "retention must follow the selected decision source")
        else:
            contrast = payload["contrast"]
            if type(contrast) is not int or not 0 <= contrast <= 255 or "source" in metadata:
                raise ValueError("invalid synthetic camera input")
            if (digest(blob) if blob is not None else None) != metadata["sha256"]:
                raise HttpError(422, "camera image hash mismatch")
            metadata["verdict"] = "NG" if contrast >= 160 else "OK"
        if metadata["verdict"] == "OK":
            blob = None
            metadata["sha256"] = None
        try:
            key, created = enqueue_frame(args.db, metadata, blob, args.reserve_bytes, args.logical_budget_bytes)
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_FULL:
                raise
            event("outbox_backpressure", id=record_id(metadata), reason="sqlite_full")
            raise HttpError(507, "edge outbox storage is full") from exc
        event("enqueued", id=key, image=bool(blob), created=created)
        req.send({"id": key, "queued": True})
    return handle


def edge(args):
    init_db(args.db, edge=True)
    tls = ssl.create_default_context(cafile=str(args.cert))
    token = args.token.read_text().strip()
    admission = ImageAdmission(args)
    scheduler = MetadataScheduler(args.db, Path("/run/mvq-network/policy.json") if args.site == "B" else None)

    threading.Thread(target=admission.run, daemon=True).start()
    threading.Thread(target=metadata_worker, args=(args.db, args.metadata_archive or args.archive, args.metadata_source,
                     token, tls, scheduler), daemon=True).start()
    for lane in range(args.lanes):
        threading.Thread(target=image_worker, args=(args.db, args.image_archive or args.archive, args.image_source,
                         token, tls, lane, args.lanes, admission), daemon=True).start()
    event("edge_ready", site=args.site, db=str(args.db))
    listener(args.bind, 8090, edge_handler(args)).serve_forever()


def defect_image(seed):
    """Draw a deterministic synthetic camera image as a 24-bit BMP."""
    width, height = 480, 340
    rng = random.Random(seed)
    cx, cy = rng.randint(188, 289), rng.randint(130, 200)
    rows = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            if x < 52 or x > 428 or y < 40 or y > 300:
                grid = x % 32 == 0 or y % 32 == 0
                rgb = (28, 48, 57) if grid else (15, 26, 34)
            else:
                shade = 136 + ((x * 13 + y * 3 + (x ^ y) + seed) % 25)
                rgb = (shade, shade - 6, shade - 14)
                if abs((x - cx) * 2 + y - cy) < 4 and abs(y - cy) < 19:
                    rgb = (38, 36, 34)
                if 25**2 <= (x - cx)**2 + (y - cy)**2 <= 27**2:
                    rgb = (255, 129, 51)
            row.extend(rgb[::-1])
        rows.append(row)
    pixels = b"".join(rows)
    return (struct.pack("<2sIHHI", b"BM", len(pixels) + 54, 0, 0, 54)
            + struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 24, 0, len(pixels), 2835, 2835, 0, 0)
            + pixels)


def camera(args):
    images = [defect_image(seed) for seed in range(42, 46)] if args.image_every else []
    epoch = time.monotonic()
    for seq in range(1, args.count + 1):
        time.sleep(max(0, epoch + (seq - 1) * args.interval - time.monotonic()))
        sample = images[(seq - 1) % len(images)] if images and seq % args.image_every == 0 else None
        metadata = {"site": args.site, "camera": f"CAM{1 + (seq - 1) % 4:02}", "batch": args.batch,
                    "seq": seq, "sha256": digest(sample) if sample else None}
        # The generator supplies a synthetic contrast measurement. The edge applies the rule.
        payload = {"metadata": metadata, "contrast": 180 + seq % 30 if sample else 45 + seq % 40,
                   "image": base64.b64encode(sample).decode() if sample else None}
        response = request(f"http://{args.edge}:8090/camera/frame", json_bytes(payload), "POST", timeout=5)
        event("camera_sent", **json.loads(response))


def backup(source, destination):
    if destination.exists():
        raise ValueError(f"destination already exists: {destination}")
    temporary = destination.with_suffix(".partial")
    if temporary.exists():
        raise ValueError(f"backup temp file already exists: {temporary}")
    try:
        with contextlib.closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as live:
            with contextlib.closing(sqlite3.connect(temporary)) as target:
                live.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("SQLite integrity check failed")
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        fd = os.open(destination.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    server = modes.add_parser("archive")
    server.add_argument("--bind", default="10.10.50.10")
    server.add_argument("--metadata-bind", help="additional archive address for metadata upload and QA")
    server.add_argument("--image-bind", help="additional archive address for image uploads")
    server.add_argument("--db", type=Path, required=True)
    server.add_argument("--cert", type=Path, required=True)
    server.add_argument("--key", type=Path, required=True)
    server.add_argument("--token", type=Path, required=True)
    branch = modes.add_parser("edge")
    branch.add_argument("--site", required=True)
    branch.add_argument("--bind", required=True)
    branch.add_argument("--db", type=Path, required=True)
    branch.add_argument("--cert", type=Path, required=True)
    branch.add_argument("--token", type=Path, required=True)
    branch.add_argument("--archive", default="10.10.50.10")
    branch.add_argument("--metadata-archive")
    branch.add_argument("--image-archive")
    branch.add_argument("--metadata-source")
    branch.add_argument("--image-source")
    branch.add_argument("--lanes", type=int, default=6)
    branch.add_argument("--image-policy", choices=("fixed", "adaptive", "constant"), default="fixed")
    branch.add_argument("--router-namespace", help="namespace for the archive FIB lookup (site B default: mvq-br)")
    add_outbox_limits(branch)
    producer = modes.add_parser("camera")
    producer.add_argument("--site", required=True)
    producer.add_argument("--batch", required=True)
    producer.add_argument("--edge", required=True)
    producer.add_argument("--count", type=int, required=True)
    producer.add_argument("--interval", type=float, default=0.25)
    producer.add_argument("--image-every", type=int, default=4)
    stat = modes.add_parser("stats")
    stat.add_argument("db", type=Path)
    stat.add_argument("--batch")
    stat.add_argument("--verify", action="store_true")
    copy = modes.add_parser("backup")
    copy.add_argument("source", type=Path)
    copy.add_argument("destination", type=Path)
    outbox = modes.add_parser("outbox", help="inspect edge queue and SQLite filesystem usage")
    outbox.add_argument("--db", type=Path, required=True)
    add_outbox_limits(outbox)
    prune = modes.add_parser("prune-confirmed", help="manually release confirmed image payloads from the edge outbox")
    prune.add_argument("--db", type=Path, required=True)
    prune.add_argument("--limit", type=int, default=100, help="maximum number of payloads to clear (1–1000)")
    for action in ("fault-arm", "fault-ledger", "fault-clear"):
        fault = modes.add_parser(action, help="local archive response fault controls")
        fault.add_argument("--db", type=Path, required=True)
        fault.add_argument("--id", type=fault_id, required=action != "fault-ledger")
        if action != "fault-ledger":
            fault.add_argument("--part", choices=FAULT_PARTS, required=True)
    args = cli.parse_args()
    if args.mode == "edge" and args.lanes < 1:
        cli.error("--lanes must be positive")
    if args.mode in ("edge", "outbox") and (args.reserve_bytes < 0 or args.logical_budget_bytes < 1):
        cli.error("--reserve-bytes must be nonnegative and --logical-budget-bytes must be positive")
    if args.mode == "stats":
        print(json_bytes(stats(args.db, args.batch, args.verify)).decode())
    elif args.mode == "backup":
        backup(args.source, args.destination)
    elif args.mode in ("outbox", "prune-confirmed"):
        try:
            if not args.db.is_file():
                raise ValueError("edge database does not exist")
            value = (outbox_metrics(args.db, args.reserve_bytes, args.logical_budget_bytes) if args.mode == "outbox"
                     else prune_confirmed(args.db, args.limit))
            print(json_bytes(value).decode())
        except (ValueError, OSError, sqlite3.Error) as exc:
            cli.exit(1, f"{exc}\n")
    elif args.mode.startswith("fault-"):
        try:
            print(json_bytes(manage_faults(args)).decode())
        except (ValueError, sqlite3.Error) as exc:
            cli.exit(1, f"{exc}\n")
    else:
        {"archive": archive, "edge": edge, "camera": camera}[args.mode](args)


if __name__ == "__main__":
    main()
