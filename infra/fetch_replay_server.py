#!/usr/bin/env python3
"""Fetch pinned Minecraft 1.20.4 Fabric + ServerReplay artifacts with checksum verification."""
from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path
from urllib.request import Request, urlopen

MINECRAFT_VERSION = "1.20.4"
FABRIC_LOADER_VERSION = "0.20.1"
FABRIC_INSTALLER_VERSION = "2.0.1"
FABRIC_SERVER_JAR_URL = (
    f"https://meta.fabricmc.net/v2/versions/loader/"
    f"{MINECRAFT_VERSION}/{FABRIC_LOADER_VERSION}/{FABRIC_INSTALLER_VERSION}/server/jar"
)

PINNED_MODS = [
    {
        "name": "server-replay",
        "version": "1.1.3+mc1.20.4",
        "modrinth_version_id": "HQ3ygzoF",
        "filename": "ServerReplay-1.1.3+mc1.20.4.jar",
        "url": "https://cdn.modrinth.com/data/qCvSZ8ra/versions/HQ3ygzoF/ServerReplay-1.1.3%2Bmc1.20.4.jar",
        "size": 8123584,
        "sha1": "33752fabe7f38267923cd33f41bd201e55a7e410",
        "sha512": "d79d9e5bc2c62ce11b897ac803bd338d45c0dcf873e22b16ea46ab97ea318f4001e2f4fa8517b40709ad737e81038308a879c663d5fc31f72ef53876124b2552",
    },
    {
        "name": "fabric-api",
        "version": "0.97.3+1.20.4",
        "modrinth_version_id": "BPX6fK06",
        "filename": "fabric-api-0.97.3+1.20.4.jar",
        "url": "https://cdn.modrinth.com/data/P7dR8mSH/versions/BPX6fK06/fabric-api-0.97.3%2B1.20.4.jar",
        "size": 2187523,
        "sha1": "a21f3c7e700b9fc3a28e896979a07ec489507143",
        "sha512": "ea1e47672a1e0fef7fa3fd7f7b396b5a8fb2c46e6ce33dbc4cc2b8d320bc7b775a0de42a478302419c8063c47fbc18bb2ad7551772f54af8059132ac2cb4f108",
    },
    {
        "name": "fabric-language-kotlin",
        "version": "1.14.4+kotlin.2.5.0",
        "modrinth_version_id": "5gm6MHc3",
        "filename": "fabric-language-kotlin-1.14.4+kotlin.2.5.0.jar",
        "url": "https://cdn.modrinth.com/data/Ha28R6CL/versions/5gm6MHc3/fabric-language-kotlin-1.14.4%2Bkotlin.2.5.0.jar",
        "size": 8344584,
        "sha1": "0f6486d270a42d8004139b593fee2367756a3b2b",
        "sha512": "abba59557a24f1a8d01d5d34106bea4ab3af5e20a3329ca09ec838247105eacdcadf8c6bbf8c94a7849623df6b28efab17dd6fbe3729a57c83af982db6e9aac7",
    },
]

USER_AGENT = "minecraft-harness-fetch-replay/1.0"


def _digests(path: Path) -> dict[str, object]:
    raw = path.read_bytes()
    return {
        "size": len(raw),
        "sha1": hashlib.sha1(raw).hexdigest(),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "sha512": hashlib.sha512(raw).hexdigest(),
    }


def _matches(path: Path, *, expected_sha1: str | None = None, expected_sha256: str | None = None,
             expected_sha512: str | None = None, expected_size: int | None = None) -> bool:
    if not path.is_file():
        return False
    info = _digests(path)
    if expected_size is not None and info["size"] != expected_size:
        return False
    if expected_sha1 is not None and info["sha1"] != expected_sha1:
        return False
    if expected_sha256 is not None and info["sha256"] != expected_sha256:
        return False
    if expected_sha512 is not None and info["sha512"] != expected_sha512:
        return False
    return True


def _download(url: str, dest: Path, *, expected_sha1: str | None = None,
              expected_sha512: str | None = None, expected_size: int | None = None) -> dict[str, object]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if _matches(dest, expected_sha1=expected_sha1, expected_sha512=expected_sha512, expected_size=expected_size):
        return _digests(dest)
    req = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=120) as stream:
        raw = stream.read()
    if expected_size is not None and len(raw) != expected_size:
        raise RuntimeError(f"Size mismatch for {dest.name}: got {len(raw)}, expected {expected_size}")
    if expected_sha1 is not None and hashlib.sha1(raw).hexdigest() != expected_sha1:
        raise RuntimeError(f"SHA1 mismatch for {dest.name}")
    if expected_sha512 is not None and hashlib.sha512(raw).hexdigest() != expected_sha512:
        raise RuntimeError(f"SHA512 mismatch for {dest.name}")
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_bytes(raw)
    tmp.replace(dest)
    return _digests(dest)


def _ensure_vanilla_server(infra_dir: Path) -> dict[str, object]:
    lock_path = infra_dir / "server-lock.json"
    server_jar = infra_dir / ".cache" / f"server-{MINECRAFT_VERSION}.jar"
    expected_sha1 = None
    expected_sha256 = None
    if lock_path.is_file():
        existing = json.loads(lock_path.read_text(encoding="utf-8"))
        expected_sha1 = existing.get("server_sha1")
        expected_sha256 = existing.get("server_sha256")
    if not _matches(server_jar, expected_sha1=expected_sha1, expected_sha256=expected_sha256):
        sys.path.insert(0, str(infra_dir))
        import fetch_server  # noqa: PLC0415

        fetch_server.main()
    if not _matches(server_jar, expected_sha1=expected_sha1, expected_sha256=expected_sha256):
        raise RuntimeError(f"Vanilla server jar verification failed: {server_jar}")
    info = _digests(server_jar)
    return {"filename": server_jar.name, "minecraft_version": MINECRAFT_VERSION, **info}


def main() -> None:
    infra_dir = Path(__file__).resolve().parent
    cache_dir = infra_dir / ".cache" / "replay"
    upstream_dir = cache_dir / "upstream"
    mods_dir = cache_dir / "mods"
    upstream_dir.mkdir(parents=True, exist_ok=True)
    mods_dir.mkdir(parents=True, exist_ok=True)

    sys.path.insert(0, str(infra_dir))
    import patch_server_replay  # noqa: PLC0415

    vanilla = _ensure_vanilla_server(infra_dir)

    existing_lock_path = infra_dir / "replay-server-lock.json"
    existing_fabric_sha256 = None
    if existing_lock_path.is_file():
        try:
            old_lock = json.loads(existing_lock_path.read_text(encoding="utf-8"))
            if (old_lock.get("fabric_loader_version") == FABRIC_LOADER_VERSION
                    and old_lock.get("fabric_installer_version") == FABRIC_INSTALLER_VERSION):
                existing_fabric_sha256 = (old_lock.get("fabric_launcher") or {}).get("sha256")
        except (OSError, ValueError):
            existing_fabric_sha256 = None

    fabric_jar = cache_dir / "fabric-server-launch.jar"
    if existing_fabric_sha256 and _matches(fabric_jar, expected_sha256=existing_fabric_sha256):
        fabric_info = _digests(fabric_jar)
    else:
        fabric_info = _download(FABRIC_SERVER_JAR_URL, fabric_jar)
    with zipfile.ZipFile(fabric_jar) as zf:
        if "META-INF/MANIFEST.MF" not in zf.namelist():
            raise RuntimeError(f"Invalid Fabric server launcher jar: {fabric_jar}")

    expected_mod_names = {m["filename"] for m in PINNED_MODS}
    for stale in mods_dir.glob("*.jar"):
        if stale.name not in expected_mod_names:
            stale.unlink()

    locked_mods = []
    for mod in PINNED_MODS:
        if mod["name"] == "server-replay":
            upstream_dest = upstream_dir / mod["filename"]
            # Migrate an already-downloaded pristine jar if present.
            dest = mods_dir / mod["filename"]
            if not upstream_dest.is_file() and _matches(
                dest, expected_sha1=mod["sha1"], expected_sha512=mod["sha512"], expected_size=mod["size"]
            ):
                upstream_dest.write_bytes(dest.read_bytes())
            upstream_info = _download(
                mod["url"],
                upstream_dest,
                expected_sha1=mod["sha1"],
                expected_sha512=mod["sha512"],
                expected_size=mod["size"],
            )
            patched_classes = patch_server_replay.patch_server_replay_jar(upstream_dest, dest)
            with zipfile.ZipFile(dest) as zf:
                if "fabric.mod.json" not in zf.namelist():
                    raise RuntimeError(f"Mod jar missing fabric.mod.json: {dest}")
            patched_info = _digests(dest)
            locked_mods.append({
                "name": mod["name"],
                "version": mod["version"],
                "modrinth_version_id": mod["modrinth_version_id"],
                "filename": mod["filename"],
                "url": mod["url"],
                **upstream_info,
                "patch": "patch_server_replay.py",
                "patched_classes": patched_classes,
                "patched_size": patched_info["size"],
                "patched_sha256": patched_info["sha256"],
            })
            continue
        dest = mods_dir / mod["filename"]
        info = _download(
            mod["url"],
            dest,
            expected_sha1=mod["sha1"],
            expected_sha512=mod["sha512"],
            expected_size=mod["size"],
        )
        with zipfile.ZipFile(dest) as zf:
            if "fabric.mod.json" not in zf.namelist():
                raise RuntimeError(f"Mod jar missing fabric.mod.json: {dest}")
        locked_mods.append({
            "name": mod["name"],
            "version": mod["version"],
            "modrinth_version_id": mod["modrinth_version_id"],
            "filename": mod["filename"],
            "url": mod["url"],
            **info,
        })

    lock = {
        "schema_version": 1,
        "minecraft_version": MINECRAFT_VERSION,
        "protocol_version": 765,
        "fabric_loader_version": FABRIC_LOADER_VERSION,
        "fabric_installer_version": FABRIC_INSTALLER_VERSION,
        "vanilla_server": vanilla,
        "fabric_launcher": {
            "filename": fabric_jar.name,
            "url": FABRIC_SERVER_JAR_URL,
            **fabric_info,
        },
        "mods": locked_mods,
    }
    encoded = json.dumps(lock, indent=2) + "\n"
    existing_lock_path.write_text(encoded, encoding="utf-8")
    (cache_dir / "replay-server-lock.json").write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == "__main__":
    main()
