"""Unit tests for the single-file offline dashboard exporter."""
from __future__ import annotations

import base64
import gzip
import importlib.util
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "tools" / "export_offline_dashboard.py"
_SPEC = importlib.util.spec_from_file_location("export_offline_dashboard", _SCRIPT_PATH)
assert _SPEC and _SPEC.loader
_EXP = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_EXP)


def _create_synthetic_run(root: Path, *, chat_count: int = 1050) -> Path:
    run_dir = root / "synth-run" / "run"
    (run_dir / "artifacts").mkdir(parents=True)
    (run_dir / "reports").mkdir(parents=True)
    (run_dir / "memory" / "team").mkdir(parents=True)
    (run_dir / "workspaces" / "player1" / "memory" / "private").mkdir(parents=True)
    (run_dir / "workspaces" / "observer" / "memory" / "private").mkdir(parents=True)

    (run_dir / "memory" / "team" / "PINNED.md").write_text(
        "# Team Plan\nPortal at (10, 64, 20)\n", encoding="utf-8"
    )
    (run_dir / "workspaces" / "player1" / "memory" / "private" / "notes.md").write_text(
        "player1 personal notes\n", encoding="utf-8"
    )
    (run_dir / "workspaces" / "observer" / "memory" / "private" / "notes.md").write_text(
        "cursor seen = 100\n", encoding="utf-8"
    )
    (run_dir / "manifest.json").write_text(
        json.dumps({
            "run_id": "synth-run",
            "created_at": "2026-12-28T00:00:00+00:00",
            "config": {
                "experiment": {"name": "synth-run", "profile": "paper_aligned"},
                "agents": {"ids": ["player1", "player2"]},
                "runtime": {"mode": "minecraft"},
                "model": {"kind": "codex", "model": "test-model"},
            },
        }),
        encoding="utf-8",
    )

    big_report = {
        "run_status": "succeeded",
        "event_count": chat_count + 5,
        "padding": "x" * 600_000,  # exceeds legacy 512 KB cap
    }
    (run_dir / "reports" / "report.json").write_text(json.dumps(big_report), encoding="utf-8")
    (run_dir / "reports" / "report.md").write_text("# Synth Report\nAll good.\n", encoding="utf-8")

    db_path = run_dir / "events.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("""
        CREATE TABLE events (
            event_seq INTEGER PRIMARY KEY,
            kind TEXT NOT NULL,
            actor_id TEXT,
            source TEXT,
            received_at TEXT,
            world_epoch INTEGER,
            runtime_epoch INTEGER,
            execution_id TEXT,
            model_call_id TEXT,
            payload_json TEXT,
            monotonic_elapsed_ms INTEGER
        )
    """)
    conn.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value_json TEXT)")
    conn.execute("CREATE TABLE submissions (agent_id TEXT, request_id TEXT, value_json TEXT)")

    conn.execute("INSERT INTO state VALUES ('status', ?)", (json.dumps("succeeded"),))
    conn.execute("INSERT INTO state VALUES ('world_epoch', '0')")
    conn.execute("INSERT INTO state VALUES ('active_wall_seconds', '120.5')")

    seq = 1
    conn.execute(
        "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (seq, "run_started", "supervisor", "harness", "2026-12-28T00:00:00+00:00", 0, 1, None, None, "{}", 0),
    )
    seq += 1

    # Add >1,000 bot_chat messages with distinct timestamps so dedup preserves all of them.
    for i in range(chat_count):
        hour = i // 3600
        minute = (i % 3600) // 60
        second = i % 60
        ts = f"2026-12-28T{hour:02d}:{minute:02d}:{second:02d}+00:00"
        payload = json.dumps({"payload": ["player1", f"msg #{i} help at (10,64,20)"]})
        conn.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (seq, "bot_chat", "player1", "bot_client", ts, 0, 1, None, None, payload, i * 1000),
        )
        seq += 1

    # Add a server_log_segment containing one verified chat overriding a duplicate client chat.
    seg_doc = {
        "complete": True,
        "events": [{
            "kind": "chat",
            "actor_id": "player2",
            "message": "server verified hello",
            "source_time": "2026-12-28T01:00:00+00:00",
            "source": {"file": "latest.log", "line": 12},
        }],
    }
    seg_bytes = json.dumps(seg_doc).encode("utf-8")
    import hashlib
    seg_hash = hashlib.sha256(seg_bytes).hexdigest()
    (run_dir / "artifacts" / seg_hash).write_bytes(seg_bytes)
    conn.execute(
        "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (seq, "server_log_segment", "server_collector", "server", "2026-12-28T01:00:01+00:00", 0, 1, None, None,
         json.dumps({"artifact_sha256": seg_hash}), 3600000),
    )
    seq += 1
    conn.execute(
        "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (seq, "bot_chat", "player1", "bot_client", "2026-12-28T01:00:00+00:00", 0, 1, None, None,
         json.dumps({"payload": ["player2", "server verified hello"]}), 3600000),
    )
    seq += 1

    # Add one program submission with a source code artifact
    src_code = "return 'hello offline';\n".encode("utf-8")
    src_hash = hashlib.sha256(src_code).hexdigest()
    (run_dir / "artifacts" / src_hash).write_bytes(src_code)
    conn.execute(
        "INSERT INTO submissions VALUES (?,?,?)",
        ("player1", "req-1", json.dumps({
            "execution_id": "exec-1",
            "request_id": "req-1",
            "status": "succeeded",
            "source_ref": {"sha256": src_hash},
            "submitted_at": "2026-12-28T00:01:00+00:00",
            "started_at": "2026-12-28T00:01:00+00:00",
            "finished_at": "2026-12-28T00:01:02+00:00",
            "result": {"ok": True},
        })),
    )

    conn.commit()
    conn.close()
    return run_dir


class OfflineDashboardExportTests(unittest.TestCase):
    def test_safe_inline_escapes_script_and_style(self):
        self.assertEqual(_EXP._safe_inline_js("a</script>b</SCRIPT>c"), r"a<\/script>b<\/SCRIPT>c")
        self.assertEqual(_EXP._safe_inline_css("a</style>b"), r"a<\/style>b")

    def test_transform_dashboard_js_applies_offline_patches(self):
        raw_js = (_REPO_ROOT / "src" / "minecraft_harness" / "static" / "dashboard.js").read_text(encoding="utf-8")
        out = _EXP.transform_dashboard_js(raw_js)
        self.assertIn("window.__START_DASHBOARD__ = function()", out)
        self.assertIn("window.__OFFLINE_MODE__ ? 'http://offline.local' : location.origin", out)
        self.assertIn("if (text.length > 16000000)", out)
        self.assertNotIn("if (text.length > 512000)", out)
        self.assertNotIn(".slice(-240))", out)
        self.assertIn("chat-load-all", out)
        self.assertNotIn("img.src = '/figure-assets/", out)
        self.assertNotIn("img.src = '/ui-assets/", out)
        self.assertNotIn("pageIcon.style.backgroundImage = 'url(/ui-assets/", out)

    def test_unbounded_chat_extraction_and_server_priority_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = _create_synthetic_run(Path(tmp), chat_count=1050)
            chats, meta = _EXP.extract_complete_chats(run_dir)
            # 1050 distinct client chats + 1 server-verified chat (client duplicate merged!)
            self.assertEqual(len(chats), 1051)
            self.assertTrue(meta["completeness"]["history_complete"])
            self.assertEqual(meta["completeness"]["deduplication_scope"], "full_session_archive")
            sv = [c for c in chats if c["message"] == "server verified hello"]
            self.assertEqual(len(sv), 1)
            self.assertEqual(sv[0]["verification"], "server_normalized")
            self.assertEqual(sv[0]["duplicate_deliveries"], 1)

    def test_end_to_end_export_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = _create_synthetic_run(Path(tmp), chat_count=1010)
            out_html = Path(tmp) / "offline.html"
            res = _EXP.export_offline_dashboard(run_dir, out_html, include_world=False)
            self.assertTrue(out_html.is_file())
            self.assertEqual(res["counts"]["chats"], 1011)
            self.assertEqual(res["counts"]["memory_files"], 3)
            self.assertEqual(res["counts"]["programs"], 1)
            self.assertGreaterEqual(res["counts"]["artifacts"], 1)

            doc = out_html.read_text(encoding="utf-8")
            self.assertNotRegex(doc, r'(?:src|href)=["\']/(?:ui-assets|figure-assets)/')
            self.assertNotRegex(doc, r"url\(\s*['\"]?/(?:ui-assets|figure-assets)/")
            self.assertNotRegex(doc, r'<(?:script|link|img)[^>]+(?:src|href)=["\']https?://')
            self.assertIn("window.__OFFLINE_DEFER_BOOT__=true;", doc)

            m = re.search(r'<script id="offline-bundle-gz" type="application/octet-stream">(.*?)</script>', doc, re.S)
            self.assertIsNotNone(m)
            bundle = json.loads(gzip.decompress(base64.b64decode(m.group(1))).decode("utf-8"))
            self.assertEqual(len(bundle["chats"]), 1011)
            self.assertEqual(len(bundle["memory_files"]), 3)
            self.assertGreater(len(bundle["report_json_text"]), 512_000)
            self.assertTrue(any("hello offline" in v["content"] for v in bundle["artifacts"].values()))


if __name__ == "__main__":
    unittest.main()
