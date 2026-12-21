"""Matrix 03, reverse event order. Local model only, no WAN or HQ connections.

Run python -B demo/v4/pre_cut.py to reproduce and compare the archived result.
The first --record creates the adjacent JSON without replacing any prior record.
"""
import argparse
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from edge import digest
from edge_test import BAD, GOOD, OfflineModel, inspect

RESULT = Path(__file__).with_suffix(".json")
REASONS = ("peer_offline", "peer_facts_pending", "peer_risk_held")
LOT = "common"


def one(root, index):
    run = f"BeforeCut{index+1:02}"
    model = OfflineModel(root, run)
    risk, requester = [model.sites[s] for s in ("ab" if index % 2 == 0 else "ba")]
    key = risk.key(LOT)
    assert key == requester.key(LOT)
    assert risk.freeze() == requester.freeze()

    # A local OK has already been acknowledged. No rejection can be attributed
    # to an unsent requester-side inspection or to a local hold.
    assert inspect(requester, LOT, GOOD)["predicted_verdict"] == "OK"
    assert requester.sync() == {"sent": 2, "pending": 0}
    assert inspect(risk, LOT, BAD)["predicted_verdict"] == "NG"
    before = model.peer(risk.site, run, LOT)
    assert not model.muted and before["state"]["held"] and before["pending"] == 2
    assert all(r["ack"] is None and r["id"] not in model.journal for r in risk.facts())
    assert model.risk(key)["risk"] == 0
    initial = len(model.journal)

    observed = []
    for stage, reason in enumerate(REASONS):
        model.muted = stage == 0
        if stage == 1:
            # Clear only the previous refusal. Leave the remote NG unsent.
            assert len(model.journal) == initial
            assert requester.sync() == {"sent": 1, "pending": 0}
        elif stage == 2:
            assert requester.sync() == {"sent": 1, "pending": 0}
            assert risk.sync() == {"sent": 2, "pending": 0}
            assert all(model.get(r["id"])["body"]["supplier"] == key for r in risk.facts())
        remote = risk.state(LOT)
        here = requester.state(LOT)
        assert remote["state"]["held"] and remote["chain"] == before["chain"]
        assert here["pending"] == 0 and here["state"]["original"]["review"] == "OK"
        assert not here["state"]["held"] and not here["state"]["dispatch"]
        pending = remote["pending"]
        version = model.risk(key)["risk"]
        assert (pending, version) == ((0, 2) if stage == 2 else (2, 0))
        # Each evaluation uses a distinct request. Retrying an existing denial
        # would return its old result without evaluating the new network state.
        reply = requester.ship(LOT, f"apply{stage+1}")
        assert not reply["allowed"] and not reply["replayed"] and reply["reason"] == reason
        observed.append([pending, version, reply["reason"]])

    assert requester.sync() == {"sent": 1, "pending": 0}
    facts = requester.facts()
    assert [r["kind"] for r in facts] == ["inspection", "review"] + ["blocked"]*3
    assert all(r["ack"] for r in risk.facts()+facts)
    assert len(model.journal) == 8 and not any(k.startswith("ship_") for k in model.journal)
    assert not requester.state(LOT)["state"]["dispatch"]
    return run, risk.site+"->"+requester.site, observed, digest(model.journal)


def main():
    if not __debug__:
        raise SystemExit("Run without -O or PYTHONOPTIMIZE")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", action="store_true")
    args = parser.parse_args()
    rows = []
    for i in range(20):
        with TemporaryDirectory() as folder:
            rows.append(one(Path(folder), i))
    directions = Counter(r[1] for r in rows)
    reasons = Counter(v[2] for row in rows for v in row[2])
    assert directions == {"a->b":10, "b->a":10} and reasons == {r:20 for r in REASONS}
    assert len({r[0] for r in rows}) == len({r[3] for r in rows}) == 20
    assert all(row[2] == rows[0][2] for row in rows)
    result = dict(matrix="03", scope="SQLite, fixed JPEGs and OOF replay. OfflineModel simulates HQ and peer.",
                  lot=LOT, local_ok=GOOD, remote_ng_before_partition=BAD, directions=directions,
                  stages=["disconnected", "reconnected_before_risk_upload", "risk_uploaded"],
                  fields=["risk_site_pending", "mock_hq_risk_version", "refusal"],
                  observed_in_every_run=rows[0][2], blocked=reasons, shipments=0,
                  journal_digest_by_run={row[0]:row[3] for row in rows})
    if args.record:
        with RESULT.open("x", encoding="utf8") as out:
            json.dump(result, out, indent=1)
            out.write("\n")
    else:
        if json.loads(RESULT.read_bytes()) != result:
            raise ValueError("Archived pre-cut regression differs from this run")
    print(f"03 pre-cut offline model: {len(rows)} runs, {sum(reasons.values())} blocks, 0 dispatches")


if __name__ == "__main__":
    main()
