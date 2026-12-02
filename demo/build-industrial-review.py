"""Package actual browser telemetry and the corresponding verified KSDD images for offline review."""
import argparse
import base64
import hashlib
import json
from pathlib import Path

DEMO = Path(__file__).resolve().parent


def build(run_dir, output):
    frames = json.loads((run_dir / "dashboard-samples.json").read_text(encoding="utf-8"))
    case = json.loads((run_dir / "cases/show/attempt-01/result.json").read_text(encoding="utf-8"))
    if not frames or not case["pass"] or case["dataset"] != "kolektorsdd":
        raise ValueError("A completed industrial run and its recorded dashboard samples are required.")
    if any(b["captured_at"] < a["captured_at"] for a, b in zip(frames, frames[1:])):
        raise ValueError("Captured timestamps are out of order.")
    data_dir = DEMO / "data/kolektorsdd"
    items = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))["items"]
    sources = {r["id"]: r for r in items}
    images = {}
    for f in frames:
        for record in f["recent"]:
            if record["batch"] != case["batch"]:
                raise ValueError("Unexpected batch in captured telemetry.")
            if record.get("has_image"):
                sha = record["sha256"]
                source = sources[record["source"]["id"]]
                if sha != source["sha256"] or record["source"]["mask_sha256"] != source["mask_sha256"]:
                    raise ValueError("Source image or annotation hash differs from the original.")
                if sha in images:
                    continue
                data = (data_dir / source["file"]).read_bytes()
                if hashlib.sha256(data).hexdigest() != sha:
                    raise ValueError("Original image and archived source reference differ.")
                images[sha] = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
    if not images or not any(f.get("archive", {}) and f["archive"].get("complete")==case["records"]
                             and f["archive"].get("images")==case["hashes"] for f in frames):
        raise ValueError("Missing verified images or final complete snapshot.")
    review = json.dumps(dict(batch=case["batch"], frames=frames, images=images), separators=(",",":"),
                        ensure_ascii=False).replace("<", "\\u003c")
    page = (DEMO / "dashboard.html").read_text(encoding="utf-8")
    css = (DEMO / "dashboard.css").read_text(encoding="utf-8")
    page = page.replace('<link rel="stylesheet" href="dashboard.css">', "<style>" + css + "</style>")
    page = page.replace("</head>", "<script>window.capturedRun=" + review + "</script></head>", 1)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8")
    print(f"{case['batch']}: {len(frames)} captured states, {len(images)} verified original JPEGs.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("output", type=Path)
    options = parser.parse_args()
    build(options.run_dir, options.output)
