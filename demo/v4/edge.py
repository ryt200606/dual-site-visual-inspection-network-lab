"""V4 edge control and evidence storage. Only the local outbox is trusted offline.

A run fixes a supplier list *before* production. No network request can change
ownership or mint a substitute lot. In a plant, scan those assignments from the
material tracking system instead of the immutable classroom manifest.
"""
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from functools import lru_cache
from pathlib import Path

DEMO = Path(os.environ.get("MVQ_DEMO", Path(__file__).resolve().parents[1]))
IMAGES = DEMO / "data" / "kolektorsdd"
MODELS = DEMO / "evidence" / "v3" / "vision"
SOURCES = ("kos37/Part0", "kos03/Part0", "kos01/Part0", "kos05/Part5")
RUNTIME = Path(os.environ.get("MVQ4_ROOT", "/var/tmp/mvq4"))
OWNERS = {"a-only": "a", "b-only": "b", "common": "ab", "common2": "ab",
          "a-stale": "a", "b-stale": "b", "a-other": "a", "b-other": "b"}
NODES = {"a": "10.41.0.1", "b": "10.42.0.1", "c": "10.43.0.1"}


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else encode(value).encode()).hexdigest()


class Refusal(Exception):
    def __init__(self, reason, status=409):
        super().__init__(reason)
        self.reason, self.status = reason, status


def check(ok, reason, status=409):
    if not ok:
        raise Refusal(reason, status)


def tag(s):
    check(isinstance(s, str) and re.fullmatch("[A-Za-z0-9_-]{1,20}", s), "invalid_id", 400)
    return s


@lru_cache(maxsize=1)
def catalog():
    return {row["source_id"]: row for row in json.loads((MODELS/"predictions.json").read_bytes())["items"]}


def picture(source):
    check(source in catalog(), "unknown_catalog_picture", 422)
    jpeg = (IMAGES / (source + ".jpg")).read_bytes()
    check(digest(jpeg) == catalog()[source]["source_sha256"], "catalog_mismatch", 422)
    return jpeg


@lru_cache(maxsize=1)
def model():
    sys.path.insert(0, str(DEMO))
    from vision.infer import RoutedPredictor
    return RoutedPredictor(MODELS, threads=2)


@contextlib.contextmanager
def db(path):
    conn = sqlite3.connect(path, timeout=4)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA synchronous=FULL")
        with conn:
            yield conn
    finally:
        conn.close()


class Vault:
    """A private, durable blob store. C accepts only inspected evidence."""
    def __init__(self, path, site, limit=128 * 10**9):
        self.path, self.site, self.limit = path, site, limit
        with db(path) as c:
            c.execute("CREATE TABLE IF NOT EXISTS images(sha TEXT PRIMARY KEY, body BLOB, purpose TEXT)")

    def read(self, sha):
        with db(self.path) as c:
            row = c.execute("SELECT body FROM images WHERE sha=?", (sha,)).fetchone()
            check(row, "missing_image", 404)
            check(digest(row["body"]) == sha, "damaged_image", 422)
            return row["body"]

    def put(self, sha, body, purpose):
        check(purpose in ("original", "resample", "ordinary"), "invalid_kind", 400)
        check(self.site != "c" or purpose != "ordinary", "c_evidence_only", 403)
        check(digest(body) == sha and body.startswith(b"\xff\xd8"), "image_mismatch", 422)
        with db(self.path) as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("SELECT 1 FROM images WHERE sha=?", (sha,)).fetchone():
                total = c.execute("SELECT coalesce(sum(length(body)),0) FROM images").fetchone()[0]
                check(total + len(body) <= self.limit, "vault_full", 507)
                c.execute("INSERT INTO images VALUES(?,?,?)", (sha,body,purpose))
        data = self.read(sha)
        return dict(sha=digest(data), site=self.site, size=len(data))


def empty():
    return dict(held=False, original=None, sample=None, released=False,
                hazard=0, issued=None, release=None, dispatch=None)


class Edge:
    """Small classroom workload. Each local fact and outbox row commit together."""
    def __init__(self, folder, site, run, backend, live=False, capacity=128 * 10**9):
        tag(run)
        check(site in ("a", "b"), "invalid_site")
        self.site, self.run, self.backend = site, run, backend
        self.live, self.capacity = live, capacity
        self.peer = "b" if site == "a" else "a"
        self.path = Path(folder)/("edge-%s-%s.db" % (site,run))
        self.lock = threading.RLock()
        self.manifest = dict(run=run, owners=OWNERS, version=1)
        self.signature = digest(self.manifest)
        with db(self.path) as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS state(lot TEXT PRIMARY KEY, detail TEXT);
                CREATE TABLE IF NOT EXISTS facts(n INTEGER PRIMARY KEY, body TEXT, signature TEXT, receipt TEXT);
                CREATE TABLE IF NOT EXISTS blobs(sha TEXT PRIMARY KEY, jpeg BLOB);
                CREATE TABLE IF NOT EXISTS policy(signature TEXT PRIMARY KEY, expires REAL);
                CREATE TABLE IF NOT EXISTS used(ref TEXT PRIMARY KEY, lot TEXT, request TEXT, result TEXT);
            """)

    def key(self, lot):
        return f"{self.run}_{tag(lot)}"

    def supplier(self, lot):
        """Labels in this teaching manifest stand for prefixed supply lots."""
        return self.key(lot) if lot in OWNERS else None

    def _read(self, c, lot):
        row = c.execute("SELECT detail FROM state WHERE lot=?", (lot,)).fetchone()
        return json.loads(row[0]) if row else empty()

    def _append(self, c, lot, state, action, payload):
        prev = c.execute("SELECT n,signature FROM facts ORDER BY n DESC LIMIT 1").fetchone()
        n, chain = (prev["n"] + 1, prev["signature"]) if prev else (1,"0"*64)
        body = dict(id=f"edge_{self.run}_{self.site}_{n}", kind=action, site=self.site,
                    lot=f"{self.run}_{self.site}_{lot}", supplier=self.supplier(lot),
                    seq=n, previous=chain, detail=payload)
        c.execute("INSERT INTO facts VALUES(?,?,?,NULL)", (n,encode(body),digest(body)))
        c.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (lot,encode(state)))
        return body

    def state(self, lot):
        tag(lot)
        with db(self.path) as c:
            # /peer must describe one SQLite snapshot, including pending and chain.
            c.execute("BEGIN")
            state = self._read(c,lot)
            n, pending = c.execute("SELECT count(*),count(*)-count(receipt) FROM facts").fetchone()
            old = c.execute("SELECT signature FROM facts ORDER BY n DESC LIMIT 1").fetchone()
            return dict(site=self.site, lot=lot, state=state, head=n,
                        chain=old[0] if old else "0"*64, pending=pending,
                        owner=OWNERS.get(lot), manifest=self.signature, run=self.run,
                        exclusive_ok=self._eligible(c,lot))

    def _eligible(self, c, lot):
        policy = c.execute("SELECT * FROM policy LIMIT 1").fetchone()
        return bool(policy and policy["signature"]==self.signature and
                    time.time()<policy["expires"] and OWNERS.get(lot)==self.site)

    def freeze(self):
        # Serialize approval with the first local observation. A late or expired
        # request must never mint a new offline privilege for a used batch.
        with self.lock, db(self.path) as c:
            old = c.execute("SELECT * FROM policy LIMIT 1").fetchone()
            if old:
                check(old["signature"]==self.signature,"manifest_conflict")
                check(time.time()<old["expires"],"missing_or_expired_assignment")
            else:
                check(not c.execute("SELECT 1 FROM facts LIMIT 1").fetchone(),
                      "assignment_not_preapproved")
            peer = self.backend.peer(self.peer, self.run,"common")
            check(peer["manifest"]==self.signature and peer["site"]==self.peer,
                  "peer_assignment_disagrees")
            if not old:
                check(not peer["head"],"assignment_not_preapproved")
            event = dict(id=f"policy_{self.run}", kind="edge_consent", body=self.manifest)
            receipt = self.backend.post(event)
            check(receipt["event"]["body"]==self.manifest, "manifest_not_committed")
            if not old:
                c.execute("INSERT INTO policy VALUES(?,?)", (self.signature,time.time()+16*3600))
        return dict(manifest=self.signature, ack=receipt["revision"])

    def capture(self, lot, source, mode="original"):
        tag(lot)
        check(mode in ("original","resample","risk"),"invalid_capture_mode",400)
        check(lot not in OWNERS or self.site in OWNERS[lot],"allocated_elsewhere")
        jpeg = picture(source)
        if self.live:
            prediction = model().predict(jpeg)
        else:
            prediction = catalog()[source]
        record = {k:prediction[k] for k in ("score","model_version","source_sha256","predicted_verdict")}
        record.update(source_id=source, mode=mode, inference="onnx" if self.live else "oof_replay")
        check(record["source_sha256"]==digest(jpeg),"prediction_mismatch")
        with self.lock, db(self.path) as c:
            c.execute("BEGIN IMMEDIATE")
            state = self._read(c,lot)
            if mode == "original":
                check(not state["original"],"duplicate_original")
            elif mode == "risk":
                check(state["original"] and record["predicted_verdict"]=="NG","new_risk_required")
            else:
                check(state["held"] and state["issued"] and not state["sample"],
                      "sample_order_needed")
                check(record["source_sha256"] != state["original"]["source_sha256"] and
                      source.split("/")[0]!=state["original"]["source_id"].split("/")[0],
                      "different_workpiece_required")
                record["sample_for"] = state["issued"]["id"]
            # An earlier shipment is immutable. Later alarms still have to
            # protect other factories and create a recall/trace investigation.
            check(mode=="risk" or not state["dispatch"],"dispatch_closed")
            if not c.execute("SELECT 1 FROM blobs WHERE sha=?",(digest(jpeg),)).fetchone():
                used = c.execute("SELECT coalesce(sum(length(jpeg)),0) FROM blobs").fetchone()[0]
                if used + len(jpeg) > self.capacity:
                    if record["predicted_verdict"]=="NG":
                        # This quota covers image bytes only. Commit an explicit
                        # hold before returning 507 if metadata is still writable.
                        record["image_pending"]=True
                        state.update(held=True,hazard=state["hazard"]+1,sample=None,issued=None,
                                     release=None,released=False,original=record)
                        self._append(c,lot,state,"storage_hold",record)
                        c.commit()
                        raise Refusal("risk_image_unavailable",507)
                    raise Refusal("local_storage_full",507)
                c.execute("INSERT INTO blobs VALUES(?,?)",(digest(jpeg),jpeg))
            if record["predicted_verdict"]=="NG":
                state.update(held=True,hazard=state["hazard"]+1,sample=None,issued=None,
                             release=None,released=False,original=record)
            elif mode=="resample":
                state["sample"]=record
            else:
                state["original"]=record
            self._append(c,lot,state,"inspection",record)
        return record

    def review(self, lot, mode, verdict):
        tag(lot)
        check(verdict in ("OK","NG") and mode in ("original","sample"),"review_fields",400)
        with self.lock,db(self.path) as c:
            state=self._read(c,lot)
            doc=state[mode]
            check(not state["dispatch"] or (doc and doc["mode"]=="risk" and state["held"]),
                  "dispatch_closed")
            check(doc and not doc.get("review"),"no_pending_review")
            check(not doc.get("image_pending"),"risk_image_unavailable",507)
            doc["review"]=verdict
            if verdict=="NG":
                state.update(held=True,hazard=state["hazard"]+1,sample=None,
                             released=False,issued=None,release=None,original=doc)
            self._append(c,lot,state,"review",dict(mode=mode,source_id=doc["source_id"],verdict=verdict))
            return doc

    def sync(self):
        """Acknowledge each id only after HQ can return its committed content."""
        with self.lock, db(self.path) as c:
            sent=0
            for row in c.execute("SELECT n,body,signature FROM facts WHERE receipt IS NULL ORDER BY n"):
                body=json.loads(row["body"])
                check(digest(body)==row["signature"],"local_fact_mismatch")
                event=dict(id=body["id"],kind="edge_fact",body=body)
                value = body["detail"]
                if body["supplier"] and (value.get("predicted_verdict")=="NG" or value.get("verdict")=="NG"):
                    event.update(risk_key=body["supplier"],bump=True)
                rec=self.backend.post(event)
                check(rec["event"]["body"]==body,"commit_content_differs")
                c.execute("UPDATE facts SET receipt=? WHERE n=?",(encode(
                    dict(epoch=rec["event"]["epoch"],revision=rec["revision"])),row["n"]))
                c.commit()
                sent+=1
            return dict(sent=sent,pending=0)

    def _checked_copy(self, node, sha):
        data = self.backend.read(node,sha)
        check(digest(data)==sha,"invalid_readback",422)
        return dict(site=node,sha=sha,size=len(data))

    def archive(self,lot,target,mode):
        tag(lot)
        check(target in NODES and mode in ("original","sample"),"archive_fields",400)
        with self.lock,db(self.path) as c:
            state=self._read(c,lot)
            image=state[mode]
            check(image,"missing_capture")
            sha=image["source_sha256"]
            data=c.execute("SELECT jpeg FROM blobs WHERE sha=?",(sha,)).fetchone()
            check(data and digest(data[0])==sha,"local_image_invalid",422)
            kind=("resample" if mode=="sample" else
                  "original" if state["held"] or state["released"] else "ordinary")
            self.backend.put(target,sha,data[0],kind)
            return self._checked_copy(target,sha)

    def _proof(self, lot, state):
        proof=[]
        for mode in ("original","sample"):
            sha=state[mode]["source_sha256"]
            copies=[]
            for node in (self.site,"c",self.peer):
                try:
                    copies.append(self._checked_copy(node,sha))
                except Refusal:
                    continue
                if len(copies)==2:
                    break
            check(len(copies)==2,"two_verified_copies_required_"+mode)
            proof.append(dict(mode=mode,copies=copies))
        return proof

    def _check_grant(self,lot,state,order):
        """Bind the approved digests to the currently held originals.
        Independent replicas can move, but both bytes and digests must match.
        """
        body=order["body"]
        check(order.get("kind")=="release_order" and order.get("risk_key")==self.key(lot)
              and order.get("expected_risk")==body["risk"],"invalid_release_scope")
        proof=body.get("proof")
        check(isinstance(proof,list) and len(proof)==2,"invalid_release_proof")
        for signed,live in zip(proof,self._proof(lot,state)):
            check(isinstance(signed,dict) and signed.get("mode")==live["mode"],"invalid_release_proof")
            copies=signed.get("copies")
            check(isinstance(copies,list) and len(copies)==2,"invalid_release_proof")
            sample=live["copies"][0]
            for item in copies:
                check(isinstance(item,dict) and item.get("site") in ("a","b","c")
                      and item.get("sha")==sample["sha"] and item.get("size")==sample["size"],
                      "invalid_release_proof")
            check(copies[0]["site"]!=copies[1]["site"],"invalid_release_proof")

    def _guard(self,lot,check_peer=True):
        """Require a live peer with a committed head for *any* shared shipment."""
        here=self.state(lot)
        check(here["pending"]==0,"local_facts_pending")
        check(lot in OWNERS,"origin_unknown")
        observed=here["state"]["hazard"]
        if OWNERS[lot]=="ab" and check_peer:
            remote=self.backend.peer(self.peer,self.run,lot)
            check(remote["manifest"]==self.signature and remote["run"]==self.run and
                  remote["site"]==self.peer,"peer_assignment_disagrees")
            check(not remote["pending"],"peer_facts_pending")
            if remote["head"]:
                event=self.backend.get(f"edge_{self.run}_{self.peer}_{remote['head']}")
                check(digest(event["body"])==remote["chain"],"peer_history_not_confirmed")
            check(not remote["state"]["held"],"peer_risk_held")
            remote_version=remote["state"].get("hazard")
            check(type(remote_version) is int and remote_version>=0,"peer_risk_version_missing")
            observed+=remote_version
        risk=self.backend.risk(self.key(lot))
        # One bump per NG observation or NG review. A newer committed
        # risk must not become the permissive baseline for an older snapshot.
        # A subsequent change is rejected by expected_risk during HQ commit.
        if check_peer:
            check(risk["risk"]==observed,"risk_snapshot_changed")
        return risk

    def sample_order(self,lot,ref):
        tag(ref)
        with self.lock:
            self.sync()
            state=self.state(lot)["state"]
            check(not state["dispatch"],"dispatch_closed")
            check(state["held"] and state["original"].get("review"),"review_before_sample")
            risk=self._guard(lot,False)
            command=dict(id=f"sample_{self.run}_{self.site}_{ref}",kind="sample_order",
                         epoch=risk["epoch"],expected_risk=risk["risk"],risk_key=self.key(lot),
                         body=dict(lot=lot,site=self.site,run=self.run,risk=risk["risk"],
                                   hazard=state["hazard"],source=state["original"]["source_id"]))
            if state["issued"] and state["issued"]["epoch"]==risk["epoch"] and state["issued"]["body"]["risk"]==risk["risk"]:
                check(state["issued"]["id"]==command["id"], "sample_already_open")
                return state["issued"]
            rec=self.backend.post(command,supervisor=True)
            order=rec["event"]
            check(order["epoch"]==risk["epoch"],"stale_sample_order")
            state.update(issued=order,sample=None)
            with db(self.path) as c:
                self._append(c,lot,state,"sample_receipt",order)
            return order

    def _release_conditions(self,lot,state):
        check(state["held"] and state["issued"] and state["sample"] and
              state["sample"].get("review")=="OK" and
              state["sample"]["predicted_verdict"]=="OK","independent_review_required")
        check(state["issued"]["body"]["hazard"]==state["hazard"] and
              state["sample"]["sample_for"]==state["issued"]["id"],"stale_sample")
        risk=self._guard(lot)
        check(state["issued"]["epoch"]==risk["epoch"] and
              state["issued"]["body"]["risk"]==risk["risk"],"stale_sample_order")
        return risk

    def authorize(self,lot,ref):
        tag(ref)
        with self.lock:
            self.sync()
            state=self.state(lot)["state"]
            risk=self._release_conditions(lot,state)
            evidence=self._proof(lot,state)
            order=dict(id=f"release_{self.run}_{self.site}_{ref}",kind="release_order",
                       epoch=risk["epoch"],expected_risk=risk["risk"],risk_key=self.key(lot),
                       body=dict(lot=lot,site=self.site,run=self.run,hazard=state["hazard"],
                                 risk=risk["risk"],sample_for=state["issued"]["id"],proof=evidence))
            rec=self.backend.post(order,supervisor=True)
            check(rec["event"]["epoch"]==risk["epoch"],"old_release_number")
            return rec["event"]

    def apply(self,lot,ref):
        tag(ref)
        with self.lock:
            key=f"release_{self.run}_{self.site}_{ref}"
            order=self.backend.get(key)
            check(order.get("kind")=="release_order" and order.get("id")==key,"invalid_release_scope")
            body=order.get("body")
            check(isinstance(body,dict) and {"lot","site","run","hazard","risk","sample_for"}<=body.keys(),
                  "invalid_release_scope")
            check((body.get("lot"),body.get("site"),body.get("run"))==(lot,self.site,self.run),
                  "wrong_release_scope")
            state=self.state(lot)["state"]
            if state["release"]==order:
                return order
            check(state["hazard"]==body["hazard"],"new_local_risk")
            risk=self._release_conditions(lot,state)
            check(risk["epoch"]==order["epoch"] and risk["risk"]==body["risk"] and
                  state["issued"]["id"]==body["sample_for"],"stale_release")
            self._check_grant(lot,state,order)
            self.backend.post(dict(id="apply_"+order["id"],kind="edge_consent",epoch=risk["epoch"],
               risk_key=self.key(lot),expected_risk=risk["risk"],
               body=dict(command=order["id"],lot=lot,hazard=state["hazard"])))
            state.update(held=False,released=True,release=order)
            with db(self.path) as c:
                self._append(c,lot,state,"release_receipt",dict(id=order["id"],epoch=order["epoch"]))
            return order

    def _can_ship(self,lot,state,ref):
        check(state["original"],"no_inspection")
        check(lot in OWNERS, "origin_unknown")
        check(not state["held"],"local_risk_held")
        check(not state["dispatch"],"authorization_consumed")
        check(state["released"] or (state["original"].get("review")=="OK" and
              state["original"]["predicted_verdict"]=="OK"),"review_required")
        here=self.state(lot)
        if OWNERS[lot]!="ab":
            check(here["exclusive_ok"],"missing_or_expired_assignment")
            if not state["released"]:
                return "valid_exclusive"
        risk=self._guard(lot)
        if state["released"]:
            release=state["release"]
            check(release["epoch"]==risk["epoch"] and release["body"]["risk"]==risk["risk"],
                  "release_needs_revalidation")
            self._check_grant(lot,state,release)
        # The id represents one material movement, independent of retry number.
        rec=self.backend.post(dict(id=f"ship_{self.run}_{self.site}_{lot}",kind="edge_consent",
                               epoch=risk["epoch"],risk_key=self.key(lot),expected_risk=risk["risk"],
                               body=dict(ref=ref,lot=lot,site=self.site,run=self.run,risk=risk["risk"])))
        check(rec["event"]["epoch"]==risk["epoch"],"uncertain_prior_movement")
        return "online_verified"

    def ship(self,lot,ref):
        tag(lot)
        tag(ref)
        with self.lock,db(self.path) as c:
            c.execute("BEGIN IMMEDIATE")
            prior=c.execute("SELECT * FROM used WHERE ref=?",(ref,)).fetchone()
            if prior:
                check(prior["lot"]==lot,"request_scope_mismatch")
                return {**json.loads(prior["result"]), "replayed":True}
            state=self._read(c,lot)
            try:
                reason=self._can_ship(lot,state,ref)
                allowed=True
            except Refusal as e:
                # An unconfirmed global permit must be recovered under its original id.
                if e.reason=="commit_unknown":
                    raise
                reason,allowed=e.reason,False
            result=dict(allowed=allowed,reason=reason,ref=ref,lot=lot,
                        movement=f"{self.run}_{self.site}_{lot}",replayed=False)
            if allowed:
                state.update(dispatch=result)
            self._append(c,lot,state,"shipped" if allowed else "blocked",result)
            c.execute("INSERT INTO used VALUES(?,?,?,?)",(ref,lot,ref,encode(result)))
            return result

    def facts(self):
        with db(self.path) as c:
            return [{**json.loads(r[0]),"ack":json.loads(r[1]) if r[1] else None}
                    for r in c.execute("SELECT body,receipt FROM facts ORDER BY n")]

