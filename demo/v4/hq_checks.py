"""Offline HQ regression examples. No namespace, sockets, tokens or service calls.

Run from demo/v4 with python -B hq_checks.py. All edits are made in temporary
copies of archived evidence. Protocol stubs exercise specific branches only.
"""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

import cluster_test
import hq
import hq_audit

ARCHIVE = Path(__file__).resolve().parents[1] / "evidence" / "v4" / "hq"


def check_files(folder, *, trace_only=False):
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        result = hq_audit.verify(folder, trace_only=trace_only)
    if not result:
        raise AssertionError("audit failed")
    return json.loads(stdout.getvalue())


class AuditCases(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        for name in ("protocol.json", "trials.jsonl", "summary.json",
                     "observer.jsonl", "client-readback.json"):
            src = ARCHIVE / "AB10" / name
            (self.folder / name).write_bytes(src.read_bytes())

    def alter(self, name, fn):
        file = self.folder / name
        lines = name.endswith(".jsonl")
        text = file.read_text(encoding="utf8")
        data = [json.loads(line) for line in text.splitlines()] if lines else json.loads(text)
        fn(data)
        changed = "\n".join(map(json.dumps, data)) if lines else json.dumps(data)
        file.write_text(changed + "\n", encoding="utf8")
        with self.assertRaises(AssertionError):
            check_files(self.folder)

    def test_intact_copy(self):
        self.assertEqual(check_files(self.folder)["client_readback"], 64)

    def test_missing_readback_fails_full_audit(self):
        (self.folder / "client-readback.json").unlink()
        with self.assertRaises(AssertionError):
            check_files(self.folder)

    def test_smoke_is_trace_only(self):
        out = check_files(ARCHIVE / "Smoke01", trace_only=True)
        self.assertTrue(out["trace_only"])
        self.assertIsNone(out["client_readback"])

    def test_missing_summary_group(self):
        self.alter("summary.json", lambda d: d.pop("old_live"))

    def test_reordered_ledger(self):
        self.alter("client-readback.json", lambda d: d["events"].reverse())

    def test_changed_extra_payload(self):
        self.alter("client-readback.json", lambda d: d["events"][0]["body"].update(action="changed"))

    def test_corrupted_checkpoint(self):
        self.alter("trials.jsonl", lambda rows: rows[1]["final_head"].update(hash="f" * 64))

    def test_wrong_denial_reason(self):
        self.alter("trials.jsonl", lambda rows: rows[2].update(handoff_blocked=[403, {}]))

    def test_commit_cannot_precede_injection(self):
        def mutate(lines):
            row = next(x for x in lines if x.get("id") == "AB10_lag_off_1_new")
            row["time"] = 0
        self.alter("observer.jsonl", mutate)


class ControlCases(unittest.TestCase):
    def test_previous_nonce_is_not_ready(self):
        # Only a replacement process answering for a previous lease has this
        # combination. The site name alone must not end the readiness wait.
        monitor = cluster_test.Monitor.__new__(cluster_test.Monitor)
        site = dict(site="b", owner="b", online_s=2)
        monitor.http = Mock(side_effect=[(200, dict(site, ready=False)),
                                         (200, dict(site, ready=True))])
        with patch.object(cluster_test.time, "sleep"):
            self.assertTrue(monitor.wait("b")["ready"])
        self.assertEqual(monitor.http.call_count, 2)

    def setUp(self):
        app = self.app = hq.HQ.__new__(hq.HQ)
        app.site, app.nonce = "b", "instance-b"
        app.lock, app.view, app.kv = threading.RLock(), Mock(), Mock()
        self.owner = dict(site="b", nonce=app.nonce, epoch=7)
        self.head = dict(n=42, hash="a" * 64)
        app.kv.read.return_value = self.owner, self.head, 7
        self.doc = dict(epoch=7, head=42, digest=self.head["hash"], approve=True,
                        risk_reconciled=True, evidence_checked=True)
        probe = patch.object(hq, "request", return_value=(200, dict(
            site="a", nonce="instance-a", owner="b", ready=False, epoch=7,
            online_s=3, head=42, digest=self.head["hash"])))
        self.probe = probe.start()
        self.addCleanup(probe.stop)

    def test_incomplete_or_stale_handoff_does_not_issue_transaction(self):
        for change in (dict(approve=False), dict(risk_reconciled=False),
                       dict(evidence_checked=False), dict(epoch=6), dict(head=41),
                       dict(digest="b" * 64)):
            with self.subTest(change=change), self.assertRaises(hq.Reject) as rejected:
                self.app.transfer(dict(self.doc, **change))
            self.assertEqual(rejected.exception.status, 409)
        self.probe.assert_not_called()
        self.app.kv.txn.assert_not_called()

    def test_state_changed_after_probe(self):
        self.app.kv.txn.return_value = None  # Simulate a failed atomic comparison.
        with self.assertRaises(hq.Reject) as rejected:
            self.app.transfer(self.doc)
        self.assertEqual(rejected.exception.status, 409)
        self.assertEqual(self.app.kv.txn.call_count, 1)
        guards, _ = self.app.kv.txn.call_args.args
        self.assertEqual(guards, [hq.match("owner", self.owner), hq.match("epoch", 7),
                                  hq.match("head", self.head)])


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    unittest.main(verbosity=2)
