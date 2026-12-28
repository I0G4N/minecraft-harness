#!/usr/bin/env python3
"""Validate ServerReplay / Replay Mod .mcpr archives without launching Minecraft."""
from __future__ import annotations

import argparse
import json
import struct
import sys
import zipfile
from pathlib import Path
from typing import Any

EXPECTED_MC_VERSION = "1.20.4"
EXPECTED_PROTOCOL = 765
EXPECTED_FORMAT = "MCPR"
UNSAVED_SUFFIXES = (".tmp", ".part", ".mcpr.tmp")
HEADER_STRUCT = struct.Struct(">ii")


def _validate_tmcpr_stream(zf: zipfile.ZipFile, member: str = "recording.tmcpr") -> dict[str, Any]:
    frame_count = 0
    max_timestamp_ms = 0
    prev_timestamp_ms = -1
    non_monotonic_count = 0
    total_packet_bytes = 0
    uncompressed_bytes = 0

    with zf.open(member, "r") as stream:
        while True:
            header = stream.read(HEADER_STRUCT.size)
            if not header:
                break
            if len(header) != HEADER_STRUCT.size:
                raise ValueError(
                    f"truncated frame header at byte {uncompressed_bytes} "
                    f"(got {len(header)} of {HEADER_STRUCT.size} bytes)"
                )
            uncompressed_bytes += len(header)
            ts_ms, pkt_len = HEADER_STRUCT.unpack(header)
            if ts_ms < 0:
                raise ValueError(f"negative frame timestamp {ts_ms} at frame {frame_count}")
            if pkt_len < 0:
                raise ValueError(f"negative packet length {pkt_len} at frame {frame_count}")
            if pkt_len > 64 * 1024 * 1024:
                raise ValueError(f"implausible packet length {pkt_len} at frame {frame_count}")
            if ts_ms < prev_timestamp_ms:
                non_monotonic_count += 1
            prev_timestamp_ms = ts_ms
            if ts_ms > max_timestamp_ms:
                max_timestamp_ms = ts_ms

            remaining = pkt_len
            while remaining > 0:
                chunk = stream.read(min(remaining, 65536))
                if not chunk:
                    raise ValueError(
                        f"truncated packet payload at frame {frame_count} "
                        f"(expected {pkt_len} bytes, missing {remaining})"
                    )
                remaining -= len(chunk)
            uncompressed_bytes += pkt_len
            total_packet_bytes += pkt_len
            frame_count += 1

    return {
        "frame_count": frame_count,
        "max_timestamp_ms": max_timestamp_ms,
        "uncompressed_bytes": uncompressed_bytes,
        "total_packet_bytes": total_packet_bytes,
        "non_monotonic_frames": non_monotonic_count,
    }


def inspect_mcpr_file(
    path: str | Path,
    *,
    expected_mc_version: str = EXPECTED_MC_VERSION,
    expected_protocol: int = EXPECTED_PROTOCOL,
    allow_empty: bool = False,
) -> dict[str, Any]:
    mcpr = Path(path)
    errors: list[str] = []
    report: dict[str, Any] = {
        "path": str(mcpr),
        "ok": False,
        "compressed_bytes": mcpr.stat().st_size if mcpr.is_file() else 0,
        "errors": errors,
    }
    if not mcpr.is_file():
        errors.append("file does not exist")
        return report

    try:
        with zipfile.ZipFile(mcpr, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                errors.append(f"corrupt zip member: {bad}")
                return report

            names = set(zf.namelist())
            for req in ("metaData.json", "recording.tmcpr"):
                if req not in names:
                    errors.append(f"missing required entry: {req}")
            if errors:
                return report

            meta = json.loads(zf.read("metaData.json").decode("utf-8"))
            if not isinstance(meta, dict):
                errors.append("metaData.json is not a JSON object")
                return report

            report["mcversion"] = meta.get("mcversion")
            report["protocol"] = meta.get("protocol")
            report["file_format"] = meta.get("fileFormat")
            report["file_format_version"] = meta.get("fileFormatVersion")
            report["duration_ms"] = meta.get("duration")
            report["date"] = meta.get("date")
            report["players"] = meta.get("players")
            report["server_name"] = meta.get("serverName")
            report["has_crc32"] = "recording.tmcpr.crc32" in names
            report["has_markers"] = "markers.json" in names

            if expected_mc_version and meta.get("mcversion") != expected_mc_version:
                errors.append(
                    f"unexpected mcversion {meta.get('mcversion')!r} (expected {expected_mc_version!r})"
                )
            if expected_protocol and meta.get("protocol") != expected_protocol:
                errors.append(
                    f"unexpected protocol {meta.get('protocol')!r} (expected {expected_protocol!r})"
                )
            if meta.get("fileFormat") != EXPECTED_FORMAT:
                errors.append(
                    f"unexpected fileFormat {meta.get('fileFormat')!r} (expected {EXPECTED_FORMAT!r})"
                )
            duration = meta.get("duration")
            if not isinstance(duration, int) or isinstance(duration, bool) or duration < 0:
                errors.append(f"invalid duration: {duration!r}")
            elif duration == 0 and not allow_empty:
                errors.append("duration is 0ms (pass --allow-empty to permit)")
            players = meta.get("players")
            if not isinstance(players, list) or (not players and not allow_empty):
                errors.append(f"missing or empty players list: {players!r}")

            stream_stats = _validate_tmcpr_stream(zf, "recording.tmcpr")
            report.update(stream_stats)
            if stream_stats["frame_count"] == 0 and not allow_empty:
                errors.append("recording.tmcpr contains 0 frames")
    except (zipfile.BadZipFile, UnicodeDecodeError, ValueError, OSError) as exc:
        errors.append(str(exc))
        return report

    report["ok"] = len(errors) == 0
    return report


def _find_leftover_temp_entries(root: Path) -> list[str]:
    leftovers: list[str] = []
    for entry in sorted(root.rglob("*")):
        name = entry.name
        if name.endswith(UNSAVED_SUFFIXES):
            leftovers.append(str(entry))
            continue
        if entry.is_file() and name in {"recording.tmcpr", "metaData.json"}:
            # Unpacked recording directory left behind when a replay was never zipped/finalized.
            leftovers.append(str(entry.parent))
    return sorted(set(leftovers))


def inspect_recordings_dir(
    path: str | Path,
    *,
    expected_mc_version: str = EXPECTED_MC_VERSION,
    expected_protocol: int = EXPECTED_PROTOCOL,
    allow_empty: bool = False,
) -> dict[str, Any]:
    root = Path(path)
    if not root.is_dir():
        return {
            "root": str(root),
            "ok": False,
            "file_count": 0,
            "files": [],
            "leftovers": [],
            "errors": ["recordings directory does not exist"],
        }
    mcpr_files = sorted(root.rglob("*.mcpr"))
    leftovers = _find_leftover_temp_entries(root)
    results = [
        inspect_mcpr_file(
            f,
            expected_mc_version=expected_mc_version,
            expected_protocol=expected_protocol,
            allow_empty=allow_empty,
        )
        for f in mcpr_files
    ]
    errors: list[str] = []
    if not results and not allow_empty:
        errors.append("no .mcpr files found")
    if leftovers:
        errors.append(f"unfinalized/temp recording artifacts present: {leftovers}")
    if any(not r["ok"] for r in results):
        errors.append("one or more .mcpr files failed validation")

    players_seen = sorted(
        {str(p) for r in results for p in (r.get("players") or []) if isinstance(p, str)}
    )
    return {
        "root": str(root),
        "ok": len(errors) == 0,
        "file_count": len(results),
        "valid_count": sum(1 for r in results if r["ok"]),
        "total_frames": sum(int(r.get("frame_count") or 0) for r in results),
        "total_compressed_bytes": sum(int(r.get("compressed_bytes") or 0) for r in results),
        "total_uncompressed_bytes": sum(int(r.get("uncompressed_bytes") or 0) for r in results),
        "players_seen": players_seen,
        "leftovers": leftovers,
        "files": results,
        "errors": errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path, help="Path to a .mcpr file or recordings directory")
    parser.add_argument("--mc-version", default=EXPECTED_MC_VERSION)
    parser.add_argument("--protocol", type=int, default=EXPECTED_PROTOCOL)
    parser.add_argument("--allow-empty", action="store_true")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    target = args.target
    if target.is_file() and target.suffix == ".mcpr":
        summary = inspect_mcpr_file(
            target,
            expected_mc_version=args.mc_version,
            expected_protocol=args.protocol,
            allow_empty=args.allow_empty,
        )
        ok = bool(summary["ok"])
    else:
        summary = inspect_recordings_dir(
            target,
            expected_mc_version=args.mc_version,
            expected_protocol=args.protocol,
            allow_empty=args.allow_empty,
        )
        ok = bool(summary["ok"])

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        if "files" in summary:
            status = "PASS" if ok else "FAIL"
            print(
                f"{status}: {summary.get('valid_count', 0)}/{summary.get('file_count', 0)} .mcpr valid, "
                f"frames={summary.get('total_frames', 0)}, "
                f"compressed={summary.get('total_compressed_bytes', 0)}B, "
                f"leftovers={len(summary.get('leftovers', []))}"
            )
            for item in summary["files"]:
                tag = "OK" if item["ok"] else "ERR"
                print(
                    f"  [{tag}] {item['path']} mc={item.get('mcversion')} proto={item.get('protocol')} "
                    f"dur={item.get('duration_ms')}ms frames={item.get('frame_count')} "
                    f"max_ts={item.get('max_timestamp_ms')}ms size={item.get('compressed_bytes')}B "
                    f"players={item.get('players')} errors={item.get('errors')}"
                )
            for err in summary["errors"]:
                print(f"  ERROR: {err}", file=sys.stderr)
        else:
            status = "PASS" if ok else "FAIL"
            print(
                f"{status}: {summary['path']} mc={summary.get('mcversion')} proto={summary.get('protocol')} "
                f"dur={summary.get('duration_ms')}ms frames={summary.get('frame_count')} "
                f"max_ts={summary.get('max_timestamp_ms')}ms size={summary.get('compressed_bytes')}B "
                f"players={summary.get('players')} errors={summary.get('errors')}"
            )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
