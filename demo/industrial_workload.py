"""Deterministic network replay of original KolektorSDD camera JPEGs and supplied mask labels."""

import argparse
import base64
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import random
import tempfile


MANIFEST = Path(__file__).resolve().parent / "data" / "kolektorsdd" / "manifest.json"
CACHE = Path("/var/cache/mvq-kolektorsdd")


def sha(data):
    return hashlib.sha256(data).hexdigest()


@lru_cache(maxsize=1)
def catalog():
    raw = MANIFEST.read_bytes()
    version = sha(raw)
    cached = CACHE / version / "manifest.json"
    directory = cached.parent if cached.is_file() and cached.read_bytes() == raw else MANIFEST.parent
    value = json.loads(raw)
    rows = {row["id"]: row for row in value["items"]}
    if len(rows) != 399 or sum(row["verdict"] == "NG" for row in rows.values()) != 52:
        raise ValueError("expected the 399 annotated KolektorSDD frames with 52 defect masks")
    return directory, rows, version


def checked_image(row):
    directory, _, _ = catalog()
    blob = (directory / row["file"]).read_bytes()
    if len(blob) != row["bytes"] or not blob.startswith(b"\xff\xd8\xff") or sha(blob) != row["sha256"]:
        raise ValueError("camera source JPEG differs from manifest: " + row["id"])
    return blob


PREDICTIONS = MANIFEST.parents[2] / "evidence" / "v3" / "vision" / "predictions.json"


@lru_cache(maxsize=2)
def decision_catalog(predicted=False):
    _, originals, _ = catalog()
    if not predicted:
        return originals
    rows = {}
    for result in json.loads(PREDICTIONS.read_bytes())["items"]:
        key = result["source_id"]
        original = originals[key]
        if (key in rows or result["source_sha256"] != original["sha256"]
                or result["predicted_verdict"] not in ("OK", "NG")):
            raise ValueError("invalid frozen out-of-fold prediction: " + key)
        rows[key] = dict(original, verdict=result["predicted_verdict"], model_version=result["model_version"])
    if set(rows) != set(originals):
        raise ValueError("incomplete out-of-fold predictions")
    return {k: rows[k] for k in originals}


def make_workload(seed, count, interval, predicted=False):
    rows = decision_catalog(predicted)
    rng = random.Random(seed)
    ordered = []
    while len(ordered) < count:
        block = list(rows.values())
        rng.shuffle(block)
        ordered.extend(block)
    return [{"seq": i + 1, "offset": round(i * interval, 3), "camera": f"CAM{1+i%4:02}",
             "image": i if item["verdict"] == "NG" else None, "source": item}
            for i, item in enumerate(ordered[:count])]


def prepare_batch(workload, batch):
    payloads, hashes, sizes = [], [], []
    for row in workload:
        item = row["source"]
        image = checked_image(item)
        metadata = {"site": "B", "camera": row["camera"], "batch": batch, "seq": row["seq"],
                    "sha256": item["sha256"] if item["verdict"] == "NG" else None}
        payloads.append(json.dumps({"metadata": metadata, "dataset": "KolektorSDD-OOF" if "model_version" in item else "KolektorSDD", "source_id": item["id"],
                                    "image": base64.b64encode(image).decode("ascii")},
                                   separators=(",", ":")).encode())
        hashes.append(item["sha256"])
        sizes.append(len(image))
    return payloads, hashes, sizes


def stage():
    directory, rows, version = catalog()
    final = CACHE / version
    if directory == final:
        print(f"Source cache ready: {directory}")
        return
    CACHE.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=CACHE) as temp:
        target = Path(temp) / "data"
        target.mkdir()
        for row in rows.values():
            for name, checksum in ((row["file"], row["sha256"]), (row["mask"], row["mask_sha256"])):
                content = (directory / name).read_bytes()
                if sha(content) != checksum:
                    raise ValueError("invalid dataset checksum: " + name)
                dest = target / name
                dest.parent.mkdir(exist_ok=True)
                dest.write_bytes(content)
        (target / "manifest.json").write_bytes(MANIFEST.read_bytes())
        target.rename(final)
    print(f"Verified and cached {len(rows)} original JPEGs and masks at {final}")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--stage", required=True, action="store_true", help="verify and cache the source in WSL")
    cli.parse_args()
    stage()
