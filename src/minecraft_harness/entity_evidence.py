"""Read-only entity evidence from the server's saved world.

Only End Crystal count/positions are extracted. A vanilla saved world does not
record which player destroyed a crystal; per-crystal attribution therefore
remains a player observation, not server truth.
"""
from __future__ import annotations

from pathlib import Path
import re

from .environment import _NBT
from .world_mesh import _Region

_REGION_NAME = re.compile(r"^r\.(-?\d+)\.(-?\d+)\.mca$")
# All 10 Vanilla End obsidian pillars stand on a circle of radius ~42 around
# (0, 0), well inside -64..64, -64..64 (chunks -4..4). The arrival obsidian
# platform sits at (100, 49, 0) (chunk 6, 0), outside this box.
_MAIN_ISLAND_MIN_CHUNK = -4
_MAIN_ISLAND_MAX_CHUNK = 4


def _is_main_island_chunk(chunk_x: int, chunk_z: int) -> bool:
    return (_MAIN_ISLAND_MIN_CHUNK <= chunk_x <= _MAIN_ISLAND_MAX_CHUNK
            and _MAIN_ISLAND_MIN_CHUNK <= chunk_z <= _MAIN_ISLAND_MAX_CHUNK)


def _region_overlaps_main_island(region_x: int | None, region_z: int | None) -> bool:
    if region_x is None or region_z is None:
        return True
    min_cx = region_x * 32
    max_cx = min_cx + 31
    min_cz = region_z * 32
    max_cz = min_cz + 31
    return (min_cx <= _MAIN_ISLAND_MAX_CHUNK and max_cx >= _MAIN_ISLAND_MIN_CHUNK
            and min_cz <= _MAIN_ISLAND_MAX_CHUNK and max_cz >= _MAIN_ISLAND_MIN_CHUNK)


def end_crystal_summary(world_dir: str | Path) -> dict:
    world = Path(world_dir)
    candidates = [world / "DIM1" / "entities"]
    existing = [path for path in candidates if path.is_dir() and not path.is_symlink()]
    if not existing:
        return {"available": False, "count": None, "positions": [],
                "chunks_read": 0, "corrupt_chunks": 0,
                "main_island_chunks": 0, "main_island_complete": False, "pillars_scanned": False,
                "errors": [],
                "method": "world/DIM1/entities not present; the End has not been saved or was not generated",
                "source": "server save"}
    positions = []
    chunks = 0
    corrupt_chunks = 0
    main_island_chunks = 0
    region_errors = 0
    main_island_region_errors = 0
    main_island_corrupt_chunks = 0
    errors = []

    def note_error(message: str) -> None:
        if len(errors) < 20:
            errors.append(message)

    for directory in existing:
        for path in sorted(directory.glob("*.mca")):
            match = _REGION_NAME.fullmatch(path.name)
            region_x = int(match.group(1)) if match else None
            region_z = int(match.group(2)) if match else None
            overlaps_main = _region_overlaps_main_island(region_x, region_z)
            if path.is_symlink():
                region_errors += 1
                if overlaps_main:
                    main_island_region_errors += 1
                note_error(f"{path.name}: entity region is a symlink")
                continue
            try:
                size = path.stat().st_size
            except OSError as exc:
                region_errors += 1
                if overlaps_main:
                    main_island_region_errors += 1
                note_error(f"{path.name}: {exc}")
                continue
            if size == 0:
                continue
            region = None
            try:
                region = _Region(path)
            except (OSError, ValueError, EOFError) as exc:
                region_errors += 1
                if overlaps_main:
                    main_island_region_errors += 1
                note_error(f"{path.name}: {exc}")
                continue
            try:
                for local_x in range(32):
                    for local_z in range(32):
                        try:
                            payload = region.chunk_payload(local_x, local_z)
                            if not payload:
                                continue
                            parser = _NBT(payload)
                            if parser.number(">B") != 10:
                                continue
                            parser.text()
                            document = parser.value(10)
                        except (OSError, ValueError, EOFError) as exc:
                            corrupt_chunks += 1
                            if (region_x is None or region_z is None
                                    or _is_main_island_chunk(region_x * 32 + local_x, region_z * 32 + local_z)):
                                main_island_corrupt_chunks += 1
                            note_error(f"{path.name}[{local_x},{local_z}]: {exc}")
                            continue
                        chunks += 1
                        if region_x is not None and region_z is not None:
                            world_cx = region_x * 32 + local_x
                            world_cz = region_z * 32 + local_z
                        elif (isinstance(document, dict) and isinstance(document.get("Position"), list)
                              and len(document["Position"]) == 2
                              and all(type(value) is int for value in document["Position"])):
                            world_cx, world_cz = document["Position"]
                        else:
                            world_cx = world_cz = None
                        if world_cx is not None and world_cz is not None and _is_main_island_chunk(world_cx, world_cz):
                            main_island_chunks += 1
                        entities = document.get("Entities") if isinstance(document, dict) else None
                        if not isinstance(entities, list):
                            continue
                        for entity in entities:
                            if not isinstance(entity, dict) or entity.get("id") != "minecraft:end_crystal":
                                continue
                            pos = entity.get("Pos")
                            if isinstance(pos, list) and len(pos) == 3 and all(
                                    isinstance(value, (int, float)) and not isinstance(value, bool)
                                    for value in pos):
                                positions.append([round(float(value), 3) for value in pos])
                            else:
                                positions.append(None)
            finally:
                if region is not None:
                    try:
                        region.close()
                    except Exception:
                        pass
    main_island_complete = (main_island_chunks > 0
                            and main_island_region_errors == 0
                            and main_island_corrupt_chunks == 0)
    if chunks == 0:
        return {"available": False, "count": None, "positions": [], "errors": errors,
                "chunks_read": 0, "corrupt_chunks": corrupt_chunks,
                "main_island_chunks": 0, "main_island_complete": False, "pillars_scanned": False,
                "method": "entity regions exist but no readable entity chunks",
                "source": "server save"}
    if len(positions) == 0 and main_island_chunks == 0:
        return {"available": False, "count": None, "positions": [], "errors": errors,
                "chunks_read": chunks, "corrupt_chunks": corrupt_chunks,
                "main_island_chunks": 0, "main_island_complete": False, "pillars_scanned": False,
                "method": "world/DIM1/entities has no main-island chunks (-64..64, -64..64) scanned; obsidian platform arrival cannot confirm 0 crystals",
                "source": "server save"}
    return {"available": True, "count": len(positions),
            "positions": [position for position in positions if position is not None],
            "errors": errors, "chunks_read": chunks, "corrupt_chunks": corrupt_chunks,
            "main_island_chunks": main_island_chunks,
            "main_island_complete": main_island_complete,
            "pillars_scanned": main_island_complete,
            "method": "read-only world/DIM1/entities scan for minecraft:end_crystal",
            "source": "server save"}
