"""Read-only, bounded operator views of the canonical experiment ledger.

These views never run an Evaluator or infer success from model prose. Event
filters run in SQLite before pagination; expensive whole-ledger aggregates are
cached briefly and carry their ledger high-water mark. No Recorder is opened.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import OrderedDict, Counter
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time

from .usage import estimate_cost

_LOCK = threading.RLock()
_CACHE = OrderedDict()
_INFLIGHT = {}
_CACHE_LIMIT = 48
_TTL = 5.0
_PAYLOAD_PREVIEW = 16000
_PAGE_BYTES = 110000  # events has a compatibility alias; two copies stay below HTTP's 512 KiB cap.
_TERMINAL = {'succeeded', 'failed', 'timed_out', 'cancelled', 'interrupted', 'rejected', 'invalidated'}
_CATEGORY = """CASE
 WHEN kind LIKE 'job_%' THEN 'job'
 WHEN kind LIKE 'execution_%' OR kind LIKE 'program_%' THEN 'program'
 WHEN kind LIKE '%chat%' THEN 'chat'
 WHEN kind LIKE 'model_%' OR kind='context_compacted' THEN 'model'
 WHEN kind LIKE 'observer_%' THEN 'observer'
 WHEN kind LIKE 'control_%' OR kind LIKE 'session_%' THEN 'control'
 WHEN kind LIKE 'server_%' OR kind LIKE 'world_%' OR kind LIKE '%death%'
   OR kind LIKE '%advancement%' OR kind LIKE '%evidence%' OR kind LIKE '%success%' THEN 'evidence'
 ELSE 'system' END"""
_SEVERITY = """CASE
 WHEN kind LIKE '%failed%' OR kind LIKE '%error%' OR kind LIKE '%exhausted%'
   OR kind IN ('execution_timed_out','job_timed_out','agent_stalled') THEN 'error'
 WHEN kind LIKE '%warning%' OR kind LIKE '%gap%' OR kind LIKE '%truncated%'
   OR kind LIKE '%interrupted%' OR kind LIKE '%unknown%' OR kind LIKE '%degraded%'
   OR kind IN ('runtime_exit','runtime_recovery_started','server_recovery_started') THEN 'warning'
 ELSE 'info' END"""
_SELECT = "event_seq,kind,actor_id,source,received_at,world_epoch,runtime_epoch,execution_id,model_call_id,monotonic_elapsed_ms,length(payload_json) AS payload_length,substr(payload_json,1,16000) AS payload_json"
_RECORD_KEYS = ('execution_id', 'request_id', 'status', 'source_ref', 'source_hash', 'submitted_at',
                'accepted_at', 'started_at', 'finished_at', 'world_epoch', 'runtime_epoch', 'timeout_ms',
                'evidence_incomplete', 'output_truncated')
_RECORD_PROJECTION = 'json_object(' + ','.join("'" + key + "',json_extract(value_json,'$." + key + "')" for key in _RECORD_KEYS) + ", 'error',substr(json_extract(value_json,'$.error'),1,4000))"


def _integer(value, default=None, *, maximum=None):
    if value is None or value == '':
        return default
    if isinstance(value, bool) or not re.fullmatch(r'\d+', str(value)):
        raise ValueError('Expected a non-negative integer cursor')
    value = int(value)
    if maximum is not None and value > maximum:
        raise ValueError('Page limit exceeds the allowed maximum')
    return value


def _limit(value, maximum=100):
    value = _integer(value, maximum=maximum)
    if not value:
        raise ValueError('Page limit must be positive')
    return value


def _text(value, maximum=256):
    if value in (None, ''):
        return None
    if not isinstance(value, str) or len(value) > maximum or '\x00' in value:
        raise ValueError('Invalid filter')
    return value


def _json(raw, default=None):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


@contextmanager
def _connection(run_dir):
    database = Path(run_dir).resolve() / 'events.sqlite3'
    if database.is_symlink() or not database.is_file():
        raise ValueError('Run has no regular event ledger')
    connection = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA busy_timeout=5000')
    connection.execute('PRAGMA query_only=ON')
    connection.execute('PRAGMA temp_store=FILE')
    deadline = time.monotonic() + 8
    connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
    try:
        yield connection
    except sqlite3.OperationalError as error:
        if 'interrupted' in str(error):
            raise ValueError('Query exceeded the read budget; narrow the time or cursor filters') from error
        raise
    finally:
        connection.close()


def _has_table(connection, name):
    return bool(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _cached(run_dir, name, compute):
    key = (str(Path(run_dir).resolve()), name)
    with _LOCK:
        entry = _CACHE.get(key)
        if entry and time.monotonic() - entry[0] < _TTL:
            _CACHE.move_to_end(key)
            result = deepcopy(entry[1])
            result.setdefault('scope', {})['cache_age_seconds'] = round(time.monotonic() - entry[0], 3)
            return result
        event = _INFLIGHT.get(key)
        if event is None:
            event = _INFLIGHT[key] = threading.Event()
            leader = True
        else:
            leader = False
    if not leader:
        event.wait(30)
        with _LOCK:
            entry = _CACHE.get(key)
            if entry:
                result = deepcopy(entry[1])
                result.setdefault('scope', {})['cache_age_seconds'] = round(time.monotonic() - entry[0], 3)
                return result
        return compute()
    try:
        result = compute()
        with _LOCK:
            _CACHE[key] = (time.monotonic(), deepcopy(result))
            _CACHE.move_to_end(key)
            while len(_CACHE) > _CACHE_LIMIT:
                _CACHE.popitem(last=False)
            _INFLIGHT.pop(key, None)
            event.set()
        return result
    except BaseException:
        with _LOCK:
            _INFLIGHT.pop(key, None)
            event.set()
        raise


def _event(row):
    event = dict(row)
    raw = event.pop('payload_json', '{}')
    length = event.pop('payload_length', len(raw))
    event['payload'] = _json(raw, {'preview': raw, 'truncated': True}) if length <= _PAYLOAD_PREVIEW else {'preview': raw, 'truncated': True}
    event['payload_truncated'] = length > _PAYLOAD_PREVIEW
    event['detail_url'] = '/api/event/' + str(event['event_seq'])
    event['category'] = event.pop('_category', None) or _category(event['kind'])
    event['severity'] = event.pop('_severity', None) or _severity(event['kind'])
    return event


def _category(kind):
    if kind.startswith('job_'): return 'job'
    if kind.startswith(('execution_', 'program_')): return 'program'
    if 'chat' in kind: return 'chat'
    if kind.startswith('model_') or kind == 'context_compacted': return 'model'
    if kind.startswith('observer_'): return 'observer'
    if kind.startswith(('control_', 'session_')): return 'control'
    if kind.startswith(('server_', 'world_')) or any(part in kind for part in ('death', 'advancement', 'evidence', 'success')): return 'evidence'
    return 'system'


def _severity(kind):
    if any(part in kind for part in ('failed', 'error', 'exhausted')) or kind in ('execution_timed_out', 'job_timed_out', 'agent_stalled'): return 'error'
    if any(part in kind for part in ('warning', 'gap', 'truncated', 'interrupted', 'unknown', 'degraded')) or kind in ('runtime_exit', 'runtime_recovery_started', 'server_recovery_started'): return 'warning'
    return 'info'


def _scope(connection, **extra):
    high = connection.execute('SELECT COALESCE(MAX(event_seq),0) FROM events').fetchone()[0]
    return {'ledger_through_event_seq': high, 'read_only': True, **extra}


_EVENT_PRESETS = {
    'signal': (
        "kind IN ('context_compacted','context_handoff','runtime_reset','runtime_soft_reset',"
        "'operator_alert','observer_report','observer_degraded','observer_infra_confirmed',"
        "'bot_death','player_death','first_success_verified','run_started','run_finished',"
        "'model_error','runtime_error','execution_failed','execution_timed_out','job_failed','job_timed_out')"
        " OR kind LIKE '%advancement%' OR kind LIKE '%error%' OR kind LIKE '%failed%'"
    ),
    'compaction': "kind IN ('context_compacted','context_handoff','model_usage')",
    'reset': (
        "kind IN ('runtime_reset','runtime_soft_reset','operator_alert','observer_degraded',"
        "'observer_infra_confirmed','runtime_exit','bot_error','bot_end','model_error','runtime_error')"
    ),
}
_COORD_RE = re.compile(r'\((-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\)')
_ACTOR_RE = re.compile(r'^[A-Za-z0-9_-]{1,32}$')
_MEM_MAX_BYTES = 256 * 1024
_PI_TRUNCATE_BYTES = 51200


def _extract_coords(text: str, *, limit: int = 32) -> list[dict]:
    found, seen = [], set()
    for m in _COORD_RE.finditer(text or ''):
        x, y, z = float(m.group(1)), float(m.group(2)), float(m.group(3))
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            continue
        if abs(x) > 30_000_000 or abs(z) > 30_000_000 or abs(y) > 512:
            continue
        key = (round(x, 1), round(y, 1), round(z, 1))
        if key in seen:
            continue
        seen.add(key)
        found.append({'x': key[0], 'y': key[1], 'z': key[2], 'raw': m.group(0)})
        if len(found) >= limit:
            break
    return found


def events_page(run_dir, after=None, before=None, recent=True, limit=50, category='all', actor=None,
                kind=None, severity=None, q=None, start=None, end=None, preset=None):
    """Filter first, then paginate. Descending by default; ``after`` is ascending."""
    limit = _limit(limit)
    after, before = _integer(after), _integer(before)
    if after is not None and before is not None:
        raise ValueError('Use either after or before')
    ascending = after is not None or not recent
    where, arguments = [], []
    if after is not None: where.append('event_seq>?'); arguments.append(after)
    if before is not None: where.append('event_seq<?'); arguments.append(before)
    exact_seq = bool(_text(q) and re.fullmatch(r'#\d+', q.strip()))
    if preset not in (None, '', 'all') and not exact_seq:
        if preset not in _EVENT_PRESETS:
            raise ValueError('Unknown event preset')
        where.append('(' + _EVENT_PRESETS[preset] + ')')
    if category not in (None, '', 'all'):
        if category not in {'program', 'job', 'chat', 'model', 'observer', 'control', 'evidence', 'system'}:
            raise ValueError('Unknown event category')
        where.append('(' + _CATEGORY + ')=?'); arguments.append(category)
    for column, value in [('actor_id', actor), ('kind', kind)]:
        if _text(value): where.append(column + '=?'); arguments.append(value)
    if severity not in (None, '', 'all'):
        if severity not in {'error', 'warning', 'info'}: raise ValueError('Unknown severity')
        where.append('(' + _SEVERITY + ')=?'); arguments.append(severity)
    if _text(q):
        stripped = q.strip()
        if re.fullmatch(r'#\d+', stripped):
            where.append('event_seq=?')
            arguments.append(int(stripped[1:]))
        elif re.fullmatch(r'\d+', stripped):
            where.append("(event_seq=? OR instr(lower(kind||' '||actor_id||' '||payload_json),lower(?))>0)")
            arguments.extend([int(stripped), stripped])
        else:
            where.append("instr(lower(kind||' '||actor_id||' '||payload_json),lower(?))>0"); arguments.append(q)
    for value, operator in [(start, '>='), (end, '<=')]:
        if value:
            try:
                stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
                if stamp.tzinfo is None: raise ValueError()
            except (ValueError, TypeError): raise ValueError('Time filters require ISO timestamps with a timezone')
            where.append('julianday(received_at)' + operator + 'julianday(?)'); arguments.append(value)
    sql = 'SELECT ' + _SELECT + ' FROM events' + (' WHERE ' + ' AND '.join(where) if where else '')
    sql += ' ORDER BY event_seq ' + ('ASC' if ascending else 'DESC') + ' LIMIT ?'
    with _connection(run_dir) as connection:
        rows = list(connection.execute(sql, [*arguments, limit + 1]))
        items, used = [], 0
        for row in rows[:limit]:
            event = _event(row)
            size = len(json.dumps(event, ensure_ascii=False).encode())
            if items and used + size > _PAGE_BYTES: break
            items.append(event); used += size
        has_more = len(rows) > len(items)
        scope = _scope(connection, selection='filtered_ledger', order='ascending' if ascending else 'descending')
    return {'events': items, 'items': items, 'next_cursor': items[-1]['event_seq'] if items else (after if ascending else before),
            'previous_cursor': items[0]['event_seq'] if items else None, 'has_more': has_more,
            'direction': 'after' if ascending else 'before', 'scope': scope,
            'completeness': {'page_complete': not any(item['payload_truncated'] for item in items),
                             'payload_previews': any(item['payload_truncated'] for item in items)}}


def event_detail(run_dir, event_seq, offset=0, limit=64000):
    event_seq, offset, limit = _integer(event_seq), _integer(offset, 0), _limit(limit, 64000)
    with _connection(run_dir) as connection:
        row = connection.execute('SELECT ' + _SELECT + ' FROM events WHERE event_seq=?', (event_seq,)).fetchone()
        if not row: raise ValueError('Event unavailable')
        raw = connection.execute('SELECT substr(payload_json,?,?),length(payload_json) FROM events WHERE event_seq=?',
                                 (offset + 1, limit, event_seq)).fetchone()
        # Return registered-looking references as references, never execute paths.
        refs = []
        for key, value in connection.execute("SELECT key,atom FROM events,json_tree(events.payload_json) WHERE events.event_seq=? AND json_tree.type='text' AND key IN ('sha256','hash','artifact_sha256','source_hash','raw_sha256') LIMIT 100", (event_seq,)):
            if isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value) and value not in refs: refs.append(value)
    return {'event': _event(row), 'payload_page': {'content': raw[0], 'offset': offset,
            'next_offset': offset + len(raw[0]) if offset + len(raw[0]) < raw[1] else None,
            'total_characters': raw[1], 'offset_unit': 'unicode_characters'}, 'artifact_refs': refs}


def _small_file(run_dir, relative, maximum=1024 * 1024, *, verify_hash=None):
    root = Path(run_dir).resolve()
    path = root / relative
    if path.is_symlink() or not path.is_file() or any(parent.is_symlink() for parent in path.parents if parent != root and parent.is_relative_to(root)):
        raise ValueError('Read-only document unavailable')
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, 'rb') as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > maximum: raise ValueError('Document exceeds bounded read limit')
        raw = stream.read(maximum + 1)
    if len(raw) > maximum: raise ValueError('Document exceeds bounded read limit')
    if verify_hash and hashlib.sha256(raw).hexdigest() != verify_hash: raise ValueError('Artifact checksum mismatch')
    return raw


def report_page(run_dir, format='json', offset=0, limit=32000):
    if format not in {'json', 'markdown'}: raise ValueError('Unknown report format')
    offset, limit = _integer(offset, 0), _limit(limit, 64000)
    relative = 'reports/report.' + ('json' if format == 'json' else 'md')
    try:
        raw = _small_file(run_dir, relative, 8 * 1024 * 1024)
    except FileNotFoundError:
        raw = None
    except ValueError:
        if not (Path(run_dir) / relative).exists(): raw = None
        else: raise
    if raw is None:
        return {'available': False, 'format': format, 'content': '', 'offset': offset, 'next_offset': None, 'size_bytes': None}
    # Character cursors preserve UTF-8 across page boundaries.
    text = raw.decode('utf-8', errors='replace'); chunk = text[offset:offset + limit]
    return {'available': True, 'format': format, 'content': chunk, 'offset': offset,
            'next_offset': offset + len(chunk) if offset + len(chunk) < len(text) else None,
            'size_bytes': len(raw), 'offset_unit': 'unicode_characters',
            'scope': {'selection': 'existing_report', 'live': False, 'read_only': True}}


def _state(connection, keys):
    if not _has_table(connection, 'state'): return {}
    result = {}
    for row in connection.execute('SELECT key,value_json FROM state WHERE key IN (' + ','.join('?' for _ in keys) + ')', keys):
        if len(row['value_json']) <= 256000: result[row['key']] = _json(row['value_json'])
    return result


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else None


def normalize_display_prices(rates):
    if rates is None:
        return None
    if not isinstance(rates, dict) or not all(key in rates for key in ('input', 'output')):
        raise ValueError('display prices_per_million requires input and output rates')
    cleaned = {}
    for key in ('input', 'output', 'cached_input', 'reasoning'):
        if key in rates:
            value = rates[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f'display prices_per_million.{key} must be a non-negative finite number')
            cleaned[key] = float(value)
    return cleaned


def _usage_groups(connection, *, display_prices=None):
    # model_usage is the durable settlement event; admission/response copies
    # are deliberately excluded so usage is never billed twice.
    fields = ['input_tokens', 'output_tokens', 'cached_input_tokens', 'noncached_input_tokens', 'reasoning_tokens']
    expressions = []
    for field in fields:
        path = "COALESCE(json_extract(payload_json,'$.normalized_usage." + field + "'),json_extract(payload_json,'$.usage." + field + "'))"
        type_path = "COALESCE(json_type(payload_json,'$.normalized_usage." + field + "'),json_type(payload_json,'$.usage." + field + "'))"
        expressions.extend([f'SUM(CASE WHEN {type_path} IN (\'integer\',\'real\') AND {path}>=0 THEN {path} ELSE 0 END) AS {field}_sum',
                            f'SUM(CASE WHEN {type_path} IN (\'integer\',\'real\') AND {path}>=0 THEN 0 ELSE 1 END) AS {field}_unknown'])
    cost = "COALESCE(json_extract(payload_json,'$.cost.cost_usd'),json_extract(payload_json,'$.usage.cost_usd'))"
    cost_type = "COALESCE(json_type(payload_json,'$.cost.cost_usd'),json_type(payload_json,'$.usage.cost_usd'))"
    query = "SELECT actor_id,COALESCE(json_extract(payload_json,'$.role'),CASE WHEN actor_id='observer' THEN 'observer' ELSE 'player' END) AS role,COALESCE(json_extract(payload_json,'$.purpose'),'unknown') AS purpose,COUNT(*) AS calls,"
    query += f"SUM(CASE WHEN {cost_type} IN ('integer','real') AND {cost}>=0 THEN {cost} ELSE 0 END) AS known_cost_usd,SUM(CASE WHEN {cost_type} IN ('integer','real') AND {cost}>=0 THEN 0 ELSE 1 END) AS unknown_cost_calls,"
    query += ','.join(expressions) + " FROM events WHERE kind='model_usage' AND source!='agent_claim' GROUP BY actor_id,role,purpose"
    groups = []
    for row in connection.execute(query):
        item = dict(row)
        for field in fields:
            unknown_count = item.pop(field + '_unknown')
            partial_sum = item[field + '_sum']
            item[field + '_unknown'] = unknown_count
            item[field] = partial_sum if unknown_count == 0 else None
        item['cost_usd'] = item['known_cost_usd'] if not item['unknown_cost_calls'] else None
        groups.append(item)
    unknown = sum(item['unknown_cost_calls'] for item in groups)
    known = sum(item['known_cost_usd'] for item in groups)
    cost_source = 'ledger'
    if display_prices is not None and unknown > 0:
        # Read-only reference-rate estimation: fills only unpriced model_usage rows
        # without mutating the ledger or replacing any ledger-settled cost.
        by_group = {(item['actor_id'], item['role'], item['purpose']): item for item in groups}
        for item in groups:
            item['known_cost_usd'] = 0.0
            item['unknown_cost_calls'] = 0
        raw_query = ("SELECT actor_id,COALESCE(json_extract(payload_json,'$.role'),CASE WHEN actor_id='observer' THEN 'observer' ELSE 'player' END) AS role,"
                     "COALESCE(json_extract(payload_json,'$.purpose'),'unknown') AS purpose,payload_json "
                     "FROM events WHERE kind='model_usage' AND source!='agent_claim'")
        for row in connection.execute(raw_query):
            item = by_group.get((row['actor_id'], row['role'], row['purpose']))
            if item is None:
                continue
            payload = _json(row['payload_json'], {})
            if not isinstance(payload, dict):
                item['unknown_cost_calls'] += 1
                continue
            settled = _num((payload.get('cost') or {}).get('cost_usd'))
            if settled is None:
                settled = _num((payload.get('usage') or {}).get('cost_usd'))
            if settled is not None:
                item['known_cost_usd'] += settled
                continue
            raw_usage = payload.get('normalized_usage')
            if not isinstance(raw_usage, dict):
                raw_usage = payload.get('usage')
            estimated = estimate_cost(raw_usage if isinstance(raw_usage, dict) else {}, display_prices)
            est_cost = _num(estimated.get('cost_usd'))
            if est_cost is not None:
                item['known_cost_usd'] += est_cost
            else:
                item['unknown_cost_calls'] += 1
        for item in groups:
            item['cost_usd'] = item['known_cost_usd'] if not item['unknown_cost_calls'] else None
        unknown = sum(item['unknown_cost_calls'] for item in groups)
        known = sum(item['known_cost_usd'] for item in groups)
        cost_source = 'display_prices'
    result = {'groups': groups, 'cost_usd': known if groups and not unknown else None,
              'known_cost_usd': known, 'unknown_cost_calls': unknown,
              'cost_source': cost_source,
              'scope': 'durable_model_usage_settlements_only'}
    if cost_source == 'display_prices':
        result['display_prices'] = dict(display_prices)
    return result


def overview(run_dir, *, display_prices=None):
    rates = normalize_display_prices(display_prices)
    cache_name = 'overview'
    if rates is not None:
        digest = hashlib.sha256(json.dumps(rates, sort_keys=True).encode()).hexdigest()[:12]
        cache_name = f'overview:display_prices:{digest}'
    def compute():
        manifest = {}
        try: manifest = _json(_small_file(run_dir, 'manifest.json').decode(), {})
        except (ValueError, OSError): pass
        config = manifest.get('config', {}) if isinstance(manifest, dict) else {}
        ledger_pricing_configured = bool((config.get('budgets') or {}).get('prices_per_million') or config.get('pricing') or manifest.get('pricing'))
        effective_display_prices = rates if (rates is not None and not ledger_pricing_configured) else None
        with _connection(run_dir) as connection:
            state = _state(connection, ['status', 'budget', 'resources', 'storage', 'evaluation', 'first_success',
                'first_verified_success', 'world_epoch', 'runtime_epoch', 'observer_outcome', 'observer_degraded', 'active_wall_seconds'])
            counts = dict(connection.execute('SELECT kind,COUNT(*) FROM events GROUP BY kind'))
            actors = [dict(row) for row in connection.execute('SELECT actor_id,COUNT(*) AS event_count,MAX(received_at) AS last_activity FROM events GROUP BY actor_id ORDER BY actor_id')]
            costs = _usage_groups(connection, display_prices=effective_display_prices)
            recent = [_event(row) for row in connection.execute('SELECT ' + _SELECT + ' FROM events ORDER BY event_seq DESC LIMIT 8')]
            scope = _scope(connection, selection='all_ledger_aggregates', sampled_at=datetime.now(timezone.utc).isoformat())
            gaps = {key: value for key, value in counts.items() if any(word in key for word in ('evidence_gap', 'log_gap', 'truncated', 'log_unavailable', 'collection_failed'))}
            program_counts = {}
            program_total = None
            if _has_table(connection, 'submissions'):
                program_counts = dict(connection.execute("SELECT COALESCE(json_extract(value_json,'$.status'),'unknown'),COUNT(*) FROM submissions GROUP BY 1"))
                program_total = sum(program_counts.values())
            first = connection.execute("SELECT received_at,payload_json FROM events WHERE kind='run_started' ORDER BY event_seq LIMIT 1").fetchone()
            finished = connection.execute("SELECT json_extract(payload_json,'$.evaluation') FROM events WHERE kind='run_finished' AND source!='agent_claim' ORDER BY event_seq DESC LIMIT 1").fetchone()
            final_evaluation = _json(finished[0]) if finished and finished[0] and len(finished[0]) <= 64000 else None
        experiment = config.get('experiment', {})
        name = Path(run_dir).name
        report = {}
        try: report = _json(_small_file(run_dir, 'reports/report.json', 1024 * 1024).decode(), {})
        except (ValueError, OSError): pass
        if not isinstance(report, dict): report = {}
        report_window = report.get('paper_metrics', {}).get('full_session', {}) if isinstance(report.get('paper_metrics'), dict) else {}
        evaluation = state.get('evaluation') or final_evaluation
        runtime_mode = config.get('runtime', {}).get('mode', manifest.get('runtime_mode'))
        model_kind = manifest.get('model_kind', config.get('model', {}).get('kind'))
        diagnostic = manifest.get('diagnostic_only')
        if runtime_mode == 'fake' or model_kind == 'fake': diagnostic = True
        elif type(diagnostic) is not bool: diagnostic = False if runtime_mode and model_kind else None
        return {'run': {'run_id': manifest.get('run_id', name), 'name': name,
                        'experiment_name': experiment.get('name'),
                        'profile': experiment.get('profile'), 'diagnostic_only': diagnostic,
                        'created_at': manifest.get('created_at') or (first['received_at'] if first else None),
                        'world_epoch': state.get('world_epoch'), 'runtime_epoch': state.get('runtime_epoch')},
                'status': state.get('status', 'unknown'), 'evaluation': evaluation,
                'first_success': state.get('first_verified_success', state.get('first_success')),
                'budget': state.get('budget'), 'costs': costs, 'resources': state.get('resources'),
                'budget_limits': {key: config.get('budgets', {}).get(key) for key in ('total_model_calls', 'max_cost_usd', 'wall_time_minutes', 'max_web_calls')},
                'storage': state.get('storage'), 'active_wall_seconds': state.get('active_wall_seconds'),
                'counts': {'events': sum(counts.values()), 'by_kind': counts, 'program_statuses': program_counts,
                           'programs': program_total,
                           'observer_reports': counts.get('observer_report', 0),
                           'job_events': sum(value for key, value in counts.items() if key.startswith('job_')),
                           'model_settlements': sum(group['calls'] for group in costs['groups']),
                           'chat_deliveries': sum(value for key, value in counts.items() if 'chat' in key),
                           'client_death_reports': sum(value for key, value in counts.items() if key in {'bot_death', 'player_death'}),
                           'server_log_segments': counts.get('server_log_segment', 0)},
                'actors': actors, 'recent_activity': recent,
                'observer': {'outcome': state.get('observer_outcome'), 'degraded': state.get('observer_degraded'), 'advisory': True},
                'report_metrics': report.get('metrics') if report else None,
                'paper_hero_metrics': report.get('paper_hero_metrics') if report else None,
                'evidence': {'status': 'known_gaps' if gaps or report_window.get('incomplete') else 'not_assessed', 'gaps': gaps,
                             'report_incomplete': report_window.get('incomplete'), 'report_complete': report_window.get('complete'),
                             'authoritative_server_counts': report_window.get('authoritative_server_counts'),
                             'report_through_event_count': report.get('event_count'),
                             'claim': 'No gaps in event names is not proof that evidence is complete.'},
                'scope': scope, 'completeness': {'aggregate_scope': 'all_ledger', 'cost_complete': costs['cost_usd'] is not None,
                                                'pricing_configured': bool(ledger_pricing_configured or costs.get('cost_source') == 'display_prices'),
                                                'ledger_pricing_configured': ledger_pricing_configured,
                                                'display_prices_active': costs.get('cost_source') == 'display_prices',
                                                'report_stale': bool(state.get('status') == 'running' and report),
                                                'success_source': 'persisted_deterministic_evaluation_only'}}
    return _cached(run_dir, cache_name, compute)


def _record_item(record, actor, rowid):
    identifier = record.get('execution_id')
    item = {key: record.get(key) for key in ['execution_id', 'request_id', 'status', 'source_ref', 'accepted_at',
            'started_at', 'finished_at', 'world_epoch', 'runtime_epoch', 'error', 'timeout_ms']}
    item.update(actor_id=actor, submitted_at=record.get('submitted_at', record.get('accepted_at')),
                event_seq=None, last_event_seq=None, cursor=rowid, duration_ms=None)
    item['status'] = item['status'] or 'unknown'
    if isinstance(item['error'], str) and len(item['error']) > 4000: item['error'] = item['error'][:4000] + ' [preview]'
    if isinstance(item['source_ref'], dict):
        item['source_ref'] = {key: value[:4096] for key, value in item['source_ref'].items()
                              if key in {'sha256', 'hash', 'path'} and isinstance(value, str)}
    if not item['source_ref'] and record.get('source_hash'): item['source_ref'] = {'sha256': record['source_hash']}
    if item['started_at'] and item['finished_at']:
        try:
            elapsed = (datetime.fromisoformat(item['finished_at'].replace('Z','+00:00')) - datetime.fromisoformat(item['started_at'].replace('Z','+00:00'))).total_seconds() * 1000
            item['duration_ms'] = elapsed if elapsed >= 0 else None
        except (ValueError, TypeError): pass
    item['detail_id'] = identifier or ('request:' + str(item['request_id']))
    item['evidence_incomplete'] = bool(record.get('evidence_incomplete') or record.get('output_truncated'))
    return item


def programs_page(run_dir, cursor=None, limit=50, actor=None, status=None, q=None):
    return _programs_page_cached(run_dir, cursor, limit, actor, status, q)


def _programs_page_cached(run_dir, cursor, limit, actor, status, q):
    key = 'programs:' + json.dumps([cursor, limit, actor, status, q], ensure_ascii=False, sort_keys=True)
    return _cached(run_dir, key, lambda: _programs_page(run_dir, cursor, limit, actor, status, q))


def _source_summary(run_dir, source_ref):
    if not isinstance(source_ref, dict):
        return None
    digest = source_ref.get('sha256') or source_ref.get('hash')
    if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
        return None
    try:
        raw = _small_file(run_dir, 'artifacts/' + digest, 65536)
    except (ValueError, OSError):
        return None
    text = raw.decode('utf-8', errors='replace')
    for line in text.splitlines()[:25]:
        cleaned = line.strip()
        if not cleaned or cleaned in {'{', '}', '/*', '*/', "'use strict';", '"use strict";'}:
            continue
        cleaned = re.sub(r'^//+\s*|^/\*+\s*|\*+/$', '', cleaned).strip()
        if cleaned:
            return cleaned[:88]
    return None


def _fault_tags(error_text, status):
    tags = []
    text = str(error_text or '')
    if status == 'timed_out' or 'TimeoutError' in text or 'exceeded' in text:
        tags.append('Timeout')
    if "Identifier 'bot'" in text or 'already been declared' in text:
        tags.append('变量重声明')
    if 'process is not defined' in text:
        tags.append('process 陷阱')
    if 'Module is not enabled' in text or 'Cannot find module' in text:
        tags.append('require 限制')
    if 'nonfinite_bot_state' in text:
        tags.append('物理守卫')
    if 'SyntaxError' in text and '变量重声明' not in tags:
        tags.append('SyntaxError')
    return tags


def _error_preview(error_val):
    if not error_val:
        return None
    if isinstance(error_val, dict):
        name = error_val.get('name') or ''
        msg = error_val.get('message') or ''
        line = f'{name}: {msg}'.strip(': ')
        return (line or json.dumps(error_val, ensure_ascii=False))[:140]
    text = str(error_val).strip()
    if text.startswith('{'):
        parsed = _json(text)
        if isinstance(parsed, dict):
            return _error_preview(parsed)
    return text.splitlines()[0][:140] if text else None


def _programs_page(run_dir, cursor=None, limit=50, actor=None, status=None, q=None):
    cursor, limit = _integer(cursor), _limit(limit)
    where, arguments = [], []
    if cursor is not None: where.append('rowid<?'); arguments.append(cursor)
    if _text(actor): where.append('agent_id=?'); arguments.append(actor)
    if _text(status) and status != 'all':
        if status == 'issues':
            where.append("COALESCE(json_extract(value_json,'$.status'),'unknown') IN ('failed','timed_out','interrupted','cancelled')")
        else:
            where.append("COALESCE(json_extract(value_json,'$.status'),'unknown')=?"); arguments.append(status)
    if _text(q): where.append("instr(lower(value_json),lower(?))>0"); arguments.append(q)
    with _connection(run_dir) as connection:
        if not _has_table(connection, 'submissions'):
            return {'items': [], 'next_cursor': None, 'has_more': False, 'scope': _scope(connection), 'completeness': {'complete': False, 'reason': 'legacy_ledger_without_submission_table'}}
        sql = 'SELECT rowid,agent_id,' + _RECORD_PROJECTION + ' AS value_json FROM submissions' + (' WHERE ' + ' AND '.join(where) if where else '') + ' ORDER BY rowid DESC LIMIT ?'
        rows = list(connection.execute(sql, [*arguments, limit + 1]))
        items = []
        for row in rows[:limit]:
            record = _json(row['value_json'], {})
            if not isinstance(record, dict): record = {}
            item = _record_item(record, row['agent_id'], row['rowid'])
            item['summary'] = _source_summary(run_dir, item.get('source_ref'))
            item['error_preview'] = _error_preview(item.get('error'))
            item['fault_tags'] = _fault_tags(item.get('error'), item.get('status'))
            items.append(item)
        ids = [item['execution_id'] for item in items if item['execution_id']]
        if ids:
            events = {}
            for row in connection.execute('SELECT actor_id,execution_id,MIN(event_seq),MAX(event_seq),MIN(received_at) FROM events WHERE source!=? AND execution_id IN (' + ','.join('?' for _ in ids) + ') GROUP BY actor_id,execution_id', ['agent_claim', *ids]):
                events[(row[0], row[1])] = row
            reset_execs = {}
            for row in connection.execute("SELECT actor_id,execution_id,kind FROM events WHERE kind IN ('runtime_soft_reset','runtime_reset') AND execution_id IN (" + ','.join('?' for _ in ids) + ')', ids):
                reset_execs[(row[0], row[1])] = row[2]
            for item in items:
                row = events.get((item['actor_id'], item['execution_id']))
                if row: item.update(event_seq=row[2], last_event_seq=row[3], submitted_at=item['submitted_at'] or row[4])
                rk = reset_execs.get((item['actor_id'], item['execution_id']))
                if rk == 'runtime_soft_reset' and '触发 soft_reset' not in item['fault_tags']:
                    item['fault_tags'].append('触发 soft_reset')
                elif rk == 'runtime_reset' and '触发 reset' not in item['fault_tags']:
                    item['fault_tags'].append('触发 reset')
        return {'items': items, 'next_cursor': items[-1]['cursor'] if items else cursor, 'has_more': len(rows) > limit,
                'scope': _scope(connection, selection='durable_submissions', order='admission_descending'),
                'completeness': {'complete': not any(item['evidence_incomplete'] for item in items), 'unknown_status_is_not_failure': True}}


def program_detail(run_dir, execution_id, actor=None):
    execution_id, actor = _text(execution_id, 512), _text(actor)
    if not execution_id: raise ValueError('Program identifier required')
    with _connection(run_dir) as connection:
        column, identifier = ('request_id', execution_id[8:]) if execution_id.startswith('request:') else ("json_extract(value_json,'$.execution_id')", execution_id)
        sql = 'SELECT rowid,agent_id,' + _RECORD_PROJECTION + ' AS value_json FROM submissions WHERE ' + column + '=?'
        arguments = [identifier]
        if actor: sql += ' AND agent_id=?'; arguments.append(actor)
        rows = list(connection.execute(sql + ' LIMIT 2', arguments))
        if len(rows) != 1: raise ValueError('Program unavailable or actor is required')
        row = rows[0]
        record = _json(row['value_json'], {}) if len(row['value_json']) <= 4 * 1024 * 1024 else {}
        if not isinstance(record, dict): record = {}
        item = _record_item(record, row['agent_id'], row['rowid'])
        refs = [item['source_ref']] if item.get('source_ref') else []
        events, used, capped = [], 0, False
        for event in connection.execute('SELECT ' + _SELECT + ' FROM events WHERE actor_id=? AND execution_id=? ORDER BY event_seq DESC LIMIT 101', (row['agent_id'], item['execution_id'])):
            event = _event(event); size = len(json.dumps(event, ensure_ascii=False).encode())
            if len(events) >= 100 or (events and used + size > 150000): capped = True; break
            events.append(event); used += size
        # Large receipts stay in event_detail's bounded original JSON pages.
        receipt_row = connection.execute("SELECT length(value_json),substr(value_json,1,32000) FROM submissions WHERE rowid=?", (row['rowid'],)).fetchone()
        full = _json(receipt_row[1]) if receipt_row[0] <= 32000 else None
        receipt = {key: full.get(key) for key in ('result', 'error', 'before', 'after', 'cleanup', 'evidence_incomplete')} if isinstance(full, dict) else {'preview': receipt_row[1], 'truncated': True}
        return {'program': item, 'receipt': receipt, 'events': events, 'source_refs': refs,
                'has_more_events': capped, 'scope': _scope(connection),
                'completeness': {'receipt_complete': not receipt.get('truncated', False), 'events_complete': not capped}}


def _inner(event):
    payload = event.get('payload')
    if not isinstance(payload, dict): return {}
    nested = payload.get('payload')
    return nested if isinstance(nested, dict) else payload


def jobs_page(run_dir, cursor=None, limit=50, actor=None, status=None, q=None):
    cursor, limit = _integer(cursor), _limit(limit)
    actor, status, q = _text(actor), _text(status), _text(q)
    def compute():
        with _connection(run_dir) as connection:
            rows = list(connection.execute('SELECT ' + _SELECT + " FROM events WHERE kind LIKE 'job_%' ORDER BY event_seq DESC LIMIT 2001"))
            jobs = {}
            for row in reversed(rows[:2000]):
                event = _event(row); payload = _inner(event)
                record = payload.get('job', payload)
                if not isinstance(record, dict) or not record.get('job_id'): continue
                key = (event['actor_id'], record['job_id'])
                item = jobs.setdefault(key, {'actor_id': key[0], 'job_id': key[1], 'status': 'unknown', 'started_at': None,
                    'finished_at': None, 'execution_id': event['execution_id'], 'ttl_ms': None, 'cancel_reason': None})
                for field in ('status', 'started_at', 'finished_at', 'execution_id', 'ttl_ms', 'cancel_reason'):
                    if record.get(field) is not None: item[field] = record[field]
                if not item['cancel_reason']:
                    item['cancel_reason'] = record.get('reset_reason', record.get('reason'))
                if event['kind'] == 'job_started':
                    item['status'] = record.get('status', 'running'); item['started_at'] = item['started_at'] or event['received_at']
                elif event['kind'] == 'job_finished':
                    item['status'] = record.get('status', 'unknown'); item['finished_at'] = item['finished_at'] or event['received_at']
                elif event['kind'][4:] in _TERMINAL:
                    item['status'] = event['kind'][4:]; item['finished_at'] = item['finished_at'] or event['received_at']
                item.update(last_event_seq=event['event_seq'],
                            world_epoch=record.get('world_epoch', item.get('world_epoch', event['world_epoch'])),
                            runtime_epoch=record.get('runtime_epoch', item.get('runtime_epoch', event['runtime_epoch'])),
                            last_event_runtime_epoch=event['runtime_epoch'])
            return {'items': sorted(jobs.values(), key=lambda item: item['last_event_seq'], reverse=True),
                    'scope': _scope(connection, selection='job_event_tail', scanned_events=min(len(rows), 2000)),
                    'completeness': {'history_complete': len(rows) <= 2000, 'live_state': False,
                                     'claim': 'Last recorded job state; running is not a current liveness guarantee.'}}
    result = _cached(run_dir, 'jobs', compute)
    items = [item for item in result['items'] if (cursor is None or item['last_event_seq'] < cursor)
        and (not actor or item['actor_id'] == actor)
        and (not status or status == 'all' or (item['status'] in {'failed', 'timed_out', 'interrupted', 'cancelled'} if status == 'issues' else item['status'] == status))
        and (not q or q.lower() in json.dumps(item).lower())]
    result.update(items=items[:limit], has_more=len(items) > limit, next_cursor=items[min(limit, len(items)) - 1]['last_event_seq'] if items else cursor)
    return result


def observer_page(run_dir, cursor=None, limit=30):
    page = events_page(run_dir, before=cursor, limit=limit, kind='observer_report')
    selected, used = [], 0
    total_contradicted, total_infra = 0, 0
    latest_cursor = None
    for item in page['items']:
        inner = _inner(item)
        item['findings'] = inner.get('findings')
        item['through_cursor'] = inner.get('through_cursor')
        if item['payload_truncated']:
            with _connection(run_dir) as connection:
                cur_row = connection.execute("SELECT json_extract(payload_json,'$.through_cursor') FROM events WHERE event_seq=?", (item['event_seq'],)).fetchone()
                if cur_row and cur_row[0] is not None:
                    item['through_cursor'] = cur_row[0]
                rows = connection.execute("SELECT json_extract(value,'$.status'),substr(json_extract(value,'$.claim'),1,4000),json_extract(value,'$.evidence_refs') FROM events,json_each(events.payload_json,'$.findings') WHERE events.event_seq=? LIMIT 4", (item['event_seq'],))
                item['findings'] = [{'status': row[0], 'claim': row[1],
                    'evidence_refs': _json(row[2]) if row[2] and len(row[2]) < 2000 else [],
                    'preview': True} for row in rows]
        findings = item['findings'] if isinstance(item['findings'], list) else []
        c_cnt = sum(1 for f in findings if isinstance(f, dict) and f.get('status') == 'contradicted')
        infra_list = inner.get('infrastructure_findings') if isinstance(inner.get('infrastructure_findings'), list) else []
        item['contradicted_count'] = c_cnt
        item['infra_count'] = len(infra_list)
        total_contradicted += c_cnt
        total_infra += len(infra_list)
        if latest_cursor is None and item.get('through_cursor') is not None:
            latest_cursor = item['through_cursor']
        item['advisory'] = True
        size = len(json.dumps(item, ensure_ascii=False).encode())
        while size > _PAGE_BYTES and isinstance(item['findings'], list) and item['findings']:
            item['findings'].pop(); size = len(json.dumps(item, ensure_ascii=False).encode())
        if selected and used + size > _PAGE_BYTES: break
        selected.append(item); used += size
    with _connection(run_dir) as connection:
        deg = connection.execute("SELECT COUNT(*) FROM events WHERE kind='observer_degraded'").fetchone()[0]
        resets = connection.execute("SELECT COUNT(*) FROM events WHERE kind='observer_review_session_reset'").fetchone()[0]
    page['has_more'] = page['has_more'] or len(selected) < len(page['items'])
    page['items'] = page['events'] = selected
    page['next_cursor'] = selected[-1]['event_seq'] if selected else _integer(cursor)
    page['summary'] = {
        'through_cursor': latest_cursor,
        'contradicted_in_page': total_contradicted,
        'infra_in_page': total_infra,
        'degraded_count': deg,
        'session_reset_count': resets,
    }
    return page


def observer_notes(run_dir):
    """Read-only view of workspaces/observer/memory/private/notes.md."""
    try:
        return {'available': True, **memory_file(run_dir, 'private', 'observer', 'notes.md')}
    except (ValueError, OSError):
        return {'available': False, 'path': 'workspaces/observer/memory/private/notes.md', 'content': ''}


def resources_page(run_dir, cursor=None, limit=100):
    cursor, limit = _integer(cursor), _limit(limit, 200)
    with _connection(run_dir) as connection:
        where = "kind IN ('resource_sample','resources_sampled','resource_guard_sample','storage_sample')"
        arguments = []
        if cursor is not None: where += ' AND event_seq<?'; arguments.append(cursor)
        rows = list(connection.execute('SELECT ' + _SELECT + ' FROM events WHERE ' + where + ' ORDER BY event_seq DESC LIMIT ?', [*arguments, limit + 1]))
        items = [{**_inner(event), 'event_seq': event['event_seq'], 'sampled_at': _inner(event).get('sampled_at', event['received_at'])} for event in map(_event, rows[:limit])]
        state = _state(connection, ['resources'])
        return {'items': items, 'latest': state.get('resources'), 'next_cursor': items[-1]['event_seq'] if items else cursor,
                'has_more': len(rows) > limit, 'scope': _scope(connection, selection='persisted_resource_samples'),
                'completeness': {'history_available': bool(rows), 'claim': 'State-only samples have no persisted time series.'}}


def _chat_cursor(value):
    if value is None or value == '': return None
    if not re.fullmatch(r'\d+:\d+', str(value)): raise ValueError('Invalid chat cursor')
    return tuple(map(int, str(value).split(':')))


def _chat_labels(item):
    cls = item.get('classification')
    if isinstance(cls, dict) and isinstance(cls.get('labels'), list):
        return [str(x) for x in cls['labels'] if x]
    msg = (item.get('message') or '').lower()
    labels = []
    if _COORD_RE.search(item.get('message') or ''):
        labels.append('coordinates')
    if any(k in msg for k in ('help', 'rescue', 'save', 'trapped', 'bring', 'toss', 'hp', 'food', 'apple', 'beef')):
        labels.append('rescue')
    if any(k in msg for k in ('warn', 'danger', 'pillager', 'lava', 'creeper', 'avoid', 'dusk', 'seal', 'night')):
        labels.append('warning')
    if any(k in msg for k in ('chest', 'furnace', 'table', 'shared', 'camp', 'deposit')):
        labels.append('shared_storage')
    if any(k in msg for k in ('lesson', 'never ', 'always ', 'rule', 'learned', 'do not ', "don't ", 'remember')):
        labels.append('lesson')
    return labels


def chat_page(run_dir, cursor=None, limit=50, actor=None, q=None, label=None):
    """A bounded server-first view. Deduplication is explicit and window-local.

    Source positions, not message text alone, identify server messages. Client
    deliveries are collapsed across recipients only within the same epoch and
    second; repeated identical messages remain uncertain, rather than counted
    as independently verified messages.
    """
    cursor, limit, actor, q, label = _chat_cursor(cursor), _limit(limit), _text(actor), _text(q), _text(label)
    if label == 'lessons':
        label = 'lesson'
    def compute():
        with _connection(run_dir) as connection:
            rows = list(connection.execute('SELECT ' + _SELECT + " FROM events WHERE kind IN ('server_log_segment','server_chat','game_chat','chat','chat_received','bot_chat') ORDER BY event_seq DESC LIMIT 1001"))
            scope = _scope(connection, selection='recent_chat_and_log_events', scanned_events=min(len(rows), 1000))
        server, clients, gaps = [], [], Counter()
        budget, segments = 16 * 1024 * 1024, 0
        for row in rows[:1000]:
            event = _event(row); payload = _inner(event)
            if event['kind'] == 'server_log_segment' and event['source'] == 'server':
                digest = payload.get('artifact_sha256')
                if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest): gaps['invalid_segment_reference'] += 1; continue
                if segments >= 32 or budget <= 0: gaps['segment_read_window_capped'] += 1; continue
                try:
                    raw = _small_file(run_dir, 'artifacts/' + digest, min(budget, 8 * 1024 * 1024), verify_hash=digest)
                    budget -= len(raw); segments += 1
                    document = _json(raw, {})
                    if not isinstance(document, dict): document = {}
                    if not document.get('complete'): gaps['incomplete_log_segment'] += 1
                    for index, message in enumerate(document.get('events', [])):
                        if not isinstance(message, dict) or message.get('kind') != 'chat': continue
                        if len(server) >= 4000: gaps['message_window_capped'] += 1; break
                        server.append({**message, 'event_seq': event['event_seq'], 'item_index': index,
                            'source_location': message.get('source'),
                            'verification': 'server_normalized', 'evidence_ref': {'event_seq': event['event_seq'], 'artifact_sha256': digest},
                            'duplicate_deliveries': 0, 'merged_deliveries': [], 'source': 'server', 'world_epoch': event['world_epoch']})
                except (ValueError, OSError, TypeError): gaps['unreadable_log_segment'] += 1
                continue
            message, author = payload.get('message'), payload.get('actor_id', payload.get('username', event['actor_id']))
            outer = event['payload']; inner = outer.get('payload') if isinstance(outer, dict) else None
            if isinstance(inner, list) and len(inner) >= 2: author, message = inner[0], inner[1]
            if not isinstance(message, str): continue
            item = {'actor_id': author, 'receiver_id': event['actor_id'], 'message': message, 'source': 'server' if event['source'] == 'server' else 'client',
                    'verification': 'server_event' if event['source'] == 'server' else 'client_delivery',
                    'event_seq': event['event_seq'], 'item_index': 0, 'received_at': event['received_at'],
                    'source_time': payload.get('source_time'), 'world_epoch': event['world_epoch'], 'duplicate_deliveries': 0, 'merged_deliveries': []}
            (server if event['source'] == 'server' else clients).append(item)
        seen, items = {}, []
        for item in sorted(server, key=lambda value: (value['event_seq'], value['item_index']), reverse=True):
            location = item.get('source_location') or {'event_seq': item['event_seq'], 'item_index': item['item_index']}
            key = (item['world_epoch'], json.dumps(location, sort_keys=True), item.get('source_time'), item['actor_id'], item['message'])
            if key in seen: seen[key]['duplicate_deliveries'] += 1
            else: seen[key] = item; items.append(item)
        matches = {(item['world_epoch'], item['actor_id'], item['message']): item for item in items}
        client_seen = {}
        for item in clients:
            key = (item['world_epoch'], item['actor_id'], item['message'])
            rec = {'actor_id': item.get('receiver_id'), 'event_seq': item['event_seq'], 'self_echo': item.get('receiver_id') == item.get('actor_id')}
            candidate = matches.get(key)
            if candidate and _near(candidate.get('source_time') or candidate.get('received_at'), item['received_at'], 3):
                candidate['duplicate_deliveries'] += 1
                if len(candidate['merged_deliveries']) < 8:
                    candidate['merged_deliveries'].append(rec)
                continue
            delivery_key = (*key, item['received_at'][:19])
            if delivery_key in client_seen:
                client_seen[delivery_key]['duplicate_deliveries'] += 1
                if len(client_seen[delivery_key]['merged_deliveries']) < 8:
                    client_seen[delivery_key]['merged_deliveries'].append(rec)
            else:
                item['deduplication'] = 'recipient_deliveries_same_second_heuristic'
                item.pop('receiver_id', None)
                client_seen[delivery_key] = item; items.append(item)
        ordered = sorted(items, key=lambda item: (item['event_seq'], item['item_index']), reverse=True)
        by_actor, by_label = Counter(), Counter()
        total_dups = 0
        for item in ordered:
            lbls = _chat_labels(item)
            item['labels'] = lbls
            by_actor[item.get('actor_id') or 'unknown'] += 1
            for lb in lbls:
                by_label[lb] += 1
            total_dups += int(item.get('duplicate_deliveries') or 0)
        return {'items': ordered, 'scope': scope,
                'summary': {'unique_count': len(ordered), 'by_actor': dict(by_actor),
                            'duplicate_deliveries': total_dups, 'by_label': dict(by_label)},
                'completeness': {'history_complete': len(rows) <= 1000 and not gaps, 'gaps': dict(gaps),
                                 'deduplication_scope': 'bounded_recent_window', 'server_priority': True}}
    result = _cached(run_dir, 'chat', compute)
    items = [item for item in result['items'] if (cursor is None or (item['event_seq'], item['item_index']) < cursor)
             and (not actor or item.get('actor_id') == actor)
             and (not label or label in (item.get('labels') or []))
             and (not q or q.lower() in item.get('message', '').lower())]
    selected, used = [], 0
    for item in items[:limit]:
        size = len(json.dumps(item, ensure_ascii=False).encode())
        if selected and used + size > _PAGE_BYTES: break
        selected.append(item); used += size
    result.update(items=selected, has_more=len(items) > len(selected),
                  next_cursor=f"{selected[-1]['event_seq']}:{selected[-1]['item_index']}" if selected else None)
    return result


def _near(first, second, seconds):
    try:
        return abs((datetime.fromisoformat(first.replace('Z', '+00:00')) - datetime.fromisoformat(second.replace('Z', '+00:00'))).total_seconds()) <= seconds
    except (ValueError, TypeError, AttributeError): return False


def _read_bounded_regular(path: Path, *, root: Path, max_bytes: int = _MEM_MAX_BYTES) -> tuple[bytes, bool, int, float]:
    resolved_root = root.resolve()
    if path.is_symlink():
        raise ValueError('Refusing symlink file')
    for parent in path.parents:
        if parent == resolved_root:
            break
        if parent.is_relative_to(resolved_root) and parent.is_symlink():
            raise ValueError('Refusing symlink ancestor')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Refusing non-regular file')
        with os.fdopen(fd, 'rb') as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    return raw, truncated, st.st_size, st.st_mtime


def _memory_actors(run_dir: Path) -> list[str]:
    root = Path(run_dir).resolve()
    actors = []
    manifest_path = root / 'manifest.json'
    if manifest_path.is_file() and not manifest_path.is_symlink():
        try:
            mf = _json(_small_file(root, 'manifest.json', 4 * 1024 * 1024).decode('utf-8'), {})
            if not isinstance(mf, dict): mf = {}
            ids = ((mf.get('config') or {}).get('agents') or {}).get('ids') or []
            for aid in ids:
                if isinstance(aid, str) and _ACTOR_RE.fullmatch(aid) and aid not in actors:
                    actors.append(aid)
        except (ValueError, OSError):
            pass
    ws_dir = root / 'workspaces'
    if ws_dir.is_dir() and not ws_dir.is_symlink():
        for child in sorted(ws_dir.iterdir()):
            if child.is_dir() and not child.is_symlink() and _ACTOR_RE.fullmatch(child.name) and child.name not in actors:
                actors.append(child.name)
    return actors


def _check_memory_symlinks(run_dir: Path, actors: list[str]) -> dict:
    root = Path(run_dir).resolve()
    ok = 0
    total = 0
    broken = []
    split_brain = []
    for actor in actors:
        checks = [
            (root / 'workspaces' / actor / 'memory' / 'team', '/memory/team'),
            (root / 'agents' / actor / 'home' / 'memory' / 'team', '/memory/team'),
            (root / 'agents' / actor / 'home' / 'memory' / 'private', '/workspace/memory/private'),
        ]
        for path, expected in checks:
            if not path.parent.exists():
                continue
            total += 1
            if path.is_symlink():
                try:
                    actual = os.readlink(path)
                except OSError:
                    actual = None
                if actual == expected:
                    ok += 1
                else:
                    broken.append({'path': str(path.relative_to(root)), 'expected': expected, 'actual': actual})
            elif path.exists():
                split_brain.append(str(path.relative_to(root)))
            else:
                broken.append({'path': str(path.relative_to(root)), 'expected': expected, 'actual': 'missing'})
    return {'symlinks_ok': ok, 'symlinks_total': total, 'broken': broken[:12], 'split_brain': split_brain[:12]}


def _scan_memory_dir(base: Path, *, root: Path, scope: str, actor: str | None, q_low: str | None) -> list[dict]:
    if not base.is_dir() or base.is_symlink():
        return []
    entries = []
    for item in sorted(base.rglob('*')):
        if len(entries) >= 64:
            break
        if item.is_symlink() or not item.is_file():
            continue
        rel = item.relative_to(base).as_posix()
        if '..' in rel.split('/'):
            continue
        try:
            raw, truncated, size_bytes, mtime = _read_bounded_regular(item, root=base, max_bytes=_MEM_MAX_BYTES)
        except (ValueError, OSError):
            continue
        has_nul = b'\x00' in raw
        try:
            text = raw.decode('utf-8')
            utf8_ok = True
        except UnicodeDecodeError:
            text = raw.decode('utf-8', errors='replace')
            utf8_ok = False
        match_count = 0
        if q_low:
            hay = (rel + '\n' + text).lower()
            match_count = hay.count(q_low)
            if match_count == 0:
                continue
        lines = text.count('\n') + (1 if text else 0)
        sha = hashlib.sha256(raw).hexdigest()[:16]
        coords = _extract_coords(text, limit=12)
        entries.append({
            'scope': scope,
            'actor': actor or 'team',
            'path': rel,
            'display_path': f'memory/team/{rel}' if scope == 'team' else f'workspaces/{actor}/memory/private/{rel}',
            'bytes': size_bytes,
            'lines': lines,
            'mtime_ms': int(mtime * 1000),
            'sha256': sha,
            'utf8_ok': utf8_ok,
            'has_nul': has_nul,
            'truncated': truncated,
            'pi_ratio': round(size_bytes / _PI_TRUNCATE_BYTES, 4),
            'coord_count': len(coords),
            'match_count': match_count,
        })
    return entries


def memory_index(run_dir, q=None):
    """Read-only index of memory/team/* and workspaces/*/memory/private/* with symlink audit."""
    q_clean = _text(q, 128)
    q_low = q_clean.strip().lower() if q_clean else None
    cache_key = 'memory_index:' + (q_low or '')

    def compute():
        root = Path(run_dir).resolve()
        actors = _memory_actors(root)
        sentinels = _check_memory_symlinks(root, actors)
        team_files = _scan_memory_dir(root / 'memory' / 'team', root=root, scope='team', actor=None, q_low=q_low)
        players = {}
        observer_files = []
        for actor in actors:
            base = root / 'workspaces' / actor / 'memory' / 'private'
            files = _scan_memory_dir(base, root=root, scope='private', actor=actor, q_low=q_low)
            if actor == 'observer':
                observer_files = files
            elif files or not q_low:
                players[actor] = files
        obs_unfiltered = _scan_memory_dir(root / 'workspaces' / 'observer' / 'memory' / 'private', root=root, scope='private', actor='observer', q_low=None)
        obs_cursor = None
        if obs_unfiltered:
            try:
                obs_doc = memory_file(root, 'private', 'observer', obs_unfiltered[0]['path'])
                m_cur = re.findall(r'(?:cursor(?:\s+seen)?|event_seq|seq|through)\s*[=:~#]?\s*(\d{3,8})', obs_doc.get('content', ''), flags=re.I)
                if m_cur:
                    obs_cursor = max(int(x) for x in m_cur)
            except (ValueError, OSError):
                pass
        all_files = team_files + observer_files + [f for fl in players.values() for f in fl]
        max_bytes = max((f['bytes'] for f in all_files), default=0)
        total_bytes = sum(f['bytes'] for f in all_files)
        return {
            'sentinels': {
                **sentinels,
                'total_files': len(all_files),
                'total_bytes': total_bytes,
                'max_file_bytes': max_bytes,
                'pi_limit_bytes': _PI_TRUNCATE_BYTES,
                'observer_single_file_ok': len(obs_unfiltered) <= 1,
                'observer_file_count': len(obs_unfiltered),
                'observer_cursor_seq': obs_cursor,
                'any_corrupt': any((not f['utf8_ok']) or f['has_nul'] for f in all_files),
            },
            'groups': {
                'team': team_files,
                'players': players,
                'observer': observer_files,
            },
            'query': q_clean or '',
            'scope': {'read_only': True, 'selection': 'memory_filesystem_direct'},
        }

    return _cached(run_dir, cache_key, compute)


def memory_file(run_dir, scope, actor, rel_path):
    """Bounded O_NOFOLLOW read of a single memory file under team or private root."""
    if scope not in {'team', 'private'}:
        raise ValueError('Invalid memory scope')
    rel = _text(rel_path, 256)
    if not rel or rel.startswith('/') or '\\' in rel or '..' in rel.split('/'):
        raise ValueError('Invalid memory path')
    root = Path(run_dir).resolve()
    if scope == 'team':
        base = root / 'memory' / 'team'
        norm_actor = 'team'
    else:
        if not actor or not _ACTOR_RE.fullmatch(str(actor)):
            raise ValueError('Invalid actor for private memory')
        base = root / 'workspaces' / str(actor) / 'memory' / 'private'
        norm_actor = str(actor)
    if not base.is_dir() or base.is_symlink():
        raise ValueError('Memory root unavailable')
    target = (base / rel)
    if not target.resolve().is_relative_to(base.resolve()):
        raise ValueError('Memory path escapes root')
    raw, truncated, size_bytes, mtime = _read_bounded_regular(target, root=base, max_bytes=_MEM_MAX_BYTES)
    has_nul = b'\x00' in raw
    try:
        text = raw.decode('utf-8')
        utf8_ok = True
    except UnicodeDecodeError:
        text = raw.decode('utf-8', errors='replace')
        utf8_ok = False
    return {
        'scope': scope,
        'actor': norm_actor,
        'path': rel,
        'display_path': f'memory/team/{rel}' if scope == 'team' else f'workspaces/{norm_actor}/memory/private/{rel}',
        'bytes': size_bytes,
        'lines': text.count('\n') + (1 if text else 0),
        'mtime_ms': int(mtime * 1000),
        'sha256': hashlib.sha256(raw).hexdigest(),
        'utf8_ok': utf8_ok,
        'has_nul': has_nul,
        'truncated': truncated,
        'pi_ratio': round(size_bytes / _PI_TRUNCATE_BYTES, 4),
        'coords': _extract_coords(text, limit=32),
        'content': text,
    }


def _percentile(sorted_vals, p):
    if not sorted_vals:
        return None
    idx = min(len(sorted_vals) - 1, max(0, int(round(p * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def _compaction_trigger_from_manifest(manifest):
    cfg = manifest.get('config', {}) if isinstance(manifest, dict) else {}
    cfg_rt = cfg.get('runtime', {}) if isinstance(cfg.get('runtime'), dict) else {}
    cfg_model = cfg.get('model', {}) if isinstance(cfg.get('model'), dict) else {}
    ee = manifest.get('effective_environment', {}) if isinstance(manifest, dict) else {}
    runner_runtime = str(
        (manifest.get('runner_runtime') if isinstance(manifest, dict) else None)
        or cfg_rt.get('runner_runtime')
        or 'python'
    ).lower()
    model_name = str(cfg_model.get('model') or '').lower()
    if runner_runtime == 'codex':
        raw_trigger = (
            ee.get('codex_auto_compact_token_limit')
            or cfg_rt.get('codex_auto_compact_token_limit')
            or cfg.get('codex_auto_compact_token_limit')
        )
        trigger_tokens = int(raw_trigger) if raw_trigger is not None else None
    elif runner_runtime == 'dsh':
        raw_trigger = (
            ee.get('dsh_auto_compact_token_limit')
            or cfg_rt.get('dsh_auto_compact_token_limit')
            or cfg.get('dsh_auto_compact_token_limit')
        )
        trigger_tokens = int(raw_trigger) if raw_trigger is not None else 280000
    else:
        raw_trigger = (
            ee.get('pi_compaction_trigger_tokens')
            or cfg_rt.get('pi_compaction_trigger_tokens')
            or cfg.get('pi_compaction_trigger_tokens')
        )
        trigger_tokens = int(raw_trigger) if raw_trigger is not None else (112000 if runner_runtime == 'pi' else None)
    return runner_runtime, model_name, trigger_tokens


def llm_health(run_dir, *, display_prices=None):
    """Read-only LLM thinking, compaction sawtooth, cache & workspace telemetry."""
    rates = normalize_display_prices(display_prices)
    cache_key = 'llm_health' + (':' + hashlib.sha256(json.dumps(rates, sort_keys=True).encode()).hexdigest()[:10] if rates else '')

    def compute():
        root = Path(run_dir).resolve()
        manifest = {}
        try:
            manifest = _json(_small_file(root, 'manifest.json', 4 * 1024 * 1024).decode('utf-8'), {})
        except (ValueError, OSError):
            pass
        runner_runtime, model_name, trigger_tokens = _compaction_trigger_from_manifest(manifest)
        is_pi_baseline = runner_runtime == 'pi'
        use_deepseek_fallback = is_pi_baseline or ('deepseek' in model_name)

        def _parse_iso_dt(value):
            if not isinstance(value, str) or not value:
                return None
            try:
                return datetime.fromisoformat(value.replace('Z', '+00:00'))
            except ValueError:
                return None

        with _connection(root) as connection:
            t0_ts_row = connection.execute('SELECT MIN(received_at) FROM events WHERE received_at IS NOT NULL').fetchone()
            t0_dt = _parse_iso_dt(t0_ts_row[0]) if t0_ts_row and t0_ts_row[0] else None
            t0_row = connection.execute('SELECT MIN(monotonic_elapsed_ms) FROM events WHERE monotonic_elapsed_ms IS NOT NULL').fetchone()
            t0_ms = int(t0_row[0]) if t0_row and t0_row[0] is not None else 0
            st = _state(connection, ['active_wall_seconds'])
            active_wall = _num(st.get('active_wall_seconds'))

            # Scalar projection via json_extract avoids loading full 24h JSON blobs into Python.
            lat_by_res = {}
            all_lats = []
            for row in connection.execute(
                "SELECT json_extract(payload_json, '$.latency_ms') AS latency_ms, "
                "json_extract(payload_json, '$.reservation_id') AS reservation_id "
                "FROM events WHERE kind='model_response' AND source!='agent_claim'"
            ):
                lat = _num(row['latency_ms'])
                if lat is not None:
                    all_lats.append(lat)
                    rid = row['reservation_id']
                    if isinstance(rid, str):
                        lat_by_res[rid] = lat

            mu_rows = list(connection.execute(
                "SELECT event_seq, actor_id, monotonic_elapsed_ms, received_at, "
                "json_extract(payload_json, '$.purpose') AS purpose, "
                "json_type(payload_json, '$.normalized_usage') AS nu_type, "
                "json_type(payload_json, '$.normalized_usage.input_tokens') AS nu_in_type, "
                "json_extract(payload_json, '$.normalized_usage.input_tokens') AS nu_in, "
                "json_type(payload_json, '$.normalized_usage.output_tokens') AS nu_out_type, "
                "json_extract(payload_json, '$.normalized_usage.output_tokens') AS nu_out, "
                "json_type(payload_json, '$.normalized_usage.cached_input_tokens') AS nu_ca_type, "
                "json_extract(payload_json, '$.normalized_usage.cached_input_tokens') AS nu_ca, "
                "json_type(payload_json, '$.normalized_usage.reasoning_tokens') AS nu_rt_type, "
                "json_extract(payload_json, '$.normalized_usage.reasoning_tokens') AS nu_rt, "
                "json_extract(payload_json, '$.usage.prompt_tokens') AS u_pt, "
                "json_extract(payload_json, '$.usage.input_tokens') AS u_in, "
                "json_extract(payload_json, '$.usage.completion_tokens') AS u_ct, "
                "json_extract(payload_json, '$.usage.output_tokens') AS u_out, "
                "json_extract(payload_json, '$.usage.prompt_tokens_details.cached_tokens') AS u_ptd_ca, "
                "json_extract(payload_json, '$.usage.prompt_cache_hit_tokens') AS u_pch_ca, "
                "json_extract(payload_json, '$.usage.cache_read_input_tokens') AS u_cri_ca, "
                "json_extract(payload_json, '$.usage.cached_tokens') AS u_ca, "
                "json_extract(payload_json, '$.usage.completion_tokens_details.reasoning_tokens') AS u_ctd_rt, "
                "json_extract(payload_json, '$.usage.reasoning_tokens') AS u_rt, "
                "json_extract(payload_json, '$.thinking_chars') AS thinking_chars, "
                "json_extract(payload_json, '$.cost.cost_usd') AS cost_usd, "
                "json_extract(payload_json, '$.usage.cost_usd') AS usage_cost_usd, "
                "json_extract(payload_json, '$.reservation_id') AS reservation_id, "
                "json_extract(payload_json, '$.role') AS role, "
                "json_type(payload_json) AS payload_type "
                "FROM events WHERE kind='model_usage' AND source!='agent_claim' ORDER BY event_seq"
            ))
            comp_rows = list(connection.execute(
                "SELECT event_seq, actor_id, monotonic_elapsed_ms, received_at, "
                "json_extract(payload_json, '$.reason') AS reason, "
                "json_extract(payload_json, '$.result_ref.path') AS ref_path, "
                "json_extract(payload_json, '$.result_ref.sha256') AS ref_sha256, "
                "json_extract(payload_json, '$.result_ref.hash') AS ref_hash, "
                "json_type(payload_json) AS payload_type "
                "FROM events WHERE kind='context_compacted' ORDER BY event_seq"
            ))
            err_counts = dict(connection.execute(
                "SELECT kind, COUNT(*) FROM events WHERE kind IN ('model_error','runtime_error','runtime_reset','runtime_soft_reset','execution_succeeded','execution_failed','execution_timed_out') GROUP BY kind"
            ))
            actor_resets = {}
            for row in connection.execute(
                "SELECT actor_id, kind, COUNT(*) FROM events WHERE kind IN ('runtime_reset','runtime_soft_reset','execution_succeeded','execution_failed','execution_timed_out') GROUP BY actor_id, kind"
            ):
                actor_resets.setdefault(row[0], {})[row[1]] = row[2]
            scope = _scope(connection, selection='llm_health_all_ledger')

        saw_raw = []
        player_prompts, player_reason, all_reason = [], [], []
        think_nz = unk_calls = loop_1tok = unpriced_calls = 0
        tot_in = tot_cached = tot_noncached = tot_out = 0
        known_cost = 0.0
        by_actor = {}
        actor_prompt_seqs = {}
        actor_prompt_pts = {}

        for row in mu_rows:
            actor = row['actor_id'] or 'unknown'
            if row['payload_type'] != 'object':
                unk_calls += 1
                continue
            has_nu = row['nu_type'] == 'object'
            # Preserve explicit null in normalized_usage rather than falling back
            # to raw usage fields (keeps parity with overview/report.py).
            if has_nu and row['nu_in_type'] is not None:
                raw_pt = row['nu_in']
            else:
                raw_pt = row['u_pt'] if row['u_pt'] is not None else row['u_in']
            if has_nu and row['nu_out_type'] is not None:
                raw_ct = row['nu_out']
            else:
                raw_ct = row['u_ct'] if row['u_ct'] is not None else row['u_out']
            if has_nu and row['nu_ca_type'] is not None:
                raw_ca = row['nu_ca']
            else:
                raw_ca = row['u_ptd_ca']
                if raw_ca is None:
                    raw_ca = row['u_pch_ca']
                if raw_ca is None:
                    raw_ca = row['u_cri_ca']
                if raw_ca is None:
                    raw_ca = row['u_ca']
            if has_nu and row['nu_rt_type'] is not None:
                raw_rt = row['nu_rt']
            else:
                raw_rt = row['u_ctd_rt'] if row['u_ctd_rt'] is not None else row['u_rt']
            pt_known = raw_pt is not None
            ct_known = raw_ct is not None
            pt = int(raw_pt or 0)
            ct = int(raw_ct or 0)
            ca = int(raw_ca or 0)
            rt = int(raw_rt or 0)
            nc = max(0, pt - ca)
            if (not pt_known and not ct_known) or (pt == 0 and ct == 0):
                unk_calls += 1
            if ct_known and ct == 1:
                loop_1tok += 1
            if rt > 0 or int(row['thinking_chars'] or 0) > 0:
                think_nz += 1
            if pt_known or ct_known:
                all_reason.append(rt)
                if actor != 'observer':
                    player_reason.append(rt)
                    if pt > 0:
                        player_prompts.append(pt)
            tot_in += pt; tot_cached += ca; tot_noncached += nc; tot_out += ct

            settled = _num(row['cost_usd'])
            if settled is None:
                settled = _num(row['usage_cost_usd'])
            if settled is None and rates and pt_known and ct_known:
                settled = _num(estimate_cost({'input_tokens': pt, 'cached_input_tokens': ca, 'noncached_input_tokens': nc, 'output_tokens': ct, 'reasoning_tokens': rt}, rates).get('cost_usd'))
            if settled is None and use_deepseek_fallback and pt_known and ct_known:
                # Reference peak rate for Pi/DeepSeek display estimation when unpriced.
                settled = (nc / 1e6) * 0.30 + (ca / 1e6) * 0.006 + (ct / 1e6) * 1.20
            if settled is not None:
                known_cost += settled
            else:
                unpriced_calls += 1

            row_dt = _parse_iso_dt(row['received_at'])
            if t0_dt is not None and row_dt is not None:
                elapsed_s = round(max(0.0, (row_dt - t0_dt).total_seconds()), 1)
            else:
                ems = row['monotonic_elapsed_ms']
                elapsed_s = round(max(0.0, ((ems - t0_ms) / 1000.0)), 1) if ems is not None else 0.0
            lat_ms = lat_by_res.get(row['reservation_id'])
            if pt > 0:
                saw_raw.append({
                    'event_seq': row['event_seq'], 'elapsed_s': elapsed_s, 'actor_id': actor,
                    'prompt_tokens': pt, 'cached_tokens': ca, 'output_tokens': ct, 'reasoning_tokens': rt,
                    'latency_ms': round(lat_ms, 1) if lat_ms is not None else None,
                })
                if row['purpose'] != 'context_compaction':
                    actor_prompt_seqs.setdefault(actor, []).append(row['event_seq'])
                    actor_prompt_pts.setdefault(actor, []).append(pt)

            ab = by_actor.setdefault(actor, {
                'actor_id': actor, 'role': row['role'] or ('observer' if actor == 'observer' else 'player'),
                'calls': 0, 'input_tokens': 0, 'cached_tokens': 0, 'output_tokens': 0, 'reasoning_tokens': 0,
                'cost_usd': 0.0, 'compactions': 0, 'null_compactions': 0,
            })
            ab['calls'] += 1
            ab['input_tokens'] += pt
            ab['cached_tokens'] += ca
            ab['output_tokens'] += ct
            ab['reasoning_tokens'] += rt
            if settled is not None:
                ab['cost_usd'] += settled

        # Downsample sawtooth <= 600 points evenly while preserving per-actor peaks & drops
        if len(saw_raw) <= 600:
            sawtooth = saw_raw
        else:
            step = len(saw_raw) / 600.0
            sawtooth = [saw_raw[min(len(saw_raw) - 1, int(i * step))] for i in range(600)]

        # Compaction nodes with before/after prompt_tokens & artifact info
        compactions = []
        null_compactions = 0
        ref_cache: dict[str, tuple[int | None, int | None, bool]] = {}
        for row in comp_rows:
            actor = row['actor_id'] or 'unknown'
            if row['payload_type'] != 'object':
                continue
            ref = {}
            ref_path = row['ref_path']
            dig = row['ref_sha256'] or row['ref_hash']
            if isinstance(ref_path, str):
                ref['path'] = ref_path
            if isinstance(dig, str):
                ref['sha256'] = dig
            before_pt = None
            summary_chars = None
            is_null = False
            if not isinstance(ref_path, str):
                if isinstance(dig, str) and re.fullmatch('[a-f0-9]{64}', dig):
                    ref_path = 'artifacts/' + dig
            if isinstance(ref_path, str):
                cached_ref = ref_cache.get(ref_path)
                if cached_ref is None:
                    cached_ref = (None, None, False)
                    try:
                        raw_c = _small_file(root, ref_path, 512 * 1024)
                        cdoc = _json(raw_c.decode('utf-8', errors='replace'), {})
                        if not isinstance(cdoc, dict):
                            cached_ref = (None, None, True)
                        elif 'result' in cdoc and cdoc.get('result') is None and 'tokensBefore' not in cdoc and 'summary' not in cdoc:
                            cached_ref = (None, None, True)
                        else:
                            cres = cdoc.get('result') if isinstance(cdoc.get('result'), dict) else cdoc
                            tb = cres.get('tokensBefore')
                            raw_sum = cres.get('summary')
                            sc = len(raw_sum) if isinstance(raw_sum, str) else (len(str(raw_sum)) if raw_sum is not None else 0)
                            cached_ref = (tb, sc, False)
                    except (ValueError, OSError):
                        pass
                    ref_cache[ref_path] = cached_ref
                before_pt, summary_chars, is_null = cached_ref
            if is_null:
                null_compactions += 1
                if actor in by_actor:
                    by_actor[actor]['null_compactions'] += 1
                continue
            # Find adjacent prompt_tokens for actor in O(log M)
            after_pt = None
            seqs = actor_prompt_seqs.get(actor)
            pts = actor_prompt_pts.get(actor)
            if seqs:
                if before_pt is None:
                    idx = bisect_left(seqs, row['event_seq'])
                    if idx > 0:
                        before_pt = pts[idx - 1]
                idx_after = bisect_right(seqs, row['event_seq'])
                if idx_after < len(pts):
                    after_pt = pts[idx_after]
            comp_dt = _parse_iso_dt(row['received_at'])
            if t0_dt is not None and comp_dt is not None:
                elapsed_s = round(max(0.0, (comp_dt - t0_dt).total_seconds()), 1)
            else:
                ems = row['monotonic_elapsed_ms']
                elapsed_s = round(max(0.0, ((ems - t0_ms) / 1000.0)), 1) if ems is not None else 0.0
            compactions.append({
                'event_seq': row['event_seq'], 'actor_id': actor, 'elapsed_s': elapsed_s,
                'received_at': row['received_at'], 'reason': row['reason'],
                'before_prompt_tokens': before_pt, 'after_prompt_tokens': after_pt,
                'summary_chars': summary_chars, 'result_ref': ref,
            })
            if actor in by_actor:
                by_actor[actor]['compactions'] += 1

        # Histogram buckets for player reasoning_tokens
        buckets = [('1-100', 0, 100), ('101-300', 101, 300), ('301-700', 301, 700), ('701-1.5k', 701, 1500), ('>1.5k', 1501, 10**9)]
        hist = []
        for label, lo, hi in buckets:
            hist.append({'label': label, 'count': sum(1 for v in player_reason if lo <= v <= hi)})

        pr_sorted = sorted(player_reason)
        pp_sorted = sorted(player_prompts)
        lat_sorted = sorted(all_lats)
        max_elapsed_s = saw_raw[-1]['elapsed_s'] if saw_raw else 0.0
        wall_h = (active_wall or max_elapsed_s) / 3600.0 if (active_wall or max_elapsed_s) > 0 else None
        burn_rate = round(known_cost / wall_h, 4) if wall_h and wall_h > 0.01 else None

        # Bounded workspace storage counts (memory & .js scripts)
        actors = _memory_actors(root)
        mem_idx = memory_index(root)
        js_counts = {}
        for actor in actors:
            ws_dir = root / 'workspaces' / actor
            if ws_dir.is_dir() and not ws_dir.is_symlink():
                js_counts[actor] = sum(1 for f in ws_dir.iterdir() if f.suffix == '.js' and not f.is_symlink())

        actor_rows = []
        for aid in sorted(by_actor):
            ab = by_actor[aid]
            st_a = actor_resets.get(aid, {})
            ab['cache_hit_rate'] = round(ab['cached_tokens'] / ab['input_tokens'], 4) if ab['input_tokens'] else None
            ab['reasoning_share'] = round(ab['reasoning_tokens'] / ab['output_tokens'], 4) if ab['output_tokens'] else None
            ab['cost_usd'] = round(ab['cost_usd'], 4)
            ab['exec_ok'] = st_a.get('execution_succeeded', 0)
            ab['exec_fail'] = st_a.get('execution_failed', 0)
            ab['exec_timeout'] = st_a.get('execution_timed_out', 0)
            ab['runtime_reset'] = st_a.get('runtime_reset', 0)
            ab['runtime_soft_reset'] = st_a.get('runtime_soft_reset', 0)
            ab['js_files'] = js_counts.get(aid, 0)
            actor_rows.append(ab)

        return {
            'sawtooth': sawtooth,
            'compactions': compactions,
            'prompt_stats': {
                'p50': _percentile(pp_sorted, 0.5),
                'mean': round(sum(pp_sorted) / len(pp_sorted)) if pp_sorted else None,
                'p90': _percentile(pp_sorted, 0.9),
                'max': pp_sorted[-1] if pp_sorted else None,
            },
            'reasoning_stats': {
                'total_calls': len(mu_rows),
                'nonzero_calls': think_nz,
                'nonzero_rate': round(think_nz / len(mu_rows), 4) if mu_rows else None,
                'p50': _percentile(pr_sorted, 0.5),
                'mean': round(sum(pr_sorted) / len(pr_sorted), 1) if pr_sorted else None,
                'p90': _percentile(pr_sorted, 0.9),
                'max': pr_sorted[-1] if pr_sorted else None,
                'histogram': hist,
            },
            'latency_stats': {
                'count': len(lat_sorted),
                'p50_ms': round(_percentile(lat_sorted, 0.5), 1) if lat_sorted else None,
                'mean_ms': round(sum(lat_sorted) / len(lat_sorted), 1) if lat_sorted else None,
                'p90_ms': round(_percentile(lat_sorted, 0.9), 1) if lat_sorted else None,
                'max_ms': round(lat_sorted[-1], 1) if lat_sorted else None,
            },
            'cache_stats': {
                'total_input_tokens': tot_in,
                'total_cached_tokens': tot_cached,
                'total_output_tokens': tot_out,
                'hit_rate': round(tot_cached / tot_in, 4) if tot_in else None,
            },
            'sentinels': {
                'unknown_usage_calls': unk_calls,
                'loop_1tok_calls': loop_1tok,
                'model_error_calls': err_counts.get('model_error', 0),
                'runtime_error_calls': err_counts.get('runtime_error', 0),
                'null_compaction_events': null_compactions,
                'unpriced_calls': unpriced_calls,
            },
            'known_cost_usd': round(known_cost, 4),
            'burn_rate_usd_per_hour': burn_rate,
            'active_wall_seconds': active_wall or max_elapsed_s,
            'baselines': {
                'runner_runtime': runner_runtime,
                'paper_ref': '§6' if is_pi_baseline else None,
                'avg_prompt_tokens': 56000 if is_pi_baseline else None,
                'cache_hit_rate': 0.91 if is_pi_baseline else None,
                'reasoning_mean': 167 if is_pi_baseline else None,
                'compaction_trigger_tokens': trigger_tokens,
            },
            'by_actor': actor_rows,
            'storage_workspace': {
                'memory_files': mem_idx['sentinels']['total_files'],
                'memory_bytes': mem_idx['sentinels']['total_bytes'],
                'symlinks_ok': mem_idx['sentinels']['symlinks_ok'],
                'symlinks_total': mem_idx['sentinels']['symlinks_total'],
                'player_js_counts': js_counts,
            },
            'scope': scope,
        }

    return _cached(run_dir, cache_key, compute)


def _extract_team_landmarks(run_dir: Path) -> list[dict]:
    """Extract notable overworld landmarks (village/beds/lava/camp) from memory/team/*.md."""
    base = Path(run_dir).resolve() / 'memory' / 'team'
    if not base.is_dir() or base.is_symlink():
        return []
    landmarks, seen = [], set()
    tag_rules = [
        ('village', '村庄', ('village', 'bed', 'hay', 'bell')),
        ('lava', '岩浆', ('lava', 'obsidian', 'portal')),
        ('diamond', '钻石/矿点', ('diamond', 'iron', 'shaft')),
        ('camp', '营地/掩体', ('camp', 'bunker', 'table', 'furnace', 'chest', 'spawn')),
    ]
    for fp in sorted(base.glob('*.md'))[:12]:
        try:
            raw, _, _, _ = _read_bounded_regular(fp, root=base, max_bytes=65536)
        except (ValueError, OSError):
            continue
        text = raw.decode('utf-8', errors='replace')
        for line in text.splitlines():
            low = line.lower()
            kind, label_prefix = 'poi', '地标'
            for k, lbl, kws in tag_rules:
                if any(w in low for w in kws):
                    kind, label_prefix = k, lbl
                    break
            if kind == 'poi':
                continue
            for c in _extract_coords(line, limit=3):
                # Cluster nearby coords within 8 blocks
                bucket = (kind, int(round(c['x'] / 8.0)), int(round(c['z'] / 8.0)))
                if bucket in seen:
                    continue
                seen.add(bucket)
                landmarks.append({
                    'kind': kind,
                    'label': f"{label_prefix} ({int(round(c['x']))},{int(round(c['z']))})",
                    'x': c['x'], 'y': c['y'], 'z': c['z'],
                    'source_file': fp.name,
                    'snippet': line.strip()[:96],
                })
                if len(landmarks) >= 16:
                    return landmarks
    return landmarks


def live_hud(run_dir):
    """Per-player live HUD & full slot-by-slot inventory from latest execution_finished receipts."""
    def compute():
        root = Path(run_dir).resolve()
        manifest = {}
        try:
            manifest = _json(_small_file(root, 'manifest.json', 4 * 1024 * 1024).decode('utf-8'), {})
        except (ValueError, OSError):
            pass
        _runner_runtime, _model_name, trigger_tokens = _compaction_trigger_from_manifest(manifest)
        actors = [a for a in _memory_actors(root) if a != 'observer']
        if not actors:
            actors = ['player1', 'player2', 'player3', 'player4']
        players = {}
        with _connection(root) as connection:
            deaths_map = dict(connection.execute("SELECT actor_id, COUNT(*) FROM events WHERE kind='bot_death' GROUP BY actor_id"))
            for actor in actors:
                row = connection.execute(
                    "SELECT event_seq, received_at, payload_json FROM events WHERE kind='execution_finished' AND actor_id=? ORDER BY event_seq DESC LIMIT 1",
                    (actor,),
                ).fetchone()
                # Latest prompt_tokens
                mu = connection.execute(
                    "SELECT payload_json FROM events WHERE kind='model_usage' AND actor_id=? ORDER BY event_seq DESC LIMIT 1",
                    (actor,),
                ).fetchone()
                ctx_tokens = None
                if mu:
                    mp = _json(mu['payload_json'], {})
                    if not isinstance(mp, dict): mp = {}
                    nu = mp.get('normalized_usage') or mp.get('usage') or {}
                    ctx_tokens = nu.get('input_tokens') or nu.get('prompt_tokens')
                # Latest chat by actor
                ch = connection.execute(
                    "SELECT payload_json FROM events WHERE kind='bot_chat' ORDER BY event_seq DESC LIMIT 40"
                ).fetchall()
                latest_chat = None
                for crow in ch:
                    cp = _json(crow['payload_json'], {})
                    if not isinstance(cp, dict): continue
                    pl = cp.get('payload')
                    if isinstance(pl, list) and len(pl) >= 2 and str(pl[0]) == actor:
                        latest_chat = str(pl[1])[:120]
                        break
                # Running program summary if any
                running_script = None
                if _has_table(connection, 'submissions'):
                    srow = connection.execute(
                        "SELECT " + _RECORD_PROJECTION + " AS value_json FROM submissions WHERE agent_id=? ORDER BY rowid DESC LIMIT 1",
                        (actor,),
                    ).fetchone()
                    if srow:
                        srec = _json(srow['value_json'], {})
                        if not isinstance(srec, dict): srec = {}
                        running_script = _source_summary(root, srec.get('source_ref') or ({'sha256': srec.get('source_hash')} if srec.get('source_hash') else None))

                if not row:
                    players[actor] = {
                        'actor_id': actor, 'available': False, 'deaths': deaths_map.get(actor, 0),
                        'ctx_tokens': ctx_tokens, 'compaction_trigger_tokens': trigger_tokens,
                        'latest_chat': latest_chat, 'running_script': running_script,
                    }
                    continue
                p = _json(row['payload_json'], {})
                if not isinstance(p, dict): p = {}
                bf = p.get('before') if isinstance(p.get('before'), dict) else {}
                af = p.get('after') if isinstance(p.get('after'), dict) else {}
                inv = af.get('inventory') if isinstance(af.get('inventory'), list) else []
                b_inv = bf.get('inventory') if isinstance(bf.get('inventory'), list) else []
                b_cnt, a_cnt = Counter(), Counter()
                for it in b_inv:
                    if isinstance(it, dict) and it.get('name'):
                        b_cnt[it['name']] += int(it.get('count') or 0)
                for it in inv:
                    if isinstance(it, dict) and it.get('name'):
                        a_cnt[it['name']] += int(it.get('count') or 0)
                deltas = [{'name': k, 'delta': a_cnt[k] - b_cnt[k]} for k in sorted(set(b_cnt) | set(a_cnt)) if a_cnt[k] != b_cnt[k]]
                b_slots = {it.get('slot'): (it.get('name'), it.get('count')) for it in b_inv if isinstance(it, dict)}
                changed_slots = [it.get('slot') for it in inv if isinstance(it, dict) and b_slots.get(it.get('slot')) != (it.get('name'), it.get('count'))]
                pos = af.get('position') if isinstance(af.get('position'), dict) else None
                players[actor] = {
                    'actor_id': actor,
                    'available': True,
                    'event_seq': row['event_seq'],
                    'updated_at': row['received_at'],
                    'health': round(float(af['health']), 1) if isinstance(af.get('health'), (int, float)) else None,
                    'food': int(af['food']) if isinstance(af.get('food'), (int, float)) else None,
                    'dimension': af.get('dimension') or 'overworld',
                    'position': {'x': round(float(pos['x']), 1), 'y': round(float(pos['y']), 1), 'z': round(float(pos['z']), 1)} if pos and all(isinstance(pos.get(k), (int, float)) for k in ('x', 'y', 'z')) else None,
                    'inventory': inv,
                    'deltas': deltas[:6],
                    'changed_slots': changed_slots,
                    'held_slot': 36,
                    'deaths': deaths_map.get(actor, 0),
                    'ctx_tokens': ctx_tokens,
                    'compaction_trigger_tokens': trigger_tokens,
                    'latest_chat': latest_chat,
                    'running_script': running_script,
                }
            scope = _scope(connection, selection='live_hud_execution_snapshots')
        return {
            'players': players,
            'landmarks': _extract_team_landmarks(root),
            'scope': scope,
        }

    return _cached(run_dir, 'live_hud', compute)
