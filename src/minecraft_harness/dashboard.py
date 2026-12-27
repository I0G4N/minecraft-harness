"""Local operator timeline. Player code never receives this listener or its token."""
from __future__ import annotations

from collections import OrderedDict
import gzip
import hashlib
import html
import codecs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
from importlib.resources import files
import ipaddress
import json
import math
import os
import select
import socket
import stat
import tempfile
import threading
import time
from pathlib import Path
import re
import secrets
import sqlite3
from urllib.parse import parse_qs, unquote, urlsplit

from .dashboard_catalog import RunCatalog
from .world_render import SUPPORTED_DIMENSIONS, WorldRenderError, available_dimensions, render_world, world_fingerprint

_WORLD_IMAGE_LOCKS: OrderedDict[tuple[str, str, str], threading.Lock] = OrderedDict()
_WORLD_IMAGE_LOCK = threading.Lock()
_WORLD_IMAGE_MAX_LOCKS = 64
_WORLD_CACHE_MAX_ENTRIES = 64
_WORLD_RENDER_SEMAPHORE = threading.BoundedSemaphore(2)
_WORLD_DIM_MIN = 16
_WORLD_DIM_MAX = 256
_WORLD_COORD_LIMIT = 30_000_000
_WORLD_CACHE_DEFAULT_TTL_S = 15.0
_GZIP_MIN_BYTES = 1024
_LIVE_REPORT_CACHE_TTL_S = 30.0
_LIVE_REPORT_TERMINAL_STATUSES = frozenset({
    'stopped', 'finished', 'completed', 'succeeded', 'failed',
    'budget_exhausted', 'infra_failed', 'model_failed', 'stalled',
    'reliability_failed', 'resource_exhausted',
})


def _ledger_signature(run_path: Path) -> tuple[int, int, int, int]:
    db_path = run_path / 'events.sqlite3'
    wal_path = run_path / 'events.sqlite3-wal'
    try:
        db_st = db_path.stat()
        db_mtime_ns, db_size = db_st.st_mtime_ns, db_st.st_size
    except OSError:
        db_mtime_ns, db_size = 0, 0
    try:
        wal_st = wal_path.stat()
        wal_size = wal_st.st_size
        wal_mtime_ns = wal_st.st_mtime_ns if wal_size > 0 else 0
    except OSError:
        wal_mtime_ns, wal_size = 0, 0
    return (db_mtime_ns, db_size, wal_mtime_ns, wal_size)


def _try_load_terminal_report(run_path: Path, ledger_sig: tuple[int, int, int, int]) -> dict | None:
    report_path = run_path / 'reports' / 'report.json'
    if report_path.parent.is_symlink() or report_path.is_symlink():
        return None
    try:
        descriptor = os.open(report_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, 'rb') as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > 16 * 1024 ** 2:
                return None
            raw = stream.read(16 * 1024 ** 2 + 1)
            if len(raw) > 16 * 1024 ** 2:
                return None
        doc = json.loads(raw.decode('utf-8'))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not (isinstance(doc, dict) and doc.get('run_status') in _LIVE_REPORT_TERMINAL_STATUSES):
        return None
    effective_ledger_mtime = max(ledger_sig[0], ledger_sig[2] if ledger_sig[3] > 0 else 0)
    if st.st_mtime_ns >= effective_ledger_mtime:
        return doc
    if ledger_sig[3] == 0 and type(doc.get('event_count')) is int and doc['event_count'] > 0:
        db_path = run_path / 'events.sqlite3'
        if not db_path.is_symlink() and db_path.is_file():
            connection = None
            try:
                connection = sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
                connection.execute('PRAGMA query_only=ON')
                ledger_count = connection.execute('SELECT COUNT(*) FROM events').fetchone()[0]
                if ledger_count == doc['event_count']:
                    return doc
            except (OSError, sqlite3.Error):
                return None
            finally:
                if connection is not None:
                    connection.close()
    return None
_STATIC_IMMUTABLE_CACHE = 'private, max-age=604800, immutable'
_STATIC_REVALIDATE_CACHE = 'private, no-cache'
_FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    b'<rect width="32" height="32" rx="8" fill="#28594b"/>'
    b'<path d="M8 23V9h4l4 7 4-7h4v14h-4v-8l-4 6-4-6v8z" fill="#fff"/></svg>'
)


def _world_cache_ttl_s() -> float:
    raw = (os.environ.get("MC_DASHBOARD_WORLD_CACHE_TTL_S") or "").strip()
    if not raw:
        return _WORLD_CACHE_DEFAULT_TTL_S
    try:
        value = float(raw)
    except ValueError:
        return _WORLD_CACHE_DEFAULT_TTL_S
    if not math.isfinite(value) or value < 0:
        return _WORLD_CACHE_DEFAULT_TTL_S
    return min(value, 300.0)


def _etag_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    for token in header_value.split(','):
        candidate = token.strip()
        if candidate == '*':
            return True
        if candidate.startswith('W/'):
            candidate = candidate[2:].strip()
        if candidate == etag:
            return True
    return False


def _read_regular_nofollow(path: Path, *, max_bytes: int = 16 * 1024 ** 2) -> bytes:
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Refusing symlink read")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Refusing non-regular file read")
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("File exceeds bounded read limit")
    return data


def _world_render_cache_root() -> Path:
    """Return a UID-private render cache directory strictly outside run_dir."""
    explicit = (os.environ.get("MC_DASHBOARD_RENDER_CACHE_DIR") or "").strip()
    if explicit:
        root = Path(explicit).expanduser().resolve()
    else:
        user = os.environ.get("USER") or ""
        ssd_cache = Path(f"/ssd_data1/users/{user}/.cache") if user else None
        if ssd_cache is not None and ssd_cache.is_dir() and os.access(ssd_cache, os.W_OK):
            root = ssd_cache / "minecraft-harness-renders"
        else:
            root = Path(tempfile.gettempdir()) / f"minecraft-harness-renders-{os.getuid()}"
    if root.is_symlink():
        raise ValueError("render cache root must not be a symlink")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def _prune_render_cache(cache_dir: Path, *, max_entries: int = _WORLD_CACHE_MAX_ENTRIES) -> None:
    try:
        pngs = []
        for entry in cache_dir.iterdir():
            if entry.is_symlink() or not entry.name.endswith(".png"):
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            pngs.append((mtime, entry))
        if len(pngs) <= max_entries:
            return
        pngs.sort(key=lambda item: item[0])
        for _mtime, old_png in pngs[:-max_entries]:
            old_meta = old_png.with_suffix(".json")
            for target in (old_png, old_meta):
                try:
                    target.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _get_world_image_lock(key: tuple[str, str, str]) -> threading.Lock:
    with _WORLD_IMAGE_LOCK:
        existing = _WORLD_IMAGE_LOCKS.get(key)
        if existing is not None:
            _WORLD_IMAGE_LOCKS.move_to_end(key)
            return existing
        while len(_WORLD_IMAGE_LOCKS) >= _WORLD_IMAGE_MAX_LOCKS:
            evicted = False
            for oldest_key, oldest_lock in list(_WORLD_IMAGE_LOCKS.items()):
                if not oldest_lock.locked():
                    _WORLD_IMAGE_LOCKS.pop(oldest_key, None)
                    evicted = True
                    break
            if not evicted:
                break
        lock = threading.Lock()
        _WORLD_IMAGE_LOCKS[key] = lock
        return lock


def timeline(run_dir: Path, after=0, limit=50, actor=None):
    if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid timeline page')
    query = 'SELECT * FROM events WHERE event_seq>?'
    arguments = [after]
    if actor:
        query += ' AND actor_id=?'
        arguments.append(actor)
    query += ' ORDER BY event_seq LIMIT ?'
    arguments.append(limit)
    connection = sqlite3.connect((Path(run_dir) / 'events.sqlite3').resolve().as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    events, size = [], 0
    try:
        for row in connection.execute(query, arguments):
            event = dict(row)
            raw = event.pop('payload_json')
            event['payload'] = json.loads(raw) if len(raw) <= 16000 else {'preview': raw[:16000], 'truncated': True}
            encoded = json.dumps(event, ensure_ascii=False)
            if events and size + len(encoded.encode()) > 256000:
                break
            events.append(event)
            size += len(encoded.encode())
    finally:
        connection.close()
    return {'events': events, 'next_cursor': events[-1]['event_seq'] if events else after}


def artifact_page(run_dir, digest, offset=0, limit=32000):
    if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest) or type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 64000:
        raise ValueError('Invalid artifact page')
    directory = Path(run_dir) / 'artifacts'
    path = directory / digest
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError('Artifact unavailable')
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('Artifact unavailable')
        check = hashlib.sha256()
        while chunk := stream.read(128000):
            check.update(chunk)
        if check.hexdigest() != digest:
            raise ValueError('Artifact checksum mismatch')
        size = os.fstat(stream.fileno()).st_size
        stream.seek(offset)
        raw = stream.read(limit + 4)
    # Page boundaries must not replace a split Chinese character or emoji.
    # A very small page may extend by at most three bytes to make progress.
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    content = decoder.decode(raw[:limit], final=offset + len(raw[:limit]) >= size)
    pending = decoder.getstate()[0]
    consumed = len(raw[:limit]) - len(pending)
    if not consumed and pending:
        fed = len(raw[:limit])
        for byte in raw[limit:]:
            fed += 1
            content += decoder.decode(bytes([byte]), final=False)
            if content:
                consumed = fed - len(decoder.getstate()[0])
                break
    return {'sha256': digest, 'offset': offset, 'content': content,
            'next_offset': offset + consumed if offset + consumed < size else None,
            'size_bytes': size, 'offset_unit': 'utf8_bytes'}


def _prismarine_public_dir() -> Path | None:
    candidates = [
        Path(__file__).resolve().parents[2] / 'bot_runtime' / 'node_modules' / 'prismarine-viewer' / 'public',
        Path.cwd() / 'bot_runtime' / 'node_modules' / 'prismarine-viewer' / 'public',
    ]
    for candidate in candidates:
        if candidate.is_dir() and not candidate.is_symlink():
            return candidate
    return None


def _patched_prismarine_worker_js() -> bytes:
    """Fix Minecraft 1.18+ minY=-64 (co=4) section indexing in prismarine-viewer worker.js."""
    pub = _prismarine_public_dir()
    if pub is None:
        raise ValueError('prismarine-viewer public bundle unavailable')
    raw = _read_regular_nofollow(pub / 'worker.js', max_bytes=96 * 1024 ** 2).decode('utf-8')
    patches = [
        ('i&&i.sections[Math.floor(a/16)]', 'i&&i.sections[(i.co||0)+Math.floor(a/16)]'),
        ('l&&l.sections[Math.floor(n/16)]', 'l&&l.sections[(l.co||0)+Math.floor(n/16)]'),
    ]
    for old, new in patches:
        if raw.count(old) != 1:
            raise ValueError(f'Unsupported prismarine-viewer worker.js layout (expected 1 match for {old!r})')
        raw = raw.replace(old, new, 1)
    return raw.encode('utf-8')


def _patched_prismarine_index_js() -> bytes:
    """Expose prismarine-viewer's bundled THREE/Viewer/Entity/TWEEN/io/Vec3 to viewer-client.js."""
    pub = _prismarine_public_dir()
    if pub is None:
        raise ValueError('prismarine-viewer public bundle unavailable')
    raw = _read_regular_nofollow(pub / 'index.js', max_bytes=8 * 1024 ** 2).decode('utf-8')
    worker_ver = hashlib.sha256(_patched_prismarine_worker_js()).hexdigest()[:16]
    patches = [
        ('constructor(t,e=4)', 'constructor(t,e=1)'),
        ('"undefined"!=typeof window?t="worker.js":t+="/worker.js"', f'"undefined"!=typeof window?t="/viewer-assets/worker.js?v={worker_ver}":t+="/worker.js"'),
        ('this.texturesDataUrl||`textures/${this.version}.png`', 'this.texturesDataUrl||`/viewer-assets/textures/${this.version}.png`'),
        ('o(`blocksStates/${this.version}.json`,t)', 'o(`/viewer-assets/blocksStates/${this.version}.json`,t)'),
        ('n.replace("textures","textures/"+t)+".png"', '"/viewer-assets/"+n.replace("textures","textures/"+t)+".png"'),
        ('t.parent?i[t.parent].add(i[t.name]):o.push(i[t.name])', 't.parent&&i[t.parent]?i[t.parent].add(i[t.name]):o.push(i[t.name])'),
        ('const n=r.textures[e];if(!n)continue;', 'const n=r.textures[e]||(e==="default"?Object.values(r.textures||{})[0]:null);if(!n)continue;'),
        (
            '"zombie":{"identifier":"minecraft:zombie","min_engine_version":"1.8.0","materials":{"default":"zombie"},"textures":{"default":"textures/entity/zombie/zombie"},"geometry":{"default":{"visible_bounds_width":2,"visible_bounds_height":2,"visible_bounds_offset":[0,1,0],"texturewidth":64,"textureheight":32,',
            '"zombie":{"identifier":"minecraft:zombie","min_engine_version":"1.8.0","materials":{"default":"zombie"},"textures":{"default":"textures/entity/zombie/zombie"},"geometry":{"default":{"visible_bounds_width":2,"visible_bounds_height":2,"visible_bounds_offset":[0,1,0],"texturewidth":64,"textureheight":64,',
        ),
        (
            '"husk":{"identifier":"minecraft:husk","min_engine_version":"1.8.0","materials":{"default":"husk"},"textures":{"default":"textures/entity/zombie/husk"},"geometry":{"default":{"visible_bounds_width":1.5,"visible_bounds_height":2.5,"visible_bounds_offset":[0,1.25,0],"texturewidth":64,"textureheight":32,',
            '"husk":{"identifier":"minecraft:husk","min_engine_version":"1.8.0","materials":{"default":"husk"},"textures":{"default":"textures/entity/zombie/husk"},"geometry":{"default":{"visible_bounds_width":1.5,"visible_bounds_height":2.5,"visible_bounds_offset":[0,1.25,0],"texturewidth":64,"textureheight":64,',
        ),
        (
            '"sheep":{"identifier":"minecraft:sheep","min_engine_version":"1.8.0","materials":{"default":"sheep"},"textures":{"default":"textures/entity/sheep/sheep_fur","sheared":"textures/entity/sheep/sheep"},"geometry":{"default":{"visible_bounds_width":2,"visible_bounds_height":1.75,"visible_bounds_offset":[0,0.5,0],"bones":[',
            '"sheep":{"identifier":"minecraft:sheep","min_engine_version":"1.8.0","materials":{"default":"sheep"},"textures":{"default":"textures/entity/sheep/sheep_fur","sheared":"textures/entity/sheep/sheep"},"geometry":{"default":{"visible_bounds_width":2,"visible_bounds_height":1.75,"visible_bounds_offset":[0,0.5,0],"texturewidth":64,"textureheight":32,"bones":[',
        ),
        (
            '"sheared":{"visible_bounds_width":2,"visible_bounds_height":1.75,"visible_bounds_offset":[0,0.5,0],"bones":[{"name":"body","pivot":[0,19,2],"bind_pose_rotation":[90,0,0],"cubes":[{"origin":[-4,13,-5],"size":[8,16,6],"uv":[28,8]}]}',
            '"sheared":{"visible_bounds_width":2,"visible_bounds_height":1.75,"visible_bounds_offset":[0,0.5,0],"texturewidth":64,"textureheight":32,"bones":[{"name":"body","pivot":[0,19,2],"bind_pose_rotation":[90,0,0],"cubes":[{"origin":[-4,13,-5],"size":[8,16,6],"uv":[28,8]}]}',
        ),
        (
            '"llama_spit":{"identifier":"minecraft:llama_spit","materials":{"default":"llama_spit"},"textures":{"default":"textures/entity/llama/spit"},"geometry":{"default":{"visible_bounds_width":1,"visible_bounds_height":1,"visible_bounds_offset":[0,0.5,0],"texturewidth":64,"textureheight":64,',
            '"llama_spit":{"identifier":"minecraft:llama_spit","materials":{"default":"llama_spit"},"textures":{"default":"textures/entity/llama/spit"},"geometry":{"default":{"visible_bounds_width":1,"visible_bounds_height":1,"visible_bounds_offset":[0,0.5,0],"texturewidth":64,"textureheight":32,',
        ),
        (
            '"villager":{"identifier":"minecraft:villager","min_engine_version":"1.8.0","materials":{"default":"villager"},"textures":{"farmer":"textures/entity/villager/profession/farmer",',
            '"villager":{"identifier":"minecraft:villager","min_engine_version":"1.8.0","materials":{"default":"villager"},"textures":{"default":"textures/entity/villager/villager","farmer":"textures/entity/villager/profession/farmer",',
        ),
        (
            '"zombie_villager":{"identifier":"minecraft:zombie_villager","min_engine_version":"1.8.0","materials":{"default":"zombie_villager"},"textures":{"smith":"textures/entity/zombie_villager/profession/weaponsmith",',
            '"zombie_villager":{"identifier":"minecraft:zombie_villager","min_engine_version":"1.8.0","materials":{"default":"zombie_villager"},"textures":{"default":"textures/entity/zombie_villager/zombie_villager","smith":"textures/entity/zombie_villager/profession/weaponsmith",',
        ),
        (
            '"creeper":{"identifier":"minecraft:creeper","min_engine_version":"1.8.0","materials":{"default":"creeper","charged":"charged_creeper"},"textures":{"default":"textures/entity/creeper/creeper","charged":"textures/entity/creeper/creeper_armor"},',
            '"creeper":{"identifier":"minecraft:creeper","min_engine_version":"1.8.0","materials":{"default":"creeper","charged":"charged_creeper"},"textures":{"default":"textures/entity/creeper/creeper"},',
        ),
        ('const h=(n.uv[0]+o(a[3]?p:c,n.size))/r,f=(n.uv[1]+o(a[4]?m:d,n.size))/s', 'const h=(((n.uv&&n.uv[0])||0)+o(a[3]?p:c,n.size))/r,f=(((n.uv&&n.uv[1])||0)+o(a[4]?m:d,n.size))/s'),
        ('const r=new n.MeshBasicMaterial({color:16711935});return new n.Mesh(i,r)', 'const r=new n.MeshLambertMaterial({color:14208960,transparent:!0,opacity:.65});return Object.assign(new n.Mesh(i,r),{userData:{mcFallbackEntity:t.name||"unknown"}})'),
        (
            'addColumn(t,e,i){this.loadedChunks[`${t},${e}`]=!0;for(const n of this.workers)n.postMessage({type:"chunk",x:t,z:e,chunk:i});for(let i=0;i<256;i+=16)',
            'addColumn(t,e,i){this.loadedChunks[`${t},${e}`]=!0;for(const n of this.workers)n.postMessage({type:"chunk",x:t,z:e,chunk:i});for(let i=-64;i<320;i+=16)',
        ),
        (
            'removeColumn(t,e){delete this.loadedChunks[`${t},${e}`];for(const i of this.workers)i.postMessage({type:"unloadChunk",x:t,z:e});for(let i=0;i<256;i+=16)',
            'removeColumn(t,e){delete this.loadedChunks[`${t},${e}`];for(const i of this.workers)i.postMessage({type:"unloadChunk",x:t,z:e});for(let i=-64;i<320;i+=16)',
        ),
    ]
    for old, new in patches:
        if raw.count(old) != 1:
            raise ValueError(f'Unsupported prismarine-viewer index.js layout (expected 1 match for {old!r})')
        raw = raw.replace(old, new, 1)
    marker = 'i.g.THREE=i(8964);'
    if raw.count(marker) != 1:
        raise ValueError('Unsupported prismarine-viewer index.js bundle layout')
    idx = raw.rfind(marker)
    tail = (
        'i.g.THREE=i(8964);const n=i(484);i(1324);'
        'const{Viewer:r,Entity:a}=i(5988),o=i(8007),{Vec3:v}=i(742);'
        'if(typeof window.__MC_VIEWER_BOOT__==="function")'
        'window.__MC_VIEWER_BOOT__({THREE:i.g.THREE,TWEEN:n,Viewer:r,Entity:a,io:o,Vec3:v});})();'
    )
    return (raw[:idx] + tail).encode('utf-8')


def world_image(run_dir: Path, style: str = "mesh", *, dimension: str = "overworld",
                center=None, width=None, depth=None,
                focus: str | None = None, full_world: bool = False) -> tuple[bytes, dict]:
    """Render/cache a read-only block map from the run's configured server save.

    Caches rendered PNG/metadata pairs in a bounded LRU directory strictly
    outside ``run_dir`` so the dashboard never mutates the run directory.
    """
    if style not in {"top", "iso", "mesh"}:
        raise ValueError("unsupported world style")
    if not isinstance(dimension, str) or dimension not in SUPPORTED_DIMENSIONS:
        raise ValueError("unsupported world dimension")
    base = 160 if style == "mesh" else 64
    if width is None:
        view_w = base
    else:
        if type(width) is not int or not _WORLD_DIM_MIN <= width <= _WORLD_DIM_MAX:
            raise ValueError(f"world image width must be an integer in [{_WORLD_DIM_MIN}, {_WORLD_DIM_MAX}]")
        view_w = width
    if depth is None:
        view_d = base
    else:
        if type(depth) is not int or not _WORLD_DIM_MIN <= depth <= _WORLD_DIM_MAX:
            raise ValueError(f"world image depth must be an integer in [{_WORLD_DIM_MIN}, {_WORLD_DIM_MAX}]")
        view_d = depth
    if center is not None:
        if (not isinstance(center, (tuple, list)) or len(center) != 2
                or type(center[0]) is not int or type(center[1]) is not int
                or abs(center[0]) > _WORLD_COORD_LIMIT or abs(center[1]) > _WORLD_COORD_LIMIT):
            raise ValueError("world image center must be a bounded (cx, cz) integer pair")
        center = (center[0], center[1])

    resolved_run = Path(run_dir).resolve()
    manifest_path = resolved_run / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("manifest.json must not be a symlink")
    manifest = json.loads(_read_regular_nofollow(manifest_path, max_bytes=4 * 1024 ** 2).decode("utf-8")) if manifest_path.is_file() else {}
    config = manifest.get("config", {}) if isinstance(manifest, dict) else {}
    server = config.get("server", {}) if isinstance(config, dict) else {}
    raw = server.get("world_dir")
    if not raw:
        raise ValueError("run has no server world_dir")
    path = Path(raw)
    if not path.is_absolute():
        candidates = [Path(__file__).resolve().parents[2] / path, Path.cwd() / path, resolved_run / path]
        path = next((candidate for candidate in candidates if candidate.exists()), candidates[0])

    cache_root = _world_render_cache_root()
    run_key = hashlib.sha256(str(resolved_run).encode("utf-8")).hexdigest()[:16]
    dim_tag = "" if dimension == "overworld" else f"_{dimension}"
    if full_world:
        suffix = f"{dim_tag}_full"
    elif center is None and view_w == base and view_d == base:
        suffix = f"{dim_tag}_160" if style == "mesh" else dim_tag
    else:
        digest = hashlib.sha256(json.dumps([style, dimension, center, view_w, view_d], sort_keys=True).encode()).hexdigest()[:12]
        suffix = f"{dim_tag}_{view_w}x{view_d}_{digest}"
    png = cache_root / f"{run_key}_world_render_{style}{suffix}.png"
    meta_path = cache_root / f"{run_key}_world_render_{style}{suffix}.json"

    lock = _get_world_image_lock((run_key, style, f"{dimension}:{suffix}"))
    with lock:
        ttl_s = _world_cache_ttl_s()
        if ttl_s > 0 and meta_path.is_file() and not meta_path.is_symlink() and png.is_file() and not png.is_symlink():
            try:
                if (time.time() - meta_path.stat().st_mtime) < ttl_s:
                    cached = json.loads(_read_regular_nofollow(meta_path, max_bytes=512 * 1024).decode("utf-8"))
                    if (isinstance(cached, dict)
                            and cached.get("view", {}).get("dimension", "overworld") == dimension
                            and (style != "mesh" or cached.get("projection"))):
                        return _read_regular_nofollow(png), cached
            except (OSError, ValueError):
                pass
        fingerprint = world_fingerprint(path, dimension=dimension)
        cached = {}
        if meta_path.is_file() and not meta_path.is_symlink() and png.is_file() and not png.is_symlink():
            try:
                cached = json.loads(_read_regular_nofollow(meta_path, max_bytes=512 * 1024).decode("utf-8"))
            except (OSError, ValueError):
                cached = {}
        if (cached.get("input_fingerprint", {}).get("sha256") != fingerprint.get("sha256")
                or cached.get("view", {}).get("dimension", "overworld") != dimension
                or not png.is_file() or png.is_symlink()
                or (style == "mesh" and not cached.get("projection"))):
            with _WORLD_RENDER_SEMAPHORE:
                tmp_png_fd, tmp_png_str = tempfile.mkstemp(prefix=".world-", suffix=".png", dir=str(cache_root))
                os.close(tmp_png_fd)
                tmp_png = Path(tmp_png_str)
                tmp_meta_path: Path | None = None
                try:
                    metadata = render_world(path, tmp_png, style=style, dimension=dimension,
                                            center=center, width=view_w, depth=view_d, full_world=bool(full_world))
                    metadata.setdefault("dimension", dimension)
                    metadata["view"] = {"dimension": dimension, "center": center,
                                        "width": view_w, "depth": view_d, "focus": focus, "full_world": bool(full_world)}
                    metadata["available_dimensions"] = available_dimensions(path) or [dimension]
                    os.chmod(tmp_png, 0o600)
                    os.replace(tmp_png, png)
                    meta_fd, tmp_meta_str = tempfile.mkstemp(prefix=".world-", suffix=".json", dir=str(cache_root))
                    tmp_meta_path = Path(tmp_meta_str)
                    with os.fdopen(meta_fd, "w", encoding="utf-8") as handle:
                        json.dump(metadata, handle, ensure_ascii=False, indent=2)
                    os.chmod(tmp_meta_path, 0o600)
                    os.replace(tmp_meta_path, meta_path)
                    _prune_render_cache(cache_root)
                except BaseException:
                    for stale in (tmp_png, tmp_meta_path):
                        if stale is not None:
                            try:
                                stale.unlink()
                            except OSError:
                                pass
                    raise
            return _read_regular_nofollow(png), metadata
        return _read_regular_nofollow(png), cached


def _normalize_player_dimension(value) -> str | None:
    if not isinstance(value, str):
        return None
    lowered = value.strip().lower().removeprefix("minecraft:")
    if lowered in {"overworld", "the_overworld"}:
        return "overworld"
    if lowered in {"nether", "the_nether", "dim-1"}:
        return "nether"
    if lowered in {"end", "the_end", "dim1"}:
        return "end"
    return None


def _manifest_player_ids(run_dir: Path) -> list[str]:
    manifest_path = Path(run_dir).resolve() / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return []
    try:
        manifest = json.loads(_read_regular_nofollow(manifest_path, max_bytes=4 * 1024 ** 2).decode("utf-8"))
    except (OSError, ValueError):
        return []
    config = manifest.get("config", {}) if isinstance(manifest, dict) else {}
    agents = config.get("agents", {}) if isinstance(config, dict) else {}
    ids = agents.get("ids") if isinstance(agents, dict) else None
    if not isinstance(ids, list):
        return []
    return [item for item in ids if isinstance(item, str) and item and len(item) <= 64]


def player_positions(run_dir: Path, limit: int = 5000) -> dict:
    """Latest observable position per configured player, from persisted snapshots."""
    database = Path(run_dir) / "events.sqlite3"
    if not database.is_file():
        return {"players": [], "method": "no ledger"}
    configured_players = _manifest_player_ids(run_dir)
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    latest = {}
    position_kinds = "('runtime_ready','execution_finished','execution_succeeded','execution_failed','execution_timed_out')"
    try:
        if configured_players:
            placeholders = ",".join("?" for _ in configured_players)
            rows = connection.execute(
                f"SELECT event_seq,kind,actor_id,payload_json FROM events WHERE actor_id IN ({placeholders}) "
                f"AND kind IN {position_kinds} ORDER BY event_seq DESC LIMIT ?",
                [*configured_players, limit],
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT event_seq,kind,actor_id,payload_json FROM events "
                "WHERE actor_id IS NOT NULL AND actor_id NOT IN ('supervisor','server_collector','observer','system','server','harness','') "
                f"AND kind IN {position_kinds} ORDER BY event_seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
    finally:
        connection.close()

    max_depth = 12
    max_nodes = 4096

    def find_snapshot(root):
        visited = 0
        found_pos = None
        found_dim = None
        stack = [(root, 0)]
        while stack and visited < max_nodes:
            value, depth = stack.pop()
            visited += 1
            if depth > max_depth:
                continue
            if isinstance(value, dict):
                if found_dim is None:
                    dim = _normalize_player_dimension(value.get("dimension"))
                    if dim is not None:
                        found_dim = dim
                if found_pos is None:
                    pos = value.get("position")
                    if (isinstance(pos, dict)
                            and all(isinstance(pos.get(axis), (int, float))
                                    and not isinstance(pos.get(axis), bool)
                                    and math.isfinite(pos.get(axis))
                                    for axis in ("x", "y", "z"))):
                        found_pos = {"x": float(pos["x"]), "y": float(pos["y"]), "z": float(pos["z"])}
                        pos_dim = _normalize_player_dimension(value.get("dimension") or pos.get("dimension"))
                        if pos_dim is not None:
                            found_dim = pos_dim
                if found_pos is not None and found_dim is not None:
                    return found_pos, found_dim
                if depth < max_depth:
                    # Prefer `after` state over `before` when both exist on a receipt.
                    items = list(value.items())
                    for key, child in reversed(items):
                        if key == "after":
                            stack.append((child, depth + 1))
                    for key, child in reversed(items):
                        if key != "after" and isinstance(child, (dict, list)):
                            stack.append((child, depth + 1))
            elif isinstance(value, list) and depth < max_depth:
                for child in reversed(value[:128]):
                    if isinstance(child, (dict, list)):
                        stack.append((child, depth + 1))
        return found_pos, found_dim

    for row in rows:
        actor = row["actor_id"]
        if actor in latest:
            continue
        payload_text = row["payload_json"]
        if len(payload_text) > 1_000_000:
            continue
        try:
            payload = json.loads(payload_text)
        except ValueError:
            continue
        position, dim = find_snapshot(payload)
        if position:
            latest[actor] = {"agent_id": actor, "x": position["x"], "y": position["y"],
                             "z": position["z"], "dimension": dim,
                             "event_seq": row["event_seq"], "source": row["kind"]}
    return {"players": [latest[key] for key in sorted(latest)],
            "method": "latest persisted runtime/execution snapshot for configured players; approximate and not a live position stream"}


def _asset(name):
    return files('minecraft_harness').joinpath('static', name).read_bytes()


class _DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256

    def __init__(self, *args, **kwargs):
        self._connections = threading.BoundedSemaphore(256)
        super().__init__(*args, **kwargs)

    def process_request(self, request, address):
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self._connections.release()


def _validate_bind_host(host: str | None) -> tuple[str, bool]:
    raw = (host or '127.0.0.1').strip()
    if not raw or raw.lower() == 'localhost':
        raw = '127.0.0.1'
    ip = ipaddress.ip_address(raw)
    if ip.is_unspecified or ip.is_multicast:
        raise ValueError(f'Refusing wildcard or multicast bind host: {host!r}')
    if not (ip.is_loopback or ip.is_private or ip.is_link_local):
        raise ValueError(f'Refusing non-private bind host: {host!r}')
    return str(ip), ip.is_loopback


def _is_private_or_loopback_peer(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address((addr or '').strip())
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (not ip.is_unspecified and not ip.is_multicast
            and (ip.is_loopback or ip.is_private or ip.is_link_local))


def create_dashboard(run_dir, port, status_reader, control_writer, *, display_prices=None, host='127.0.0.1', read_only=False):
    from .dashboard_data import normalize_display_prices
    bind_host, is_loopback_bind = _validate_bind_host(host)
    bind_host_literal = f'[{bind_host}]' if ':' in bind_host else bind_host
    effective_read_only = bool(read_only) or (not is_loopback_bind)
    normalized_display_prices = normalize_display_prices(display_prices)
    catalog = RunCatalog(run_dir)
    token = secrets.token_urlsafe(32)
    static_cache_lock = threading.Lock()
    core_static_cache: dict[str, tuple[float, int, bytes, bytes | None, str]] = {}
    file_static_cache: OrderedDict[str, tuple[float, int, bytes, bytes | None, str]] = OrderedDict()
    viewer_large_cache_lock = threading.Lock()
    viewer_large_cache: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
    live_report_lock = threading.Lock()
    live_report_cache: dict[str, tuple[float, tuple[int, int, int, int], dict]] = {}
    live_report_inflight: dict[str, threading.Event] = {}

    def load_static_entry(cache_key: str, raw_loader, *, compress: bool) -> tuple[bytes, bytes | None, str]:
        if cache_key in {'dashboard.css', 'dashboard.js', 'favicon.svg', 'viewer.html', 'viewer.css', 'viewer-client.js', 'pv:patched_index.js', 'pv:patched_worker.js'}:
            with static_cache_lock:
                entry = core_static_cache.get(cache_key)
                if entry is not None:
                    return entry[2], entry[3], entry[4]
            raw = raw_loader()
            gz = None
            if compress and len(raw) >= _GZIP_MIN_BYTES:
                candidate = gzip.compress(raw, compresslevel=6)
                if len(candidate) < len(raw):
                    gz = candidate
            etag = '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'
            with static_cache_lock:
                core_static_cache[cache_key] = (0.0, len(raw), raw, gz, etag)
            return raw, gz, etag
        target = raw_loader()
        st = target.stat()
        with static_cache_lock:
            entry = file_static_cache.get(cache_key)
            if entry is not None and entry[0] == st.st_mtime and entry[1] == st.st_size:
                file_static_cache.move_to_end(cache_key)
                return entry[2], entry[3], entry[4]
        raw = _read_regular_nofollow(target, max_bytes=8 * 1024 ** 2)
        gz = None
        if compress and len(raw) >= _GZIP_MIN_BYTES:
            candidate = gzip.compress(raw, compresslevel=6)
            if len(candidate) < len(raw):
                gz = candidate
        etag = '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'
        with static_cache_lock:
            file_static_cache[cache_key] = (st.st_mtime, st.st_size, raw, gz, etag)
            file_static_cache.move_to_end(cache_key)
            while len(file_static_cache) > 2048:
                file_static_cache.popitem(last=False)
        return raw, gz, etag

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def setup(self):
            super().setup()
            self.connection.settimeout(15)

        def log_message(self, format, *args):
            pass

        def _client_accepts_gzip(self) -> bool:
            accept_encoding = (self.headers.get('Accept-Encoding') or '').lower()
            return 'gzip' in accept_encoding

        def _validated_local_host(self):
            try:
                values = self.headers.get_all('Host', [])
                if len(values) != 1 or len(self.path) > 8192:
                    return None
                raw_host = values[0].strip()
                host = urlsplit('http://' + raw_host)
                parsed_port = host.port
                if parsed_port is not None and not 1 <= parsed_port <= 65535:
                    return None
                if is_loopback_bind:
                    allowed_hosts = {'127.0.0.1', 'localhost', '::1'}
                    allowed_peer = self.client_address[0] in {'127.0.0.1', '::1'}
                else:
                    allowed_hosts = {bind_host, '127.0.0.1', 'localhost', '::1'}
                    allowed_peer = _is_private_or_loopback_peer(self.client_address[0])
                if (host.hostname in allowed_hosts and allowed_peer
                        and not host.username and not host.password and not host.path
                        and not host.query and not host.fragment):
                    return raw_host, host.hostname, parsed_port
                return None
            except ValueError:
                return None

        def _local_request(self):
            return self._validated_local_host() is not None

        def _send_security_headers(self, *, cache_control: str = 'no-store', viewer_frame: bool = False):
            self.send_header('Cache-Control', cache_control)
            self.send_header('X-Content-Type-Options', 'nosniff')
            if viewer_frame:
                extra_ws = f' ws://{bind_host_literal}:*' if not is_loopback_bind else ''
                self.send_header('X-Frame-Options', 'SAMEORIGIN')
                self.send_header(
                    'Content-Security-Policy',
                    "default-src 'self'; script-src 'self' 'unsafe-eval'; worker-src 'self' blob:; "
                    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                    f"connect-src 'self' ws://127.0.0.1:* ws://localhost:*{extra_ws}; "
                    "frame-ancestors 'self'; base-uri 'self'; form-action 'none'",
                )
            else:
                extra_http = f' http://{bind_host_literal}:*' if not is_loopback_bind else ''
                self.send_header('X-Frame-Options', 'DENY')
                # Isolate top-level dashboard and restrict frame-src strictly to loopback (plus LAN bind when enabled);
                # omit COEP so older viewer images without COEP/CORP on '/' remain embeddable.
                self.send_header('Cross-Origin-Opener-Policy', 'same-origin')
                self.send_header(
                    'Content-Security-Policy',
                    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                    f"frame-src 'self' http://127.0.0.1:* http://localhost:*{extra_http}; "
                    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
                )

        def _resolve_viewer_port(self, agent_id: str, run_id: str | None) -> int:
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', agent_id):
                raise ValueError('Invalid viewer agent')
            run_path = catalog.resolve(run_id)
            st = status_reader(run_path) or {}
            viewers = st.get('viewers') if isinstance(st, dict) else None
            if not isinstance(viewers, dict) or agent_id not in viewers:
                raise ValueError('Viewer unavailable for agent')
            port = int(viewers[agent_id])
            if not 1024 <= port <= 65535:
                raise ValueError('Invalid viewer port')
            return port

        def _enable_tcp_keepalive(self, sock):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, 'TCP_KEEPIDLE'):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
                if hasattr(socket, 'TCP_KEEPINTVL'):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
                if hasattr(socket, 'TCP_KEEPCNT'):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
            except OSError:
                pass

        def _proxy_viewer_websocket(self, target_port: int, upstream_path: str):
            upstream = socket.create_connection(('127.0.0.1', target_port), timeout=10)
            try:
                self._enable_tcp_keepalive(self.connection)
                self._enable_tcp_keepalive(upstream)
                upstream.settimeout(120.0)
                self.connection.settimeout(120.0)
                self.close_connection = True
                req_lines = [f'{self.command} {upstream_path} HTTP/1.1', f'Host: 127.0.0.1:{target_port}']
                for header, val in self.headers.items():
                    low = header.lower()
                    if low in {'host', 'origin', 'referer'}:
                        continue
                    req_lines.append(f'{header}: {val}')
                req_lines.extend(['', ''])
                upstream.sendall('\r\n'.join(req_lines).encode('latin-1'))
                import selectors
                sel = selectors.DefaultSelector()
                sel.register(self.connection, selectors.EVENT_READ)
                sel.register(upstream, selectors.EVENT_READ)
                idle_rounds = 0
                try:
                    while True:
                        events = sel.select(timeout=30.0)
                        if not events:
                            idle_rounds += 1
                            if idle_rounds >= 4:
                                break
                            continue
                        idle_rounds = 0
                        for key, _mask in events:
                            src = key.fileobj
                            dst = upstream if src is self.connection else self.connection
                            chunk = src.recv(32768)
                            if not chunk:
                                return
                            dst.sendall(chunk)
                finally:
                    sel.close()
            except (OSError, BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    upstream.close()
                except OSError:
                    pass

        def _proxy_viewer_http(self, target_port: int, upstream_path: str, method: str = 'GET', body: bytes | None = None):
            conn = http.client.HTTPConnection('127.0.0.1', target_port, timeout=25)
            try:
                fwd_headers = {}
                for header in ('Content-Type', 'Accept', 'Accept-Encoding'):
                    if header in self.headers:
                        fwd_headers[header] = self.headers[header]
                conn.request(method, upstream_path, body=body, headers=fwd_headers)
                resp = conn.getresponse()
                data = resp.read(4 * 1024 * 1024)
                self.send_response(resp.status)
                for h, v in resp.getheaders():
                    if h.lower() in {'transfer-encoding', 'connection', 'keep-alive', 'content-length'}:
                        continue
                    self.send_header(h, v)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            finally:
                conn.close()

        def send_json(self, value, code=200, compress=False):
            encoded = json.dumps(value, ensure_ascii=False).encode()
            headers = {}
            client_accepts_gzip = self._client_accepts_gzip()
            if len(encoded) > 512000 and not compress:
                encoded = b'{"error":"response exceeds page limit; request bounded evidence pages"}'
                code = 413
            elif client_accepts_gzip and len(encoded) >= _GZIP_MIN_BYTES:
                compressed = gzip.compress(encoded, compresslevel=6)
                if len(compressed) < len(encoded):
                    encoded = compressed
                    headers['Content-Encoding'] = 'gzip'
                    headers['Vary'] = 'Accept-Encoding'
            self.send_bytes(encoded, 'application/json', code, extra_headers=headers)

        def send_bytes(self, raw, content_type, code=200, *, download=None, extra_headers=None,
                       cache_control='no-store', allow_gzip=False, precompressed=None, viewer_frame=False):
            headers = dict(extra_headers or {})
            payload = raw
            if allow_gzip and 'Content-Encoding' not in headers and len(raw) >= _GZIP_MIN_BYTES and self._client_accepts_gzip():
                candidate = precompressed if precompressed is not None else gzip.compress(raw, compresslevel=6)
                if len(candidate) < len(raw):
                    payload = candidate
                    headers['Content-Encoding'] = 'gzip'
                    headers['Vary'] = 'Accept-Encoding'
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(payload)))
            self._send_security_headers(cache_control=cache_control, viewer_frame=viewer_frame)
            for header, value in headers.items():
                self.send_header(header, value)
            if download:
                self.send_header('Content-Disposition', f'attachment; filename="{download}"')
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass  # Closing a tab or changing a filter cancels in-flight reads.

        def send_static(self, raw, gz, etag, content_type, *, cache_control=_STATIC_IMMUTABLE_CACHE, allow_gzip=False, viewer_frame=False):
            if _etag_matches(self.headers.get('If-None-Match'), etag):
                self.send_response(304)
                self._send_security_headers(cache_control=cache_control, viewer_frame=viewer_frame)
                self.send_header('ETag', etag)
                if allow_gzip:
                    self.send_header('Vary', 'Accept-Encoding')
                self.end_headers()
                return
            self.send_bytes(
                raw,
                content_type,
                cache_control=cache_control,
                extra_headers={'ETag': etag},
                allow_gzip=allow_gzip,
                precompressed=gz,
                viewer_frame=viewer_frame,
            )

        def _send_viewer_asset(self, rel: str, *, version: str | None = None):
            if not re.fullmatch(r'(?:index\.js|worker\.js|(?:textures|blocksStates)/[A-Za-z0-9_./-]{1,140}\.(?:png|json))', rel) or '..' in rel.split('/'):
                self.send_json({'error': 'viewer asset not found'}, 404)
                return
            if rel == 'index.js':
                raw, gz, etag = load_static_entry('pv:patched_index.js', _patched_prismarine_index_js, compress=True)
                cc = _STATIC_IMMUTABLE_CACHE if (version and version == etag.strip('"')) else _STATIC_REVALIDATE_CACHE
                self.send_static(raw, gz, etag, 'text/javascript; charset=utf-8', cache_control=cc, allow_gzip=True, viewer_frame=True)
                return
            if rel == 'worker.js':
                raw, gz, etag = load_static_entry('pv:patched_worker.js', _patched_prismarine_worker_js, compress=True)
                cc = _STATIC_IMMUTABLE_CACHE if (version and version == etag.strip('"')) else _STATIC_REVALIDATE_CACHE
                self.send_static(raw, gz, etag, 'text/javascript; charset=utf-8', cache_control=cc, allow_gzip=True, viewer_frame=True)
                return
            pub = _prismarine_public_dir()
            if pub is None:
                raise ValueError('prismarine-viewer assets unavailable')
            pub_resolved = pub.resolve()
            candidate = pub / rel
            if candidate.is_symlink() or any(parent.is_symlink() for parent in candidate.parents if parent != pub and parent.is_relative_to(pub)):
                self.send_json({'error': 'viewer asset not found'}, 404)
                return
            target = candidate.resolve()
            if not target.is_relative_to(pub_resolved) or target.is_symlink() or not target.is_file():
                self.send_json({'error': 'viewer asset not found'}, 404)
                return
            ctype = 'text/javascript; charset=utf-8' if rel.endswith('.js') else ('application/json' if rel.endswith('.json') else 'image/png')
            allow_gz = not rel.endswith('.png')
            st = target.stat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > 96 * 1024 ** 2:
                self.send_json({'error': 'viewer asset unavailable'}, 404)
                return
            if st.st_size <= 4 * 1024 ** 2:
                raw, gz, etag = load_static_entry(f'pv:{rel}', lambda: target, compress=allow_gz)
                self.send_static(raw, gz, etag, ctype, cache_control=_STATIC_IMMUTABLE_CACHE, allow_gzip=allow_gz, viewer_frame=True)
                return
            etag = f'"{st.st_size:x}-{st.st_mtime_ns:x}"'
            if _etag_matches(self.headers.get('If-None-Match'), etag):
                self.send_response(304)
                self._send_security_headers(cache_control=_STATIC_IMMUTABLE_CACHE, viewer_frame=True)
                self.send_header('ETag', etag)
                if allow_gz:
                    self.send_header('Vary', 'Accept-Encoding')
                self.end_headers()
                return
            if allow_gz and self._client_accepts_gzip():
                cache_key = (rel, st.st_mtime_ns, st.st_size)
                with viewer_large_cache_lock:
                    gz_bytes = viewer_large_cache.get(cache_key)
                    if gz_bytes is not None:
                        viewer_large_cache.move_to_end(cache_key)
                if gz_bytes is None:
                    raw = _read_regular_nofollow(target, max_bytes=96 * 1024 ** 2)
                    gz_bytes = gzip.compress(raw, compresslevel=1)
                    with viewer_large_cache_lock:
                        viewer_large_cache[cache_key] = gz_bytes
                        viewer_large_cache.move_to_end(cache_key)
                        while len(viewer_large_cache) > 16:
                            viewer_large_cache.popitem(last=False)
                self.send_bytes(
                    gz_bytes,
                    ctype,
                    cache_control=_STATIC_IMMUTABLE_CACHE,
                    extra_headers={'ETag': etag, 'Content-Encoding': 'gzip', 'Vary': 'Accept-Encoding'},
                    allow_gzip=False,
                    viewer_frame=True,
                )
                return
            descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as stream:
                meta = os.fstat(stream.fileno())
                if not stat.S_ISREG(meta.st_mode) or meta.st_size > 96 * 1024 ** 2:
                    self.send_json({'error': 'viewer asset unavailable'}, 404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(meta.st_size))
                self._send_security_headers(cache_control=_STATIC_IMMUTABLE_CACHE, viewer_frame=True)
                self.send_header('ETag', etag)
                if allow_gz:
                    self.send_header('Vary', 'Accept-Encoding')
                self.end_headers()
                try:
                    while chunk := stream.read(65536):
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def do_GET(self):
            if not self._local_request():
                self.send_json({'error': 'local operator Host required'}, 403)
                return
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            try:
                def value(name, default=None):
                    values = query.get(name)
                    if values is None:
                        return default
                    if len(values) != 1:
                        raise ValueError('Repeated query parameter')
                    return values[0]

                def integer(name, default=None):
                    item = value(name)
                    return default if item is None else int(item)

                if parsed.path == '/':
                    _, _, css_etag = load_static_entry('dashboard.css', lambda: _asset('dashboard.css'), compress=True)
                    _, _, js_etag = load_static_entry('dashboard.js', lambda: _asset('dashboard.js'), compress=True)
                    css_ver = css_etag.strip('"')
                    js_ver = js_etag.strip('"')
                    page = (
                        _asset('dashboard.html')
                        .decode('utf-8')
                        .replace('__TOKEN__', '' if effective_read_only else html.escape(token, quote=True))
                        .replace('href="/dashboard.css"', f'href="/dashboard.css?v={css_ver}"')
                        .replace('src="/dashboard.js"', f'src="/dashboard.js?v={js_ver}"')
                    )
                    self.send_bytes(page.encode(), 'text/html; charset=utf-8', allow_gzip=True)
                    return
                if parsed.path in {'/dashboard.css', '/dashboard.js', '/viewer.css', '/viewer-client.js'}:
                    asset_name = parsed.path[1:]
                    raw, gz, etag = load_static_entry(asset_name, lambda: _asset(asset_name), compress=True)
                    version = value('v')
                    cc = _STATIC_IMMUTABLE_CACHE if (version and version == etag.strip('"')) else _STATIC_REVALIDATE_CACHE
                    ctype = 'text/css; charset=utf-8' if asset_name.endswith('.css') else 'text/javascript; charset=utf-8'
                    self.send_static(raw, gz, etag, ctype, cache_control=cc, allow_gzip=True, viewer_frame=asset_name.startswith('viewer'))
                    return
                if parsed.path.startswith('/mc-textures/'):
                    # Read-only Mojang item/block/GUI sprites from prismarine-viewer public assets
                    # Keep 1.20.1 first for GUI sprites; prefer 1.21.1 first for items/blocks so 1.20.4 additions resolve.
                    rel = unquote(parsed.path.removeprefix('/mc-textures/'))
                    if not re.fullmatch(r'(?:items|blocks|gui)/[A-Za-z0-9_./-]{1,120}\.png', rel) or '..' in rel.split('/'):
                        raise ValueError('Invalid texture path')
                    pub = _prismarine_public_dir()
                    if pub is None:
                        raise ValueError('Minecraft textures unavailable')
                    versions = ('1.20.1', '1.21.1') if rel.startswith('gui/') else ('1.21.1', '1.20.1')
                    found_ver = None
                    target = None
                    for ver in versions:
                        base = (pub / 'textures' / ver).resolve()
                        cand = (base / rel).resolve()
                        if cand.is_relative_to(base) and not cand.is_symlink() and cand.is_file():
                            found_ver = ver
                            target = cand
                            break
                    if target is None or found_ver is None:
                        self.send_json({'error': 'texture not found'}, 404)
                        return
                    raw, gz, etag = load_static_entry(f'mctex:{found_ver}:{rel}', lambda: target, compress=False)
                    self.send_static(raw, gz, etag, 'image/png', cache_control=_STATIC_IMMUTABLE_CACHE, allow_gzip=False, viewer_frame=True)
                    return
                if parsed.path.startswith('/viewer-assets/'):
                    rel = unquote(parsed.path.removeprefix('/viewer-assets/'))
                    self._send_viewer_asset(rel, version=value('v'))
                    return
                if parsed.path.startswith('/viewer-proxy/'):
                    rest = parsed.path.removeprefix('/viewer-proxy/')
                    parts = rest.split('/', 1)
                    agent_id = unquote(parts[0])
                    subpath = parts[1] if len(parts) > 1 else ''
                    if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', agent_id):
                        raise ValueError('Invalid viewer agent')
                    if subpath == '' or subpath == 'index.html':
                        try:
                            self._resolve_viewer_port(agent_id, value('run'))
                        except ValueError:
                            self.send_json({'error': 'viewer unavailable for agent'}, 404)
                            return
                        raw_html, _, _ = load_static_entry('viewer.html', lambda: _asset('viewer.html'), compress=False)
                        _, _, vcss_etag = load_static_entry('viewer.css', lambda: _asset('viewer.css'), compress=True)
                        _, _, vjs_etag = load_static_entry('viewer-client.js', lambda: _asset('viewer-client.js'), compress=True)
                        vpage = (
                            raw_html.decode('utf-8')
                            .replace('href="/viewer.css"', f'href="/viewer.css?v={vcss_etag.strip(chr(34))}"')
                            .replace('src="/viewer-client.js"', f'src="/viewer-client.js?v={vjs_etag.strip(chr(34))}"')
                        )
                        try:
                            _, _, vidx_etag = load_static_entry('pv:patched_index.js', _patched_prismarine_index_js, compress=True)
                            vpage = vpage.replace('src="/viewer-assets/index.js"', f'src="/viewer-assets/index.js?v={vidx_etag.strip(chr(34))}"')
                        except Exception:
                            pass
                        vbytes = vpage.encode('utf-8')
                        vetag = '"' + hashlib.sha256(vbytes).hexdigest()[:16] + '"'
                        self.send_static(vbytes, None, vetag, 'text/html; charset=utf-8', cache_control=_STATIC_REVALIDATE_CACHE, allow_gzip=True, viewer_frame=True)
                        return
                    if subpath == 'socket.io' or subpath.startswith('socket.io/'):
                        target_port = self._resolve_viewer_port(agent_id, value('run'))
                        up_path = '/' + subpath + (('?' + parsed.query) if parsed.query else '')
                        if (self.headers.get('Upgrade') or '').lower() == 'websocket':
                            self._proxy_viewer_websocket(target_port, up_path)
                        else:
                            self._proxy_viewer_http(target_port, up_path, 'GET')
                        return
                    if subpath == 'health':
                        target_port = self._resolve_viewer_port(agent_id, value('run'))
                        self._proxy_viewer_http(target_port, '/health', 'GET')
                        return
                    rel = unquote(subpath)
                    self._send_viewer_asset(rel)
                    return
                if parsed.path.startswith('/ui-assets/'):
                    # Minecraft-styled dashboard chrome: Pixel Perfection textures and
                    # the Cubic 11 pixel font (CC BY-SA 4.0 / SIL OFL 1.1).
                    name = unquote(parsed.path.removeprefix('/ui-assets/'))
                    if not re.fullmatch(r'(?:[A-Za-z0-9_.-]{1,80}\.(?:png|md)|fonts/[A-Za-z0-9_.-]{1,80}\.woff2)', name):
                        raise ValueError('Invalid UI asset')
                    directory = Path(__file__).resolve().parent / 'static' / 'ui-assets'
                    target = directory / name
                    if directory.is_symlink() or target.is_symlink() or not target.is_file():
                        raise ValueError('UI asset unavailable')
                    if name.endswith('.png'):
                        content_type, allow_gz = 'image/png', False
                    elif name.endswith('.woff2'):
                        content_type, allow_gz = 'font/woff2', False
                    else:
                        content_type, allow_gz = 'text/markdown; charset=utf-8', True
                    raw, gz, etag = load_static_entry(f'ui:{name}', lambda: target, compress=allow_gz)
                    self.send_static(raw, gz, etag, content_type, cache_control=_STATIC_IMMUTABLE_CACHE, allow_gzip=allow_gz)
                    return
                if parsed.path.startswith('/figure-assets/'):
                    # Pixel Perfection Legacy item/player textures (CC BY-SA 4.0),
                    # served only by this local operator dashboard.
                    name = unquote(parsed.path.removeprefix('/figure-assets/'))
                    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}\.(png|md)', name):
                        raise ValueError('Invalid figure asset')
                    directory = Path(__file__).resolve().parent / 'static' / 'figure-assets'
                    target = directory / name
                    if directory.is_symlink() or target.is_symlink() or not target.is_file():
                        raise ValueError('Figure asset unavailable')
                    allow_gz = not name.endswith('.png')
                    content_type = 'image/png' if name.endswith('.png') else 'text/markdown; charset=utf-8'
                    raw, gz, etag = load_static_entry(f'fig:{name}', lambda: target, compress=allow_gz)
                    self.send_static(raw, gz, etag, content_type, cache_control=_STATIC_IMMUTABLE_CACHE, allow_gzip=allow_gz)
                    return
                if parsed.path in {'/favicon.ico', '/favicon.svg'}:
                    raw, gz, etag = load_static_entry('favicon.svg', lambda: _FAVICON_SVG, compress=False)
                    self.send_static(raw, gz, etag, 'image/svg+xml', cache_control=_STATIC_IMMUTABLE_CACHE, allow_gzip=False)
                    return
                if parsed.path == '/api/runs':
                    page = catalog.list(cursor=integer('cursor', 0), limit=integer('limit', 100))
                    selected = value('run')
                    if selected:
                        page['selected_run_id'] = catalog.resolve(selected).name
                    self.send_json(page)
                    return
                if parsed.path == '/api/world-image':
                    run_path = catalog.resolve(value('run'))
                    style = value('style', 'mesh')
                    if style not in {'top', 'iso', 'mesh'}:
                        raise ValueError('unsupported world style')
                    dimension = value('dimension', 'overworld')
                    if dimension not in SUPPORTED_DIMENSIONS:
                        raise ValueError('unsupported world dimension')
                    cx, cz = value('cx'), value('cz')
                    center = (int(cx), int(cz)) if cx is not None and cz is not None else None
                    view_w = integer('w') if value('w') is not None else None
                    view_d = integer('d') if value('d') is not None else None
                    focus = value('focus')
                    full_world = value('full_world') in {'1', 'true'}
                    raw, metadata = world_image(run_path, style, dimension=dimension, center=center, width=view_w,
                                                depth=view_d, focus=focus if focus and re.fullmatch(r'[A-Za-z0-9_]{1,16}', focus) else None,
                                                full_world=full_world)
                    self.send_bytes(raw, 'image/png')
                    return
                if parsed.path == '/api/players':
                    run_path = catalog.resolve(value('run'))
                    self.send_json(player_positions(run_path))
                    return
                if parsed.path == '/api/world-meta':
                    run_path = catalog.resolve(value('run'))
                    style = value('style', 'mesh')
                    if style not in {'top', 'iso', 'mesh'}:
                        raise ValueError('unsupported world style')
                    dimension = value('dimension', 'overworld')
                    if dimension not in SUPPORTED_DIMENSIONS:
                        raise ValueError('unsupported world dimension')
                    cx, cz = value('cx'), value('cz')
                    center = (int(cx), int(cz)) if cx is not None and cz is not None else None
                    view_w = integer('w') if value('w') is not None else None
                    view_d = integer('d') if value('d') is not None else None
                    focus = value('focus')
                    full_world = value('full_world') in {'1', 'true'}
                    _raw, metadata = world_image(run_path, style, dimension=dimension, center=center, width=view_w,
                                                 depth=view_d, focus=focus if focus and re.fullmatch(r'[A-Za-z0-9_]{1,16}', focus) else None,
                                                 full_world=full_world)
                    from . import dashboard_data as data
                    self.send_json({'metadata': metadata, 'landmarks': data._extract_team_landmarks(run_path)})
                    return
                if parsed.path == '/api/live-report':
                    run_path = catalog.resolve(value('run'))
                    cache_key = str(run_path.resolve())
                    ledger_sig = _ledger_signature(run_path)
                    now = time.monotonic()
                    with live_report_lock:
                        cached_live = live_report_cache.get(cache_key)
                    if cached_live is not None and (cached_live[1] == ledger_sig or (now - cached_live[0]) < _LIVE_REPORT_CACHE_TTL_S):
                        self.send_json(cached_live[2], compress=True)
                        return
                    terminal_report = _try_load_terminal_report(run_path, ledger_sig)
                    if terminal_report is not None:
                        payload = {'available': True, 'report': terminal_report}
                        with live_report_lock:
                            if len(live_report_cache) > 16:
                                live_report_cache.clear()
                            live_report_cache[cache_key] = (time.monotonic(), ledger_sig, payload)
                        self.send_json(payload, compress=True)
                        return
                    with live_report_lock:
                        inflight = live_report_inflight.get(cache_key)
                        if inflight is None:
                            inflight = live_report_inflight[cache_key] = threading.Event()
                            leader = True
                        else:
                            leader = False
                    if not leader:
                        inflight.wait(30)
                        with live_report_lock:
                            cached_live = live_report_cache.get(cache_key)
                        if cached_live is not None:
                            self.send_json(cached_live[2], compress=True)
                            return
                        self.send_json({'available': False, 'error': 'live report computation timed out'}, 200)
                        return
                    try:
                        from .observer.report import build_report
                        try:
                            report = build_report(run_path)
                        except (OSError, ValueError, sqlite3.Error) as error:
                            self.send_json({'available': False, 'error': str(error)[:500]}, 200)
                            return
                        payload = {'available': True, 'report': report}
                        with live_report_lock:
                            if len(live_report_cache) > 16:
                                live_report_cache.clear()
                            live_report_cache[cache_key] = (time.monotonic(), ledger_sig, payload)
                        self.send_json(payload, compress=True)
                        return
                    finally:
                        with live_report_lock:
                            live_report_inflight.pop(cache_key, None)
                            inflight.set()
                path = catalog.resolve(value('run'))
                if parsed.path == '/api/status':
                    self.send_json({**status_reader(path), 'selected_run_id': path.name})
                elif parsed.path.startswith('/api/artifact/'):
                    self.send_json(artifact_page(path, parsed.path.removeprefix('/api/artifact/'), integer('offset', 0), integer('limit', 32000)))
                elif parsed.path in {'/download/report.json', '/download/report.md'}:
                    name = parsed.path.removeprefix('/download/')
                    target = path / 'reports' / name
                    if target.parent.is_symlink() or target.is_symlink():
                        raise ValueError('Report unavailable')
                    descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(descriptor, 'rb') as stream:
                        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                            raise ValueError('Report unavailable')
                        raw = stream.read(16 * 1024 ** 2 + 1)
                    if len(raw) > 16 * 1024 ** 2:
                        self.send_json({'error': 'report exceeds download limit; use paged report API'}, 413)
                        return
                    self.send_bytes(raw, 'application/json; charset=utf-8' if name.endswith('.json') else 'text/markdown; charset=utf-8', download=name)
                else:
                    from . import dashboard_data as data
                    if parsed.path == '/api/events':
                        recent = value('recent', 'true')
                        if recent not in {'true', 'false', '1', '0'}:
                            raise ValueError('Invalid recent flag')
                        result = data.events_page(path, after=integer('after'), before=integer('before'),
                            recent=recent in {'true', '1'}, limit=integer('limit', 50), category=value('category', 'all'),
                            actor=value('actor'), kind=value('kind'), severity=value('severity'), q=value('q'),
                            start=value('start'), end=value('end'), preset=value('preset'))
                    elif re.fullmatch(r'/api/event/[1-9][0-9]*', parsed.path):
                        result = data.event_detail(path, int(parsed.path.rsplit('/', 1)[1]), offset=integer('offset', 0), limit=integer('limit', 32000))
                    elif parsed.path == '/api/overview':
                        result = data.overview(path, display_prices=normalized_display_prices)
                    elif parsed.path == '/api/programs':
                        result = data.programs_page(path, cursor=value('cursor'), limit=integer('limit', 50), actor=value('actor'), status=value('status'), q=value('q'))
                    elif parsed.path.startswith('/api/programs/'):
                        identity = unquote(parsed.path.removeprefix('/api/programs/'))
                        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,512}', identity):
                            raise ValueError('Invalid program identity')
                        result = data.program_detail(path, identity, actor=value('actor'))
                    elif parsed.path == '/api/jobs':
                        result = data.jobs_page(path, cursor=value('cursor'), limit=integer('limit', 50), actor=value('actor'), status=value('status'), q=value('q'))
                    elif parsed.path == '/api/chat':
                        result = data.chat_page(path, cursor=value('cursor'), limit=integer('limit', 50), actor=value('actor'), q=value('q'), label=value('label'))
                    elif parsed.path == '/api/observer':
                        result = data.observer_page(path, cursor=value('cursor'), limit=integer('limit', 30))
                    elif parsed.path == '/api/observer/notes':
                        result = data.observer_notes(path)
                    elif parsed.path == '/api/memory':
                        result = data.memory_index(path, q=value('q'))
                    elif parsed.path == '/api/memory/file':
                        result = data.memory_file(path, value('scope'), value('actor'), value('path'))
                    elif parsed.path == '/api/llm-health':
                        result = data.llm_health(path, display_prices=normalized_display_prices)
                        self.send_json(result, compress=True)
                        return
                    elif parsed.path == '/api/live-hud':
                        result = data.live_hud(path)
                    elif parsed.path == '/api/resources':
                        result = data.resources_page(path, cursor=value('cursor'), limit=integer('limit', 100))
                    elif parsed.path == '/api/report':
                        result = data.report_page(path, format=value('format', 'json'), offset=integer('offset', 0), limit=integer('limit', 32000))
                    elif parsed.path == '/api/figures':
                        from .figures import figures_for_dashboard
                        result = figures_for_dashboard(path)
                        self.send_json(result, compress=True)
                        return
                    else:
                        self.send_json({'error': 'not found'}, 404)
                        return
                    self.send_json(result)
            except (ValueError, OSError, sqlite3.Error, OverflowError, KeyError):
                self.send_json({'error': 'requested evidence unavailable or invalid'}, 400)

        def do_POST(self):
            validated = self._validated_local_host()
            if validated is None:
                self.send_json({'error': 'local operator origin required'}, 403)
                return
            raw_host, _hostname, host_port = validated
            origins = {
                f'http://127.0.0.1:{self.server.server_port}',
                f'http://localhost:{self.server.server_port}',
                f'http://{raw_host}',
            }
            if not is_loopback_bind:
                origins.add(f'http://{bind_host_literal}:{self.server.server_port}')
            if host_port is not None:
                origins.add(f'http://127.0.0.1:{host_port}')
                origins.add(f'http://localhost:{host_port}')
                origins.add(f'http://[::1]:{host_port}')
                if not is_loopback_bind:
                    origins.add(f'http://{bind_host_literal}:{host_port}')
            if self.headers.get('Origin') not in (None, *origins):
                self.send_json({'error': 'local operator origin required'}, 403)
                return
            # Socket.io HTTP polling POSTs for same-origin live viewer proxy (strictly read-only viewer socket)
            parsed_post = urlsplit(self.path)
            if parsed_post.path.startswith('/viewer-proxy/'):
                try:
                    rest = parsed_post.path.removeprefix('/viewer-proxy/')
                    parts = rest.split('/', 1)
                    agent_id = unquote(parts[0])
                    subpath = parts[1] if len(parts) > 1 else ''
                    if subpath != 'socket.io' and not subpath.startswith('socket.io/'):
                        self.send_json({'error': 'not found'}, 404)
                        return
                    length = int(self.headers.get('Content-Length', 0))
                    if not 0 <= length <= 65536:
                        raise ValueError('Invalid socket.io polling payload')
                    q_post = parse_qs(parsed_post.query)
                    run_vals = q_post.get('run')
                    run_id = run_vals[0] if run_vals and len(run_vals) == 1 else None
                    target_port = self._resolve_viewer_port(agent_id, run_id)
                    up_path = '/' + subpath + (('?' + parsed_post.query) if parsed_post.query else '')
                    raw_body = self.rfile.read(length) if length > 0 else b''
                    self._proxy_viewer_http(target_port, up_path, 'POST', raw_body)
                except (ValueError, OSError):
                    self.send_json({'error': 'viewer proxy unavailable'}, 400)
                return
            if effective_read_only:
                self.send_json({'error': 'dashboard is in read-only mode'}, 403)
                return
            supplied = self.headers.get('X-Control-Token', '')
            if (self.path != '/api/control' or not supplied.isascii() or len(supplied) > 512
                    or not secrets.compare_digest(supplied, token)):
                self.send_json({'error': 'operator token required'}, 403)
                return
            try:
                if len(self.headers.get_all('Content-Length', [])) != 1 or self.headers.get('Transfer-Encoding'):
                    raise ValueError('Invalid request framing')
                length = int(self.headers.get('Content-Length', 0))
                if not 0 < length <= 4096 or self.headers.get('Content-Type') != 'application/json':
                    raise ValueError('Invalid request')
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError('Control request must be an object')
                command = body.get('command')
                if command not in {'pause', 'freeze', 'resume', 'checkpoint', 'stop'}:
                    raise ValueError('Unsupported command')
                if set(body) - {'command', 'run'}:
                    raise ValueError('Unsupported control field')
                path = catalog.resolve(body.get('run'))
                self.send_json({'control_id': control_writer(path, command), 'command': command,
                                'run': path.name, 'state': 'queued'}, 202)
            except (ValueError, RuntimeError, TypeError, OSError):
                self.send_json({'error': 'command rejected; check Supervisor status'}, 400)
    return _DashboardServer((bind_host, port), Handler)


def serve_dashboard(run_dir, port, status_reader, control_writer, *, display_prices=None, host='127.0.0.1', read_only=False):
    bind_host, is_loopback_bind = _validate_bind_host(host)
    effective_read_only = bool(read_only) or (not is_loopback_bind)
    server = create_dashboard(run_dir, port, status_reader, control_writer,
                              display_prices=display_prices, host=bind_host, read_only=effective_read_only)
    try:
        host_literal = f'[{bind_host}]' if ':' in bind_host else bind_host
        mode = ' (read-only)' if effective_read_only else ''
        print(f'Operator dashboard: http://{host_literal}:{server.server_port}{mode}', flush=True)
        server.serve_forever()
    finally:
        server.server_close()
