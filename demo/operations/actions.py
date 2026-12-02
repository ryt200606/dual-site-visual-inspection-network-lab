"""Domain actions. The durable log is also the source used by the read API."""
import json
import math
import sqlite3
import threading
from functools import lru_cache

from store import Problem, append, digest, events, existing, name, require, site, state, text_field


def find_one(rows, identifier):
    matches = [row for row in rows if row["id"] == identifier]
    require(len(matches) == 1, "not found or ambiguous identifier", 404 if not matches else 409)
    return matches[0]


def lot_state(c, s, lot):
    view = state(events(c, s, lot))
    require(view["lots"], "unknown lot", 404)
    return view, view["lots"][0]


@lru_cache(maxsize=8)
def catalog_entries(path):
    with path.open(encoding="utf-8-sig") as f:
        return {r["id"]:r["sha256"] for r in json.load(f)["items"]}


class Vision:
    def __init__(self, model_dir=None, fixture=False):
        self.dir, self.fixture = model_dir, fixture
        self.models = {}
        self.lock = threading.Lock()

    def predict(self, image, source_id):
        if self.fixture:
            # JPEGs remain real; predictions in protocol regressions are explicitly synthetic.
            return {"predicted_verdict":"OK","score":0.0,"predicted_bbox":None,"model_version":"fixture-only",
                    "source_sha256":digest(image),"latency_ms":0.0}
        require(self.dir and self.dir.is_dir(), "vision model unavailable", 503)
        from vision.infer import Predictor, RoutedPredictor
        fold = self.dir
        with self.lock:
            if fold not in self.models:
                ctor = RoutedPredictor if (fold / "model-routing.json").is_file() else Predictor
                self.models[fold] = ctor(fold, threads=2)
            result = self.models[fold].predict(image)
        require(result["source_sha256"] == digest(image), "prediction digest mismatch", 500)
        require(result["predicted_verdict"] in ("OK","NG") and math.isfinite(result["score"]), "invalid prediction", 500)
        return {k: result[k] for k in ("predicted_verdict","score","predicted_bbox","model_version","source_sha256","latency_ms")}


def inspection(c, cfg, data, image, prediction):
    s, lot, ref = cfg.site, name(data["lot"],"lot"), name(data["id"])
    parts = ref.split("/")
    require(len(parts)==4 and parts[0] == s and all(parts) and parts[-1].isdigit() and int(parts[-1]) > 0,
            "record key must be site/camera/batch/seq")
    origin = "edge:" + s
    source = data.get("source_id")
    if source is not None:
        name(source,"source_id")
    sample = data.get("sample_for")
    supplier = data.get("supplier_lot")
    if supplier is not None:
        name(supplier,"supplier_lot")
    old = existing(c, origin, "inspection", ref)
    sha = digest(image)
    if old:
        d = old["detail"]
        require((old["lot"],d["source_sha256"],d["source_id"],d["sample_for"],d.get("supplier_lot")) ==
                (lot,sha,source,sample,supplier if supplier is not None else d.get("supplier_lot")),
                "inspection key content differs", 409)
        return d
    if source:
        require(cfg.catalog and cfg.catalog.is_file(),"named source needs a verified catalog",422)
        require(catalog_entries(cfg.catalog).get(source)==sha,"source ID and JPEG digest differ",422)
    lot_suppliers = {e["detail"].get("supplier_lot") for e in events(c,s,lot) if e["kind"]=="inspection"}
    lot_suppliers.discard(None)
    require(not supplier or not lot_suppliers or supplier in lot_suppliers,"lot supplier differs",409)
    if not supplier and lot_suppliers:
        supplier = next(iter(lot_suppliers))
    if sample:
        name(sample,"sample_for")
        view, loc = lot_state(c,s,lot)
        cmd = find_one(view["commands"], sample)
        require(cmd["action"] == "sample" and loc["sample_command"] == sample and not any(
            r["sample_for"] == sample or r["source_sha256"] == sha for r in view["inspections"]),
            "sample requires an independently collected image for an open extra-sample request",409)
    d = dict(prediction, id=ref,lot=lot,site=s,source_id=source,sample_for=sample,supplier_lot=supplier,
             source_verification="catalog_sha256" if source else "uploaded_bytes_sha256")
    c.execute("INSERT OR IGNORE INTO blobs VALUES(?,?)", (sha, image))
    append(c,origin,s,lot,"inspection",ref,d)
    return d


def review(c, cfg, data):
    ref, record = name(data["id"]), name(data["record_id"],"record_id")
    verdict = data["verdict"]
    require(verdict in ("OK","NG"),"invalid review verdict")
    note = text_field(data["note"],"note")
    s, origin = cfg.site, "edge:" + cfg.site
    inspected = existing(c,origin,"inspection",record)
    require(inspected,"record absent at this site",404)
    lot = inspected["lot"]
    d = dict(id=ref,record_id=record,verdict=verdict,note=note,site=s,lot=lot)
    if existing(c,origin,"review",ref):
        return append(c,origin,s,lot,"review",ref,d)["detail"]
    view, loc = lot_state(c,s,lot)
    require(not any(r["record_id"] == record for r in view["reviews"]),"record already reviewed",409)
    append(c,origin,s,lot,"review",ref,d)
    sample = inspected["detail"]["sample_for"]
    if sample and loc["sample_command"] == sample:
        command = find_one(view["commands"],sample)
        _, current = lot_state(c,s,lot)
        # An independent OK sample only clears the hazard generation to which it was assigned.
        ok = verdict == "OK" and command["hazard"] == current["hazard"]
        receipt(c,command,"sample_ok" if ok else "sample_ng",current["hazard"],record)
    return d


def receipt(c, cmd, result, hazard, record=None):
    ref = cmd["id"] + ":" + result
    d = dict(id=ref,command_id=cmd["id"],version=cmd["version"],action=cmd["action"],status=result,
             hazard=hazard,record_id=record,site=cmd["site"],lot=cmd["lot"])
    return append(c,"edge:"+cmd["site"],cmd["site"],cmd["lot"],"receipt",ref,d)["detail"]


def issue(c, data):
    ref,s,lot = name(data["id"]),site(data["site"]),name(data["lot"],"lot")
    action,note = data["action"],text_field(data["note"],"note")
    require(action in ("hold","sample","release","maintain"),"unknown action")
    prior = existing(c,"hq","command",ref)
    if prior:
        d = prior["detail"]
        require((s,lot,action,note) == (d["site"],d["lot"],d["action"],d["note"]),
                "command key content differs",409)
        return d
    view,loc = lot_state(c,s,lot)
    for cmd in view["commands"]:
        results = [r["status"] for r in view["receipts"] if r["command_id"] == cmd["id"]]
        require(results and ("awaiting_sample" not in results or len(results)>1),
                "previous command still pending",409)
    if action in ("sample","release","maintain"):
        require(loc["status"]=="held","lot must be held",409)
    if action == "release":
        require(loc["sample_ok"],"independent OK sample and review required",409)
    d = dict(id=ref,site=s,lot=lot,action=action,note=note,version=loc["version"]+1,hazard=loc["hazard"])
    return append(c,"hq",s,lot,"command",ref,d)["detail"]


def apply_command(c, s, d):
    require(d["site"] == s,"command belongs to another site",403)
    lot,ref,action = d["lot"],d["id"],d["action"]
    if existing(c,"hq","command",ref):
        append(c,"hq",s,lot,"command",ref,d)
        return
    _, loc = lot_state(c,s,lot)
    require(d["version"]==loc["version"]+1,"non-contiguous command version",409)
    append(c,"hq",s,lot,"command",ref,d)
    if action=="release" and (not loc["sample_ok"] or d["hazard"] != loc["hazard"]):
        receipt(c,d,"rejected_stale",loc["hazard"])
        return
    if action=="sample" and d["hazard"] != loc["hazard"]:
        receipt(c,d,"rejected_stale",loc["hazard"])
        return
    receipt(c,d,"awaiting_sample" if action=="sample" else "applied",loc["hazard"])


def shipment(c, cfg, data):
    s,lot,ref = cfg.site,name(data["lot"],"lot"),name(data["id"])
    destination = text_field(data["destination"],"destination",120)
    origin = "edge:"+s
    for k in ("shipped","shipment_blocked"):
        old = existing(c,origin,k,ref)
        if old:
            require((old["lot"],old["detail"]["destination"])==(lot,destination),"shipment key differs",409)
            return (409 if k=="shipment_blocked" else 200),old["detail"]
    view, loc = lot_state(c,s,lot)
    require(view["inspections"],"record evidence required before shipment",409)
    blocked = loc["status"] == "held"
    kind = "shipment_blocked" if blocked else "shipped"
    d = dict(id=ref,site=s,lot=lot,destination=destination,status="blocked" if blocked else "shipped")
    append(c,origin,s,lot,kind,ref,d)
    return (409 if blocked else 201),d


def return_shipment(c,data):
    ref,ship = name(data["id"]),name(data["shipment_id"],"shipment_id")
    note = text_field(data["note"],"note")
    s = site(data["site"]) if data.get("site") else None
    matches = [e for e in events(c,s) if e["kind"] == "shipped" and e["ref"] == ship]
    require(len(matches)==1,"shipment absent or ambiguous; supply its site",409 if matches else 404)
    s,lot = matches[0]["site"],matches[0]["lot"]
    d = dict(id=ref,shipment_id=ship,site=s,lot=lot,note=note)
    return append(c,"hq",s,lot,"return",ref,d)["detail"]


def trace(c, identifier, s):
    all_events = events(c,s)
    by_supplier = {(e["site"],e["lot"]) for e in all_events
                   if e["kind"]=="inspection" and e["detail"].get("supplier_lot")==identifier}
    if by_supplier:
        return dict(state([e for e in all_events if (e["site"],e["lot"]) in by_supplier]),
                    key=identifier,matched_by="supplier_lot")
    candidates = {(e["site"],e["lot"]) for e in all_events if identifier in (e["id"],e["ref"],e["lot"])}
    require(candidates,"no registered lot or distribution mapping",404)
    if len(candidates)>1 and s is None:
        raise Problem(409,"ambiguous lot or identifier; specify site")
    suppliers = {e["detail"]["supplier_lot"] for e in all_events if (e["site"],e["lot"]) in candidates
                 and e["kind"]=="inspection" and e["detail"].get("supplier_lot")}
    related = {(e["site"],e["lot"]) for e in all_events if e["kind"]=="inspection"
               and e["detail"].get("supplier_lot") in suppliers}
    return dict(state([e for e in all_events if (e["site"],e["lot"]) in candidates|related]),key=identifier,
                root_lots=[{"site":a,"lot":b} for a,b in sorted(candidates)],related_supplier_lots=sorted(suppliers))


def legacy(path, identifier):
    require(path and path.is_file(),"legacy archive not connected",404)
    with sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True) as c:
        r = c.execute("SELECT metadata,sha,image IS NOT NULL FROM records WHERE id=?",(identifier,)).fetchone()
    require(r,"legacy record absent",404)
    return {"key":identifier,"legacy_metadata":json.loads(r[0]),"sha":r[1],"image_present":bool(r[2]),
            "distribution":"historical_not_registered","lots":[],"inspections":[],"reviews":[],"commands":[],
            "receipts":[],"shipments":[],"returns":[],"events":[]}
