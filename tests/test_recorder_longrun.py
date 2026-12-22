import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from minecraft_harness.recorder import Recorder, StorageLimitError, TransportGapError


class RecorderLongRunTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.recorder = Recorder(self.root, run_id="fixture-run")
        self.addCleanup(self.recorder.close)

    def event(self, cursor, kind="bot_chat", **changes):
        return {"cursor": cursor, "session_id": "session-a", "run_id": "fixture-run",
                "kind": kind, "payload": {"text": f"message-{cursor}"}, **changes}

    def reopen(self):
        self.recorder.close()
        self.recorder = Recorder(self.root, run_id="fixture-run")
        self.addCleanup(self.recorder.close)

    def test_transport_batch_is_durable_before_ack_and_replayed_batch_is_noop(self):
        batch = [self.event(1), self.event(2, "runtime_reset")]
        self.assertEqual(self.recorder.ingest_transport("alice", "session-a", batch), 2)
        events = list(self.recorder.all_events())
        players = self.recorder.player_events("alice")
        self.assertEqual([event["kind"] for event in players], ["chat", "runtime_reset"])
        self.assertEqual(len(events), 4)
        self.reopen()
        self.assertEqual(self.recorder.transport_cursor("alice", "session-a"), 2)
        self.assertEqual(self.recorder.ingest_transport("alice", "session-a", batch), 2)
        self.assertEqual(list(self.recorder.all_events()), events)
        self.assertEqual(self.recorder.player_events("bob"), [])

    def test_gap_rolls_back_entire_batch_including_execution_and_player_indexes(self):
        first = self.event(1, "execution_finished", payload={"record": {"execution_id": "exec-1", "status": "succeeded"}})
        with self.assertRaises(TransportGapError):
            self.recorder.ingest_transport("alice", "session-a", [first, self.event(3)])
        self.assertEqual(self.recorder.transport_cursor("alice", "session-a"), 0)
        self.assertEqual(list(self.recorder.all_events()), [])
        self.assertIsNone(self.recorder.execution("alice", "exec-1"))
        self.assertEqual(self.recorder.player_events("alice"), [])
        self.assertEqual(self.recorder.ingest_transport("alice", "session-a", [first, self.event(2)]), 2)

    def test_mixed_session_or_storage_failure_never_advances_ack_cursor(self):
        with self.assertRaises(TransportGapError):
            self.recorder.ingest_transport("alice", "session-a", [self.event(1), self.event(2, session_id="session-b")])
        self.assertEqual(self.recorder.latest_event_seq(), 0)
        self.recorder.limits["max_artifact_bytes"] = 1
        with self.assertRaises(StorageLimitError):
            self.recorder.ingest_transport("alice", "session-a", [self.event(1, payload={"source": "return 2"})])
        self.assertEqual(self.recorder.transport_cursor("alice", "session-a"), 0)
        self.assertEqual(self.recorder.latest_event_seq(), 0)

    def test_submission_sequence_and_identity_are_atomic_and_survive_restart(self):
        self.recorder.limits["max_event_bytes"] = 1
        with self.assertRaises(StorageLimitError):
            self.recorder.reserve_submission("alice", "request-a", "digest-a", {"status": "unknown"})
        self.assertIsNone(self.recorder.submission("alice", "request-a"))
        self.assertEqual(self.recorder.get_state("program_sequence:alice", 0), 0)
        self.recorder.limits.clear()
        record, fresh = self.recorder.reserve_submission("alice", "request-a", "digest-a", {"status": "unknown"})
        self.assertTrue(fresh)
        self.assertEqual(record["request_sequence"], 1)
        self.reopen()
        duplicate, fresh = self.recorder.reserve_submission("alice", "request-a", "digest-a", {"status": "would-reexecute"})
        self.assertFalse(fresh)
        self.assertEqual(duplicate, record)
        self.assertEqual(self.recorder.latest_event_seq(), 1)
        second, _ = self.recorder.reserve_submission("alice", "request-b", "digest-b", {"status": "unknown"})
        self.assertEqual(second["request_sequence"], 2)
        with self.assertRaises(ValueError):
            self.recorder.reserve_submission("alice", "request-a", "different", {})

    def test_concurrent_submission_sequences_are_unique_and_duplicate_is_one_admission(self):
        def submit(index):
            return self.recorder.reserve_submission("alice", str(index), str(index), {"status": "unknown"})
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, [index // 2 for index in range(80)]))
        self.assertEqual(sum(fresh for _, fresh in results), 40)
        self.assertEqual({record["request_sequence"] for record, _ in results}, set(range(1, 41)))
        self.assertEqual(self.recorder.latest_event_seq(), 40)

    def test_state_and_corresponding_audit_event_commit_or_rollback_together(self):
        self.recorder.set_state("budget", {"calls": 0})
        with patch.object(self.recorder, "_insert", side_effect=StorageLimitError("disk full")):
            with self.assertRaises(StorageLimitError):
                self.recorder.state_event("budget", {"calls": 1}, "model_admitted", {"reservation_id": "r"})
        self.assertEqual(self.recorder.get_state("budget"), {"calls": 0})
        self.assertEqual(self.recorder.latest_event_seq(), 0)

    def test_ingest_transport_offloads_oversized_execution_logs_and_result(self):
        import json

        logs = [{"level": "log", "message": f"entry-{i:04d} " + ("x" * 70)} for i in range(4000)]
        result = {"blob": "y" * 250_000, "items": list(range(100))}
        record = {
            "execution_id": "exec-big-1",
            "request_id": "req-big-1",
            "status": "succeeded",
            "logs": logs,
            "result": result,
        }
        batch = [
            self.event(1, "execution_succeeded", payload={"record": record}),
        ]
        # Must stay well below default max_event_bytes (4 MiB) and offload both logs & result.
        self.assertEqual(self.recorder.ingest_transport("alice", "session-a", batch), 1)

        # Caller's original dict must not be mutated.
        self.assertEqual(len(record["logs"]), 4000)
        self.assertEqual(record["result"], result)

        events = list(self.recorder.all_events())
        self.assertEqual(len(events), 1)
        stored_rec = events[0]["payload"]["payload"]["record"]
        self.assertTrue(stored_rec["logs_truncated_in_ledger"])
        self.assertEqual(stored_rec["logs_total_count"], 4000)
        self.assertEqual(len(stored_rec["logs"]), 129)  # 64 head + 1 marker + 64 tail
        self.assertIn("3872 middle log entries offloaded", stored_rec["logs"][64]["message"])
        self.assertTrue(stored_rec["result_truncated_in_ledger"])
        self.assertIn("result offloaded", stored_rec["result"])

        # Same compacted record persisted to executions and submissions tables.
        exec_rec = self.recorder.execution("alice", "exec-big-1")
        self.assertEqual(exec_rec["logs_ref"], stored_rec["logs_ref"])
        self.assertEqual(exec_rec["result_ref"], stored_rec["result_ref"])
        self.assertEqual(len(exec_rec["logs"]), 129)

        # Referenced artifacts deserialize back to the exact original logs and result.
        logs_artifact = self.root / stored_rec["logs_ref"]["path"]
        result_artifact = self.root / stored_rec["result_ref"]["path"]
        self.assertEqual(json.loads(logs_artifact.read_text(encoding="utf-8")), logs)
        self.assertEqual(json.loads(result_artifact.read_text(encoding="utf-8")), result)

        # Oversized individual log messages also stay strictly within max_logs_bytes.
        huge_single_logs = [{"level": "log", "message": "z" * 20_000} for _ in range(10)]
        compacted_huge = self.recorder.compact_execution_record(
            {"execution_id": "exec-big-2", "status": "succeeded", "logs": huge_single_logs},
            max_logs_bytes=16_384,
        )
        self.assertTrue(compacted_huge["logs_truncated_in_ledger"])
        self.assertLessEqual(len(json.dumps(compacted_huge["logs"]).encode("utf-8")), 16_384)
        huge_artifact = self.root / compacted_huge["logs_ref"]["path"]
        self.assertEqual(json.loads(huge_artifact.read_text(encoding="utf-8")), huge_single_logs)

        # Re-compacting an already-compacted record is a no-op.
        self.assertIs(self.recorder.compact_execution_record(stored_rec), stored_rec)
