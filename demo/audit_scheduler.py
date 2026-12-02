"""Reconstruct recovery-queue shares from the original single-sender event stream."""

import argparse
import json
from pathlib import Path


def check_round(folder):
    source = json.loads((folder / "trace.json").read_text(encoding="utf-8"))
    rows = source["edge"]
    receipts = {}
    for line in (folder / "producer.jsonl").read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        if "id" in event and "end" in event:
            receipts[event["id"]] = event["end"]
    boundaries = [event for event in source["dispatch"] if event["kind"] == "metadata_recovery_boundary"]
    recovery = next(phase["end"] for phase in source["phases"] if phase["name"] == "backup")
    primary_restore = next(phase["start"] for phase in source["phases"] if phase["name"] == "returned")
    boundary = next(event["cutoff"] for event in boundaries if event["cutoff"] >= recovery)
    ack_times = {row["id"]: row["metadata_ack"] for row in rows}
    selected = None
    new_successes = competing = single_queue = failures = 0
    violations, overlaps, example, backup_services = [], [], [], []
    previous_sender_at = 0
    confirmed_competing = 0
    # This lab uses one metadata sender. Its ACK and dispatch events are in program order.
    for event in source["dispatch"]:
        kind = event["kind"]
        earliest_selection = previous_sender_at
        if kind == "metadata_dispatch" or (kind in ("ack", "retry") and event.get("part") == "metadata"):
            previous_sender_at = event["at"]
        if kind == "ack" and event.get("part") == "metadata" and selected and selected["id"] == event["id"]:
            new_successes = min(3, new_successes + 1) if selected["cohort"] == "new" else 0
            if ack_times[selected["id"]] < primary_restore:
                backup_services.append((selected["at"], ack_times[selected["id"]], selected["cohort"]))
            selected = None
        elif kind == "retry" and event.get("part") == "metadata" and selected and selected["id"] == event["id"]:
            failures += 1
            selected = None
        elif kind == "metadata_dispatch" and event["cutoff"] == boundary:
            selected = event
            at = event["at"]
            waiting = sorted((row for row in rows if row["created"] <= at < row["metadata_ack"]),
                             key=lambda row: (row["created"], row["id"]))
            old = [row for row in waiting if row["created"] <= boundary]
            new = [row for row in waiting if row["created"] > boundary]
            if old and new:
                competing += 1
                expected = "new" if new_successes < 3 else "old"
                if len(example) < 8:
                    example.append({"id": event["id"], "cohort": event["cohort"], "at": at,
                                    "waiting_old": len(old), "waiting_new": len(new)})
            else:
                single_queue += 1
                expected = "old" if old else "new"
            queue = new if expected == "new" else old
            # Acquisition timestamp is taken inside the INSERT transaction, before COMMIT.
            # The camera's successful response supplies an upper bound on that COMMIT.
            # A prior sender log precedes this single worker's next SELECT. The selected
            # row itself was necessarily committed. Bounds leave overlapping writes open.
            committed = [r for r in waiting if r["id"] == event["id"] or receipts.get(r["id"], float("inf")) <= earliest_selection]
            definite_old = [r for r in committed if r["created"] <= boundary]
            definite_new = [r for r in committed if r["created"] > boundary]
            confirmed_competing += bool(definite_old and definite_new)
            if expected != event["cohort"] or not queue or queue[0]["id"] != event["id"]:
                item = {"at": at, "actual": event["id"], "cohort": event["cohort"],
                        "expected": queue[0]["id"] if queue else None, "expected_cohort": expected,
                        "earliest_selection": earliest_selection}
                preferred = (definite_new or definite_old) if new_successes < 3 else (definite_old or definite_new)
                if preferred and preferred[0]["id"] == event["id"] and queue and queue[0]["id"] in receipts:
                    item.update(expected_created=queue[0]["created"], expected_camera_receipt=receipts[queue[0]["id"]])
                    overlaps.append(item)
                else:
                    violations.append(item)
    throughput = None
    if backup_services:
        start, end = backup_services[0][0], backup_services[-1][1]
        seconds = end - start
        arrivals = sum(start <= row["created"] <= end for row in rows)
        fresh = sum(cohort == "new" for _, _, cohort in backup_services)
        throughput = {"start": start, "end": end, "seconds": round(seconds, 4),
                      "new_arrivals": arrivals, "new_acks": fresh, "old_acks": len(backup_services) - fresh,
                      "new_arrivals_per_s": round(arrivals / seconds, 3),
                      "metadata_acks_per_s": round(len(backup_services) / seconds, 3)}
    return {"batch": source["batch"], "routing": source["routing"], "recovered_at": boundary,
            "competing_dispatches": competing, "single_queue_dispatches": single_queue,
            "confirmed_competing": confirmed_competing, "overlapping_enqueue": overlaps,
            "failed_dispatches": failures, "violations": violations, "first_competing_dispatches": example,
            "backup_only_service_interval": throughput}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    rounds = []
    summary = json.loads((args.run / "summary.json").read_text(encoding="utf-8"))
    for value in summary["completed"]:
        if value["scenario"] == "factorial" and value["scheduler"] == "weighted":
            case_path = args.run / value["evidence"]
            case = json.loads((case_path / "result.json").read_text(encoding="utf-8"))
            if not case["pass"] or case["batch"] != value["batch"]:
                raise ValueError("Selected case has not passed or its batch differs: " + value["evidence"])
            audited = check_round(case_path)
            audited["evidence"] = value["evidence"]
            rounds.append(audited)
    report = {"run_id": args.run.name, "rounds": rounds,
              "competing_dispatches": sum(r["competing_dispatches"] for r in rounds),
              "confirmed_competing": sum(r["confirmed_competing"] for r in rounds),
              "overlapping_enqueue": sum(len(r["overlapping_enqueue"]) for r in rounds),
              "violations": sum(len(r["violations"]) for r in rounds)}
    enough = len(rounds) == 10 and all(r["confirmed_competing"] for r in rounds)
    report["pass"] = bool(enough and not report["violations"] and not report["overlapping_enqueue"])
    report["status"] = ("pass" if report["pass"] else "indeterminate_at_overlapping_enqueue"
                        if enough and not report["violations"] else "failed")
    data = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(data + "\n", encoding="utf-8")
    else:
        print(data)
    raise SystemExit(1 if report["status"] == "failed" else 0)


if __name__ == "__main__":
    main()
