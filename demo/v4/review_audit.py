"""Check the separate post-fix campaign without pooling its results with AB10."""
import argparse
import json
from pathlib import Path
import edge_audit as edge
from edge_audit import require


def main():
    if not __debug__:
        raise SystemExit("run without -O")
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--manifest-only", action="store_true")
    cli.add_argument("--extract", action="store_true", help="Read live lab for the original run only")
    args = cli.parse_args()
    if args.extract and args.manifest_only:
        cli.error("Extraction requires the source files")
    edge._manifest_only = args.manifest_only
    data = Path(__file__).resolve().parents[1] / "evidence" / "v4"
    raw = json.loads((data / "ReviewEdge.json").read_bytes())
    groups = {}
    cases = raw["rounds"]
    require(raw["planned"] == raw["passed"] == len(cases) == 20, "partial campaign")
    for i, row in enumerate(cases, 1):
        require(row["run"] == f"ReviewEdge{i}" and row["success"], "invalid run")
        groups[row["run"]] = row["other_site"] + "c"
    lower = cases[0]["timeline"][1]["result"]["ack"]
    upper = max(item["ack"]["revision"] for item in cases[-1]["timeline"][-1]["result"])
    target = data / "ReviewEdgeSnapshot.json"
    saved = (edge.collect(lower, upper, groups, edge.RUNTIME) if args.extract
             else json.loads(target.read_bytes()))
    require(saved["previous"]["n"] == lower-1 and saved["records"][-1]["n"] == upper, "coverage")
    ledger = edge.audit_ledger(saved)
    require(len(ledger) == upper-lower+1 == 720 and len(saved["archived"]) == 80, "wrong totals")
    refs = {v["source_id"]:v for v in json.loads((edge.MODELS / "oof.json").read_bytes())["items"]}
    for src in edge.SOURCES:
        require(edge.source_pair(src)[0] == refs[src]["source_sha256"], "source mismatch")
    counts, _, directions = edge.check_cases(cases, groups, saved, ledger, refs)
    if args.extract:
        with target.open("x", encoding="utf8") as out:
            out.write(edge.encode(saved) + "\n")
    print(json.dumps(dict(counts=counts, directions=directions, events=len(ledger),
                          verified_copies=len(saved["archived"]), interval=[lower, upper])))


if __name__ == "__main__":
    main()
