"""Verify online migration and queue accounting on an isolated edge database."""
import hashlib
import json
import tempfile
from pathlib import Path
import quality


def run(path):
    quality.init_db(path, edge=True)
    with quality.db(path) as conn:
        conn.execute("DROP INDEX pending_images_by_time")
    states = {}

    def check(name, expected):
        with quality.db(path) as conn:
            records = conn.execute("SELECT sha,image,image_ack FROM records NOT INDEXED")
            oracle = sum(len(blob or b"") for sha, blob, ack in records if sha is not None and ack is None)
            assert quality.pending_image_bytes(conn) == oracle == expected, name
            states[name] = oracle

    def add(seq, blob):
        meta = dict(site="B", camera="CAM01", batch="QueueIndex", seq=seq, verdict="OK" if blob is None else "NG",
                    sha256=None if blob is None else hashlib.sha256(blob).hexdigest())
        return quality.enqueue_frame(path, meta, blob, reserve=0, budget=1000)

    check("empty_before_migration", 0)
    add(1, None)
    add(2, b"")
    add(3, b"abcd")
    add(4, b"123456789")
    check("loaded_before_migration", 13)
    quality.init_db(path, edge=True)
    quality.init_db(path, edge=True)
    check("migrated_old_rows", 13)
    add(3, b"abcd")
    check("retried_before_ack", 13)
    with quality.db(path) as conn:
        conn.execute("UPDATE records SET metadata_ack=10 WHERE batch='QueueIndex'")
        conn.execute("UPDATE records SET attempts=attempts+1 WHERE id LIKE '%/4'")
    check("metadata_ack_and_image_retry", 13)
    with quality.db(path) as conn:
        conn.execute("UPDATE records SET image_ack=0 WHERE id LIKE '%/3'")
    add(3, b"abcd")
    check("zero_timestamp_and_duplicate", 9)
    with quality.db(path) as conn:
        conn.execute("UPDATE records SET image=NULL WHERE id LIKE '%/4'")
    check("null_payload_with_digest", 0)
    with quality.db(path) as conn:
        conn.execute("UPDATE records SET image=? WHERE id LIKE '%/4'", (b"123456789",))
    check("payload_repopulated", 9)
    with quality.db(path) as conn:
        conn.execute("UPDATE records SET image_ack=15 WHERE sha IS NOT NULL AND image_ack IS NULL")
    check("all_acked", 0)
    return states


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        print(json.dumps(run(Path(folder) / "edge.sqlite"), indent=2))
