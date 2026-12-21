"""Read the pinned image manifest or verify original bytes on a full checkout."""
from pathlib import Path
from functools import lru_cache
import hashlib
import json
BASE = Path(__file__).resolve().parents[1] / "data" / "kolektorsdd"

@lru_cache(maxsize=None)
def image_ref(source, manifest_only=False):
    rows=json.loads((BASE/"manifest.json").read_bytes())["items"]
    row,=[r for r in rows if r["id"]==source]
    expected=row["sha256"],row["bytes"]
    if not manifest_only:
        data=(BASE/(source+".jpg")).read_bytes()
        if (hashlib.sha256(data).hexdigest(),len(data)) != expected:
            raise ValueError("Source JPEG differs from the recorded manifest")
    return expected
