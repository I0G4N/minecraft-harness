"""Dynamic data for the paper-figure gallery.

Read-only view over a run ledger and its server evidence. Times are seconds
since the first program (the paper's Fig. 3/4 convention). Snapshot-derived
milestones are observation upper bounds and are labelled as such; agent claims
never establish a stage by themselves.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from .entity_evidence import _is_main_island_chunk, _region_overlaps_main_island
from .evaluation.collector import artifact_bytes

_REGION_ERROR_RE = re.compile(r"^r\.(-?\d+)\.(-?\d+)\.mca(?:\[(\d+),(\d+)\])?:")


def _errors_affect_main_island(errors) -> bool:
    if not errors:
        return False
    for err in errors:
        match = _REGION_ERROR_RE.match(str(err).strip())
        if not match:
            return True
        rx, rz = int(match.group(1)), int(match.group(2))
        if match.group(3) is not None and match.group(4) is not None:
            lx, lz = int(match.group(3)), int(match.group(4))
            if _is_main_island_chunk(rx * 32 + lx, rz * 32 + lz):
                return True
        elif _region_overlaps_main_island(rx, rz):
            return True
    return False

SCHEMA_VERSION = 1
MAX_SERIES = 4000
STAGE_ORDER = (
    ("stone_tools", "Stone tools", "overworld"),
    ("iron_tools", "Iron tools", "overworld"),
    ("bucket", "Bucket", "overworld"),
    ("flint_and_steel", "Flint and steel", "overworld"),
    ("nether_portal", "Nether portal", "nether"),
    ("nether_fortress", "Nether fortress", "nether"),
    ("ender_pearls", "Ender pearls", "nether"),
    ("blaze_rods", "Blaze rods", "nether"),
    ("eyes_of_ender", "Eyes of Ender", "stronghold"),
    ("stronghold", "Stronghold", "stronghold"),
    ("the_end", "The End", "end"),
    ("ten_crystals", "Ten crystals", "end"),
    ("ender_dragon", "Ender Dragon", "end"),
)
STAGE_LABELS = {key: label for key, label, _ in STAGE_ORDER}
STAGE_DIMENSION = {key: dimension for key, _, dimension in STAGE_ORDER}

# The paper's thirteen-step figure combines Vanilla 1.20.4 advancements,
# item statistics stored in world saves, and End Crystal clearance
# (server DIM1/entities scans plus player program observations).
ADVANCEMENT_STAGE = {
    "minecraft:story/upgrade_tools": "stone_tools",
    "minecraft:story/iron_tools": "iron_tools",
    "minecraft:story/enter_the_nether": "nether_portal",
    "minecraft:nether/find_fortress": "nether_fortress",
    "minecraft:nether/obtain_blaze_rod": "blaze_rods",
    "minecraft:story/follow_ender_eye": "stronghold",
    "minecraft:story/enter_the_end": "the_end",
    "minecraft:end/kill_dragon": "ender_dragon",
}
TITLE_STAGE = {
    "getting an upgrade": "stone_tools",
    "isn't it iron pick": "iron_tools",
    "we need to go deeper": "nether_portal",
    "a terrible fortress": "nether_fortress",
    "into fire": "blaze_rods",
    "eye spy": "stronghold",
    "the end?": "the_end",
    "free the end": "ender_dragon",
}
# (stage, stats category, item ids). The first snapshot in which any item is
# present is an observation upper bound; the source player is recorded.
STAT_STAGES = (
    ("stone_tools", "minecraft:crafted", ("minecraft:stone_pickaxe", "minecraft:stone_axe", "minecraft:stone_shovel", "minecraft:stone_sword", "minecraft:stone_hoe")),
    ("stone_tools", "minecraft:used", ("minecraft:stone_pickaxe", "minecraft:stone_axe", "minecraft:stone_shovel", "minecraft:stone_sword", "minecraft:stone_hoe")),
    ("iron_tools", "minecraft:crafted", ("minecraft:iron_pickaxe", "minecraft:iron_axe", "minecraft:iron_shovel", "minecraft:iron_sword", "minecraft:iron_hoe")),
    ("iron_tools", "minecraft:used", ("minecraft:iron_pickaxe", "minecraft:iron_axe", "minecraft:iron_shovel", "minecraft:iron_sword", "minecraft:iron_hoe")),
    ("bucket", "minecraft:crafted", ("minecraft:bucket",)),
    ("bucket", "minecraft:used", ("minecraft:bucket", "minecraft:water_bucket", "minecraft:lava_bucket")),
    ("flint_and_steel", "minecraft:crafted", ("minecraft:flint_and_steel",)),
    ("flint_and_steel", "minecraft:used", ("minecraft:flint_and_steel",)),
    ("ender_pearls", "minecraft:picked_up", ("minecraft:ender_pearl",)),
    ("ender_pearls", "minecraft:used", ("minecraft:ender_pearl",)),
    ("eyes_of_ender", "minecraft:crafted", ("minecraft:ender_eye",)),
    ("eyes_of_ender", "minecraft:used", ("minecraft:ender_eye",)),
)
# Paper Figure 13's five message-pattern categories, reconstructed from the
# published bars: warnings, item rescues, shared chests, lessons/tips, exact coords.
PAPER_BEHAVIORS = (
    ("warnings", r"\b(danger|careful|creeper|lava|watch out|watch for|warning|heads up|do not|don't|avoid|incoming|urgent|critical|beware|never (?:end|stand|go|jump|dig|mine|enter|leave))\b"),
    ("rescues", r"\b(rescue|save (?:me|my|him|her|them)|help|stuck|trapped|bring .{0,20}back|recover|retrieve|despawn\w*|pick up|grab my|dropped (?:my|all)|items?)\b"),
    ("shared_chests", r"\b(chest|barrel|storage|deposit|withdraw|stored|drop ?box|bank|shulker)\b"),
    ("lessons", r"\b(lesson|tips?|learned|learn from|remember|next time|note that|rules?|strategy|root cause|work ?around|quirk|protocol|correction)\b"),
    ("coordinates", r"(?<![\w.])(?:-?\d{1,6}\s*,\s*-?\d{1,4}\s*,\s*-?\d{1,6})(?![\w.])|\(\s*-?\d{1,6}\s*,\s*-?\d{1,6}\s*\)|\b(?:x\s*[=:]\s*-?\d+(?:\.\.-?\d+)?[^\n]{0,24}[yz]\s*[=:]\s*-?\d+|z\s*[=:]\s*-?\d+[^\n]{0,24}[xy]\s*[=:]\s*-?\d+)"),
)
PROJECT_LABEL_TO_PAPER = {
    "warning": "warnings",
    "rescue": "rescues",
    "shared_storage": "shared_chests",
    "coordinates": "coordinates",
    "lesson": "lessons",
}
PAPER_DEATH_GROUPS = {
    "Monsters": {"combat", "explosion", "magic", "sonic_boom"},
    "The dragon": {"dragon", "dragon_breath"},
    "Drowning": {"drowning"},
    "Falls and the void": {"void", "fall", "kinetic_energy", "falling_object"},
    "Lava and fire": {"lava", "fire", "hot_floor"},
}
_DRAGON_HP_PATTERNS = (
    re.compile(r"\bdragon(?:'s)?\s+(?:hp|health)\s*(?:is|=|:)?\s*(\d+(?:\.\d+)?)(?:\s*/\s*200(?:\.0)?)?", re.I),
    re.compile(r"\bmetadata\[\s*9\s*\]\s*(?:=|:)\s*(\d+(?:\.\d+)?)", re.I),
)
_CRYSTALS_ALL_DOWN_PATTERN = re.compile(
    r"(?:(?:destroyed|broken|cleared)\s+(?:all\s+)?10\s*/\s*10\s+(?:end\s+)?crystals?\b"
    r"|all\s+10\s+(?:end\s+)?crystals?\s+(?:destroyed|broken|cleared|down|gone)\b)",
    re.I,
)
_CRYSTAL_COUNT_PATTERNS = (
    re.compile(r"\b(?:end\s+)?crystals?\s+(?:remaining|left)\s*(?:is|=|:)?\s*(\d{1,2})\b", re.I),
    re.compile(r"\b(?:remaining|left)\s+(?:end\s+)?crystals?\s*(?:is|=|:)?\s*(\d{1,2})\b", re.I),
    re.compile(r"\b(\d{1,2})\s+(?:end\s+)?crystals?\s+(?:remaining|left)\b", re.I),
    re.compile(r"(?<!destroyed\s)(?<!broken\s)(?<!cleared\s)\b(\d{1,2})\s*/\s*10\s+(?:end\s+)?crystals?\b(?!\s+(?:destroyed|broken|cleared))", re.I),
    re.compile(r"\b(?:end\s+)?crystals?\s*[:=]\s*(\d{1,2})\b", re.I),
)
AGENT_COLORS = ("#4a72b8", "#dc7a1f", "#2f8f6b", "#a33f9e")
TERMINALS = {"succeeded", "failed", "timed_out", "cancelled", "interrupted", "rejected", "invalidated"}
STATUSES = {"execution_accepted", "execution_running", "execution_submitted", "execution_finished",
            "execution_succeeded", "execution_failed", "execution_timed_out", "execution_cancelled",
            "execution_interrupted", "execution_rejected", "execution_invalidated"}


def _ts(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _json(raw):
    try:
        value = json.loads(raw)
        return value if isinstance(value, (dict, list)) else None
    except (ValueError, TypeError):
        return None


def _artifact(run_dir, digest):
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        return None
    try:
        return _json(artifact_bytes(run_dir, digest))
    except (OSError, ValueError, UnicodeError):
        return None


def _offline_uuid(agent):
    return str(uuid.UUID(bytes=hashlib.md5(("OfflinePlayer:" + agent).encode()).digest(), version=3))


def _clamp(value, origin):
    if value is None:
        return None
    if origin is None:
        return 0.0
    return max(0.0, round(value - origin, 3))


def _evidence(row, item=None):
    try:
        raw = row["payload_json"]
        event_seq = row["event_seq"]
    except (KeyError, IndexError):
        raw, event_seq = None, None
    payload = _json(raw or "{}") or {}
    source = (item or {}).get("source") or {}
    return {"event_seq": event_seq, "evidence_id": payload.get("evidence_id"),
            "artifact_sha256": payload.get("artifact_sha256"), "line": source.get("line")}


def _program_series(conn, origin):
    records = {}
    for row in conn.execute("SELECT event_seq, kind, actor_id, received_at, payload_json FROM events WHERE kind LIKE 'execution_%' ORDER BY event_seq"):
        if row["kind"] not in STATUSES:
            continue
        payload = _json(row["payload_json"]) or {}
        inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
        record = inner.get("record") if isinstance(inner.get("record"), dict) else (
            payload.get("record") if isinstance(payload.get("record"), dict) else inner
        )
        execution_id = record.get("execution_id") or inner.get("execution_id") or payload.get("execution_id")
        if not execution_id:
            continue
        agent = record.get("agent_id") or row["actor_id"] or "unknown"
        item = records.setdefault(execution_id, {"execution_id": execution_id, "agent": agent, "event_seq": row["event_seq"]})
        start = _ts(record.get("started_at") or record.get("accepted_at")) or _ts(row["received_at"])
        finish = _ts(record.get("finished_at"))
        status = record.get("status")
        suffix = row["kind"].removeprefix("execution_")
        if suffix in TERMINALS:
            status = suffix
        if start is not None:
            item["start"] = min(item.get("start", start), start)
        if finish is not None:
            item["finish"] = max(item.get("finish", finish), finish)
        if status:
            item["status"] = status
        item["event_seq"] = min(item.get("event_seq", row["event_seq"]), row["event_seq"])
    series = []
    for item in records.values():
        start = item.get("start")
        if start is None:
            continue
        finish = item.get("finish")
        series.append({"agent": item["agent"], "start": _clamp(start, origin),
                       "end": _clamp(finish if finish is not None else start, origin),
                       "status": item.get("status") or "unknown", "event_seq": item["event_seq"],
                       "_start_unix": start})
    series.sort(key=lambda item: (item["start"], item["agent"]))
    return series


def _job_series(conn, origin):
    records = {}
    for row in conn.execute("SELECT event_seq, kind, actor_id, received_at, payload_json FROM events WHERE kind LIKE 'job_%' ORDER BY event_seq"):
        payload = _json(row["payload_json"]) or {}
        inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
        record = inner.get("job") if isinstance(inner.get("job"), dict) else (
            payload.get("job") if isinstance(payload.get("job"), dict) else inner
        )
        job_id = record.get("job_id") or inner.get("job_id") or payload.get("job_id")
        if not job_id:
            continue
        item = records.setdefault(job_id, {"agent": record.get("agent_id") or row["actor_id"] or "unknown", "event_seq": row["event_seq"]})
        received = _ts(row["received_at"])
        start = _ts(record.get("started_at"))
        if start is None and row["kind"] == "job_started":
            start = received
        finish = _ts(record.get("finished_at"))
        suffix = row["kind"].removeprefix("job_")
        if finish is None and suffix in TERMINALS:
            finish = received
        if start is not None:
            item["start"] = min(item.get("start", start), start)
        if finish is not None:
            item["finish"] = max(item.get("finish", finish), finish)
        status = record.get("status") or (suffix if suffix in TERMINALS else None)
        if status:
            item["status"] = status
        item["event_seq"] = min(item.get("event_seq", row["event_seq"]), row["event_seq"])
    out = []
    for item in records.values():
        start = item.get("start")
        if start is None:
            continue
        out.append({"agent": item["agent"], "start": _clamp(start, origin),
                    "end": _clamp(item.get("finish") or start, origin),
                    "status": item.get("status") or "unknown", "event_seq": item["event_seq"],
                    "_start_unix": start})
    out.sort(key=lambda item: item["start"])
    return out


def _server_items(conn, run_dir):
    """Normalized server-log facts (chat/death/advancement) from evidence artifacts."""
    chats, deaths, advancements, memory_events = [], [], [], []
    omitted = Counter()
    for row in conn.execute("SELECT event_seq, payload_json, received_at FROM events WHERE kind='server_log_segment' ORDER BY event_seq"):
        payload = _json(row["payload_json"]) or {}
        data = _artifact(run_dir, payload.get("artifact_sha256"))
        if not isinstance(data, dict):
            omitted["server_log_artifact_unavailable"] += 1
            continue
        for item in data.get("events") or []:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind")
            if kind not in {"chat", "death", "advancement"}:
                continue
            when = _ts(item.get("source_time") or item.get("received_at") or row["received_at"])
            if when is None:
                omitted["server_item_without_time"] += 1
                continue
            actor = item.get("actor_id") or "unknown"
            ref = _evidence(row, item)
            if kind == "chat":
                target, text = chats, (item.get("message") or item.get("raw_message") or "")
                value = {"t": when, "agent": actor, "text": str(text)[:4000],
                         "labels": (item.get("classification") or {}).get("labels") or [], "evidence": ref}
            elif kind == "death":
                target, text = deaths, (item.get("raw_message") or "")
                value = {"t": when, "agent": actor, "cause": item.get("cause") or "unknown",
                         "text": str(text)[:4000], "evidence": ref}
            else:
                target, text = advancements, (item.get("raw_message") or "")
                value = {"t": when, "agent": actor, "title": item.get("title") or "",
                         "canonical_id": item.get("canonical_id"), "text": str(text)[:4000], "evidence": ref}
            target.append(value)
    return chats, deaths, advancements, omitted


def _snapshot_stages(conn, run_dir, agents, origin):
    """Detect the thirteen paper stages from world snapshots and log titles."""
    by_uuid = {_offline_uuid(agent): agent for agent in agents}
    candidates = defaultdict(list)
    snapshots = list(conn.execute("SELECT event_seq, payload_json, received_at FROM events WHERE kind='server_world_snapshot' ORDER BY event_seq"))
    baseline_seen = False
    for row in snapshots:
        payload = _json(row["payload_json"]) or {}
        snapshot = _artifact(run_dir, payload.get("artifact_sha256"))
        if not isinstance(snapshot, dict):
            continue
        baseline = bool(payload.get("baseline"))
        observed = _ts(row["received_at"])
        for relative, digest in (snapshot.get("files") or {}).items():
            if not isinstance(relative, str):
                continue
            player_uuid = Path(relative).stem
            agent = by_uuid.get(player_uuid, agents[0] if len(agents) == 1 else player_uuid)
            if relative.startswith("advancements/"):
                document = _artifact(run_dir, digest)
                if not isinstance(document, dict):
                    continue
                for advancement_id, entry in document.items():
                    stage = ADVANCEMENT_STAGE.get(advancement_id)
                    if not stage or not isinstance(entry, dict) or entry.get("done") is not True:
                        continue
                    times = [_ts(value) for value in (entry.get("criteria") or {}).values() if isinstance(value, str)]
                    times = [value for value in times if value is not None]
                    when = max(times) if times else observed
                    precision = "advancement_criteria" if times else "snapshot_observation_upper_bound"
                    if baseline:
                        when, precision = origin, "baseline"
                    candidates[stage].append({"t": when, "agent": agent, "precision": precision,
                                              "source": "world_advancement:" + advancement_id,
                                              "evidence": _evidence(row)})
            elif relative.startswith("stats/"):
                document = _artifact(run_dir, digest)
                if not isinstance(document, dict):
                    continue
                stats = document.get("stats") if isinstance(document.get("stats"), dict) else {}
                for stage, category, items in STAT_STAGES:
                    values = stats.get(category) if isinstance(stats.get(category), dict) else {}
                    if not any(isinstance(values.get(item), int) and values[item] > 0 for item in items):
                        continue
                    when = origin if baseline else observed
                    if when is None:
                        continue
                    candidates[stage].append({"t": when, "agent": agent,
                                              "precision": "baseline" if baseline else "snapshot_observation_upper_bound",
                                              "source": "world_statistics:" + category, "evidence": _evidence(row)})
        if baseline:
            baseline_seen = True
    return candidates


def _stage_payload(candidates, chats_advancements, origin, duration, running, *, crystals_observed=False):
    stages = []
    for key, label, dimension in STAGE_ORDER:
        items = list(candidates.get(key) or [])
        # Log advancement titles are precise; snapshot candidates are bounds.
        for item in chats_advancements.get(key, []):
            items.append(item)
        if not items:
            if key == "ten_crystals" and not crystals_observed:
                state = "unavailable"
                note = "No End Crystal server snapshot or player crystal observation recorded yet."
            else:
                state = "pending" if running else "not_reached"
                note = None
            stages.append({"key": key, "label": label, "dimension": dimension, "state": state,
                           "t": None, "agent": None, "precision": None, "source": None, "note": note,
                           "evidence": None})
            continue
        items.sort(key=lambda item: (
            item.get("t") is None,
            item["t"] if item.get("t") is not None else float("inf"),
            0 if item.get("precision") != "snapshot_observation_upper_bound" else 1,
        ))
        best = items[0]
        t = _clamp(best.get("t"), origin)
        state = "reached"
        stages.append({"key": key, "label": label, "dimension": dimension, "state": state,
                       "t": t, "agent": best.get("agent"), "precision": best.get("precision"),
                       "source": best.get("source"), "note": None, "evidence": best.get("evidence")})
    return stages


def _behavior_counts(chats):
    counts = Counter()
    by_agent = defaultdict(Counter)
    for item in chats:
        text = (item.get("text") or "").lower()
        for name, pattern in PAPER_BEHAVIORS:
            if re.search(pattern, text):
                counts[name] += 1
                by_agent[item.get("agent") or "unknown"][name] += 1
        for label in item.get("labels") or []:
            name = PROJECT_LABEL_TO_PAPER.get(label)
            if name:
                counts[name + "_via_label"] += 1
    return {"paper": dict(counts), "by_agent": {agent: dict(counter) for agent, counter in by_agent.items()},
            "project_labels": dict(Counter(label for item in chats for label in (item.get("labels") or []))),
            "method": "deterministic regular expressions for paper-style behaviors; project lexical labels are mapped separately; no intent or causal inference"}


def _deaths_payload(deaths):
    raw = Counter(item.get("cause") or "unknown" for item in deaths)
    grouped = Counter()
    by_agent = defaultdict(Counter)
    for cause, count in raw.items():
        group = next((name for name, members in PAPER_DEATH_GROUPS.items() if cause in members), "Other")
        grouped[group] += count
        for item in deaths:
            if (item.get("cause") or "unknown") == cause:
                by_agent[item.get("agent") or "unknown"][group] += 1
    return {"total": len(deaths), "causes": dict(grouped), "raw_causes": dict(raw),
            "by_agent": {agent: dict(counter) for agent, counter in by_agent.items()},
            "method": "paper Figure 13 cause groups; raw server-log causes retained separately"}


def _in_game_days(conn, run_dir, *, cutoff_unix=None):
    rows = conn.execute(
        "SELECT event_seq, received_at, payload_json FROM events WHERE kind='server_world_snapshot' ORDER BY event_seq DESC"
    ).fetchall()
    row = None
    for candidate in rows:
        if cutoff_unix is not None:
            stamp = _ts(candidate["received_at"])
            if stamp is None or stamp > cutoff_unix:
                continue
        row = candidate
        break
    if not row:
        detail = ("no registered world snapshot before first win; server level.dat not collected"
                  if cutoff_unix is not None else "no registered world snapshot; server level.dat not collected")
        return {"value": None, "method": detail}
    payload = _json(row["payload_json"]) or {}
    snapshot = _artifact(run_dir, payload.get("artifact_sha256"))
    level = snapshot.get("level") if isinstance(snapshot, dict) else None
    if not isinstance(level, dict) or level.get("error"):
        return {"value": None, "method": "latest server save has no readable level.dat clock"}
    ticks = level.get("time")
    if not isinstance(ticks, int):
        ticks = level.get("daytime")
    day = level.get("day")
    if isinstance(day, int) and day >= 0:
        value = day
    elif isinstance(ticks, int) and ticks >= 0:
        value = ticks // 24000 + 1
    else:
        return {"value": None, "method": "level.dat has no usable Time/Day"}
    scope_text = "latest server save before first win" if cutoff_unix is not None else "latest server save"
    return {"value": value, "day": value, "ticks": ticks,
            "method": f"world/level.dat clock at {scope_text} (not agent-reported)",
            "snapshot_event_seq": row["event_seq"]}


def _server_crystal_series(connection, run_dir, origin):
    out = []
    for row in connection.execute("SELECT event_seq, received_at, payload_json FROM events WHERE kind='server_world_snapshot' ORDER BY event_seq"):
        payload = _json(row["payload_json"]) or {}
        document = _artifact(run_dir, payload.get("artifact_sha256"))
        if not isinstance(document, dict):
            continue
        summary = document.get("end_crystals")
        if not isinstance(summary, dict) or summary.get("available") is not True:
            continue
        count = summary.get("count")
        if type(count) is not int or not 0 <= count <= 10:
            continue
        when = _ts(row["received_at"])
        out.append({"t": _clamp(when, origin), "_unix_t": when, "count": count,
                    "positions": summary.get("positions") or [],
                    "main_island_complete": summary.get("main_island_complete"),
                    "main_island_chunks": summary.get("main_island_chunks"),
                    "errors": summary.get("errors") or [],
                    "event_seq": row["event_seq"], "source": "server save"})
    return out


def _extract_dragon_text_observations(message: str):
    """Extract (hp, crystal_count) from natural player log text (Paper Fig. 11)."""
    hp = None
    for pattern in _DRAGON_HP_PATTERNS:
        found = pattern.search(message)
        if found:
            try:
                candidate = float(found.group(1))
            except ValueError:
                continue
            if 0.0 <= candidate <= 200.0:
                hp = candidate
                break
    crystals = None
    if _CRYSTALS_ALL_DOWN_PATTERN.search(message):
        crystals = 0
    else:
        for pattern in _CRYSTAL_COUNT_PATTERNS:
            found = pattern.search(message)
            if found:
                try:
                    candidate = int(found.group(1))
                except ValueError:
                    continue
                if 0 <= candidate <= 10:
                    crystals = candidate
                    break
    return hp, crystals


def _dragon_payload(connection, origin, run_dir):
    """Parse structured JSON and natural-text dragon/crystal observations from player logs.

    This is deliberately observation-only: values are agent-observed, never
    server truth, and the UI labels them as such. No extra game tool is exposed;
    agents use the normal console.log path.
    """
    health, crystals = [], []
    server_crystals = _server_crystal_series(connection, run_dir, origin)
    for row in connection.execute(
        "SELECT event_seq, actor_id, received_at, payload_json FROM events "
        "WHERE kind='program_log' AND ("
        "LOWER(payload_json) LIKE '%dragon%' OR LOWER(payload_json) LIKE '%crystal%'"
        ") ORDER BY event_seq ASC"
    ):
        payload = _json(row["payload_json"]) or {}
        if not isinstance(payload, dict):
            continue
        inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
        message = inner.get("message") if isinstance(inner, dict) else None
        if not isinstance(message, str):
            message = payload.get("message")
        if not isinstance(message, str):
            continue
        stamp = _ts(row["received_at"])
        hp = None
        count = None
        parsed_data = None
        match = re.search(r"\{[^{}]{0,2000}\}", message)
        if match:
            try:
                value = json.loads(match.group(0))
            except (ValueError, TypeError):
                value = None
            if isinstance(value, dict):
                parsed_data = value
                raw_hp = value.get("dragon_health", value.get("dragonHealth"))
                if isinstance(raw_hp, (int, float)) and not isinstance(raw_hp, bool) and 0 <= raw_hp <= 1000:
                    hp = float(raw_hp)
                raw_count = value.get("crystals", value.get("crystal_count", value.get("crystalCount")))
                if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool) and 0 <= raw_count <= 10:
                    count = int(raw_count)
        if hp is None or count is None:
            text_hp, text_count = _extract_dragon_text_observations(message)
            if hp is None and text_hp is not None:
                hp = text_hp
            if count is None and text_count is not None:
                count = text_count
        if hp is None and count is None:
            continue
        data_field = parsed_data if parsed_data is not None else {"raw_message": message[:240], "parse_mode": "natural_text"}
        base = {"agent": row["actor_id"], "event_seq": row["event_seq"], "data": data_field}
        if hp is not None:
            health.append({"t": _clamp(stamp, origin), "_unix_t": stamp, "hp": hp, **base})
        if count is not None:
            crystals.append({"t": _clamp(stamp, origin), "_unix_t": stamp, "count": count, **base})
    health.sort(key=lambda item: (item["_unix_t"] is None, item["_unix_t"] or 0.0, item["event_seq"]))
    crystals.sort(key=lambda item: (item["_unix_t"] is None, item["_unix_t"] or 0.0, item["event_seq"]))
    return {"health": health, "crystals": crystals, "server_crystals": server_crystals}


def _strip_internal(items):
    return [{k: v for k, v in item.items() if not k.startswith("_")} for item in items]


def _finalize_dragon(dragon_raw, *, cutoff_unix=None, max_series=MAX_SERIES):
    def keep(items):
        if cutoff_unix is None:
            return items
        return [item for item in items if item.get("_unix_t") is None or item["_unix_t"] <= cutoff_unix]
    health = keep(dragon_raw.get("health", []))
    crystals = keep(dragon_raw.get("crystals", []))
    server_crystals = keep(dragon_raw.get("server_crystals", []))
    available = bool(health or crystals or server_crystals)
    return {
        "available": available,
        "health": _strip_internal(health[-max_series:]),
        "crystals": _strip_internal(crystals[-max_series:]),
        "server_crystals": _strip_internal(server_crystals[-max_series:]),
        "reason": None if available else "no server crystal snapshot and no player dragon_health/crystals observation",
        "basis": "server save counts End Crystal entities; health and per-crystal attribution are player observations, not server truth",
    }, health, crystals, server_crystals


def _state(conn):
    state = {}
    try:
        for row in conn.execute(
            "SELECT key, value_json FROM state WHERE key IN "
            "('status','evaluation','active_wall_seconds','world_epoch','first_success','first_verified_success','first_success_event_seq')"
        ):
            try:
                state[row[0]] = json.loads(row[1])
            except (ValueError, TypeError):
                continue
    except sqlite3.Error:
        return {}
    return state


def _world_payload(manifest, run_dir):
    config = manifest.get("config", {}) if isinstance(manifest, dict) else {}
    server = config.get("server", {}) if isinstance(config, dict) else {}
    world_dir = server.get("world_dir")
    available = bool(world_dir)
    dimensions = []
    if available:
        path = Path(world_dir)
        if not path.is_absolute():
            candidates = [Path(__file__).resolve().parents[2] / path, Path.cwd() / path, Path(run_dir).resolve() / path]
            path = next((candidate for candidate in candidates if candidate.exists()), candidates[0])
        for dim, rel in (("overworld", Path("region")), ("nether", Path("DIM-1") / "region"), ("end", Path("DIM1") / "region")):
            target = path / rel
            try:
                if (target.is_dir() and not target.is_symlink()
                        and not target.parent.is_symlink()
                        and any(entry.is_file() and not entry.is_symlink() for entry in target.glob("*.mca"))):
                    dimensions.append(dim)
            except OSError:
                continue
    if available and not dimensions:
        dimensions = ["overworld"]
    run_id = Path(run_dir).name
    return {"available": available, "url": "/api/world-image?run=" + quote(run_id) + "&style=mesh" if available else None,
            "style": "mesh", "dimensions": dimensions, "default_dimension": "overworld",
            "method": "read-only 160x160-block textured 3D mesh for Overworld, Nether (DIM-1), and The End (DIM1); perspective camera, per-pixel z-buffer; complete saved-world LOD mode is also available",
            "caption": "Saved-world 160x160 textured 3D mesh from the server save (Overworld / Nether / The End; not agent-reported)."}


def _agent_cards(agents, programs, chats, deaths, advancements):
    cards = []
    for index, agent in enumerate(agents):
        cards.append({"id": agent, "color": AGENT_COLORS[index % len(AGENT_COLORS)],
                      "programs": sum(1 for item in programs if item["agent"] == agent),
                      "messages": sum(1 for item in chats if item["agent"] == agent),
                      "deaths": sum(1 for item in deaths if item["agent"] == agent),
                      "advancements": sum(1 for item in advancements if item["agent"] == agent)})
    return cards


def build_figures(run_dir, *, max_series=MAX_SERIES):
    run_dir = Path(run_dir)
    manifest = _json((run_dir / "manifest.json").read_text()) if (run_dir / "manifest.json").is_file() else None
    manifest = manifest if isinstance(manifest, dict) else {}
    config = manifest.get("config") if isinstance(manifest.get("config"), dict) else {}
    agents_cfg = config.get("agents") if isinstance(config.get("agents"), dict) else {}
    agents = [agent for agent in (agents_cfg.get("ids") or []) if isinstance(agent, str)] or ["player1"]
    experiment = config.get("experiment") if isinstance(config.get("experiment"), dict) else {}
    database = run_dir / "events.sqlite3"
    if not database.is_file():
        raise ValueError("events ledger unavailable")
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        state = _state(connection)
        first_row = connection.execute("SELECT event_seq, received_at FROM events ORDER BY event_seq LIMIT 1").fetchone()
        if first_row is None:
            raise ValueError("event ledger empty")
        first_event = connection.execute(
            "SELECT event_seq, received_at FROM events WHERE kind IN ('execution_running','execution_accepted','execution_submitted') ORDER BY event_seq LIMIT 1").fetchone()
        origin_row = first_event or connection.execute(
            "SELECT event_seq, received_at FROM events WHERE kind IN ('run_started','experiment_started') ORDER BY event_seq LIMIT 1").fetchone() or first_row
        origin = _ts(origin_row["received_at"])
        last_row = connection.execute("SELECT event_seq, received_at FROM events ORDER BY event_seq DESC LIMIT 1").fetchone()
        end = _ts(last_row["received_at"]) if last_row else origin
        if origin is None or end is None:
            raise ValueError("ledger times unavailable")
        duration = max(0.0, end - origin)
        run_status = state.get("status") if isinstance(state.get("status"), str) else "unknown"
        running = run_status in {"running", "starting", "recovering"}
        programs_all = _program_series(connection, origin)
        jobs_all = _job_series(connection, origin)
        chats_all, deaths_all, advancements_all, omitted = _server_items(connection, run_dir)
        candidates = _snapshot_stages(connection, run_dir, agents, origin)
        precise = defaultdict(list)
        for item in advancements_all:
            stage = TITLE_STAGE.get((item.get("title") or "").strip().lower())
            if stage:
                precise[stage].append({"t": item["t"], "agent": item.get("agent"), "precision": "source_time",
                                       "source": "server_log:" + str(item.get("title")), "evidence": item.get("evidence")})

        evaluation = state.get("evaluation") if isinstance(state.get("evaluation"), dict) else {}
        first_success_unix = None
        if evaluation.get("capability_success") is True and isinstance(evaluation.get("success_log"), dict):
            first_success_unix = _ts(evaluation["success_log"].get("source_time"))
        if first_success_unix is None and precise.get("ender_dragon"):
            dragon_times = [item["t"] for item in precise["ender_dragon"] if item.get("t") is not None]
            if dragon_times:
                first_success_unix = min(dragon_times)
        if first_success_unix is None:
            success_seq = None
            if evaluation.get("capability_success") is True and type(evaluation.get("first_success_event_seq")) is int:
                success_seq = evaluation["first_success_event_seq"]
            for state_key in ("first_verified_success", "first_success", "first_success_event_seq"):
                raw_val = state.get(state_key)
                candidate_seq = raw_val.get("event_seq", raw_val.get("first_success_event_seq")) if isinstance(raw_val, dict) else raw_val
                if type(candidate_seq) is int and candidate_seq > 0:
                    success_seq = min(success_seq, candidate_seq) if success_seq is not None else candidate_seq
            if success_seq is not None:
                srow = connection.execute("SELECT received_at FROM events WHERE event_seq=?", (success_seq,)).fetchone()
                if srow:
                    first_success_unix = _ts(srow["received_at"])

        win_rel = _clamp(first_success_unix, origin) if first_success_unix is not None else None
        plot_duration = win_rel if win_rel is not None else duration

        dragon_raw = _dragon_payload(connection, origin, run_dir)
        dragon, dragon_health_pre, dragon_crystals_pre, server_crystals_pre = _finalize_dragon(
            dragon_raw, cutoff_unix=first_success_unix, max_series=max_series
        )

        # Require main-island coverage + prior observed crystal count > 0 (or confirmed
        # zero with main_island_complete=True and zero scan errors) before declaring
        # ten_crystals reached, and pass absolute Unix timestamps so _stage_payload
        # never double-subtracts origin.
        positive_obs = [
            (item["_unix_t"], item.get("event_seq") or 0)
            for item in (server_crystals_pre + dragon_crystals_pre)
            if item.get("count", 0) > 0 and item.get("_unix_t") is not None
        ]
        earliest_positive_key = min(positive_obs) if positive_obs else None

        valid_server_zero = []
        for item in server_crystals_pre:
            if item.get("count") != 0 or item.get("_unix_t") is None:
                continue
            errors = item.get("errors") or []
            if _errors_affect_main_island(errors):
                continue
            mic = item.get("main_island_complete")
            after_positive = (
                earliest_positive_key is not None
                and (item["_unix_t"], item.get("event_seq") or 0) > earliest_positive_key
            )
            if mic is True:
                valid_server_zero.append(item)
            elif (mic is False and errors
                  and isinstance(item.get("main_island_chunks"), int)
                  and item["main_island_chunks"] > 0
                  and after_positive):
                valid_server_zero.append(item)
            elif mic is None and not errors and after_positive:
                valid_server_zero.append(item)
        if valid_server_zero:
            first = min(valid_server_zero, key=lambda item: (item["_unix_t"], item.get("event_seq") or 0))
            candidates["ten_crystals"].append({"t": first["_unix_t"], "agent": None,
                "precision": "snapshot_observation_upper_bound", "source": "server_save:end_crystals",
                "evidence": {"event_seq": first.get("event_seq")}})

        valid_player_zero = []
        for item in dragon_crystals_pre:
            if item.get("count") != 0 or item.get("_unix_t") is None:
                continue
            if (earliest_positive_key is not None and (item["_unix_t"], item.get("event_seq") or 0) > earliest_positive_key) or valid_server_zero:
                valid_player_zero.append(item)
        if valid_player_zero:
            first = min(valid_player_zero, key=lambda item: (item["_unix_t"], item.get("event_seq") or 0))
            candidates["ten_crystals"].append({"t": first["_unix_t"], "agent": first.get("agent"),
                "precision": "player_program_observation", "source": "program_observation:ten_crystals",
                "evidence": {"event_seq": first.get("event_seq")}})

        if first_success_unix is not None:
            stage_candidates = defaultdict(list, {
                key: [item for item in items if item.get("t") is None or item["t"] <= first_success_unix]
                for key, items in candidates.items()
            })
            stage_precise = defaultdict(list, {
                key: [item for item in items if item.get("t") is None or item["t"] <= first_success_unix]
                for key, items in precise.items()
            })
        else:
            stage_candidates = candidates
            stage_precise = precise

        crystals_observed = bool(dragon_crystals_pre or server_crystals_pre)
        stages = _stage_payload(stage_candidates, stage_precise, origin, plot_duration, running,
                                crystals_observed=crystals_observed)

        for item in chats_all + deaths_all + advancements_all:
            item["_unix_t"] = item.get("t")
            item["t"] = _clamp(item.get("t"), origin)
        chats_all.sort(key=lambda item: (item["t"] is None, item["t"] or 0.0))
        deaths_all.sort(key=lambda item: (item["t"] is None, item["t"] or 0.0))
        advancements_all.sort(key=lambda item: (item["t"] is None, item["t"] or 0.0))

        # Paper Figure 3 orange marks are *world-server restarts*, not worker
        # runtime resets. Keep the two phenomena separate so a 16-reset soak
        # run cannot visually masquerade as 16 paper-style server restarts.
        restarts_all = []
        runtime_resets_all = []
        for row in connection.execute(
            "SELECT event_seq, kind, actor_id, received_at, payload_json FROM events "
            "WHERE kind IN ('world_stopped','server_stopped','server_started','world_restored',"
            "'runtime_recovery_started','runtime_reset','runtime_soft_reset') ORDER BY event_seq"
        ):
            payload = _json(row["payload_json"]) or {}
            when = _ts(row["received_at"])
            if when is None:
                continue
            item = {"t": _clamp(when, origin), "_unix_t": when, "kind": row["kind"],
                    "reason": (payload.get("reason") if isinstance(payload, dict) else None),
                    "event_seq": row["event_seq"]}
            if row["kind"] in {'world_stopped', 'server_stopped', 'server_started', 'world_restored'}:
                restarts_all.append(item)
            else:
                # P1 soft resets keep their own wire kind here. They recreate the
                # Mineflayer client in the same worker (globals preserved), so
                # they must never be classified as paper-style server restarts.
                runtime_resets_all.append(item)

        def before_win(items, key="_unix_t"):
            if first_success_unix is None:
                return items
            return [item for item in items if item.get(key) is None or item[key] <= first_success_unix]

        pre_programs = before_win(programs_all, "_start_unix")
        pre_jobs = before_win(jobs_all, "_start_unix")
        pre_chats = before_win(chats_all)
        pre_deaths = before_win(deaths_all)
        pre_advancements = before_win(advancements_all)
        pre_restarts = before_win(restarts_all)
        pre_runtime_resets = before_win(runtime_resets_all)

        # Compute hero/Fig. 1/13 aggregates BEFORE truncating timeline arrays to max_series.
        agent_cards = _agent_cards(agents, pre_programs, pre_chats, pre_deaths, pre_advancements)
        behavior = _behavior_counts(pre_chats)
        death_causes = _deaths_payload(pre_deaths)

        whole_agent_cards = _agent_cards(agents, programs_all, chats_all, deaths_all, advancements_all)
        whole_behavior = _behavior_counts(chats_all)
        whole_death_causes = _deaths_payload(deaths_all)

        # Bound the timeline arrays; omitted counts stay visible.
        def bound(items):
            kept = _strip_internal(items[:max_series])
            return kept, max(0, len(items) - len(kept))

        chats, chats_omitted = bound(pre_chats)
        deaths, deaths_omitted = bound(pre_deaths)
        advancements, advancements_omitted = bound(pre_advancements)
        programs, programs_omitted = bound(pre_programs)
        jobs, jobs_omitted = bound(pre_jobs)
        restarts = _strip_internal(pre_restarts)
        runtime_resets = _strip_internal(pre_runtime_resets)

        reached = [stage for stage in stages if stage["state"] == "reached"]
        dimension_bands = []
        labels = {"overworld": "Overworld", "nether": "Nether", "stronghold": "Stronghold", "end": "The End"}
        points = {stage["key"]: stage["t"] for stage in reached}
        boundaries = [("overworld", 0.0)]
        if points.get("nether_portal") is not None:
            boundaries.append(("nether", points["nether_portal"]))
        if points.get("stronghold") is not None:
            boundaries.append(("stronghold", points["stronghold"]))
        if points.get("the_end") is not None:
            boundaries.append(("end", points["the_end"]))
        boundaries.sort(key=lambda item: item[1])
        for index, (key, start) in enumerate(boundaries):
            finish = boundaries[index + 1][1] if index + 1 < len(boundaries) else plot_duration
            if finish >= start:
                dimension_bands.append({"key": key, "label": labels[key], "start": round(start, 3), "end": round(max(start, finish), 3)})

        soft_reset_count = sum(1 for item in runtime_resets if item["kind"] == "runtime_soft_reset")
        in_game_days_pre = _in_game_days(connection, run_dir, cutoff_unix=first_success_unix)
        in_game_days_whole = _in_game_days(connection, run_dir)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "run": {"id": manifest.get("run_id") or run_dir.name, "dir": run_dir.name,
                    "name": experiment.get("name"), "task": experiment.get("task"),
                    "profile": experiment.get("profile"), "status": run_status,
                    "running": running, "origin": origin_row["received_at"],
                    "end": last_row["received_at"], "duration_s": round(plot_duration, 3),
                    "whole_session_duration_s": round(duration, 3),
                    "pre_win_duration_s": round(win_rel, 3) if win_rel is not None else None,
                    "first_success_t": win_rel,
                    "pre_win_cutoff_applied": first_success_unix is not None,
                    "event_count": connection.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                    "capability_success": evaluation.get("capability_success"),
                    "evaluation_status": evaluation.get("status")},
            "agents": agent_cards, "programs": programs, "jobs": jobs,
            "chats": chats, "deaths": deaths, "advancements": advancements,
            "stages": stages, "dimension_bands": dimension_bands,
            "restarts": restarts, "runtime_resets": runtime_resets,
            "soft_reset_count": soft_reset_count,
            "soft_resets": soft_reset_count,
            "behavior": behavior, "death_causes": death_causes,
            "dragon": dragon, "in_game_days": in_game_days_pre,
            "pre_win": {
                "cutoff_applied": first_success_unix is not None,
                "first_success_t": win_rel,
                "duration_s": round(plot_duration, 3),
                "programs": len(pre_programs),
                "jobs": len(pre_jobs),
                "chats": len(pre_chats),
                "deaths": len(pre_deaths),
                "advancements": len(pre_advancements),
                "restarts": len(pre_restarts),
                "in_game_days": in_game_days_pre,
            },
            "whole_session": {
                "duration_s": round(duration, 3),
                "programs": len(programs_all),
                "jobs": len(jobs_all),
                "chats": len(chats_all),
                "deaths": len(deaths_all),
                "advancements": len(advancements_all),
                "restarts": len(restarts_all),
                "agents": whole_agent_cards,
                "behavior": whole_behavior,
                "death_causes": whole_death_causes,
                "in_game_days": in_game_days_whole,
            },
            "world": _world_payload(manifest, run_dir),
            "omitted": {"programs": programs_omitted, "jobs": jobs_omitted, "chats": chats_omitted,
                        "deaths": deaths_omitted, "advancements": advancements_omitted, **dict(omitted)},
            "method": {
                "origin": "first program start (accepted/running event), or run_started when no program exists",
                "time": "seconds since the first program",
                "window": "pre-win cutoff applied at first verified win ([Free the End]) for Figs. 1/3/4/12/13; whole_session totals retained separately",
                "stages": "advancement/stat evidence from registered world snapshots and normalized server log; snapshot observations are upper bounds",
                "authority": "server files and normalized server log only; agent claims are excluded from success and milestones",
                "figures": "Fig.1/4 stages and death strip; Fig.3 lanes and program bars; Fig.5/6/8/14 chat explorer; Fig.12 server crystals + player-observed crystals/health; Fig.13 paper behavior/death groups",
                "journal": "Read-only textured 3D mesh (plus top-down and 2.5D iso) renders are available for Overworld, Nether (DIM-1), and The End (DIM1) when server world files are readable.",
                "in_game_days": "computed from level.dat Time/Day in the latest registered server save (pre-win and whole-session reported separately)",
            },
            "notes": ["The ten-crystal stage combines DIM1/entities server scans (requiring main-island coverage) with player program observations; per-crystal player attribution remains a player observation, not server truth.",
                      "Chat behavior categories are deterministic approximations, not semantic intent.",
                      "Stage times from snapshots are upper bounds; hover shows the precision and evidence reference."],
        }
        return payload
    finally:
        connection.close()

_CACHE = {}
_CACHE_TIME = {}
_CACHE_TTL_S = 30.0
_CACHE_LOCK = threading.RLock()


def figures_for_dashboard(run_dir):
    """Return the figure payload, rebuilding on status/reset changes or after TTL."""
    run_dir = Path(run_dir)
    database = run_dir / "events.sqlite3"
    if not database.is_file():
        return {"error": "events ledger unavailable"}
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        maximum = connection.execute("SELECT MAX(event_seq) FROM events").fetchone()[0]
        row = connection.execute("SELECT value_json FROM state WHERE key='status'").fetchone()
        status = row[0] if row else None
    finally:
        connection.close()
    resolved = str(run_dir.resolve())
    key = (resolved, maximum, status)
    with _CACHE_LOCK:
        now = time.monotonic()
        cached = _CACHE.get(resolved)
        if cached:
            cached_key, cached_payload = cached
            if cached_key == key:
                return cached_payload
            same_status = cached_key[2] == status
            monotonic_advance = (
                cached_key[1] is not None and maximum is not None and maximum >= cached_key[1]
            )
            # TTL rate-limits rebuilds while a live ledger advances under the
            # same status; status transitions or ledger resets rebuild immediately.
            if same_status and monotonic_advance and now - _CACHE_TIME.get(resolved, 0.0) < _CACHE_TTL_S:
                return cached_payload
        payload = build_figures(run_dir)
        _CACHE[resolved] = (key, payload)
        _CACHE_TIME[resolved] = now
        while len(_CACHE) > 8:
            old = next(iter(_CACHE))
            _CACHE.pop(old, None); _CACHE_TIME.pop(old, None)
        return payload
