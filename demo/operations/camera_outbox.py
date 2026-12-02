"""Camera-side durable intake and retry for the edge inspection endpoint."""
import argparse
import contextlib
import http.client
import json
from pathlib import Path
import sqlite3
import time

from service import Remote
from store import Problem, digest, encoded, name, require


def prepare(path):
    path.parent.mkdir(parents=True,exist_ok=True)
    c=sqlite3.connect(path)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA synchronous=FULL")
    c.execute("""CREATE TABLE IF NOT EXISTS captures(id TEXT PRIMARY KEY,hash TEXT NOT NULL,
                 payload TEXT,state TEXT NOT NULL,attempts INTEGER NOT NULL,due REAL NOT NULL,last TEXT)""")
    return c


def spool(path,payload):
    key=name(payload["id"]); data=encoded(payload); sha=digest(data.encode())
    with contextlib.closing(prepare(path)) as c, c:
        c.execute("INSERT OR IGNORE INTO captures VALUES(?,?,?,'pending',0,0,NULL)",(key,sha,data))
        row=c.execute("SELECT * FROM captures WHERE id=?",(key,)).fetchone()
        require(row["hash"]==sha,"camera key has different JPEG or metadata",409)
        return {"id":key,"state":row["state"],"hash":sha}


def drain(path,remote,retry_s=1,limit=16):
    results=[]
    require(0.1<=retry_s<=60 and 1<=limit<=100,"invalid camera retry settings")
    with contextlib.closing(prepare(path)) as c:
        rows=c.execute("SELECT * FROM captures WHERE state='pending' AND due<=? ORDER BY rowid LIMIT ?",
                       (time.time(),limit)).fetchall()
        for row in rows:
            status=200; note=None; disposition="sent"
            try:
                result=remote.call("/v3/inspection",json.loads(row["payload"]))
                require(result["id"]==row["id"],"edge acknowledged another record",503)
            except (Problem,OSError,http.client.HTTPException) as exc:
                status=getattr(exc,"status",503); note=str(exc)
                disposition="pending" if status in (408,425,429,500,502,503,504,507) else "rejected"
            wait=min(60,retry_s*2**min(6,row["attempts"]))
            with c:
                c.execute("""UPDATE captures SET state=?,attempts=attempts+1,due=?,last=?,
                             payload=CASE WHEN ?='sent' THEN NULL ELSE payload END
                             WHERE id=? AND state='pending'""",
                          (disposition,time.time()+wait,note,disposition,row["id"]))
            results.append({"id":row["id"],"state":disposition,"http":status,"detail":note})
    return results


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode",choices=("enqueue","deliver")); p.add_argument("--db",type=Path,required=True)
    p.add_argument("--payload",type=Path); p.add_argument("--edge-url"); p.add_argument("--site",choices=("A","B"))
    p.add_argument("--keys",type=Path); p.add_argument("--ca",type=Path); p.add_argument("--retry-s",type=float,default=1)
    args=p.parse_args()
    if args.mode=="enqueue":
        if not args.payload: p.error("enqueue requires --payload")
        value=spool(args.db,json.loads(args.payload.read_text(encoding="utf-8-sig")))
    else:
        if not(args.keys and args.site and args.edge_url): p.error("deliver requires --keys, --site and --edge-url")
        token=json.loads(args.keys.read_text(encoding="utf-8"))["tokens"]["operator:"+args.site]
        value=drain(args.db,Remote(args.edge_url,token,args.ca),args.retry_s)
    print(encoded(value))
