#!/usr/bin/env python3
"""Apply deterministic JVM classfile thread-safety fixes to ServerReplay 1.1.3+mc1.20.4.

Upstream ServerReplay 1.1.3 (final 1.20.4 release) runs player-login hooks on
concurrent Netty Server IO threads and mutates/iterates three unsynchronized
shared structures, throwing java.util.ConcurrentModificationException when
multiple bots connect simultaneously:

1. PlayerRecorders: LinkedHashMap/HashMap -> ConcurrentHashMap, synchronize create().
2. RecorderRecoverer: HashSet -> CopyOnWriteArraySet, synchronize add/remove/write/read.
3. PacketTypeRegistry: synchronize static get(ProtocolVersion, State).

No bytecode instructions or stack-map frames are altered; only CONSTANT_Utf8
class/descriptor strings and method ACC_SYNCHRONIZED (0x0020) flags are updated.
"""
from __future__ import annotations

import argparse
import struct
import zipfile
from pathlib import Path

ACC_SYNCHRONIZED = 0x0020


def _read_u2(buf: bytes, pos: int) -> tuple[int, int]:
    return struct.unpack_from(">H", buf, pos)[0], pos + 2


def _read_u4(buf: bytes, pos: int) -> tuple[int, int]:
    return struct.unpack_from(">I", buf, pos)[0], pos + 4


def patch_classfile(
    data: bytes,
    *,
    utf8_replacements: dict[str, str] | None = None,
    sync_methods: set[tuple[str, str]] | None = None,
    label: str = "<class>",
) -> bytes:
    utf8_replacements = utf8_replacements or {}
    sync_methods = sync_methods or set()

    if data[:4] != b"\xca\xfe\xba\xbe":
        raise ValueError(f"{label}: invalid JVM class magic")

    header = data[:8]
    pos = 8
    cp_count, pos = _read_u2(data, pos)

    # Parse constant pool verbatim while storing raw Modified-UTF-8 bytes losslessly.
    cp_raw: list[tuple[int, bytes]] = [(0, b"")]
    utf8_map: dict[int, bytes] = {}
    i = 1
    while i < cp_count:
        tag = data[pos]
        start = pos
        pos += 1
        if tag == 1:  # CONSTANT_Utf8
            ln, pos = _read_u2(data, pos)
            raw_utf8 = data[pos : pos + ln]
            pos += ln
            cp_raw.append((1, raw_utf8))
            utf8_map[i] = raw_utf8
        elif tag in (7, 8, 16, 19, 20):
            pos += 2
            cp_raw.append((tag, data[start:pos]))
        elif tag in (3, 4, 9, 10, 11, 12, 17, 18):
            pos += 4
            cp_raw.append((tag, data[start:pos]))
        elif tag in (5, 6):
            pos += 8
            cp_raw.append((tag, data[start:pos]))
            cp_raw.append((0, b""))  # wide slot placeholder
            i += 1
        elif tag == 15:
            pos += 3
            cp_raw.append((tag, data[start:pos]))
        else:
            raise ValueError(f"{label}: unsupported constant pool tag {tag} at index {i}")
        i += 1

    replacements_bytes = {k.encode("utf-8"): v.encode("utf-8") for k, v in utf8_replacements.items()}
    sync_methods_bytes = {(n.encode("utf-8"), d.encode("utf-8")) for n, d in sync_methods}

    cp_out = bytearray()
    cp_out.extend(struct.pack(">H", cp_count))
    replaced_keys: set[bytes] = set()
    for idx in range(1, len(cp_raw)):
        tag, payload = cp_raw[idx]
        if tag == 0:
            continue
        if tag == 1:
            if payload in replacements_bytes:
                encoded = replacements_bytes[payload]
                replaced_keys.add(payload)
                utf8_map[idx] = encoded
            else:
                encoded = payload
            cp_out.append(1)
            cp_out.extend(struct.pack(">H", len(encoded)))
            cp_out.extend(encoded)
        else:
            cp_out.extend(payload)

    missing_utf8 = sorted(k.decode("utf-8") for k in (set(replacements_bytes) - replaced_keys))
    if missing_utf8:
        raise ValueError(f"{label}: expected Utf8 entries not found: {missing_utf8}")

    # Remainder of classfile: access/this/super/interfaces/fields/methods/attrs.
    body = bytearray(data[pos:])
    bpos = 6  # access_flags, this_class, super_class
    if_count, bpos = _read_u2(body, bpos)
    bpos += 2 * if_count

    fields_count, bpos = _read_u2(body, bpos)
    for _ in range(fields_count):
        bpos += 6  # access_flags, name_index, descriptor_index
        attr_count, bpos = _read_u2(body, bpos)
        for _ in range(attr_count):
            bpos += 2  # attribute_name_index
            attr_len, bpos = _read_u4(body, bpos)
            bpos += attr_len

    methods_count, bpos = _read_u2(body, bpos)
    synced_found: set[tuple[bytes, bytes]] = set()
    for _ in range(methods_count):
        flags_pos = bpos
        m_flags, bpos = _read_u2(body, bpos)
        name_idx, bpos = _read_u2(body, bpos)
        desc_idx, bpos = _read_u2(body, bpos)
        sig = (utf8_map.get(name_idx, b""), utf8_map.get(desc_idx, b""))
        if sig in sync_methods_bytes:
            struct.pack_into(">H", body, flags_pos, m_flags | ACC_SYNCHRONIZED)
            synced_found.add(sig)
        attr_count, bpos = _read_u2(body, bpos)
        for _ in range(attr_count):
            bpos += 2
            attr_len, bpos = _read_u4(body, bpos)
            bpos += attr_len

    missing_methods = sorted(
        (n.decode("utf-8"), d.decode("utf-8")) for n, d in (sync_methods_bytes - synced_found)
    )
    if missing_methods:
        raise ValueError(f"{label}: expected methods not found: {missing_methods}")

    return header + bytes(cp_out) + bytes(body)


CLASS_PATCHES: dict[str, dict[str, object]] = {
    "me/senseiwells/replay/player/PlayerRecorders.class": {
        "utf8_replacements": {
            "java/util/LinkedHashMap": "java/util/concurrent/ConcurrentHashMap",
            "Ljava/util/LinkedHashMap;": "Ljava/util/concurrent/ConcurrentHashMap;",
            "java/util/HashMap": "java/util/concurrent/ConcurrentHashMap",
            "Ljava/util/HashMap;": "Ljava/util/concurrent/ConcurrentHashMap;",
        },
        "sync_methods": {
            (
                "create",
                "(Lnet/minecraft/server/MinecraftServer;Lcom/mojang/authlib/GameProfile;)Lme/senseiwells/replay/player/PlayerRecorder;",
            ),
        },
    },
    "me/senseiwells/replay/recorder/RecorderRecoverer.class": {
        "utf8_replacements": {
            "java/util/HashSet": "java/util/concurrent/CopyOnWriteArraySet",
        },
        "sync_methods": {
            ("add", "(Lme/senseiwells/replay/recorder/ReplayRecorder;)V"),
            ("remove", "(Lme/senseiwells/replay/recorder/ReplayRecorder;)V"),
            ("write", "()V"),
            ("read", "()Ljava/util/Set;"),
        },
    },
    "com/replaymod/replaystudio/protocol/PacketTypeRegistry.class": {
        "utf8_replacements": {},
        "sync_methods": {
            (
                "get",
                "(Lcom/replaymod/replaystudio/lib/viaversion/api/protocol/version/ProtocolVersion;Lcom/replaymod/replaystudio/lib/viaversion/api/protocol/packet/State;)Lcom/replaymod/replaystudio/protocol/PacketTypeRegistry;",
            ),
        },
    },
}


def patch_server_replay_jar(src_jar: str | Path, dst_jar: str | Path) -> list[str]:
    src = Path(src_jar)
    dst = Path(dst_jar)
    if not src.is_file():
        raise FileNotFoundError(f"Source ServerReplay jar not found: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")

    patched: list[str] = []
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(tmp, "w") as zout:
        present = set(zin.namelist())
        missing = sorted(set(CLASS_PATCHES) - present)
        if missing:
            raise ValueError(f"Missing target classes in {src}: {missing}")
        for info in zin.infolist():
            raw = zin.read(info.filename)
            spec = CLASS_PATCHES.get(info.filename)
            if spec is not None:
                raw = patch_classfile(
                    raw,
                    utf8_replacements=spec["utf8_replacements"],  # type: ignore[arg-type]
                    sync_methods=spec["sync_methods"],  # type: ignore[arg-type]
                    label=info.filename,
                )
                patched.append(info.filename)
            # Preserve deterministic metadata and compression type.
            zi = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
            zi.compress_type = info.compress_type
            zi.external_attr = info.external_attr
            zi.internal_attr = info.internal_attr
            zi.create_system = info.create_system
            zout.writestr(zi, raw)

    tmp.replace(dst)
    return patched


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("src_jar", type=Path)
    parser.add_argument("dst_jar", type=Path)
    args = parser.parse_args(argv)
    patched = patch_server_replay_jar(args.src_jar, args.dst_jar)
    print(f"Patched {len(patched)} classes into {args.dst_jar}: {', '.join(patched)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
