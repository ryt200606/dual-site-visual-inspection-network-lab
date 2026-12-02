"""Recover a stale HQ snapshot from the independent witness journal and verified original images."""
import contextlib
import os
import sqlite3
import uuid
from urllib.parse import urlencode

from store import (Problem, append, attach_fence, authority, connect, digest, encoded, head,
                   require, row_event, verify_database)


def reconcile(snapshot, dest, fence, expected_writer, image_sources=(), fetch=None):
    require(snapshot.is_file() and not dest.exists(),"missing source or output already exists",409)
    require(fence.is_file(),"shared authority unavailable",503)
    require(all(path.is_file() for path in image_sources),"image source missing",404)
    initial=verify_database(snapshot)
    dest.parent.mkdir(parents=True,exist_ok=True)
    temporary=dest.with_name(dest.name+"."+uuid.uuid4().hex+".partial")
    recovered=[]
    try:
        with contextlib.closing(sqlite3.connect(snapshot.resolve().as_uri()+"?mode=ro",uri=True)) as first:
            with contextlib.closing(connect(temporary)) as second: first.backup(second)
        with contextlib.closing(connect(temporary)) as c, contextlib.closing(connect(fence)) as w:
            w.execute("BEGIN")
            cap=w.execute("SELECT * FROM authority WHERE singleton=1").fetchone()
            require(cap and cap["writer"]==expected_writer,"authority owner changed",409)
            lineage=c.execute("SELECT v FROM identity WHERE k='uuid'").fetchone()[0]
            require(lineage==cap["lineage"],"snapshot lineage differs",409)
            require(w.execute("SELECT 1 FROM sqlite_master WHERE name='recovery_events' AND type='table'").fetchone(),
                    "legacy authority has no recovery journal; recover the current primary first",409)
            n,old_hash=head(c)
            require(n<=cap["n"],"snapshot later than witness",409)
            if n:
                anchor=w.execute("SELECT chain FROM recovery_events WHERE n=?",(n,)).fetchone()
                require(anchor and anchor[0]==old_hash,"snapshot does not anchor to verified journal",409)
            c.execute("BEGIN")
            for row in w.execute("SELECT * FROM recovery_events WHERE n>? AND n<=? ORDER BY n",(n,cap["n"])):
                require(row["n"]==n+1,"incremental journal missing a committed event",409)
                e=row_event(row)
                added=append(c,e["origin"],e["site"],e["lot"],e["kind"],e["ref"],e["detail"],e["at"])
                require(added["id"]==e["id"] and head(c)==(row["n"],row["chain"]),
                        "incremental event failed chain verification",409)
                n+=1
            require(head(c)==(cap["n"],cap["chain"]),"incomplete incremental journal at authority head",409)
            # Site cursors point into independently checkable original edge hash chains.
            c.execute("CREATE TABLE IF NOT EXISTS streams(site TEXT PRIMARY KEY,n INTEGER NOT NULL,chain TEXT NOT NULL)")
            c.execute("DELETE FROM streams")
            c.execute("DELETE FROM checkpoints WHERE k IN ('edge:A','edge:B')")
            streams=[tuple(r) for r in w.execute("SELECT site,n,chain FROM recovery_streams ORDER BY site")]
            expected=w.execute("SELECT v FROM recovery_meta WHERE k='streams_digest'").fetchone()
            require(expected and expected[0]==digest(encoded(streams).encode()),"replication checkpoint digest differs",409)
            for r in streams:
                c.execute("INSERT INTO streams VALUES(?,?,?)",tuple(r))
                c.execute("INSERT INTO checkpoints VALUES(?,?)",("edge:"+r[0],r[1]))
            c.commit()
            # Release the witness read view while contacting distant edge devices.
            w.commit()
            missing=c.execute("""SELECT DISTINCT l.site,l.ref,json_extract(l.data,'$.sha') AS sha
                FROM ledger l LEFT JOIN blobs b ON b.sha=json_extract(l.data,'$.sha')
                WHERE l.kind='blob_saved' AND b.sha IS NULL ORDER BY l.n""").fetchall()
            for row in missing:
                sha=row["sha"]
                if c.execute("SELECT 1 FROM blobs WHERE sha=?",(sha,)).fetchone(): continue
                body=None; origin=None
                for path in image_sources:
                    with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as archive:
                        candidate=archive.execute("SELECT body FROM blobs WHERE sha=?",(sha,)).fetchone()
                    if candidate and digest(candidate[0])==sha:
                        body,origin=candidate[0],"retained database"
                        break
                if body is None and fetch and row["site"] in fetch:
                    remote=fetch[row["site"]]
                    try: candidate=remote.call("/v3/image?"+urlencode({"id":row["ref"]}))
                    except (Problem,OSError) as exc:
                        raise Problem(409,"site image unavailable for "+row["ref"]) from exc
                    require(isinstance(candidate,bytes) and digest(candidate)==sha,
                            "returned site image differs from archived SHA-256",409)
                    body,origin=candidate,"authenticated site HTTPS"
                require(body is not None,"no verified original for confirmed image "+row["ref"],409)
                c.execute("INSERT INTO blobs VALUES(?,?)",(sha,body))
                recovered.append({"record_id":row["ref"],"site":row["site"],"sha":sha,"source":origin})
        report=verify_database(temporary)
        with contextlib.closing(connect(temporary)) as c:
            attach_fence(c,fence)
            c.execute("BEGIN")
            final=authority(c,expected_writer)
            require(final["epoch"]==cap["epoch"],"authority epoch changed during recovery",409)
        with temporary.open("r+b") as f: os.fsync(f.fileno())
        os.link(temporary,dest)
        if os.name=="posix":
            fd=os.open(dest.parent,os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
        return {"base":initial,"reconciled":report,"incremental_events":report["events"]-initial["events"],
                "retrieved_images":recovered,"matched_epoch":cap["epoch"],"eligible_for_promotion":True}
    finally:
        temporary.unlink(missing_ok=True)
