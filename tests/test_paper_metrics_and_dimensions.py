"""Comprehensive tests for paper metrics, Vanilla 1.20.4 parsing, Fig 12/13, and multi-dimension 3D rendering."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import sqlite3
import struct
import tempfile
import threading
import unittest
import uuid
import zlib
from unittest.mock import patch

from minecraft_harness import dashboard as dashboard_module
from minecraft_harness.dashboard import create_dashboard, player_positions, world_image
from minecraft_harness.entity_evidence import end_crystal_summary
from minecraft_harness.evaluation.collector import ServerEvidenceCollector
from minecraft_harness.evaluation.logs import DEATH, chat_labels, death_cause, normalize_segment
from minecraft_harness.figures import (
    PAPER_BEHAVIORS,
    PAPER_DEATH_GROUPS,
    STAGE_ORDER,
    _CACHE,
    _CACHE_TIME,
    build_figures,
    figures_for_dashboard,
)
from minecraft_harness.observer.report import build_report
from minecraft_harness.recorder import Recorder, atomic_json
from minecraft_harness.usage import normalize_usage
from minecraft_harness.world_render import (
    WorldRenderError,
    available_dimensions,
    render_world,
    world_fingerprint,
)

from tests.test_world_render import (
    _text,
    chunk_nbt,
    flat_chunk,
    nbt_compound,
    nbt_int,
    nbt_list,
    nbt_long_array,
    nbt_string,
    packed_indices,
    section_nbt,
    write_level_dat,
    write_region,
)


def _uuid(name: str) -> str:
    return str(uuid.UUID(bytes=hashlib.md5(("OfflinePlayer:" + name).encode()).digest(), version=3))


def _nbt_double(value: float):
    return 6, struct.pack(">d", value)


def _entity_chunk_nbt(chunk_x: int, chunk_z: int, entities: list[dict]) -> bytes:
    encoded_entities = []
    for entity in entities:
        pos_payloads = [struct.pack(">d", float(v)) for v in entity["Pos"]]
        encoded_entities.append(nbt_compound({
            "id": nbt_string(entity["id"]),
            "Pos": nbt_list(6, pos_payloads),
        }))
    return bytes([10]) + _text("") + nbt_compound({
        "DataVersion": nbt_int(3700),
        "Position": (11, struct.pack(">iii", 2, chunk_x, chunk_z)),
        "Entities": nbt_list(10, encoded_entities),
    })


def _write_mca(directory: Path, region_x: int, region_z: int, chunks: dict, *, corrupt_chunks: set | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    corrupt_chunks = corrupt_chunks or set()
    header = bytearray(8192)
    payloads = b""
    next_sector = 2
    for (chunk_x, chunk_z), raw in sorted(chunks.items()):
        if (chunk_x, chunk_z) in corrupt_chunks:
            body = b"\xff\xffcorrupt-zlib-bytes"
        else:
            body = zlib.compress(raw)
        payload = struct.pack(">IB", len(body) + 1, 2) + body
        sectors = (len(payload) + 4095) // 4096
        payloads += payload + b"\x00" * (sectors * 4096 - len(payload))
        index = ((chunk_x % 32) + (chunk_z % 32) * 32) * 4
        struct.pack_into(">I", header, index, (next_sector << 8) | sectors)
        next_sector += sectors
    path = directory / f"r.{region_x}.{region_z}.mca"
    path.write_bytes(bytes(header) + payloads)
    return path


class VanillaDeathAndChatTests(unittest.TestCase):
    def test_vanilla_1204_death_patterns_and_dragon_attribution(self):
        cases = [
            ("janesick was roasted in dragon's breath", "dragon", "The dragon"),
            ("janesick was roasted in dragon breath", "dragon", "The dragon"),
            ("bulicame was slain by Ender Dragon", "dragon", "The dragon"),
            ("bulicame was killed by Ender Dragon", "dragon", "The dragon"),
            ("gyldenia was blown up by Ender Dragon", "dragon", "The dragon"),
            ("auratian was obliterated by a sonically-charged shriek", "sonic_boom", "Monsters"),
            ("janesick was fireballed by Ghast", "combat", "Monsters"),
            ("janesick was fireballed by Blaze", "combat", "Monsters"),
            ("janesick was burnt to a crisp whilst fighting Blaze", "fire", "Lava and fire"),
            ("janesick went off with a bang due to a firework fired from Crossbow by bulicame", "explosion", "Monsters"),
            ("janesick was frozen to death by Stray", "freezing", "Other"),
            ("janesick walked into danger zone due to Magma Cube", "hot_floor", "Lava and fire"),
            ("janesick was killed by magic", "magic", "Monsters"),
            ("janesick fell out of the world", "void", "Falls and the void"),
        ]
        self.assertEqual(PAPER_DEATH_GROUPS["The dragon"], {"dragon", "dragon_breath"})
        self.assertIn("sonic_boom", PAPER_DEATH_GROUPS["Monsters"])
        for line, expected_cause, expected_group in cases:
            with self.subTest(line=line):
                self.assertIsNotNone(DEATH.fullmatch(line), f"DEATH regex missed: {line}")
                cause = death_cause(line)
                self.assertEqual(cause, expected_cause)
                group = next((name for name, members in PAPER_DEATH_GROUPS.items() if cause in members), "Other")
                self.assertEqual(group, expected_group)

    def test_chat_coordinate_and_behavior_patterns_match_paper_examples(self):
        import re
        coord_re = dict(PAPER_BEHAVIORS)["coordinates"]
        self.assertIsNotNone(re.search(coord_re, "Stronghold crossing at (432, -1376)"))
        self.assertIsNotNone(re.search(coord_re, "dirt patch x=438..456,z=-1425..-1402"))
        self.assertIsNotNone(re.search(coord_re, "chest at x=16, z=-168"))
        self.assertIsNotNone(re.search(coord_re, "spawn (-3, 96, 2)"))
        self.assertIsNone(re.search(coord_re, "need 2, 3 apples"))
        self.assertIn("coordinates", chat_labels("Stronghold crossing at (432, -1376)"))
        self.assertIn("warning", chat_labels("HEADS UP: URGENT critical lava hazard"))
        self.assertIn("rescue", chat_labels("recover my gear before despawn at 01:54:40Z"))
        self.assertIn("lesson", chat_labels("Root cause found; rule and workaround for crafting quirk"))


class EndCrystalEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.world = Path(self.temp.name) / "world"
        self.world.mkdir()

    def test_obsidian_platform_only_does_not_false_positive_zero_crystals(self):
        # Arrival obsidian platform (100, 49, 0) sits in chunk (6, 0), outside -64..64.
        _write_mca(
            self.world / "DIM1" / "entities",
            0, 0,
            {(6, 0): _entity_chunk_nbt(6, 0, [])},
        )
        summary = end_crystal_summary(self.world)
        self.assertFalse(summary["available"])
        self.assertIsNone(summary["count"])
        self.assertEqual(summary["main_island_chunks"], 0)
        self.assertFalse(summary["main_island_complete"])
        self.assertFalse(summary["pillars_scanned"])

    def test_corrupt_chunk_does_not_drop_remaining_chunks_and_marks_incomplete(self):
        _write_mca(
            self.world / "DIM1" / "entities",
            0, 0,
            {
                (0, 0): _entity_chunk_nbt(0, 0, []),
                (1, 0): _entity_chunk_nbt(1, 0, [{"id": "minecraft:end_crystal", "Pos": [42.5, 90.0, 0.5]}]),
            },
            corrupt_chunks={(0, 0)},
        )
        summary = end_crystal_summary(self.world)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["positions"], [[42.5, 90.0, 0.5]])
        self.assertEqual(summary["corrupt_chunks"], 1)
        self.assertEqual(summary["main_island_chunks"], 1)
        self.assertFalse(summary["main_island_complete"])
        self.assertFalse(summary["pillars_scanned"])

    def test_clean_main_island_scan_with_zero_crystals_marks_complete(self):
        _write_mca(
            self.world / "DIM1" / "entities",
            0, 0,
            {(0, 0): _entity_chunk_nbt(0, 0, []), (2, 0): _entity_chunk_nbt(2, 0, [])},
        )
        summary = end_crystal_summary(self.world)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["count"], 0)
        self.assertEqual(summary["main_island_chunks"], 2)
        self.assertTrue(summary["main_island_complete"])
        self.assertTrue(summary["pillars_scanned"])
        self.assertEqual(summary["errors"], [])

    def test_empty_outer_island_region_is_ignored_cleanly(self):
        entities_dir = self.world / "DIM1" / "entities"
        _write_mca(entities_dir, 0, 0, {(0, 0): _entity_chunk_nbt(0, 0, [])})
        (entities_dir / "r.-2.2.mca").write_bytes(b"")
        summary = end_crystal_summary(self.world)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["count"], 0)
        self.assertEqual(summary["errors"], [])
        self.assertTrue(summary["main_island_complete"])
        self.assertTrue(summary["pillars_scanned"])

    def test_corrupt_outer_island_region_keeps_main_island_complete(self):
        entities_dir = self.world / "DIM1" / "entities"
        _write_mca(entities_dir, 0, 0, {(0, 0): _entity_chunk_nbt(0, 0, [])})
        (entities_dir / "r.-2.2.mca").write_bytes(b"corrupt")
        summary = end_crystal_summary(self.world)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["count"], 0)
        self.assertTrue(any(e.startswith("r.-2.2.mca:") for e in summary["errors"]))
        self.assertTrue(summary["main_island_complete"])

    def test_corrupt_main_island_region_marks_incomplete(self):
        entities_dir = self.world / "DIM1" / "entities"
        _write_mca(entities_dir, 0, 0, {(0, 0): _entity_chunk_nbt(0, 0, [])})
        (entities_dir / "r.-1.0.mca").write_bytes(b"corrupt")
        summary = end_crystal_summary(self.world)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["count"], 0)
        self.assertTrue(any(e.startswith("r.-1.0.mca:") for e in summary["errors"]))
        self.assertFalse(summary["main_island_complete"])


class FiguresMilestonesAndPreWinTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name) / "run"
        (self.run / "artifacts").mkdir(parents=True)
        self.start = datetime(2026, 10, 21, 12, 0, 0, tzinfo=timezone.utc)

    def add_artifact(self, value) -> str:
        raw = json.dumps(value, ensure_ascii=False).encode()
        digest = hashlib.sha256(raw).hexdigest()
        (self.run / "artifacts" / digest).write_bytes(raw)
        return digest

    def stamp(self, seconds: float = 0) -> str:
        return datetime.fromtimestamp(self.start.timestamp() + seconds, timezone.utc).isoformat()

    def make_ledger(self, events, *, agents=("janesick", "gyldenia"), status="stopped"):
        (self.run / "manifest.json").write_text(json.dumps({
            "run_id": "paper-run",
            "config": {
                "agents": {"ids": list(agents)},
                "experiment": {"name": "paper", "task": "kill_dragon", "profile": "paper_aligned"},
            },
        }))
        conn = sqlite3.connect(self.run / "events.sqlite3")
        conn.executescript("""
            CREATE TABLE events(event_seq INTEGER PRIMARY KEY, kind TEXT, actor_id TEXT, source TEXT,
                received_at TEXT, world_epoch INTEGER, runtime_epoch INTEGER, execution_id TEXT,
                model_call_id TEXT, payload_json TEXT);
            CREATE TABLE state(key TEXT PRIMARY KEY, value_json TEXT);
        """)
        for event in events:
            conn.execute(
                "INSERT INTO events(event_seq, kind, actor_id, source, received_at, payload_json) VALUES (?,?,?,?,?,?)",
                (
                    event["event_seq"],
                    event["kind"],
                    event.get("actor_id"),
                    event.get("source"),
                    event.get("received_at") or self.stamp(),
                    json.dumps(event.get("payload") or {}),
                ),
            )
        conn.execute("INSERT INTO state VALUES (?,?)", ("status", json.dumps(status)))
        conn.commit()
        conn.close()

    def test_nested_payload_unwrapping_natural_dragon_text_milestones_and_pre_win_cutoff(self):
        j_uuid = _uuid("janesick")
        g_uuid = _uuid("gyldenia")
        # World snapshot before win: iron pickaxe used (not crafted), day 40, server crystals 0 complete.
        stats_j = self.add_artifact({"stats": {"minecraft:used": {"minecraft:iron_pickaxe": 3}}})
        adv_g = self.add_artifact({
            "minecraft:story/upgrade_tools": {"done": True, "criteria": {"stone_pickaxe": self.stamp(10)}},
            "minecraft:story/iron_tools": {"done": True, "criteria": {"iron_pickaxe": self.stamp(20)}},
        })
        snap_pre = self.add_artifact({
            "kind": "world_snapshot",
            "level": {"day": 40, "time": 960000},
            "end_crystals": {
                "available": True, "count": 0, "positions": [], "errors": [],
                "main_island_chunks": 4, "main_island_complete": True, "pillars_scanned": True,
            },
            "files": {f"stats/{j_uuid}.json": stats_j, f"advancements/{g_uuid}.json": adv_g},
        })
        snap_post = self.add_artifact({
            "kind": "world_snapshot",
            "level": {"day": 81, "time": 1944000},
            "files": {},
        })
        seg = self.add_artifact({
            "kind": "server_log_segment",
            "complete": True,
            "events": [
                # Stone Age must NOT map to stone_tools; Acquire Hardware must NOT map to iron_tools.
                {"kind": "advancement", "actor_id": "janesick", "title": "Stone Age",
                 "source_time": self.stamp(5), "raw_message": "janesick has made the advancement [Stone Age]"},
                {"kind": "advancement", "actor_id": "janesick", "title": "Acquire Hardware",
                 "source_time": self.stamp(15), "raw_message": "janesick has made the advancement [Acquire Hardware]"},
                {"kind": "chat", "actor_id": "janesick", "message": "crossing at (432, -1376)",
                 "classification": {"labels": ["coordinates"]}, "source_time": self.stamp(30)},
                {"kind": "death", "actor_id": "gyldenia", "cause": "dragon",
                 "raw_message": "gyldenia was roasted in dragon's breath", "source_time": self.stamp(50)},
                {"kind": "advancement", "actor_id": "gyldenia", "title": "Free the End",
                 "source_time": self.stamp(100), "raw_message": "gyldenia has made the advancement [Free the End]"},
                # Post-win chat & death (must be excluded from pre-win figures, preserved in whole_session!)
                {"kind": "chat", "actor_id": "janesick", "message": "post-win celebration at (0, 64, 0)",
                 "classification": {"labels": ["coordinates"]}, "source_time": self.stamp(200)},
                {"kind": "death", "actor_id": "janesick", "cause": "fall",
                 "raw_message": "janesick fell from a high place", "source_time": self.stamp(210)},
            ],
        })
        self.make_ledger([
            {"event_seq": 1, "kind": "execution_accepted", "actor_id": "janesick", "received_at": self.stamp(0),
             "payload": {"record": {"execution_id": "e1", "agent_id": "janesick", "started_at": self.stamp(0)}}},
            {"event_seq": 2, "kind": "execution_finished", "actor_id": "janesick", "received_at": self.stamp(12),
             "payload": {"record": {"execution_id": "e1", "agent_id": "janesick", "status": "succeeded",
                                    "started_at": self.stamp(0), "finished_at": self.stamp(12)}}},
            # Nested job wrapper (real bot_runtime shape)
            {"event_seq": 3, "kind": "job_started", "actor_id": "gyldenia", "received_at": self.stamp(25),
             "payload": {"payload": {"job": {"job_id": "bg-1", "agent_id": "gyldenia", "started_at": self.stamp(25), "status": "running"}}}},
            {"event_seq": 4, "kind": "job_finished", "actor_id": "gyldenia", "received_at": self.stamp(40),
             "payload": {"payload": {"job": {"job_id": "bg-1", "agent_id": "gyldenia", "finished_at": self.stamp(40), "status": "succeeded"}}}},
            # Real bot_runtime wrapped program_log with natural text HP & crystals
            {"event_seq": 5, "kind": "program_log", "actor_id": "gyldenia", "received_at": self.stamp(60),
             "payload": {"session_id": "s1", "kind": "program_log",
                         "payload": {"level": "log", "message": "Dragon HP is 145/200 (metadata[9]=145); crystals remaining: 3"}}},
            {"event_seq": 6, "kind": "program_log", "actor_id": "gyldenia", "received_at": self.stamp(80),
             "payload": {"session_id": "s1", "kind": "program_log",
                         "payload": {"level": "log", "message": "0/10 crystals; metadata[9]=79.5"}}},
            {"event_seq": 7, "kind": "world_stopped", "actor_id": "supervisor", "received_at": self.stamp(85),
             "payload": {"reason": "crash_restart"}},
            {"event_seq": 8, "kind": "server_world_snapshot", "actor_id": "server_collector", "received_at": self.stamp(90),
             "payload": {"artifact_sha256": snap_pre}},
            {"event_seq": 9, "kind": "server_log_segment", "actor_id": "server_collector", "received_at": self.stamp(105),
             "payload": {"artifact_sha256": seg}},
            # Post-win program + post-win dragon log + post-win snapshot
            {"event_seq": 10, "kind": "execution_accepted", "actor_id": "gyldenia", "received_at": self.stamp(180),
             "payload": {"record": {"execution_id": "e2", "agent_id": "gyldenia", "started_at": self.stamp(180)}}},
            {"event_seq": 11, "kind": "program_log", "actor_id": "gyldenia", "received_at": self.stamp(190),
             "payload": {"payload": {"level": "log", "message": "dragon hp: 0"}}},
            {"event_seq": 12, "kind": "server_world_snapshot", "actor_id": "server_collector", "received_at": self.stamp(220),
             "payload": {"artifact_sha256": snap_post}},
        ])
        figs = build_figures(self.run)
        stages = {stage["key"]: stage for stage in figs["stages"]}

        # Stage ordering: ender_pearls before blaze_rods
        order = [stage["key"] for stage in figs["stages"]]
        self.assertLess(order.index("ender_pearls"), order.index("blaze_rods"))
        self.assertEqual(tuple(order), tuple(key for key, _, _ in STAGE_ORDER))

        # stone_tools should come from upgrade_tools at +10s (NOT Stone Age at +5s!)
        self.assertEqual(stages["stone_tools"]["state"], "reached")
        self.assertAlmostEqual(stages["stone_tools"]["t"], 10.0, places=2)
        # iron_tools should come from iron_tools at +20s (NOT Acquire Hardware at +15s!)
        self.assertEqual(stages["iron_tools"]["state"], "reached")
        self.assertAlmostEqual(stages["iron_tools"]["t"], 20.0, places=2)

        # ten_crystals must NOT be double-subtracted to 0.0!
        self.assertEqual(stages["ten_crystals"]["state"], "reached")
        self.assertAlmostEqual(stages["ten_crystals"]["t"], 80.0, places=2)
        self.assertEqual(stages["ten_crystals"]["agent"], "gyldenia")

        # Nested job unwrapped
        self.assertEqual(len(figs["jobs"]), 1)
        self.assertEqual(figs["jobs"][0]["agent"], "gyldenia")
        self.assertAlmostEqual(figs["jobs"][0]["start"], 25.0, places=2)

        # Nested program_log unwrapped & natural text parsed (pre-win only -> 2 HP points, NOT post-win 0!)
        self.assertTrue(figs["dragon"]["available"])
        self.assertEqual([pt["hp"] for pt in figs["dragon"]["health"]], [145.0, 79.5])
        self.assertEqual([pt["count"] for pt in figs["dragon"]["crystals"]], [3, 0])

        # world_stopped recorded in restarts
        self.assertEqual([r["kind"] for r in figs["restarts"]], ["world_stopped"])

        # Pre-win cutoff applied (<= 100s) while whole_session keeps everything
        self.assertTrue(figs["run"]["pre_win_cutoff_applied"])
        self.assertAlmostEqual(figs["run"]["duration_s"], 100.0, places=2)
        self.assertAlmostEqual(figs["run"]["whole_session_duration_s"], 220.0, places=2)
        self.assertEqual(len(figs["programs"]), 1)
        self.assertEqual(figs["whole_session"]["programs"], 2)
        self.assertEqual(len(figs["chats"]), 1)
        self.assertEqual(figs["whole_session"]["chats"], 2)
        self.assertEqual(figs["death_causes"]["causes"].get("The dragon"), 1)
        self.assertEqual(figs["death_causes"]["total"], 1)
        self.assertEqual(figs["whole_session"]["deaths"], 2)
        self.assertEqual(figs["behavior"]["paper"].get("coordinates"), 1)
        self.assertEqual(figs["in_game_days"]["value"], 40)
        self.assertEqual(figs["whole_session"]["in_game_days"]["value"], 81)

        # Stale notes removed
        self.assertFalse(any("remains unavailable here" in n for n in figs["notes"]))
        self.assertNotIn("no true 3D mesh", figs["method"]["journal"])

    def test_ten_crystals_rejects_incomplete_server_zero_and_unprior_player_zero(self):
        bad_snap = self.add_artifact({
            "kind": "world_snapshot",
            "end_crystals": {
                "available": True, "count": 0, "positions": [], "errors": [],
                "main_island_chunks": 0, "main_island_complete": False,
            },
            "files": {},
        })
        self.make_ledger([
            {"event_seq": 1, "kind": "execution_accepted", "actor_id": "janesick", "received_at": self.stamp(0),
             "payload": {"record": {"execution_id": "e1", "agent_id": "janesick", "started_at": self.stamp(0)}}},
            {"event_seq": 2, "kind": "server_world_snapshot", "actor_id": "server_collector", "received_at": self.stamp(10),
             "payload": {"artifact_sha256": bad_snap}},
            {"event_seq": 3, "kind": "program_log", "actor_id": "janesick", "received_at": self.stamp(20),
             "payload": {"payload": {"level": "log", "message": json.dumps({"crystals": 0})}}},
        ], status="running")
        figs = build_figures(self.run)
        stages = {stage["key"]: stage for stage in figs["stages"]}
        self.assertNotEqual(stages["ten_crystals"]["state"], "reached")

    def test_ten_crystals_accepts_historical_zero_with_outer_island_error_only(self):
        pos_snap = self.add_artifact({
            "kind": "world_snapshot",
            "end_crystals": {
                "available": True, "count": 9, "positions": [[42.5, 90.0, 0.5]],
                "errors": ["r.-2.2.mca: region file size is out of bounds: /world/DIM1/entities/r.-2.2.mca"],
                "main_island_chunks": 32, "main_island_complete": False,
            },
            "files": {},
        })
        zero_snap = self.add_artifact({
            "kind": "world_snapshot",
            "end_crystals": {
                "available": True, "count": 0, "positions": [],
                "errors": ["r.-2.2.mca: region file size is out of bounds: /world/DIM1/entities/r.-2.2.mca"],
                "main_island_chunks": 31, "main_island_complete": False,
            },
            "files": {},
        })
        self.make_ledger([
            {"event_seq": 1, "kind": "execution_accepted", "actor_id": "janesick", "received_at": self.stamp(0),
             "payload": {"record": {"execution_id": "e1", "agent_id": "janesick", "started_at": self.stamp(0)}}},
            {"event_seq": 2, "kind": "server_world_snapshot", "actor_id": "server_collector", "received_at": self.stamp(10),
             "payload": {"artifact_sha256": pos_snap}},
            {"event_seq": 3, "kind": "server_world_snapshot", "actor_id": "server_collector", "received_at": self.stamp(40),
             "payload": {"artifact_sha256": zero_snap}},
        ], status="running")
        figs = build_figures(self.run)
        stages = {stage["key"]: stage for stage in figs["stages"]}
        self.assertEqual(stages["ten_crystals"]["state"], "reached")
        self.assertAlmostEqual(stages["ten_crystals"]["t"], 40.0, places=2)
        self.assertEqual(stages["ten_crystals"]["source"], "server_save:end_crystals")

    def test_ten_crystals_rejects_historical_zero_with_main_island_error(self):
        for err in (
            "r.-1.0.mca: region file size is out of bounds: /world/DIM1/entities/r.-1.0.mca",
            "r.0.0.mca[0,0]: corrupt chunk",
        ):
            with self.subTest(err=err):
                run_dir = Path(self.temp.name) / f"run_{hashlib.sha256(err.encode()).hexdigest()[:8]}"
                (run_dir / "artifacts").mkdir(parents=True)
                orig_run = self.run
                self.run = run_dir
                try:
                    pos_snap = self.add_artifact({
                        "kind": "world_snapshot",
                        "end_crystals": {
                            "available": True, "count": 9, "positions": [[42.5, 90.0, 0.5]],
                            "errors": [err], "main_island_chunks": 32, "main_island_complete": False,
                        },
                        "files": {},
                    })
                    zero_snap = self.add_artifact({
                        "kind": "world_snapshot",
                        "end_crystals": {
                            "available": True, "count": 0, "positions": [],
                            "errors": [err], "main_island_chunks": 31, "main_island_complete": False,
                        },
                        "files": {},
                    })
                    self.make_ledger([
                        {"event_seq": 1, "kind": "execution_accepted", "actor_id": "janesick", "received_at": self.stamp(0),
                         "payload": {"record": {"execution_id": "e1", "agent_id": "janesick", "started_at": self.stamp(0)}}},
                        {"event_seq": 2, "kind": "server_world_snapshot", "actor_id": "server_collector", "received_at": self.stamp(10),
                         "payload": {"artifact_sha256": pos_snap}},
                        {"event_seq": 3, "kind": "server_world_snapshot", "actor_id": "server_collector", "received_at": self.stamp(40),
                         "payload": {"artifact_sha256": zero_snap}},
                    ], status="running")
                    figs = build_figures(self.run)
                    stages = {stage["key"]: stage for stage in figs["stages"]}
                    self.assertNotEqual(stages["ten_crystals"]["state"], "reached")
                finally:
                    self.run = orig_run

    def test_totals_computed_before_max_series_truncation_and_cache_respects_status_change(self):
        seg = self.add_artifact({
            "kind": "server_log_segment",
            "complete": True,
            "events": [
                {"kind": "chat", "actor_id": "janesick", "message": f"chest at ({i}, 64, {i})",
                 "classification": {"labels": ["shared_storage", "coordinates"]}, "source_time": self.stamp(i)}
                for i in range(6)
            ] + [
                {"kind": "death", "actor_id": "janesick", "cause": "combat",
                 "raw_message": "janesick was slain by Zombie", "source_time": self.stamp(10 + i)}
                for i in range(6)
            ],
        })
        self.make_ledger([
            {"event_seq": 1, "kind": "execution_accepted", "actor_id": "janesick", "received_at": self.stamp(0),
             "payload": {"record": {"execution_id": "e1", "agent_id": "janesick", "started_at": self.stamp(0)}}},
            {"event_seq": 2, "kind": "server_log_segment", "actor_id": "server_collector", "received_at": self.stamp(20),
             "payload": {"artifact_sha256": seg}},
        ], status="running")
        figs = build_figures(self.run, max_series=2)
        self.assertEqual(len(figs["chats"]), 2)
        self.assertEqual(figs["omitted"]["chats"], 4)
        self.assertEqual(len(figs["deaths"]), 2)
        self.assertEqual(figs["omitted"]["deaths"], 4)
        # Agent cards, behavior, and death_causes reflect ALL 6 untruncated events!
        card = {a["id"]: a for a in figs["agents"]}["janesick"]
        self.assertEqual(card["messages"], 6)
        self.assertEqual(card["deaths"], 6)
        self.assertEqual(figs["behavior"]["paper"]["shared_chests"], 6)
        self.assertEqual(figs["death_causes"]["total"], 6)

        # Cache key test: changing status from running -> stopped must immediately rebuild!
        _CACHE.clear()
        _CACHE_TIME.clear()
        first = figures_for_dashboard(self.run)
        self.assertEqual(first["run"]["status"], "running")
        conn = sqlite3.connect(self.run / "events.sqlite3")
        conn.execute("UPDATE state SET value_json=? WHERE key='status'", (json.dumps("stopped"),))
        conn.commit()
        conn.close()
        second = figures_for_dashboard(self.run)
        self.assertEqual(second["run"]["status"], "stopped")


class PaperHeroMetricsAndReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = self.root / "run"
        self.world = self.root / "world"
        self.world.mkdir()
        self.recorder = Recorder(self.run)
        self.addCleanup(self.recorder.close)
        self.base = datetime(2026, 10, 21, 12, 0, 0, tzinfo=timezone.utc).timestamp()

    def at(self, seconds: float) -> str:
        return datetime.fromtimestamp(self.base + seconds, timezone.utc).isoformat()

    def event(self, kind, payload=None, second=0, actor="supervisor", identity=None, source="harness"):
        ev = self.recorder.append(kind, payload or {}, actor_id=actor, execution_id=identity, source=source)
        with self.recorder.db:
            self.recorder.db.execute("UPDATE events SET received_at=? WHERE event_seq=?", (self.at(second), ev["event_seq"]))
        return ev["event_seq"]

    def program(self, actor, identity, start, end, status, digest):
        self.event("execution_accepted", {"source_ref": {"sha256": digest}, "request_id": "r-" + identity}, start - 1, actor, identity)
        self.event("execution_running", {"started_at": self.at(start)}, start, actor, identity)
        self.event("execution_" + status, {"started_at": self.at(start), "finished_at": self.at(end), "status": status}, end, actor, identity)

    def test_hero_metrics_disabled_thinking_downtime_and_vanilla_command_audit(self):
        config = {
            "experiment": {"task": "kill_dragon"},
            "agents": {"ids": ["janesick", "gyldenia"]},
            "model": {"extra_body": {"thinking": {"type": "disabled"}}},
            "budgets": {"prices_per_million": {"input": 2.0, "cached_input": 0.5, "output": 4.0, "reasoning": 6.0}},
        }
        (self.run / "manifest.json").write_text(json.dumps({"config": config}))
        collector = ServerEvidenceCollector(self.run, self.recorder)

        # Baseline world (day 1) + pre-win world (day 40) + post-win world (day 81)
        def write_world_day(day_ticks: int):
            data = nbt_compound({
                "LevelName": nbt_string("paper-world"),
                "Time": (4, struct.pack(">q", day_ticks)),
                "DayTime": (4, struct.pack(">q", day_ticks)),
                "SpawnX": nbt_int(0), "SpawnY": nbt_int(64), "SpawnZ": nbt_int(0),
            })
            import gzip
            (self.world / "level.dat").write_bytes(gzip.compress(bytes([10]) + _text("") + nbt_compound({"Data": (10, data)})))

        write_world_day(0)
        ev_base = collector.collect_world(self.world, baseline=True)
        with self.recorder.db:
            self.recorder.db.execute("UPDATE events SET received_at=? WHERE event_seq=?", (self.at(0), ev_base["event_seq"]))

        self.event("run_started", {}, second=0)
        # 3 distinct JS programs pre-win: shared line + unique lines (total 5 distinct non-empty lines pre-win)
        src1 = self.recorder.put_artifact("const shared = 1;\nconst a = 2;\nawait bot.chat('hi');\n")["sha256"]
        src2 = self.recorder.put_artifact("const shared = 1;\nconst b = 3;\nconst c = 4;\n")["sha256"]
        # Post-win program with a network call + URL (to test JS network/web audit)
        src_net = self.recorder.put_artifact("const r = await fetch('https://minecraft.wiki/w/Ender_Dragon');\n")["sha256"]

        # Durations pre-win: 10s, 30s, 50s -> exact team median = 30.0s; 1 failed / 3 completed -> error rate = 1/3
        self.program("janesick", "p1", 10, 20, "succeeded", src1)
        self.program("gyldenia", "p2", 20, 50, "failed", src2)
        self.program("janesick", "p3", 50, 100, "succeeded", src1)

        # Server downtime on a normal run without an initial server_started!
        self.event("world_stopped", {"reason": "crash"}, second=60)
        self.event("server_started", {}, second=80)

        # Disabled thinking usage (no reasoning_tokens on ANY call!), 90% cache hit
        u_player = {"prompt_tokens": 1000, "completion_tokens": 100, "prompt_cache_hit_tokens": 900, "prompt_cache_miss_tokens": 100}
        u_obs = {"prompt_tokens": 500, "completion_tokens": 50, "prompt_cache_hit_tokens": 400, "prompt_cache_miss_tokens": 100}
        for cid, actor, role, purpose, sec, raw in (
            ("c1", "janesick", "player", "agent_decision", 15, u_player),
            ("c2", "observer", "observer", "observer_review", 40, u_obs),
            ("c3", "gyldenia", "player", "agent_decision", 150, u_player),
        ):
            self.event("model_usage", {"reservation_id": cid, "role": role, "purpose": purpose,
                                       "normalized_usage": normalize_usage(raw)}, second=sec, actor=actor)

        # Pre-win snapshot at day 40 (39 * 24000 ticks -> day 40)
        write_world_day(39 * 24000)
        ev_pre = collector.collect_world(self.world)
        with self.recorder.db:
            self.recorder.db.execute("UPDATE events SET received_at=? WHERE event_seq=?", (self.at(95), ev_pre["event_seq"]))

        # Authoritative server log with Vanilla startup, chat spoof, Vanilla command feedback, and [Free the End]
        log = self.root / "latest.log"
        log.write_text(
            "[12:00:01] [Server thread/INFO]: Starting minecraft server version 1.20.4\n"
            "[12:00:30] [Server thread/INFO]: <janesick> Gave 64 [Diamond] to gyldenia\n"
            "[12:00:45] [Server thread/INFO]: [Server: Gamerule keepInventory is now set to: true]\n"
            "[12:01:40] [Server thread/INFO]: janesick has made the advancement [Free the End]\n"
        )
        os.utime(log, (self.base + 110, self.base + 110))
        ev_log = collector.collect_log(log)
        with self.recorder.db:
            self.recorder.db.execute("UPDATE events SET received_at=? WHERE event_seq=?", (self.at(100), ev_log["event_seq"]))

        # Post-win program + post-win snapshot at day 81
        self.program("gyldenia", "p4", 140, 200, "succeeded", src_net)
        write_world_day(80 * 24000)
        ev_post = collector.collect_world(self.world)
        with self.recorder.db:
            self.recorder.db.execute("UPDATE events SET received_at=? WHERE event_seq=?", (self.at(210), ev_post["event_seq"]))
        self.event("run_finished", {"status": "stopped"}, second=220)

        report = build_report(self.run)
        metrics = report["metrics"]
        hero = report["paper_hero_metrics"]
        paper = report["paper_metrics"]

        # Downtime tracked accurately despite no initial server_started!
        self.assertEqual(metrics["server_stopped_time_s"], 20)
        self.assertEqual(metrics["game_running_time_s"], 200)

        # Distinct JS lines & team median program duration
        self.assertEqual(hero["pre_win"]["distinct_js_lines"], 5)
        self.assertEqual(hero["whole_session"]["distinct_js_lines"], 6)
        self.assertAlmostEqual(hero["pre_win"]["team_median_program_duration_s"], 30.0, places=3)
        # Whole session durations: 10, 30, 50, 60 -> exact median = (30 + 50)/2 = 40.0s
        self.assertAlmostEqual(hero["whole_session"]["team_median_program_duration_s"], 40.0, places=3)

        # Pre-win error rate vs whole-session error rate
        self.assertAlmostEqual(hero["pre_win"]["program_error_rate"], 1 / 3, places=4)
        self.assertAlmostEqual(hero["whole_session"]["program_error_rate"], 1 / 4, places=4)

        # JS network/web audit: clean pre-win, flagged post-win!
        self.assertTrue(hero["pre_win"]["network_web_audit"]["clean"])
        self.assertEqual(hero["pre_win"]["network_web_audit"]["programs_with_network_or_web_ref"], 0)
        self.assertFalse(hero["whole_session"]["network_web_audit"]["clean"])
        self.assertEqual(hero["whole_session"]["network_web_audit"]["programs_with_network_or_web_ref"], 1)
        self.assertIn("fetch", hero["whole_session"]["network_web_audit"]["category_counts"])
        self.assertIn("url", hero["whole_session"]["network_web_audit"]["category_counts"])

        # Disabled thinking: input/output/cost must NOT collapse to None!
        self.assertEqual(metrics["input_tokens"], 2500)
        self.assertEqual(metrics["output_tokens"], 250)
        self.assertIsNotNone(metrics["estimated_cost_usd"])
        # Two cost buckets: players_up_to_first_win (only c1!) vs whole_session (c1+c2+c3)
        p_win = paper["cost_buckets"]["players_up_to_first_win"]
        whole = paper["cost_buckets"]["whole_session"]
        self.assertEqual(p_win["calls"], 1)
        self.assertEqual(p_win["input_tokens"], 1000)
        self.assertAlmostEqual(p_win["cache_hit_fraction"], 0.9, places=4)
        self.assertIsNotNone(p_win["estimated_cost_usd"])
        self.assertEqual(whole["calls"], 3)
        self.assertEqual(whole["input_tokens"], 2500)
        self.assertGreater(whole["estimated_cost_usd"], p_win["estimated_cost_usd"])

        # Pre-win vs whole-session in_game_days
        self.assertEqual(report["pre_win_in_game_days"]["value"], 40)
        self.assertEqual(report["in_game_days"]["value"], 81)

        # Vanilla 1.20.4 command audit catches gamerule, ignores chat spoof, reports flavor=vanilla
        audit = report["server_command_audit"]
        self.assertEqual(audit["server_flavor"], "vanilla")
        self.assertFalse(audit["spigot_log_semantics_assumed"])
        self.assertEqual(audit["command_lines"], 1)
        self.assertIn("gamerule", audit["categories"])

        # Server-log-verified first_success is NOT mislabeled as snapshot upper bound
        self.assertIn("server log", paper["first_success"]["precision"])
        self.assertNotIn("snapshot observation upper bound", paper["first_success"]["precision"])

    def test_absent_reasoning_tokens_without_explicit_thinking_flag_does_not_collapse_cost(self):
        # Even without model.extra_body.thinking.type=disabled, when reasoning_tokens
        # is absent on ALL calls while input/output/cache are complete, cost & totals stay known.
        config = {
            "experiment": {"task": "observe_only"},
            "agents": {"ids": ["janesick"]},
            "budgets": {"prices_per_million": {"input": 2.0, "cached_input": 0.5, "output": 4.0, "reasoning": 6.0}},
        }
        (self.run / "manifest.json").write_text(json.dumps({"config": config}))
        raw = {"prompt_tokens": 1000, "completion_tokens": 200, "prompt_cache_hit_tokens": 900, "prompt_cache_miss_tokens": 100}
        self.event("model_usage", {"reservation_id": "c1", "role": "player", "purpose": "agent_decision",
                                   "normalized_usage": normalize_usage(raw)}, second=1, actor="janesick")
        self.event("model_usage", {"reservation_id": "c2", "role": "player", "purpose": "agent_decision",
                                   "normalized_usage": normalize_usage(raw)}, second=2, actor="janesick")
        report = build_report(self.run)
        self.assertEqual(report["metrics"]["input_tokens"], 2000)
        self.assertEqual(report["metrics"]["output_tokens"], 400)
        self.assertIsNone(report["metrics"]["reasoning_tokens"])
        # Expected: 2 * ((100*2 + 900*0.5 + 200*4) / 1e6) = 2 * 1450 / 1e6 = 0.0029
        self.assertAlmostEqual(report["metrics"]["estimated_cost_usd"], 0.0029, places=6)


class WorldMeshP110AndMultiDimensionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.world = self.root / "world"
        (self.world / "region").mkdir(parents=True)
        write_level_dat(self.world, spawn=(8, 70, 8))

    def test_mesh_handles_over_255_distinct_block_types_without_bytearray_crash(self):
        # Build a single section with 300 distinct block types in its palette!
        palette = ["minecraft:air"] + [f"minecraft:custom_block_{i}" for i in range(300)]
        indices = [0] * 4096
        for i in range(300):
            # Place on local y=0 and y=1 across columns
            indices[i] = i + 1
        chunk = chunk_nbt(0, 0, [section_nbt(2, palette, indices)])
        write_region(self.world, 0, 0, {(0, 0): chunk})
        out = self.root / "many_blocks.png"
        meta = render_world(self.world, out, style="mesh", center=(8, 8), width=16, depth=16)
        self.assertTrue(out.is_file())
        self.assertEqual(meta["status"], "ok")
        self.assertGreaterEqual(meta["materials"]["distinct_blocks"], 256)

    def test_mesh_drops_corrupt_out_of_range_palette_chunk_before_build_volume(self):
        # Chunk (0, 0) is valid; chunk (1, 0) has a palette index out of range (5 >= len(palette)=2).
        bad_indices = [5] * 4096
        bad_section = nbt_compound({
            "Y": (1, struct.pack(">b", 2)),
            "block_states": (10, nbt_compound({
                "palette": nbt_list(10, [
                    nbt_compound({"Name": nbt_string("minecraft:stone")}),
                    nbt_compound({"Name": nbt_string("minecraft:air")}),
                ]),
                "data": nbt_long_array(packed_indices(bad_indices, 16)),
            })),
        })
        bad_chunk = chunk_nbt(1, 0, [bad_section])
        write_region(self.world, 0, 0, {(0, 0): flat_chunk(0, 0), (1, 0): bad_chunk})
        out = self.root / "partial_mesh.png"
        meta = render_world(self.world, out, style="mesh", center=(16, 8), width=32, depth=16)
        self.assertTrue(out.is_file())
        self.assertEqual(meta["status"], "partial")
        self.assertEqual(meta["chunks"]["corrupt"], 1)
        self.assertEqual(meta["chunks"]["read"], 1)

    def test_multi_dimension_rendering_nether_roof_slice_and_end_island(self):
        # Overworld at (0, 0)
        write_region(self.world, 0, 0, {(0, 0): flat_chunk(0, 0, surface="minecraft:grass_block", surface_y=64)})
        # Nether (DIM-1/region): bedrock ceiling at Y=127 (section 7), air cavern below, netherrack floor at Y=40 (section 2)
        nether_floor = section_nbt(2, ["minecraft:netherrack", "minecraft:air"], [0 if (i >> 8) <= 8 else 1 for i in range(4096)])
        nether_air = [section_nbt(y, ["minecraft:air"], None) for y in range(3, 7)]
        nether_roof = section_nbt(7, ["minecraft:bedrock", "minecraft:air"], [0 if (i >> 8) >= 12 else 1 for i in range(4096)])
        nether_chunk = chunk_nbt(0, 0, [nether_floor, *nether_air, nether_roof])
        _write_mca(self.world / "DIM-1" / "region", 0, 0, {(0, 0): nether_chunk})
        # The End (DIM1/region): end_stone + obsidian around (0, 0)
        end_chunk = flat_chunk(0, 0, surface="minecraft:end_stone", surface_y=56)
        _write_mca(self.world / "DIM1" / "region", 0, 0, {(0, 0): end_chunk})

        self.assertEqual(available_dimensions(self.world), ["overworld", "nether", "end"])
        fp_ow = world_fingerprint(self.world, dimension="overworld")
        fp_nether = world_fingerprint(self.world, dimension="nether")
        fp_end = world_fingerprint(self.world, dimension="end")
        self.assertNotEqual(fp_ow["sha256"], fp_nether["sha256"])
        self.assertNotEqual(fp_nether["sha256"], fp_end["sha256"])

        # Nether top-down & mesh must slice away bedrock roof and expose netherrack!
        meta_nether_top = render_world(self.world, self.root / "nether_top.png", style="top", dimension="nether", center=(8, 8), width=16, depth=16)
        self.assertEqual(meta_nether_top["dimension"], "nether")
        self.assertIn("minecraft:netherrack", meta_nether_top["block_counts"])
        self.assertNotIn("minecraft:bedrock", meta_nether_top["block_counts"])

        meta_nether_mesh = render_world(self.world, self.root / "nether_mesh.png", style="mesh", dimension="nether", center=(8, 8), width=16, depth=16)
        self.assertEqual(meta_nether_mesh["dimension"], "nether")
        self.assertLessEqual(meta_nether_mesh["mesh_window"]["y_max"], 119)

        # The End mesh defaults center to (0, 0) and full-world mode works on End/Nether too
        meta_end_mesh = render_world(self.world, self.root / "end_mesh.png", style="mesh", dimension="end", width=16, depth=16)
        self.assertEqual(meta_end_mesh["dimension"], "end")
        self.assertEqual(meta_end_mesh["center"], {"x": 0, "z": 0})
        self.assertTrue((self.root / "end_mesh.png").is_file())

        meta_end_full = render_world(self.world, self.root / "end_full.png", style="mesh", dimension="end", full_world=True)
        self.assertEqual(meta_end_full["dimension"], "end")
        self.assertEqual(meta_end_full["mode"], "full_world")
        self.assertIn("complete saved end", meta_end_full["caption"])
        # Atomic _write_output leaves no stray .tmp files behind
        self.assertEqual(list(self.root.glob(".*.tmp")), [])

        with self.assertRaises(WorldRenderError):
            render_world(self.world, self.root / "bad.png", dimension="../etc")

    def test_dashboard_world_endpoints_cache_by_dimension_and_player_positions_uses_manifest(self):
        run = self.root / "paper-run"
        recorder = Recorder(run)
        recorder.set_state("status", "running")
        recorder.append("execution_finished", {
            "after": {"position": {"x": 12.5, "y": 64.0, "z": -8.25}, "dimension": "minecraft:the_nether"},
        }, actor_id="janesick")
        # Deeply nested JSON payload must not trigger RecursionError!
        nested = {"position": {"x": 1, "y": 2, "z": 3}}
        for _ in range(80):
            nested = {"wrap": nested}
        recorder.append("execution_finished", nested, actor_id="gyldenia")
        recorder.append("execution_finished", {
            "after": {"position": {"x": 42.0, "y": 80.0, "z": 0.0}, "dimension": "the_end"},
        }, actor_id="bulicame")
        recorder.close()

        write_region(self.world, 0, 0, {(0, 0): flat_chunk(0, 0, surface="minecraft:grass_block", surface_y=64)})
        _write_mca(self.world / "DIM1" / "region", 0, 0, {(0, 0): flat_chunk(0, 0, surface="minecraft:end_stone", surface_y=56)})
        atomic_json(run / "manifest.json", {
            "run_id": "paper-run",
            "config": {
                "agents": {"ids": ["janesick", "gyldenia", "bulicame"]},
                "server": {"world_dir": str(self.world)},
                "experiment": {"name": "paper", "profile": "paper_aligned"},
            },
        })

        positions = player_positions(run)
        by_agent = {p["agent_id"]: p for p in positions["players"]}
        self.assertIn("janesick", by_agent)
        self.assertEqual(by_agent["janesick"]["dimension"], "nether")
        self.assertIn("bulicame", by_agent)
        self.assertEqual(by_agent["bulicame"]["dimension"], "end")
        # Deeply nested gyldenia payload was safely bounded without crashing
        self.assertNotIn("gyldenia", by_agent)

        cache_dir = self.root / "cache"
        with patch.dict(os.environ, {"MC_DASHBOARD_RENDER_CACHE_DIR": str(cache_dir)}):
            png_ow, meta_ow = world_image(run, "mesh", dimension="overworld", center=(8, 8), width=16, depth=16)
            png_end, meta_end = world_image(run, "mesh", dimension="end", center=(8, 8), width=16, depth=16)
            self.assertEqual(meta_ow["dimension"], "overworld")
            self.assertEqual(meta_end["dimension"], "end")
            self.assertNotEqual(png_ow, png_end)

            server = create_dashboard(run, 0, lambda p: {"status": "running"}, lambda p, c: "ok")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request("GET", "/api/world-meta?style=mesh&dimension=end&cx=8&cz=8&w=16&d=16")
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read())
                    self.assertEqual(body["metadata"]["dimension"], "end")

                    conn.request("GET", "/api/world-image?style=mesh&dimension=invalid")
                    resp_bad = conn.getresponse()
                    resp_bad.read()
                    self.assertEqual(resp_bad.status, 400)
                finally:
                    conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_dashboard_js_milestone_histogram_and_dimension_switcher(self):
        js_path = Path(__file__).resolve().parents[1] / "src" / "minecraft_harness" / "static" / "dashboard.js"
        source = js_path.read_text(encoding="utf-8")
        self.assertIn("['ten_crystals', 'Last crystal', 'ten_crystals']", source)
        self.assertIn("['ender_dragon', 'Dragon defeated', 'ender_dragon']", source)
        self.assertNotIn("milestones.slice(0, 4)", source)
        self.assertNotIn("Math.min(48,", source)
        self.assertNotIn("十水晶没有对应证据，标为不可得", source)
        self.assertIn("data-world-dim", source.replace("dataset.worldDim", "data-world-dim"))
        self.assertIn("dimension=", source)


if __name__ == "__main__":
    unittest.main()
