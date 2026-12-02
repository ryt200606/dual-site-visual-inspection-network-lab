"""Recover acknowledged data and an outstanding site receipt after loss of the original primary."""
import argparse
import base64
import contextlib
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from urllib.parse import urlencode

from service import Remote, sync_control, sync_once
from store import verify_database
from verify_operations import DEMO, Instance, certificate, cli


def test(out, archive_root=None, witness_root=None, image_a=None, image_b=None):
    checks=[]
    with contextlib.ExitStack() as stack:
        tmp=Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ops-journal-")))
        primary=Path(stack.enter_context(tempfile.TemporaryDirectory(dir=archive_root,prefix="ops-journal-")))
        vault=Path(stack.enter_context(tempfile.TemporaryDirectory(dir=witness_root,prefix="ops-witness-")))
        db=primary/"live.sqlite"; fence=vault/"fence.sqlite"; edge_db=tmp/"branch.sqlite"
        keys=tmp/"keys.json"; cert,key=certificate(tmp)
        cli("init-keys","--keys",keys); tokens=json.loads(keys.read_text())["tokens"]
        qa_keys=tmp/"query-only.json"; cli("export-keys","--keys",keys,"--out",qa_keys,"--identity","qa")
        cli("fence-init","--db",db,"--fence",fence,"--writer","p")
        common=("--keys",keys,"--cert",cert,"--key",key)
        hqargs=("--role","hq","--fence",fence,*common)
        hq=Instance(stack,tmp,0,*hqargs,"--writer","p","--db",db)
        edge=Instance(stack,tmp,0,"--role","edge","--site","B","--db",edge_db,"--predictor-fixture",*common)
        operator=Remote(edge.url,tokens["operator:B"],cert); hq_operator=Remote(hq.url,tokens["hq"],cert)
        upstream=Remote(hq.url,tokens["edge:B"],cert)
        first=(image_a or DEMO/"data/kolektorsdd/kos01/Part0.jpg").read_bytes()
        second=(image_b or DEMO/"data/kolektorsdd/kos01/Part1.jpg").read_bytes()
        assert first!=second
        def collect(seq,raw):
            key=f"B/CAM01/RECOVERY/{seq}"
            operator.call("/v3/inspection",{"id":key,"lot":"R-LOT","supplier_lot":"R-SUP",
                          "image_b64":base64.b64encode(raw).decode()})
            return key
        collect(1,first)
        operator.call("/v3/shipments",{"id":"SHIP-R","lot":"R-LOT","destination":"receiving-dock"})
        sync_once(edge_db,"B",upstream,upstream)
        old=vault/"old.sqlite"
        old_info=json.loads(cli("backup","--db",db,"--fence",fence,"--writer","p","--out",old).stdout)
        new_key=collect(2,second)
        sync_once(edge_db,"B",upstream,upstream)
        known=hq_operator.call("/v3/image?"+urlencode({"id":new_key}))
        assert hashlib.sha256(known).digest()==hashlib.sha256(second).digest()
        hq_operator.call("/v3/returns",{"id":"RET-HQ-ONLY","shipment_id":"SHIP-R","note":"central decision"})
        hq_operator.call("/v3/commands",{"id":"C-R","site":"B","lot":"R-LOT","action":"hold","note":"recall"})
        class DisconnectBeforeReceipt:
            def call(self,route,data=None):
                if route=="/v3/events": raise ConnectionError("disconnected before forwarding durable local receipt")
                return upstream.call(route,data)
        try: sync_control(edge_db,"B",DisconnectBeforeReceipt())
        except ConnectionError: pass
        assert not hq_operator.call("/v3/state")["receipts"]
        before_edge=operator.call("/v3/state")
        assert len(before_edge["receipts"])==1 and before_edge["lots"][0]["status"]=="held"
        expected=verify_database(db)
        common_repair=("--snapshot",old,"--expected","p")
        def rejection(label,witness,dest,needle,*sources):
            failed=cli("reconcile",*common_repair,"--fence",witness,"--out",dest,*sources,check=False)
            assert failed.returncode and needle in failed.stderr and not dest.exists(),(label,failed.stderr)
            checks.append({"case":label,"refused":True,"response":failed.stderr.strip()})
        rejection("no surviving acknowledged JPEG",fence,vault/"no-picture.sqlite","no verified original")
        badjournal=vault/"incomplete-witness.sqlite"; shutil.copyfile(fence,badjournal)
        with contextlib.closing(sqlite3.connect(badjournal)) as c,c:
            c.execute("DELETE FROM recovery_events WHERE kind='return' AND ref='RET-HQ-ONLY'")
        rejection("headquarters-only decision absent from witness",badjournal,vault/"no-decision.sqlite",
                  "missing a committed event","--image-db",edge_db)
        badcursor=vault/"bad-cursor-witness.sqlite"; shutil.copyfile(fence,badcursor)
        with contextlib.closing(sqlite3.connect(badcursor)) as c,c: c.execute("DELETE FROM recovery_streams")
        rejection("replication checkpoint lost or altered",badcursor,vault/"no-cursor.sqlite",
                  "checkpoint digest differs","--image-db",edge_db)
        badsource=tmp/"damaged-source.sqlite"
        with contextlib.closing(sqlite3.connect(edge_db)) as c,contextlib.closing(sqlite3.connect(badsource)) as copy:
            c.backup(copy)
            copy.execute("UPDATE blobs SET body=? WHERE sha=?",(b"wrong bytes",hashlib.sha256(second).hexdigest()))
            copy.commit()
        rejection("payload with incorrect digest",fence,vault/"bad-image.sqlite","no verified original","--image-db",badsource)
        # Exercise the legacy-authority migration on isolated copies, leaving the running primary untouched.
        legacy_fence=vault/"legacy-authority.sqlite"; legacy_db=tmp/"legacy-primary.sqlite"
        shutil.copyfile(fence,legacy_fence); shutil.copyfile(db,legacy_db)
        with contextlib.closing(sqlite3.connect(legacy_fence)) as c,c:
            for table in ("recovery_events","recovery_streams","recovery_meta"): c.execute("DROP TABLE "+table)
        with contextlib.closing(sqlite3.connect(legacy_db)) as c,c:
            c.execute("DELETE FROM streams")
        rejection("old authority without a journal fails closed",legacy_fence,vault/"old-authority.sqlite",
                  "legacy authority","--image-db",edge_db)
        migration=json.loads(cli("enable-recovery","--db",legacy_db,"--fence",legacy_fence,"--writer","p").stdout)
        adopt=("adopt-stream","--db",legacy_db,"--fence",legacy_fence,"--writer","p","--site","B","--edge-copy",edge_db)
        first_adopt=json.loads(cli(*adopt).stdout)
        second_adopt=json.loads(cli(*adopt).stdout)
        assert first_adopt["confirmed_events"] and not first_adopt["already_adopted"] and second_adopt["already_adopted"]
        checks.append({"case":"old positive site cursor adopted after exact source ledger comparison","proof":first_adopt})
        migrated=vault/"migrated-snapshot.sqlite"
        cli("reconcile",*common_repair,"--fence",legacy_fence,"--out",migrated,"--image-db",edge_db)
        assert migration["journal_ready"] and verify_database(migrated)==expected
        checks.append({"case":"verified migration preserves the legacy primary and stale backups","events":migration["events"]})
        outdb=vault/"replacement.sqlite"
        fault=time.monotonic(); port=hq.port
        hq.stop()
        db.rename(primary/"offline-primary.sqlite")
        recovered=json.loads(cli("reconcile",*common_repair,"--fence",fence,"--out",outdb,
                             "--site-url","B="+edge.url,"--qa-keys",qa_keys,"--ca",cert).stdout)
        assert recovered["reconciled"]==expected and recovered["incremental_events"]==expected["events"]-old_info["events"]
        assert recovered["retrieved_images"]==[{"record_id":new_key,"site":"B","sha":hashlib.sha256(second).hexdigest(),
                                                "source":"authenticated site HTTPS"}]
        lease=json.loads(cli("promote","--db",outdb,"--fence",fence,"--expected","p","--writer","s").stdout)
        successor=Instance(stack,tmp,port,*hqargs,"--writer","s","--db",outdb)
        assert successor.url==hq.url and hq_operator.call("/v3/trace?id=RET-HQ-ONLY")["returns"][0]["id"]=="RET-HQ-ONLY"
        assert hq_operator.call("/v3/image?"+urlencode({"id":new_key}))==second
        rto=time.monotonic()-fault
        pre_sync=hq_operator.call("/v3/state")
        assert not pre_sync["receipts"] and pre_sync["commands"][0]["id"]=="C-R"
        sync_once(edge_db,"B",upstream,upstream); sync_once(edge_db,"B",upstream,upstream)
        final=hq_operator.call("/v3/state"); edge_final=operator.call("/v3/state")
        assert len(final["receipts"])==len(edge_final["receipts"])==1 and final["lots"][0]["status"]=="held"
        assert final["receipts"][0]["id"]==before_edge["receipts"][0]["id"]
        catchup=time.monotonic()-fault
        issued=hq_operator.call("/v3/commands",{"id":"C-AFTER","site":"B","lot":"R-LOT",
                                "action":"sample","note":"post-recovery independent inspection"})
        sync_once(edge_db,"B",upstream,upstream)
        assert issued["version"]==2 and any(r["command_id"]=="C-AFTER" for r in hq_operator.call("/v3/state")["receipts"])
        result={"passed":True,"transport":"TLS with restricted QA credential, independent edge and replacement processes",
                "base_snapshot":old_info,"last_committed_before_failure":expected,"reconciled":recovered,
                "promotion":lease,"negative_and_migration_checks":checks,"rpo_committed_events":expected["events"]-recovered["reconciled"]["events"],
                "rto_fault_to_same_endpoint_ret_and_image_s":round(rto,4),"fault_to_receipt_catchup_s":round(catchup,4),
                "offline_execution_receipts_before":len(before_edge["receipts"]),"hq_receipts_before_resync":len(pre_sync["receipts"]),
                "receipts_after_two_retries":len(final["receipts"]),"resumed_command":issued["id"],
                "archive_filesystem_device":os_device(primary),"witness_filesystem_device":os_device(vault),
                "limits":"operator-triggered same-host recovery; requires intact authority, verified incremental decisions, and image bytes"}
        if out:
            out.parent.mkdir(parents=True,exist_ok=True); out.write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8",newline="\n")
        return result


def os_device(path):
    return path.stat().st_dev


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for flag in ("out","archive-root","witness-root","image-a","image-b"): p.add_argument("--"+flag,type=Path)
    a=p.parse_args(); print(json.dumps(test(a.out,a.archive_root,a.witness_root,a.image_a,a.image_b)))
