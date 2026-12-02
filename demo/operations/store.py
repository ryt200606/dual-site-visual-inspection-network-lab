"""Transactional operations ledger shared by the two service roles."""
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid


class Problem(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def require(condition, message, status=400):
    if not condition:
        raise Problem(status, message)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def name(value, field="id"):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,180}", value),
            f"invalid {field}")
    return value


def text_field(value, field, limit=800):
    require(isinstance(value, str) and 0 < len(value.strip()) <= limit, f"invalid {field}")
    return value.strip()


def site(value):
    require(value in ("A", "B"), "unknown site")
    return value


def connect(path):
    con = sqlite3.connect(path, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA synchronous=FULL")
    return con


def initialize(path, role):
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(connect(path)) as c:
        # Attached HQ + fence commits use SQLite super-journals, which require rollback journal mode.
        c.execute("PRAGMA journal_mode=DELETE" if role == "hq" else "PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS identity(k TEXT PRIMARY KEY,v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS ledger(
          n INTEGER PRIMARY KEY, eid TEXT NOT NULL UNIQUE, origin TEXT NOT NULL,
          site TEXT NOT NULL,lot TEXT NOT NULL,kind TEXT NOT NULL,ref TEXT NOT NULL,
          at REAL NOT NULL,data TEXT NOT NULL,chain TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS by_lot ON ledger(site,lot,n);
        CREATE INDEX IF NOT EXISTS by_ref ON ledger(ref,kind);
        CREATE TABLE IF NOT EXISTS blobs(sha TEXT PRIMARY KEY,body BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS checkpoints(k TEXT PRIMARY KEY,v INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS streams(site TEXT PRIMARY KEY,n INTEGER NOT NULL,chain TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS backed(sha TEXT PRIMARY KEY);
        """)
        c.execute("INSERT OR IGNORE INTO identity VALUES('uuid',?)", (uuid.uuid4().hex,))
        c.execute("INSERT OR IGNORE INTO identity VALUES('role',?)", (role,))
        require(c.execute("SELECT v FROM identity WHERE k='role'").fetchone()[0] == role, "database role mismatch")


def head(c):
    r = c.execute("SELECT n,chain FROM ledger ORDER BY n DESC LIMIT 1").fetchone()
    return tuple(r) if r else (0, "0" * 64)


def bootstrap_fence(path, writer, db):
    initialize(db, "hq")
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(connect(path)) as f, contextlib.closing(connect(db)) as c:
        f.execute("PRAGMA journal_mode=DELETE")
        f.execute("""CREATE TABLE IF NOT EXISTS authority(singleton INTEGER PRIMARY KEY, writer TEXT NOT NULL,
                  epoch INTEGER NOT NULL, lineage TEXT NOT NULL,n INTEGER NOT NULL,chain TEXT NOT NULL,
                  backup_n INTEGER NOT NULL DEFAULT 0)""")
        lineage = c.execute("SELECT v FROM identity WHERE k='uuid'").fetchone()[0]
        h = head(c)
        f.execute("INSERT OR IGNORE INTO authority VALUES(1,?,1,?,?,?,0)", (writer, lineage, *h))
        auth = f.execute("SELECT * FROM authority").fetchone()
        require((auth["writer"], auth["lineage"]) == (writer, lineage), "existing authority differs", 409)
    enable_journal(db,path,writer)


def attach_fence(c, path):
    require(path and path.is_file(), "shared writer authority unavailable", 503)
    c.execute("ATTACH DATABASE ? AS fence", (str(path.resolve()),))
    c.execute("PRAGMA fence.synchronous=FULL")


def authority(c, writer):
    a = c.execute("SELECT * FROM fence.authority WHERE singleton=1").fetchone()
    lineage = c.execute("SELECT v FROM identity WHERE k='uuid'").fetchone()[0]
    require(a and a["lineage"] == lineage and a["writer"] == writer, "writer fenced", 503)
    require((a["n"], a["chain"]) == head(c), "writer history diverges", 503)
    return a


def journal_enabled(c):
    return bool(c.execute("SELECT 1 FROM fence.sqlite_master WHERE type='table' AND name='recovery_events'").fetchone())


def mirror_progress(c,start):
    # These rows and the authority head are included in the same super-journal transaction as the primary write.
    c.execute("""INSERT INTO fence.recovery_events
        SELECT n,eid,origin,site,lot,kind,ref,at,data,chain FROM main.ledger WHERE n>? ORDER BY n""",(start,))
    c.execute("INSERT OR REPLACE INTO fence.recovery_streams SELECT site,n,chain FROM main.streams")
    mirror_stream_digest(c)


def mirror_stream_digest(c):
    rows=[tuple(r) for r in c.execute("SELECT site,n,chain FROM main.streams ORDER BY site")]
    c.execute("INSERT OR REPLACE INTO fence.recovery_meta VALUES('streams_digest',?)",(digest(encoded(rows).encode()),))


def enable_journal(db,fence,writer):
    """Explicit migration of an existing authority while its current primary and payloads are available."""
    require(db.is_file(),"existing primary database required")
    initialize(db,"hq")
    verify_database(db)
    with contextlib.closing(connect(db)) as c:
        attach_fence(c,fence)
        c.execute("BEGIN IMMEDIATE")
        try:
            a=authority(c,writer)
            c.execute("""CREATE TABLE IF NOT EXISTS fence.recovery_events(n INTEGER PRIMARY KEY,eid TEXT NOT NULL,
                origin TEXT NOT NULL,site TEXT NOT NULL,lot TEXT NOT NULL,kind TEXT NOT NULL,ref TEXT NOT NULL,
                at REAL NOT NULL,data TEXT NOT NULL,chain TEXT NOT NULL)""")
            c.execute("CREATE TABLE IF NOT EXISTS fence.recovery_streams(site TEXT PRIMARY KEY,n INTEGER NOT NULL,chain TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS fence.recovery_meta(k TEXT PRIMARY KEY,v TEXT NOT NULL)")
            # An explicit migration can fill missing copies from the intact verified primary, but conflicting copies fail.
            mismatch=c.execute("""SELECT 1 FROM fence.recovery_events j LEFT JOIN main.ledger l ON l.n=j.n
                WHERE l.n IS NULL OR l.chain != j.chain OR l.eid!=j.eid OR l.data!=j.data OR
                l.origin!=j.origin OR l.site!=j.site OR l.lot!=j.lot OR l.kind!=j.kind OR l.ref!=j.ref OR l.at!=j.at
                LIMIT 1""").fetchone()
            require(not mismatch,"incremental journal conflicts with verified primary",409)
            c.execute("""INSERT INTO fence.recovery_events SELECT l.* FROM main.ledger l
                WHERE NOT EXISTS(SELECT 1 FROM fence.recovery_events j WHERE j.n=l.n) ORDER BY l.n""")
            c.execute("INSERT OR REPLACE INTO fence.recovery_streams SELECT site,n,chain FROM main.streams")
            mirror_stream_digest(c)
            c.commit()
            return {"journal_ready":True,"events":a["n"]}
        except BaseException:
            c.rollback()
            raise


@contextlib.contextmanager
def transaction(path, fence=None, writer=None):
    with contextlib.closing(connect(path)) as c:
        if writer:
            attach_fence(c, fence)
        c.execute("BEGIN IMMEDIATE")
        try:
            if writer:
                previous=authority(c, writer)
                mirror=journal_enabled(c)
                if mirror:
                    latest=c.execute("SELECT n,chain FROM fence.recovery_events ORDER BY n DESC LIMIT 1").fetchone()
                    require((tuple(latest) if latest else (0,"0"*64))==(previous["n"],previous["chain"]),
                            "incremental journal lags verified primary; migrate with writers quiesced",503)
            yield c
            if writer:
                if mirror: mirror_progress(c,previous["n"])
                c.execute("UPDATE fence.authority SET n=?,chain=? WHERE singleton=1", head(c))
            c.commit()
        except BaseException:
            c.rollback()
            raise


def promote(path, fence, expected, new_writer):
    require(new_writer != expected, "new writer must differ")
    require(not new_writer.startswith("fenced:"),"reserved writer identity")
    require(path.is_file(), "restored DB missing")
    verify_database(path)
    with contextlib.closing(connect(path)) as c:
        attach_fence(c, fence)
        c.execute("BEGIN IMMEDIATE")
        try:
            a = authority(c, expected)
            c.execute("UPDATE fence.authority SET writer=?,epoch=epoch+1", (new_writer,))
            c.commit()
            return {"writer": new_writer, "epoch": a["epoch"] + 1, "watermark": a["n"]}
        except BaseException:
            c.rollback()
            raise


def freeze_writer(path,expected):
    """Revoke the old writer with no access to its failed primary volume."""
    require(path.is_file(),"shared authority unavailable",503)
    with contextlib.closing(connect(path)) as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            a=c.execute("SELECT * FROM authority WHERE singleton=1").fetchone()
            require(a and a["writer"]==expected,"authority owner changed",409)
            require(not expected.startswith("fenced:"),"writer already fenced",409)
            epoch=a["epoch"]+1; placeholder=f"fenced:{epoch}"
            c.execute("UPDATE authority SET writer=?,epoch=? WHERE singleton=1",(placeholder,epoch))
            c.commit()
            return {"writer":placeholder,"epoch":epoch,"watermark":a["n"]}
        except BaseException:
            c.rollback()
            raise


def adopt_stream(db,fence,writer,s,edge_copy):
    """Establish a pre-chain upload cursor only after comparing both independent histories."""
    site(s)
    require(db.is_file() and edge_copy.is_file(),"both existing databases required")
    verify_database(edge_copy)
    initialize(db,"hq")
    with contextlib.closing(connect(edge_copy)) as src, transaction(db,fence,writer) as c:
        src.execute("BEGIN")
        origin="edge:"+s
        require(dict(src.execute("SELECT k,v FROM identity")).get("site")==s,"site snapshot identity differs",409)
        checkpoint=c.execute("SELECT v FROM checkpoints WHERE k=?",(origin,)).fetchone()
        after=checkpoint["v"] if checkpoint else 0
        require(after<=head(src)[0],"site history ends before headquarters cursor",409)
        confirmed=set()
        for row in src.execute("SELECT * FROM ledger WHERE n<=? ORDER BY n",(after,)):
            local=row_event(row)
            central=existing(c,local["origin"],local["kind"],local["ref"])
            require(central and local["site"]==s,"missing confirmed station event",409)
            if local["origin"]==origin:
                require(central==local,"confirmed original station event differs",409)
                confirmed.add(local["id"])
            else:
                require(local["origin"]=="hq" and local["kind"]=="command" and
                        central["detail"]==local["detail"] and central["lot"]==local["lot"],
                        "local command differs from headquarters",409)
        observed={r["eid"] for r in c.execute("SELECT eid FROM ledger WHERE origin=?",(origin,))}
        require(confirmed==observed,"headquarters and station confirmed event sets differ",409)
        boundary=src.execute("SELECT chain FROM ledger WHERE n=?",(after,)).fetchone()
        anchor=boundary[0] if boundary else "0"*64
        previously=c.execute("SELECT n,chain FROM streams WHERE site=?",(s,)).fetchone()
        require(not previously or tuple(previously)==(after,anchor),"existing station boundary differs",409)
        c.execute("INSERT OR IGNORE INTO streams VALUES(?,?,?)",(s,after,anchor))
        return {"site":s,"checkpoint":after,"confirmed_events":len(confirmed),"chain":anchor,
                "already_adopted":previously is not None}


def event_id(origin, kind, ref):
    return digest(encoded([origin, kind, ref]).encode())


def row_event(row):
    return {"id": row["eid"], "origin": row["origin"], "site": row["site"], "lot": row["lot"],
            "kind": row["kind"], "ref": row["ref"], "at": row["at"], "detail": json.loads(row["data"])}


def append(c, origin, s, lot, kind, ref, data, at=None):
    eid = event_id(origin, kind, ref)
    existing = c.execute("SELECT * FROM ledger WHERE eid=?", (eid,)).fetchone()
    if existing:
        require(existing["site"] == s and existing["lot"] == lot and existing["data"] == encoded(data),
                "idempotency key reused with different data", 409)
        return row_event(existing)
    event = {"id": eid,"origin": origin,"site": s,"lot": lot,"kind": kind,"ref": ref,
             "at": time.time() if at is None else at,"detail": data}
    n, previous = head(c)
    chain = digest(bytes.fromhex(previous) + encoded(event).encode())
    c.execute("INSERT INTO ledger VALUES(?,?,?,?,?,?,?,?,?,?)",
              (n+1, eid, origin, s, lot, kind, ref, event["at"], encoded(data), chain))
    return event


def existing(c, origin, kind, ref):
    row = c.execute("SELECT * FROM ledger WHERE eid=?", (event_id(origin, kind, ref),)).fetchone()
    return row_event(row) if row else None


def events(c, s=None, lot=None):
    clauses, values = [], []
    if s:
        clauses.append("site=?")
        values.append(s)
    if lot:
        clauses.append("lot=?")
        values.append(lot)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return [row_event(r) for r in c.execute("SELECT * FROM ledger" + where + " ORDER BY n", values)]


def state(items, role=None, s=None):
    result = {"role": role,"site": s,"lots": [],"inspections": [], "reviews": [],"commands": [],
              "receipts": [],"shipments": [],"returns": [],"events": items}
    lots = {}
    categories = {"inspection":"inspections", "review":"reviews", "command":"commands", "receipt":"receipts",
                  "shipped":"shipments", "shipment_blocked":"shipments", "return":"returns"}
    for e in items:
        s, lot, kind, d = e["site"], e["lot"], e["kind"], e["detail"]
        loc = lots.setdefault((s,lot), {"site":s,"lot":lot,"status":"open","version":0,
                                        "hazard": None,"sample_command": None,"sample_ok":False})
        if kind in categories:
            result[categories[kind]].append(dict(d, at=e["at"],site=s,lot=lot))
        if kind=="inspection" and d.get("supplier_lot"):
            loc["supplier_lot"] = d["supplier_lot"]
        if kind in ("inspection","review") and d.get("verdict", d.get("predicted_verdict")) == "NG":
            loc.update(status="held",hazard=e["id"],sample_ok=False)
        if kind == "command":
            loc["version"] = max(loc["version"],d["version"])
        if kind == "receipt" and d["status"] in ("applied","awaiting_sample","sample_ok","sample_ng"):
            if d["action"] in ("hold","maintain"):
                loc.update(status="held",hazard=e["id"],sample_ok=False)
            elif d["action"] == "release":
                loc.update(status="open",sample_ok=False,sample_command=None)
            elif d["status"] == "awaiting_sample":
                loc.update(status="held",sample_command=d["command_id"],sample_ok=False)
            elif d["status"] in ("sample_ok","sample_ng") and d["command_id"] == loc["sample_command"]:
                loc["sample_ok"] = d["status"] == "sample_ok" and d["hazard"] == loc["hazard"]
    result["lots"] = list(lots.values())
    return result


def verify_database(path):
    with contextlib.closing(connect(path)) as c:
        c.execute("BEGIN")
        require(c.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "SQLite integrity failed", 409)
        n, previous = 0, "0"*64
        for r in c.execute("SELECT * FROM ledger ORDER BY n"):
            n += 1
            previous = digest(bytes.fromhex(previous) + encoded(row_event(r)).encode())
            require(n == r["n"] and previous == r["chain"], "ledger integrity failed", 409)
        bad = any(digest(row["body"]) != row["sha"] for row in c.execute("SELECT * FROM blobs"))
        require(not bad, "image integrity failed", 409)
        missing = c.execute("""SELECT COUNT(*) FROM ledger l LEFT JOIN blobs b ON b.sha=json_extract(l.data,'$.sha')
               WHERE l.kind='blob_saved' AND b.body IS NULL""").fetchone()[0]
        require(not missing, "a confirmed archive image is missing", 409)
        return {"events": n,"chain":previous,"images":c.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]}


def snapshot(source, dest, fence, writer):
    require(source.is_file() and not dest.exists(), "source missing or destination exists", 409)
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_name(dest.name + "." + uuid.uuid4().hex + ".partial")
    try:
        with contextlib.closing(connect(source)) as c, contextlib.closing(connect(temporary)) as out:
            c.backup(out)
        result = verify_database(temporary)
        with temporary.open("r+b") as f:
            os.fsync(f.fileno())
        # Hard linking the complete snapshot publishes it atomically without replacing another backup.
        os.link(temporary, dest)
        if os.name == "posix":
            fd = os.open(dest.parent, os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
        with transaction(source, fence, writer) as live:
            n = result["events"]
            matched = live.execute("SELECT chain FROM ledger WHERE n=?", (n,)).fetchone()
            require((matched[0] if matched else "0"*64) == result["chain"], "backup outside writer lineage", 409)
            live.execute("UPDATE fence.authority SET backup_n=MAX(backup_n,?)", (n,))
        return result
    finally:
        temporary.unlink(missing_ok=True)
