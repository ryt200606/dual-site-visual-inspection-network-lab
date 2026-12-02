"""Check captured industrial provenance and replay read-only HTTP queries on localhost."""
import argparse
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import urllib.request
from collections import defaultdict

from PIL import Image
import dashboard
import quality


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def crop_size(item):
    left, top, right, bottom = item["defect_bbox"]
    margin = max(38, max(right - left, bottom - top) * .45)
    width = min(item["width"], math.ceil(right + margin)) - max(0, math.floor(left - margin))
    height = min(item["height"], math.ceil(bottom + margin)) - max(0, math.floor(top - margin))
    return [width, height]


def materialize(database, run):
    case = run / "cases/show/attempt-01"
    trace = read(case / "trace.json")
    inputs = read(case / "manifest.json")["input"]
    indexed = {row["id"]: row for row in trace["integrity"]["archive"]}
    dataset = dashboard.ROOT / "data/kolektorsdd"
    manifest = read(dataset / "manifest.json")
    sources = {row["id"]: row for row in manifest["items"]}
    assert len(indexed) == len(inputs) == len(sources) == 399
    assert {item["source"]["id"] for item in inputs} == sources.keys()
    edge = {r["id"]: r for r in trace["edge"]}
    stamps, shared, images = {}, defaultdict(list), 0
    quality.init_db(database)
    with quality.db(database) as connection:
        for row in inputs:
            source = row["source"]
            assert sources[source["id"]] == source
            key = "/".join(("B", row["camera"], trace["batch"], str(row["seq"])))
            archived = indexed[key]
            assert archived["source"] == dict(dataset="KolektorSDD", **{k: source[k] for k in ("id","sha256","mask_sha256")})
            assert archived["stage"] == "complete"
            image = (dataset / source["file"]).read_bytes()
            mask = dataset / source["mask"]
            assert len(image) == source["bytes"] and hashlib.sha256(image).hexdigest() == source["sha256"]
            assert hashlib.sha256(mask.read_bytes()).hexdigest() == source["mask_sha256"]
            with Image.open(mask) as annotation, Image.open(dataset / source["file"]) as photo:
                assert photo.format == "JPEG" and annotation.size == photo.size == (source["width"], source["height"])
                box = annotation.convert("L").getbbox()
            assert (list(box) if box else None) == source["defect_bbox"]
            assert archived["verdict"] == source["verdict"] == ("NG" if box else "OK")
            assert archived["has_image"] == bool(box)
            digest = source["sha256"] if box else None
            assert trace["integrity"]["origin_sha256"][key] == archived["sha256"] == digest
            meta = {k: archived[k] for k in quality.RECORD_FIELDS | {"source"}}
            assert quality.record_id(meta) == key
            connection.execute("INSERT INTO records(id,batch,metadata,image,sha,created) VALUES(?,?,?,?,?,?)",
                               (key,trace["batch"],quality.canonical_metadata(meta),image if box else None,digest,
                                archived["metadata_received_at"]))
            shared[source["sha256"]].append((key, source))
            images += bool(box)
            stamps[key] = {"edge_ack": edge[key]["metadata_ack"],
                           **{site + "_seen": trace["observer"][site]["found"][key]["at"] for site in ("hq","branch")}}
    assert images == 52
    assert trace["integrity"]["verified"] == images and trace["integrity"]["industrial_sources_matched"]
    checks = []
    for group in shared.values():
        if len({r["mask_sha256"] for _, r in group}) > 1 and all(r["verdict"] == "NG" for _,r in group):
            checks.extend({"key": k, "source": r["id"], "crop": crop_size(r)} for k,r in group)
    audit = dict(batch=trace["batch"], views=len(indexed), images=images, jpeg_hashes=len(shared),
                 original_camera_bytes=trace["integrity"]["original_camera_bytes"],
                 archived_bytes=sum(r["bytes"] for r in sources.values() if r["verdict"] == "NG"),
                 duplicate_images_different_annotations=checks, attribution=manifest["attribution"],
                 license=manifest["license"], source=manifest["source"], license_url=manifest["license_url"],
                 verification="all original JPEG and BMP digests, dimensions, labels, bounds, keys, and archived source references")
    return stamps, audit


def run_checks(options):
    with tempfile.TemporaryDirectory(prefix="mvq-ro-ui-") as temp:
        db = Path(temp) / "captured.sqlite"
        stamps, audit = materialize(db, options.run)
        final = read(options.run / "dashboard-samples.json")[-1]
        assert final["archive"]["complete"] == audit["views"]
        assert final["archive"]["images"] == audit["images"]
        archive = quality.listener("127.0.0.1", 0, quality.archive_handler(db, 8445, ""))
        archive_origin = "http://127.0.0.1:" + str(archive.server_port)
        local_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def query(path):
            with local_http.open(archive_origin + path, timeout=3) as reply:
                return reply.read()

        def snapshot(batch="", pinned=""):
            world = copy.deepcopy(final)
            world["archive"], recent, world["batch_status"] = dashboard.archive_state(batch, pinned)
            for row in recent:
                row["times"] = stamps[row["id"]]
                row["industrial_sample"] = dashboard.industrial_samples()[row["source"]["id"]]
            world["recent"] = recent
            if batch and batch != audit["batch"]:
                world["edge"], world["events"] = {}, []
            return world

        dashboard.query_archive = query
        dashboard.live_state = snapshot
        site = quality.listener("127.0.0.1", 0, dashboard.handler)
        for server in (archive, site):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        env = dict(os.environ, MVQ_DASHBOARD_ORIGIN="http://127.0.0.1:" + str(site.server_port),
                   MVQ_UI_DEEP_KEYS=json.dumps(audit["duplicate_images_different_annotations"]))
        try:
            result = subprocess.run([options.node, dashboard.ROOT / "check-dashboard.cjs",
                                    audit["batch"], options.output], env=env, check=True, timeout=160,
                                    stdout=subprocess.PIPE, encoding="utf-8")
        finally:
            for server in (site, archive):
                server.shutdown()
                server.server_close()
        audit["browser"] = [json.loads(line) for line in result.stdout.splitlines()]
        audit["query_source"] = "isolated localhost read-only archive endpoint populated from recorded rows and digest-verified JPEGs"
        (options.output / "audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
        print(audit["batch"], audit["views"], audit["images"], "PASS")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--node", default="node")
    run_checks(parser.parse_args())
