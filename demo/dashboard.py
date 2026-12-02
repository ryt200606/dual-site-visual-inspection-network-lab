"""Read-only loopback dashboard for live lab evidence and captured runs."""

import concurrent.futures
from contextlib import closing
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import subprocess
import threading
import time
import urllib.parse

from quality import HttpError, IDENTIFIER, image_mime, listener, request


ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("MVQ_STATE", "/var/tmp/mvq-course-demo"))
POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4)
SERVICE = "https://10.10.50.10:8445"
CLASS_SERVICE = "https://10.10.50.11:8445"
RECORD_KEY = re.compile(r"([A-Za-z0-9_-]{1,48})/([A-Za-z0-9_-]{1,48})/([A-Za-z0-9_-]{1,48})/([1-9]\d{0,6})\Z")


@lru_cache(maxsize=1)
def industrial_samples():
    path = ROOT / "data/kolektorsdd/manifest.json"
    if not path.exists():
        return {}
    items = json.loads(path.read_text(encoding="utf-8"))["items"]
    by_id = {r["id"]: {key: r[key] for key in ("id", "width", "height", "bytes", "defect_bbox", "verdict",
                                                "sha256", "mask_sha256")}
             for r in items}
    return by_id


class VisibilityWatch:
    """Timestamp the first successful incremental read at each site on the WSL host."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}

    def observe(self, batch):
        now = time.monotonic()
        with self.lock:
            session = self.sessions.get(batch)
            if session is None:
                if len(self.sessions) >= 4:
                    return {}
                session = {"last_use": now, "times": {}, "workers": 2}
                self.sessions[batch] = session
                for site in ("hq_seen", "branch_seen"):
                    threading.Thread(target=self.poll, args=(batch, site, session), daemon=True).start()
            session["last_use"] = now
            return {key: row.copy() for key, row in session["times"].items()}

    def poll(self, batch, site, session):
        cursor = 0
        try:
            while time.monotonic() - session["last_use"] < 8:
                started = time.monotonic()
                params = urllib.parse.urlencode({"batch": batch, "after_rowid": cursor, "limit": 200})
                cmd = ["curl", "--noproxy", "*", "-fsS", "--max-time", "1.5", "--cacert",
                       str(STATE / "tls.crt"), CLASS_SERVICE + "/v2/batch?" + params]
                if site == "branch_seen":
                    cmd = ["ip", "netns", "exec", "mvq-qa", *cmd]
                try:
                    raw = subprocess.run(cmd, check=True, timeout=2, capture_output=True).stdout
                    received = time.time()
                    page = json.loads(raw)
                    with self.lock:
                        for item in page["records"]:
                            session["times"].setdefault(item["id"], {}).setdefault(site, received)
                    cursor = page.get("next_cursor", cursor)
                except (OSError, subprocess.SubprocessError, ValueError, KeyError):
                    pass
                time.sleep(max(.015, .2 - (time.monotonic() - started)))
        finally:
            with self.lock:
                session["workers"] -= 1
                if not session["workers"]:
                    self.sessions.pop(batch, None)


WATCH = VisibilityWatch()


def attach_times(batch, records):
    if not batch or not IDENTIFIER.fullmatch(batch):
        return None
    try:
        observation = json.loads((STATE / "split-observation.json").read_text())
    except (ValueError, OSError):
        observation = {}
    is_current = observation.get("batch") == batch and time.time()-observation.get("updated_at", 0) < 5
    if is_current and "record_times" in observation:
        times = observation["record_times"]
        source = "实验观察器"
    else:
        try:
            saved = json.loads((STATE / "observations" / (batch + ".json")).read_text())
        except (OSError, ValueError):
            saved = {}
        if saved.get("batch") == batch and "record_times" in saved:
            times = saved["record_times"]
            source = "原批次实测"
        else:
            times = WATCH.observe(batch)
            source = "本次看板观察"
    keys = [r["id"] for r in records if r.get("site") == "B" or r["id"].startswith("B/")]
    if keys:
        placeholders = ",".join("?" for _ in keys)
        try:
            with closing(sqlite3.connect((STATE / "branch.sqlite").as_uri() + "?mode=ro", uri=True, timeout=.25)) as conn:
                stamps = {k: (c, a) for k, c, a in conn.execute(
                    f"SELECT id,created,metadata_ack FROM records WHERE id IN ({placeholders})", keys)}
        except sqlite3.Error:
            stamps = {}
        for item in records:
            key = item["id"]
            if key in stamps:
                item["times"] = {"created": stamps[key][0], "edge_ack": stamps[key][1], **times.get(key, {})}
    return {"source": source, "phase": observation.get("phase") if source == "实验观察器" else None,
            "scheduler": observation.get("scheduler") if source == "实验观察器" else None}


def command_json(*cmd):
    try:
        result = subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, timeout=3)
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def query_archive(path):
    tls = ssl.create_default_context(cafile=str(STATE / "tls.crt"))
    return request(SERVICE + path, tls=tls, timeout=1.5)


def aggregate_edges(batch):
    counters = {"total": 0, "pending": 0, "metadata_pending": 0, "images_pending": 0}
    oldest = None
    recovery = None
    available = False
    for name in ("hq", "branch"):
        path = STATE / f"{name}.sqlite"
        if not path.exists():
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
                conn.row_factory = sqlite3.Row
                where = "WHERE batch=?" if batch else ""
                row = conn.execute(f"""SELECT COUNT(*) AS total, COUNT(CASE WHEN metadata_ack IS NULL OR
                    (sha IS NOT NULL AND image_ack IS NULL) THEN 1 END) AS pending,
                    COUNT(CASE WHEN metadata_ack IS NULL THEN 1 END) AS metadata_pending,
                    COUNT(CASE WHEN sha IS NOT NULL AND image_ack IS NULL THEN 1 END) AS images_pending,
                    MIN(CASE WHEN metadata_ack IS NULL THEN created END) AS oldest
                    FROM records {where}""", (batch,) if batch else ()).fetchone()
                available = True
                if name == "branch":
                    try:
                        control = conn.execute("SELECT mode,recovered_at FROM metadata_scheduler WHERE singleton=1").fetchone()
                        if control and control["recovered_at"] > 0:
                            cohort = conn.execute("""SELECT COUNT(*) AS total,
                                 COUNT(CASE WHEN created<=? THEN 1 END) AS old
                                 FROM records WHERE metadata_ack IS NULL AND (?='' OR batch=?)""",
                                 (control["recovered_at"], batch or "", batch or "")).fetchone()
                            recovery = {"mode": control["mode"], "cutoff": control["recovered_at"],
                                        "old": cohort["old"], "new": cohort["total"]-cohort["old"]}
                        else:
                            recovery = None
                    except sqlite3.OperationalError:
                        recovery = None
        except sqlite3.Error:
            return {}
        for key in counters:
            counters[key] += row[key]
        if row["oldest"] is not None:
            oldest = row["oldest"] if oldest is None else min(oldest, row["oldest"])
    if not available:
        return {}
    counters["oldest_metadata_ms"] = round(max(0, time.time() - oldest) * 1000) if oldest is not None else 0
    counters["recovery"] = recovery
    return counters


def read_image_policy():
    try:
        value = json.loads((STATE / "branch.policy-state.json").read_text(encoding="utf-8"))
        age = time.time() - float(value["at"])
        return value if 0 <= age <= 3 else {}
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def archive_state(batch, pinned=""):
    params = "?" + urllib.parse.urlencode({"batch": batch})
    archive = json.loads(query_archive("/v1/stats" + params))
    recent = json.loads(query_archive("/v1/recent" + params))
    if pinned and all(record["id"] != pinned for record in recent):
        try:
            record = json.loads(query_archive("/v2/record?" + urllib.parse.urlencode({"id": pinned})))
            if record.get("id") == pinned:
                recent.append(record)
        except (OSError, ValueError):
            pass
    if not batch or not IDENTIFIER.fullmatch(batch):
        return archive, recent, None
    try:
        status = json.loads(query_archive("/v2/batch" + params + "&limit=500"))
    except (OSError, ValueError):
        return archive, recent, None
    evidence_keys = {record["id"] for record in recent}
    pending = sorted((record for record in status["records"] if record["stage"] == "metadata_ready"
                      and record["id"] not in evidence_keys),
                     key=lambda record: record["metadata_received_at"], reverse=True)
    # Preserve recent evidence images and prepend metadata whose image is still pending.
    archive.update(total=status["total"], complete=status["complete"], pending_images=status["pending_images"])
    complete = [{"stage": "complete", **record} for record in recent]
    newest = sorted(status["records"], key=lambda r: r["metadata_received_at"], reverse=True)[:2]
    unique = {record["id"]: record for record in pending[:5] + newest + complete}
    return archive, list(unique.values()), {key: status[key] for key in ("batch", "total", "complete", "pending_images")}


def timeline():
    path = STATE / "events.jsonl"
    if not path.exists():
        return []
    events = []
    with path.open("rb") as stream:
        length = stream.seek(0, 2)
        stream.seek(max(0, length - 16384))
        for line in stream:
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    return events[-10:][::-1]


def live_state(batch="", pinned=""):
    wan = POOL.submit(command_json, "bash", "network.sh", "status-json")
    san = POOL.submit(command_json, "bash", "storage.sh", "status-json")
    policy = POOL.submit(command_json, "bash", "network.sh", "policy-json")
    edges = aggregate_edges(batch)
    try:
        archive, recent, batch_status = archive_state(batch, pinned)
    except (OSError, ValueError):
        archive, recent, batch_status = None, [], None
    timing = attach_times(batch, recent) or {}
    by_id = industrial_samples()
    for record in recent:
        origin = record.get("source") or {}
        sample = by_id.get(origin.get("id"))
        if (sample and origin.get("dataset") == "KolektorSDD" and sample["sha256"] == origin.get("sha256")
                and sample["mask_sha256"] == origin.get("mask_sha256")):
            record["industrial_sample"] = sample
    wan_policy = policy.result()
    if time.time() - wan_policy.get("updated_at", 0) > 3:
        wan_policy = {}
    return {"mode": "live", "captured_at": time.time(), "wan": wan.result(), "wan_policy": wan_policy, "san": san.result(), "edge": edges,
            "image_policy": read_image_policy(), "archive": archive, "batch_status": batch_status,
            "recent": recent, "events": timeline(), "timing_source": timing.get("source"),
            "experiment_phase": timing.get("phase"), "scheduler": timing.get("scheduler")}


def handler(req, path, params):
    if req.command != "GET":
        raise HttpError(405, "dashboard is read-only")
    if path == "/":
        req.send((ROOT / "dashboard.html").read_bytes(), mime="text/html; charset=utf-8")
    elif path == "/dashboard.css":
        req.send((ROOT / "dashboard.css").read_bytes(), mime="text/css; charset=utf-8")
    elif path == "/api/state":
        batch = params.get("batch", "")
        pinned = params.get("record", "")
        if batch and not IDENTIFIER.fullmatch(batch):
            raise HttpError(400, "invalid batch")
        if pinned:
            match = RECORD_KEY.fullmatch(pinned)
            if not match or (batch and match[3] != batch):
                raise HttpError(400, "invalid record")
        req.send(live_state(batch, pinned))
    elif path == "/api/image":
        key = params.get("id", "")
        if not RECORD_KEY.fullmatch(key):
            raise HttpError(400, "invalid record")
        data = query_archive("/v1/image?" + urllib.parse.urlencode({"id": key}))
        req.send(data, mime=image_mime(data))
    else:
        raise HttpError(404, "resource not found")


if __name__ == "__main__":
    listener("127.0.0.1", 8765, handler).serve_forever()
