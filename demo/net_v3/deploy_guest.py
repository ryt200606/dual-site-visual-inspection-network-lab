"""Publish a verified operations release on the project app guest with its writers stopped."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

FILES=("service.py","store.py","actions.py","reconcile.py","camera_outbox.py","verify.json")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def files_hash(root):
    return hashlib.sha256("\n".join(f"{name}={sha(root/name)}" for name in FILES if (root/name).is_file()).encode()).hexdigest()


def ro(path):
    return closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=10))


def verified_head(db,fence):
    if db.exists()!=fence.exists():
        raise RuntimeError("one member of the existing database/authority pair is missing")
    if not db.exists():
        return None
    with ro(db) as c, ro(fence) as f:
        for conn in (c,f):
            if conn.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
                raise RuntimeError("pre-upgrade SQLite quick_check failed")
        writer,epoch,lineage,n,chain=f.execute("SELECT writer,epoch,lineage,n,chain FROM authority WHERE singleton=1").fetchone()
        uid=c.execute("SELECT v FROM identity WHERE k='uuid'").fetchone()[0]
        head=c.execute("SELECT n,chain FROM ledger ORDER BY n DESC LIMIT 1").fetchone() or (0,"0"*64)
        if writer!="primary" or lineage!=uid or tuple(head)!=(n,chain):
            raise RuntimeError("the proposed primary is not the complete current authority")
        journals=f.execute("SELECT 1 FROM sqlite_master WHERE name='recovery_events'").fetchone() is not None
        checkpoints=dict(c.execute("SELECT k,v FROM checkpoints").fetchall()) if c.execute("SELECT 1 FROM sqlite_master WHERE name='checkpoints'").fetchone() else {}
        streams=dict(c.execute("SELECT site,n FROM streams").fetchall()) if c.execute("SELECT 1 FROM sqlite_master WHERE name='streams'").fetchone() else {}
        unadopted=[k for k,v in checkpoints.items() if k.startswith("edge:") and v and streams.get(k.split(":")[1])!=v]
        if unadopted:
            raise RuntimeError("verified adopt-stream migration required for "+",".join(unadopted))
        return {"epoch":epoch,"ledger_height":n,"chain":chain,"lineage":lineage,"journal_present":journals,"station_cursors":streams}


def copy_database(src,dst):
    deadline=time.monotonic()+90
    def bounded(_status,_remaining,_total):
        if time.monotonic()>=deadline: raise TimeoutError("SQLite pre-upgrade snapshot exceeded 90 seconds")
    with ro(src) as reader, closing(sqlite3.connect(dst)) as writer:
        reader.backup(writer,pages=256,progress=bounded,sleep=.1)
        if writer.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
            raise RuntimeError("pre-upgrade snapshot verification failed")


def release_copy(stage,release):
    if release.exists():
        if files_hash(release)!=release.name: raise RuntimeError("existing release checksum mismatch")
        return
    release.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=release.parent) as tmp:
        src=Path(tmp)/"payload"
        src.mkdir(mode=0o700)
        for name in FILES:
            shutil.copyfile(stage/name,src/name)
            os.chmod(src/name,0o600)
        if files_hash(src)!=release.name: raise RuntimeError("uploaded release checksum mismatch")
        subprocess.run([sys.executable,"-B",str(src/"service.py"),"--help"],check=True,capture_output=True,timeout=12)
        os.replace(src,release)


def deploy(stage,app_root,db,fence):
    os.umask(0o077)
    if not all((stage/n).is_file() for n in FILES): raise RuntimeError("staged release incomplete")
    name=files_hash(stage)
    release=app_root/"ops-releases"/name
    release_copy(stage,release)
    active=app_root/"operations"
    old=files_hash(active) if active.is_dir() else "empty"
    before=verified_head(db,fence)
    backup=None
    if before and (old!=name or not before["journal_present"]):
        backup=fence.parent/"deploy-backups"/f"{old[:12]}-e{before['epoch']}-n{before['ledger_height']}-{before['chain'][:12]}"
        backup.parent.mkdir(parents=True,exist_ok=True)
        if not backup.exists():
            with tempfile.TemporaryDirectory(dir=backup.parent) as tmp:
                snap=Path(tmp)/"verified"
                snap.mkdir()
                for source in sorted(active.glob("*.py")): shutil.copy2(source,snap/source.name)
                copy_database(db,snap/"hq.sqlite")
                copy_database(fence,snap/"authority.sqlite")
                if verified_head(snap/"hq.sqlite",snap/"authority.sqlite")!=before:
                    raise RuntimeError("paired pre-upgrade snapshot differs from live primary")
                (snap/"prior.json").write_text(json.dumps(before,indent=2))
                os.replace(snap,backup)
        else:
            prior=json.loads((backup/"prior.json").read_text())
            if any(prior.get(k)!=before.get(k) for k in ("epoch","lineage","ledger_height","chain","station_cursors")):
                raise RuntimeError("existing pre-upgrade backup does not match current primary")
    cli=[sys.executable,"-B",str(release/"service.py")]
    args=["--db",str(db),"--fence",str(fence),"--writer","primary"]
    subprocess.run([*cli,"fence-init",*args],check=True,timeout=60,capture_output=True)
    subprocess.run([*cli,"enable-recovery",*args],check=True,timeout=60,capture_output=True)
    after=verified_head(db,fence)
    if not after or not after["journal_present"] or before and (before["chain"],before["ledger_height"])!=(after["chain"],after["ledger_height"]):
        raise RuntimeError("post-upgrade committed ledger head differs")
    if not active.is_symlink() or active.resolve()!=release.resolve():
        swap_dir=Path(tempfile.mkdtemp(dir=app_root,prefix=".ops-switch-"))
        saved=None
        try:
            candidate=swap_dir/"current"
            candidate.symlink_to(release)
            if active.exists() and not active.is_symlink():
                saved=swap_dir/"legacy"
                os.replace(active,saved)
            try:
                os.replace(candidate,active)
            except BaseException:
                if saved: os.replace(saved,active)
                raise
            if saved:
                retained=app_root/"ops-releases"/("legacy-"+old)
                if retained.exists(): retained=retained.with_name(retained.name+"-"+swap_dir.name)
                os.replace(saved,retained)
        finally:
            if not any(swap_dir.iterdir()): swap_dir.rmdir()
    return {"release":name,"prior_source":old,"pre_upgrade_copy":str(backup) if backup else None,
            "before":before,"after":after,"complete_primary_checked":True}


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--stage",type=Path,required=True)
    args=parser.parse_args()
    result=deploy(args.stage,Path("/opt/mvq"),Path("/srv/mvq/archive/ops-v3/hq.sqlite"),
                  Path("/srv/mvq/backup/ops-v3/authority.sqlite"))
    print(json.dumps(result))
