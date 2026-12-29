#!/usr/bin/env python3
"""Export a single-file, 100% offline HTML archive of an experiment dashboard.

Works directly via ``file://`` in modern browsers with zero backend server,
zero CORS errors, and zero external network dependencies.

Usage:
    PYTHONPATH=src python scripts/tools/export_offline_dashboard.py \
        /path/to/mc-paper-codex-s19/run \
        --output /path/to/mc-paper-codex-s19-dashboard.html
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter
from datetime import datetime, timezone
import gzip
import hashlib
import html
import json
import mimetypes
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any

# Allow running directly as a script if PYTHONPATH is already set or repo root is adjacent.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from minecraft_harness import dashboard_data as dd
from minecraft_harness.cli import run_status
from minecraft_harness.dashboard import player_positions, world_image
from minecraft_harness.dashboard_catalog import RunCatalog
from minecraft_harness.figures import figures_for_dashboard

_STATIC_DIR = _SRC_DIR / "minecraft_harness" / "static"
_HASH_RE = re.compile(r"\b([a-f0-9]{64})\b")
_HIGH_VOLUME_EVENT_KINDS = frozenset({
    "program_log",
    "model_admitted",
    "model_request",
    "model_response",
    "model_usage",
    "execution_accepted",
    "resource_sample",
    "tool_intent",
    "tool_result",
    "execution_running",
    "execution_succeeded",
    "execution_finished",
    "execution_submitted",
})
_MAX_ARTIFACT_BYTES = 262_144  # 256 KiB per artifact


def _safe_inline_js(code: str) -> str:
    return re.sub(r"</(script)", r"<\/\1", code, flags=re.IGNORECASE)


def _safe_inline_css(code: str) -> str:
    return re.sub(r"</(style)", r"<\/\1", code, flags=re.IGNORECASE)


def _mime_for_asset(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".woff2":
        return "font/woff2"
    if suffix == ".png":
        return "image/png"
    if suffix == ".svg":
        return "image/svg+xml"
    if suffix == ".jpg" or suffix == ".jpeg":
        return "image/jpeg"
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def build_assets_map(static_dir: Path = _STATIC_DIR) -> dict[str, str]:
    """Return mapping of '/ui-assets/...' and '/figure-assets/...' -> data URI."""
    assets: dict[str, str] = {}
    for folder in ("ui-assets", "figure-assets"):
        base = static_dir / folder
        if not base.is_dir():
            continue
        for item in sorted(base.rglob("*")):
            if not item.is_file() or item.is_symlink():
                continue
            if item.suffix.lower() not in {".png", ".woff2", ".svg", ".jpg", ".jpeg"}:
                continue
            rel = item.relative_to(static_dir).as_posix()
            raw = item.read_bytes()
            b64 = base64.b64encode(raw).decode("ascii")
            assets[f"/{rel}"] = f"data:{_mime_for_asset(item)};base64,{b64}"
    return assets


def inline_css_assets(css_text: str, assets_map: dict[str, str]) -> str:
    """Replace all url('/ui-assets/...') and url('/figure-assets/...') with data URIs."""
    pattern = re.compile(r"""url\(\s*(['"]?)(/(?:ui-assets|figure-assets)/[^'")]+)\1\s*\)""")

    def repl(match: re.Match[str]) -> str:
        path = match.group(2).split("?", 1)[0]
        uri = assets_map.get(path)
        if not uri:
            raise ValueError(f"Missing static asset referenced in CSS: {path}")
        return f"url('{uri}')"

    return pattern.sub(repl, css_text)


def inline_html_assets(html_text: str, assets_map: dict[str, str]) -> str:
    """Replace src/href references to /ui-assets/ and /figure-assets/ in HTML."""
    pattern = re.compile(r"""(src|href)=(['"])(/(?:ui-assets|figure-assets)/[^'"]+)\2""")

    def repl(match: re.Match[str]) -> str:
        attr, quote, path = match.group(1), match.group(2), match.group(3).split("?", 1)[0]
        uri = assets_map.get(path)
        if not uri:
            raise ValueError(f"Missing static asset referenced in HTML: {path}")
        return f"{attr}={quote}{uri}{quote}"

    return pattern.sub(repl, html_text)


def _replace_exact(text: str, old: str, new: str, *, expected_count: int = 1, label: str = "") -> str:
    actual = text.count(old)
    if actual != expected_count:
        raise ValueError(
            f"Dashboard JS patch anchor mismatch ({label or old[:48]!r}): "
            f"expected {expected_count}, found {actual}"
        )
    return text.replace(old, new)


def transform_dashboard_js(js_text: str) -> str:
    """Adapt dashboard.js in-memory for 100% offline file:// execution."""
    text = js_text

    # 1. Defer boot until offline-shim finishes decompressing the gzipped bundle.
    text = _replace_exact(
        text,
        "(() => {\n  'use strict';",
        "window.__START_DASHBOARD__ = function() {\n  'use strict';",
        expected_count=1,
        label="iife_open",
    )
    text = _replace_exact(
        text,
        "  start();\n})();",
        "  start();\n};\nif (!window.__OFFLINE_DEFER_BOOT__) window.__START_DASHBOARD__();",
        expected_count=1,
        label="iife_close",
    )

    # 2. Avoid location.origin === 'null' on file:// inside api().
    text = _replace_exact(
        text,
        "const url = new URL(path, location.origin);",
        "const url = new URL(path, window.__OFFLINE_MODE__ ? 'http://offline.local' : location.origin);",
        expected_count=1,
        label="api_url_origin",
    )

    # 3. Protect history.replaceState on file://.
    text = _replace_exact(
        text,
        "const url = new URL(location.href); url.searchParams.set('run', value); history.replaceState(null, '', url);",
        "if (!window.__OFFLINE_MODE__) { try { const url = new URL(location.href); url.searchParams.set('run', value); history.replaceState(null, '', url); } catch {} }",
        expected_count=1,
        label="history_replace_state",
    )

    # 4. Default polling to false in offline mode.
    text = _replace_exact(
        text,
        "generation: 0, poll: true, coreBusy: null, resourcesBusy: null,",
        "generation: 0, poll: !window.__OFFLINE_MODE__, coreBusy: null, resourcesBusy: null,",
        expected_count=1,
        label="poll_default",
    )

    # 5. Disable 5-second background refresh loop in offline mode.
    text = _replace_exact(
        text,
        "setInterval(() => { if (state.poll && !document.hidden) refresh(); }, 5000);",
        "if (!window.__OFFLINE_MODE__) setInterval(() => { if (state.poll && !document.hidden) refresh(); }, 5000);",
        expected_count=1,
        label="refresh_interval",
    )

    # 6. Rewrite offline chrome status, report blob downloads, and hide live controls.
    text = _replace_exact(
        text,
        """    $('last-updated').textContent = '同步于 ' + time(Date.now());
    if (state.poll) setConnection('online', '实时同步'); else setConnection('paused', '刷新已暂停');
    const high = overview.scope?.ledger_through_event_seq;
    const diagnostic = info.diagnostic_only ? '诊断数据不代表真实游戏能力。' : '';
    $('scope-text').textContent = diagnostic + '总览基于全账本聚合' + (high != null ? '（截至事件 #' + high + '）' : '') + '；列表有界分页。未知值不按零计算。' + (state.catalogNotice ? state.catalogNotice + '。' : '');
    for (const [id, format] of [['report-download-json', 'json'], ['report-download-md', 'md']]) {
      const url = new URL('/download/report.' + format, location.origin);
      if (state.run) url.searchParams.set('run', state.run);
      $(id).href = url;
    }""",
        """    if (window.__OFFLINE_MODE__) {
      $('last-updated').textContent = '离线归档 · ' + (window.__OFFLINE_EXPORTED_AT__ || '');
      setConnection('online', '离线完整归档');
      for (const id of ['poll-toggle', 'refresh', 'control-open', 'hud-control']) {
        const el = $(id);
        if (el) el.hidden = true;
      }
      if ($('mem-sync-status')) $('mem-sync-status').textContent = '离线只读快照';
    } else {
      $('last-updated').textContent = '同步于 ' + time(Date.now());
      if (state.poll) setConnection('online', '实时同步'); else setConnection('paused', '刷新已暂停');
    }
    const high = overview.scope?.ledger_through_event_seq;
    const diagnostic = info.diagnostic_only ? '诊断数据不代表真实游戏能力。' : '';
    $('scope-text').textContent = (window.__OFFLINE_MODE__ ? '离线完整归档（双击即可查看，无需后端）· ' : '') + diagnostic + '总览基于全账本聚合' + (high != null ? '（截至事件 #' + high + '）' : '') + '；' + (window.__OFFLINE_MODE__ ? '聊天/程序/记忆/Observer 已全量打包。' : '列表有界分页。') + '未知值不按零计算。' + (state.catalogNotice ? state.catalogNotice + '。' : '');
    for (const [id, format] of [['report-download-json', 'json'], ['report-download-md', 'md']]) {
      if (window.__OFFLINE_MODE__ && window.__OFFLINE_DOWNLOAD_URLS__) {
        const blobUrl = window.__OFFLINE_DOWNLOAD_URLS__['report.' + format];
        if (blobUrl) { $(id).href = blobUrl; $(id).setAttribute('download', 'report.' + format); $(id).hidden = false; }
        else { $(id).hidden = true; }
      } else {
        const url = new URL('/download/report.' + format, location.origin);
        if (state.run) url.searchParams.set('run', state.run);
        $(id).href = url;
      }
    }""",
        expected_count=1,
        label="render_chrome",
    )

    # 7. Keep mem-sync-status accurate in renderMemoryIndex().
    text = _replace_exact(
        text,
        "if ($('mem-sync-status')) $('mem-sync-status').textContent = '同步于 ' + time(state.memoryAt) + ' · 每 5 秒只读刷新';",
        "if ($('mem-sync-status')) $('mem-sync-status').textContent = window.__OFFLINE_MODE__ ? '离线只读快照 · 已完整打包' : ('同步于 ' + time(state.memoryAt) + ' · 每 5 秒只读刷新');",
        expected_count=1,
        label="mem_sync_status",
    )

    # 8. Rewrite dynamic /ui-assets/ and /figure-assets/ paths via window.__OFFLINE_ASSET__.
    text = _replace_exact(
        text,
        "img.src = '/figure-assets/avatar_' + idx + '.png';",
        "img.src = (window.__OFFLINE_ASSET__ || (p => p))('/figure-assets/avatar_' + idx + '.png');",
        expected_count=2,
        label="avatar_idx",
    )
    text = _replace_exact(
        text,
        "img.src = '/ui-assets/ender_eye.png';",
        "img.src = (window.__OFFLINE_ASSET__ || (p => p))('/ui-assets/ender_eye.png');",
        expected_count=1,
        label="ender_eye_icon",
    )
    text = _replace_exact(
        text,
        "img.src = '/figure-assets/avatar_' + playerIndex(agent) + '.png';",
        "img.src = (window.__OFFLINE_ASSET__ || (p => p))('/figure-assets/avatar_' + playerIndex(agent) + '.png');",
        expected_count=1,
        label="live_avatar_player",
    )
    text = _replace_exact(
        text,
        "image.src = '/figure-assets/' + file;",
        "image.src = (window.__OFFLINE_ASSET__ || (p => p))('/figure-assets/' + file);",
        expected_count=1,
        label="fig_item_asset",
    )
    text = _replace_exact(
        text,
        "image.src = '/figure-assets/avatar_' + idx + '.png';",
        "image.src = (window.__OFFLINE_ASSET__ || (p => p))('/figure-assets/avatar_' + idx + '.png');",
        expected_count=1,
        label="fig_avatar_asset",
    )
    text = _replace_exact(
        text,
        "pageIcon.style.backgroundImage = 'url(/ui-assets/' + (PAGE_ICONS[view] || 'map.png') + ')';",
        "pageIcon.style.backgroundImage = 'url(' + (window.__OFFLINE_ASSET__ || (p => p))('/ui-assets/' + (PAGE_ICONS[view] || 'map.png')) + ')';",
        expected_count=1,
        label="page_icon_bg",
    )

    # 9. Rewrite mountWorld3D imageUrl() to resolve pre-rendered data URIs.
    text = _replace_exact(
        text,
        """    function imageUrl() {
      const parts = ['dimension=' + encodeURIComponent(view.dimension)];
      if (view.full_world) parts.push('full_world=1');
      else {
        if (view.cx != null && view.cz != null) parts.push('cx=' + view.cx, 'cz=' + view.cz);
        if (view.w != null || view.d != null) parts.push('w=' + (view.w || 160), 'd=' + (view.d || 160));
      }
      if (view.focus) parts.push('focus=' + encodeURIComponent(view.focus));
      return withQuery(world.url, parts.join('&'));
    }""",
        """    function imageUrl() {
      if (window.__OFFLINE_MODE__ && typeof window.__OFFLINE_WORLD_IMAGE__ === 'function') {
        return window.__OFFLINE_WORLD_IMAGE__(viewParams());
      }
      const parts = ['dimension=' + encodeURIComponent(view.dimension)];
      if (view.full_world) parts.push('full_world=1');
      else {
        if (view.cx != null && view.cz != null) parts.push('cx=' + view.cx, 'cz=' + view.cz);
        if (view.w != null || view.d != null) parts.push('w=' + (view.w || 160), 'd=' + (view.d || 160));
      }
      if (view.focus) parts.push('focus=' + encodeURIComponent(view.focus));
      return withQuery(world.url, parts.join('&'));
    }""",
        expected_count=1,
        label="world_image_url",
    )

    # 10. Lift client-side 1,000-row cap to 10,000 so full 8h chat/programs fit cleanly.
    text = _replace_exact(
        text,
        "if (page.items.length > 1000) { page.items.length = 1000; toast('浏览器保留最近 1,000 条记录；请缩小筛选范围查看更早数据。'); }",
        "if (page.items.length > 10000) { page.items.length = 10000; toast('浏览器保留最近 10,000 条记录；请缩小筛选范围查看更早数据。'); }",
        expected_count=1,
        label="page_cap_1000",
    )
    text = _replace_exact(
        text,
        "button.disabled = !page.hasMore || page.items.length >= 1000;",
        "button.disabled = !page.hasMore || page.items.length >= 10000;",
        expected_count=1,
        label="button_cap_1000",
    )
    text = _replace_exact(
        text,
        "page.items = [...merged.values()].sort((a, b) => (b.event_seq ?? 0) - (a.event_seq ?? 0)).slice(0, 1000);",
        "page.items = [...merged.values()].sort((a, b) => (b.event_seq ?? 0) - (a.event_seq ?? 0)).slice(0, 10000);",
        expected_count=1,
        label="pending_cap_1000",
    )
    text = _replace_exact(
        text,
        "if (page.items.length >= 1000) parts.push('浏览器显示上限 1,000 条');",
        "if (page.items.length >= 10000) parts.push('浏览器显示上限 10,000 条');",
        expected_count=1,
        label="scope_cap_1000",
    )

    # 11. Remove 240-message tail slice in figure chat replay so all server chats replay.
    text = _replace_exact(
        text,
        "for (const item of all.slice().sort((a, b) => (a.t || 0) - (b.t || 0)).slice(-240)) {",
        "for (const item of all.slice().sort((a, b) => (a.t || 0) - (b.t || 0))) {",
        expected_count=1,
        label="fig_chat_full",
    )

    # 12. Lift 512 KB report guard so full s19 report.json (~852 KB) renders in #evidence.
    text = _replace_exact(
        text,
        "if (text.length > 512000) { state.reportState = 'too_large'; renderEvaluation(); return; }",
        "if (text.length > 16000000) { state.reportState = 'too_large'; renderEvaluation(); return; }",
        expected_count=1,
        label="report_size_guard",
    )

    # 13. Add a one-click "加载全部剩余消息" button in #chat when in offline mode.
    text = _replace_exact(
        text,
        "    if (!feed.children.length) empty(feed, '暂无匹配消息', '调整发言者、搜索词或标签筛选条件即可恢复查看。');",
        """    if (!feed.children.length) empty(feed, '暂无匹配消息', '调整发言者、搜索词或标签筛选条件即可恢复查看。');
    const chatMoreBtn = $('chat-more');
    if (chatMoreBtn && chatMoreBtn.parentElement && window.__OFFLINE_MODE__) {
      let allBtn = $('chat-load-all');
      if (!allBtn) {
        allBtn = node('button', '', 'button button-primary');
        allBtn.id = 'chat-load-all';
        allBtn.type = 'button';
        allBtn.style.marginLeft = '8px';
        allBtn.addEventListener('click', async () => {
          const p = state.pages.chat;
          if (p.busy) return;
          p.busy = true; allBtn.disabled = true; chatMoreBtn.disabled = true;
          try {
            const result = await api('/api/chat', {...p.filters, limit: 10000});
            const incoming = arr(result.items);
            const merged = new Map();
            for (const it of incoming) merged.set(itemKey('chat', it), it);
            p.items = [...merged.values()].sort((a, b) => ((b.event_seq ?? 0) - (a.event_seq ?? 0)) || ((b.item_index ?? 0) - (a.item_index ?? 0)));
            p.cursor = null; p.hasMore = false; p.loaded = true;
            if (result.summary) p.summary = obj(result.summary);
            p.scope = obj(result.scope); p.completeness = obj(result.completeness);
            renderChat();
            toast('已加载全部 ' + number(p.items.length) + ' 条消息');
          } catch (err) { reportError(err); }
          finally { p.busy = false; }
        });
        chatMoreBtn.parentElement.append(allBtn);
      }
      allBtn.hidden = !page.hasMore;
      allBtn.disabled = page.busy || !page.hasMore;
      allBtn.textContent = '加载全部 (' + number(uniqueCnt) + ' 条)';
    }""",
        expected_count=1,
        label="chat_load_all_btn",
    )

    # 14. Friendly offline archive panel for #live (no active WebGL viewers).
    text = _replace_exact(
        text,
        """      if (note) note.textContent = '当前 run 未开启实时视角端口（推荐使用服务端只读 3D 世界地形图）。';
      const jumpCard = node('div', null, 'live-card');
      jumpCard.style.padding = '18px';
      const jumpBtn = node('button', '前往 3D 世界地图（服务端只读渲染） →', 'button button-primary');
      jumpBtn.type = 'button';
      jumpBtn.addEventListener('click', () => { fig.tab = 'world'; location.hash = 'figures'; });
      jumpCard.append(jumpBtn);
      grid.append(jumpCard);
      return;""",
        """      if (note) note.textContent = window.__OFFLINE_MODE__
        ? '这是离线归档网页：实时 WebGL 第一人称画面仅在实验运行中可用，已为您打包全部 3D 存档世界地图与完整协作聊天。'
        : '当前 run 未开启实时视角端口（推荐使用服务端只读 3D 世界地形图）。';
      const jumpCard = node('div', null, 'live-card');
      jumpCard.style.padding = '20px';
      jumpCard.style.display = 'flex';
      jumpCard.style.flexWrap = 'wrap';
      jumpCard.style.gap = '10px';
      const jumpBtn = node('button', '前往 3D 存档世界地图 →', 'button button-primary');
      jumpBtn.type = 'button';
      jumpBtn.addEventListener('click', () => { fig.tab = 'world'; location.hash = 'figures'; });
      jumpCard.append(jumpBtn);
      if (window.__OFFLINE_MODE__) {
        const chatCnt = number(num(window.__OFFLINE_CHAT_COUNT__) ?? 0);
        const chatBtn = node('button', '查看完整协作聊天 (' + chatCnt + ' 条) →', 'button button-secondary');
        chatBtn.type = 'button';
        chatBtn.addEventListener('click', () => { location.hash = 'chat'; });
        jumpCard.append(chatBtn);
      }
      grid.append(jumpCard);
      return;""",
        expected_count=1,
        label="live_offline_card",
    )

    return text


def extract_complete_chats(run_dir: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract ALL deduplicated chat messages with NO 1001-row or 32-segment cap."""
    db_path = run_dir.resolve() / "events.sqlite3"
    conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = list(conn.execute(
            "SELECT event_seq,kind,actor_id,source,received_at,world_epoch,runtime_epoch,"
            "execution_id,model_call_id,monotonic_elapsed_ms,"
            "length(payload_json) AS payload_length,substr(payload_json,1,16000) AS payload_json "
            "FROM events "
            "WHERE kind IN ('server_log_segment','server_chat','game_chat','chat','chat_received','bot_chat') "
            "ORDER BY event_seq DESC"
        ))
        high_seq = conn.execute("SELECT COALESCE(MAX(event_seq),0) FROM events").fetchone()[0]
    finally:
        conn.close()

    server: list[dict[str, Any]] = []
    clients: list[dict[str, Any]] = []
    gaps: Counter[str] = Counter()
    segments_read = 0

    for row in rows:
        event = dd._event(row)
        payload = dd._inner(event)
        if event["kind"] == "server_log_segment" and event["source"] == "server":
            digest = payload.get("artifact_sha256")
            if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                gaps["invalid_segment_reference"] += 1
                continue
            try:
                raw = dd._small_file(run_dir, f"artifacts/{digest}", 16 * 1024 * 1024, verify_hash=digest)
                document = dd._json(raw, {})
                if not isinstance(document, dict):
                    document = {}
                if not document.get("complete"):
                    gaps["incomplete_log_segment"] += 1
                segments_read += 1
                for index, message in enumerate(document.get("events", [])):
                    if not isinstance(message, dict) or message.get("kind") != "chat":
                        continue
                    server.append({
                        **message,
                        "event_seq": event["event_seq"],
                        "item_index": index,
                        "source_location": message.get("source"),
                        "verification": "server_normalized",
                        "evidence_ref": {"event_seq": event["event_seq"], "artifact_sha256": digest},
                        "duplicate_deliveries": 0,
                        "merged_deliveries": [],
                        "source": "server",
                        "world_epoch": event["world_epoch"],
                    })
            except (ValueError, OSError, TypeError):
                gaps["unreadable_log_segment"] += 1
            continue

        message = payload.get("message")
        author = payload.get("actor_id", payload.get("username", event["actor_id"]))
        outer = event["payload"]
        inner = outer.get("payload") if isinstance(outer, dict) else None
        if isinstance(inner, list) and len(inner) >= 2:
            author, message = inner[0], inner[1]
        if not isinstance(message, str):
            continue
        item = {
            "actor_id": author,
            "receiver_id": event["actor_id"],
            "message": message,
            "source": "server" if event["source"] == "server" else "client",
            "verification": "server_event" if event["source"] == "server" else "client_delivery",
            "event_seq": event["event_seq"],
            "item_index": 0,
            "received_at": event["received_at"],
            "source_time": payload.get("source_time"),
            "world_epoch": event["world_epoch"],
            "duplicate_deliveries": 0,
            "merged_deliveries": [],
        }
        (server if event["source"] == "server" else clients).append(item)

    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    items: list[dict[str, Any]] = []
    for item in sorted(server, key=lambda value: (value["event_seq"], value["item_index"]), reverse=True):
        location = item.get("source_location") or {"event_seq": item["event_seq"], "item_index": item["item_index"]}
        key = (
            item["world_epoch"],
            json.dumps(location, sort_keys=True),
            item.get("source_time"),
            item["actor_id"],
            item["message"],
        )
        if key in seen:
            seen[key]["duplicate_deliveries"] += 1
        else:
            seen[key] = item
            items.append(item)

    matches = {(item["world_epoch"], item["actor_id"], item["message"]): item for item in items}
    client_seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in clients:
        key = (item["world_epoch"], item["actor_id"], item["message"])
        rec = {
            "actor_id": item.get("receiver_id"),
            "event_seq": item["event_seq"],
            "self_echo": item.get("receiver_id") == item.get("actor_id"),
        }
        candidate = matches.get(key)
        if candidate and dd._near(candidate.get("source_time") or candidate.get("received_at"), item["received_at"], 3):
            candidate["duplicate_deliveries"] += 1
            if len(candidate["merged_deliveries"]) < 8:
                candidate["merged_deliveries"].append(rec)
            continue
        delivery_key = (*key, str(item["received_at"])[:19])
        if delivery_key in client_seen:
            client_seen[delivery_key]["duplicate_deliveries"] += 1
            if len(client_seen[delivery_key]["merged_deliveries"]) < 8:
                client_seen[delivery_key]["merged_deliveries"].append(rec)
        else:
            item["deduplication"] = "recipient_deliveries_same_second_heuristic"
            item.pop("receiver_id", None)
            client_seen[delivery_key] = item
            items.append(item)

    ordered = sorted(items, key=lambda it: (it["event_seq"], it["item_index"]), reverse=True)
    by_actor: Counter[str] = Counter()
    by_label: Counter[str] = Counter()
    total_dups = 0
    for item in ordered:
        lbls = dd._chat_labels(item)
        item["labels"] = lbls
        by_actor[item.get("actor_id") or "unknown"] += 1
        for lb in lbls:
            by_label[lb] += 1
        total_dups += int(item.get("duplicate_deliveries") or 0)

    meta = {
        "summary": {
            "unique_count": len(ordered),
            "by_actor": dict(by_actor),
            "duplicate_deliveries": total_dups,
            "by_label": dict(by_label),
        },
        "scope": {
            "ledger_through_event_seq": high_seq,
            "read_only": True,
            "selection": "full_session_chat_and_log_segments",
            "scanned_events": len(rows),
            "segments_read": segments_read,
        },
        "completeness": {
            "history_complete": not gaps,
            "gaps": dict(gaps),
            "deduplication_scope": "full_session_archive",
            "server_priority": True,
        },
    }
    return ordered, meta


def _collect_event_seqs(obj: Any, out: set[int]) -> None:
    stack = [obj]
    seen_ids = set()
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            oid = id(cur)
            if oid in seen_ids:
                continue
            seen_ids.add(oid)
            ev_seq = cur.get("event_seq")
            if isinstance(ev_seq, int) and not isinstance(ev_seq, bool) and ev_seq > 0:
                out.add(ev_seq)
            refs = cur.get("evidence_refs")
            if isinstance(refs, list):
                for r in refs:
                    if isinstance(r, int) and not isinstance(r, bool) and r > 0:
                        out.add(r)
                    elif isinstance(r, dict):
                        stack.append(r)
            for k, v in cur.items():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            for v in cur:
                if isinstance(v, (dict, list)):
                    stack.append(v)


def _collect_hashes(obj: Any, out: set[str]) -> None:
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if k in {"sha256", "hash", "artifact_sha256", "source_hash", "raw_sha256"} and isinstance(v, str) and re.fullmatch(r"[a-f0-9]{64}", v):
                    out.add(v)
                elif isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            for v in cur:
                if isinstance(v, (dict, list)):
                    stack.append(v)


def _paginate_all(fetch_fn, list_key: str = "items", *, max_pages: int = 2000) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    items: list[dict[str, Any]] = []
    cursor = None
    first_meta: dict[str, Any] = {}
    for page_idx in range(max_pages):
        res = fetch_fn(cursor)
        if page_idx == 0:
            first_meta = {k: v for k, v in res.items() if k not in (list_key, "events")}
        batch = res.get(list_key) or []
        items.extend(batch)
        nxt = res.get("next_cursor")
        if not res.get("has_more") or nxt is None or not batch or nxt == cursor:
            break
        cursor = nxt
    return items, first_meta


def _extract_world_views(
    run_dir: Path,
    players: list[dict[str, Any]],
    landmarks: list[dict[str, Any]],
    avail_dims: list[str],
) -> dict[str, dict[str, Any]]:
    views: dict[str, dict[str, Any]] = {}

    def add_view(key: str, *, dimension: str, center=None, width=None, depth=None, focus=None, full_world=False) -> bool:
        if key in views:
            return True
        try:
            raw, meta = world_image(
                run_dir,
                "mesh",
                dimension=dimension,
                center=center,
                width=width,
                depth=depth,
                focus=focus,
                full_world=full_world,
            )
        except Exception:
            return False
        views[key] = {
            "data_uri": "data:image/png;base64," + base64.b64encode(raw).decode("ascii"),
            "metadata": meta,
            "dimension": dimension,
            "center": list(center) if center else None,
            "width": width,
            "depth": depth,
            "full_world": full_world,
        }
        return True

    dims = avail_dims or ["overworld"]
    for dim in dims:
        add_view(f"{dim}:default", dimension=dim)
        if not add_view(f"{dim}:wide", dimension=dim, full_world=True):
            add_view(f"{dim}:wide", dimension=dim, width=256, depth=256)

    for pl in players:
        dim = pl.get("dimension") or "overworld"
        if dim not in dims:
            continue
        cx, cz = round(float(pl["x"])), round(float(pl["z"]))
        add_view(f"{dim}:center:{cx},{cz}:96x96", dimension=dim, center=(cx, cz), width=96, depth=96, focus=pl.get("agent_id"))

    if "overworld" in dims:
        placed_centers: list[tuple[int, int]] = []
        for lm in landmarks:
            if len(placed_centers) >= 12:
                break
            try:
                cx, cz = round(float(lm["x"])), round(float(lm["z"]))
            except (KeyError, TypeError, ValueError):
                continue
            if any(((cx - ox) ** 2 + (cz - oz) ** 2) ** 0.5 < 12 for ox, oz in placed_centers):
                continue
            if add_view(f"overworld:center:{cx},{cz}:96x96", dimension="overworld", center=(cx, cz), width=96, depth=96):
                placed_centers.append((cx, cz))
    return views


def extract_bundle(run_dir: Path, *, include_world: bool = True) -> dict[str, Any]:
    """Read all dashboard data from run_dir (strictly read-only)."""
    run_dir = run_dir.resolve()
    t0 = time.monotonic()

    catalog_page = RunCatalog(run_dir).list(cursor=0, limit=100)
    catalog_page["selected_run_id"] = run_dir.name
    for r in catalog_page.get("runs", []):
        r["active"] = False

    st = run_status(run_dir, dashboard=True)
    st.update({
        "supervisor_active": False,
        "viewers": {},
        "controls": [],
        "selected_run_id": run_dir.name,
    })

    ov = dd.overview(run_dir)
    hud = dd.live_hud(run_dir)
    llm_h = dd.llm_health(run_dir)
    figs = figures_for_dashboard(run_dir)
    pp = player_positions(run_dir)
    lms = dd._extract_team_landmarks(run_dir)
    obs_notes = dd.observer_notes(run_dir)

    report_json_path = run_dir / "reports" / "report.json"
    report_md_path = run_dir / "reports" / "report.md"
    report_json_text = report_json_path.read_text(encoding="utf-8", errors="replace") if report_json_path.is_file() else ""
    report_md_text = report_md_path.read_text(encoding="utf-8", errors="replace") if report_md_path.is_file() else ""
    if not report_json_text:
        try:
            from minecraft_harness.observer.report import build_report
            report_json_text = json.dumps(build_report(run_dir), ensure_ascii=False)
        except Exception:
            report_json_text = ""

    # Complete unbounded chat archive
    chats, chat_meta = extract_complete_chats(run_dir)

    # All memory files
    mem_idx = dd.memory_index(run_dir)
    memory_files: dict[str, dict[str, Any]] = {}
    for f in mem_idx["groups"].get("team") or []:
        doc = dd.memory_file(run_dir, f["scope"], f.get("actor"), f["path"])
        memory_files[f"{f['scope']}:team:{f['path']}"] = doc
    for actor, flist in (mem_idx["groups"].get("players") or {}).items():
        for f in flist:
            doc = dd.memory_file(run_dir, f["scope"], f.get("actor") or actor, f["path"])
            memory_files[f"{f['scope']}:{actor}:{f['path']}"] = doc
    for f in mem_idx["groups"].get("observer") or []:
        actor_key = f.get("actor") or "observer"
        doc = dd.memory_file(run_dir, f["scope"], actor_key, f["path"])
        memory_files[f"{f['scope']}:{actor_key}:{f['path']}"] = doc

    # All observer reports, resource samples, programs, jobs
    observer_reports, obs_meta = _paginate_all(lambda c: dd.observer_page(run_dir, cursor=c, limit=100))
    resources, res_meta = _paginate_all(lambda c: dd.resources_page(run_dir, cursor=c, limit=200))
    programs, prog_meta = _paginate_all(lambda c: dd.programs_page(run_dir, cursor=c, limit=100))
    jobs, jobs_meta = _paginate_all(lambda c: dd.jobs_page(run_dir, cursor=c, limit=100))

    # Compact receipts for ALL programs from submissions table
    db_path = run_dir / "events.sqlite3"
    conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        program_receipts: dict[str, dict[str, Any]] = {}
        if dd._has_table(conn, "submissions"):
            for rowid, aid, vj in conn.execute("SELECT rowid, agent_id, value_json FROM submissions ORDER BY rowid DESC"):
                parsed = json.loads(vj) if len(vj) <= 32_000 else None
                if isinstance(parsed, dict):
                    ident = parsed.get("execution_id") or f"request:{parsed.get('request_id')}"
                    rec = {
                        k: parsed.get(k)
                        for k in ("result", "error", "before", "after", "cleanup", "evidence_incomplete")
                        if parsed.get(k) is not None
                    }
                else:
                    # Extract minimal execution_id/request_id header without parsing huge JSON
                    m_exec = re.search(r'"execution_id"\s*:\s*"([^"]+)"', vj[:2048])
                    m_req = re.search(r'"request_id"\s*:\s*"([^"]+)"', vj[:2048])
                    ident = m_exec.group(1) if m_exec else (f"request:{m_req.group(1)}" if m_req else f"rowid:{rowid}")
                    rec = {"preview": vj[:4000], "truncated": True}
                program_receipts[f"{aid}:{ident}"] = rec

        # Collect explicitly referenced event_seqs across reports/figures/chats/overview/status
        ref_seqs: set[int] = set()
        _collect_event_seqs(observer_reports, ref_seqs)
        _collect_event_seqs(figs, ref_seqs)
        _collect_event_seqs(chats, ref_seqs)
        _collect_event_seqs(ov.get("recent_activity"), ref_seqs)
        _collect_event_seqs(st.get("evaluation"), ref_seqs)

        placeholders = ",".join("?" for _ in _HIGH_VOLUME_EVENT_KINDS)
        non_hv_rows = list(conn.execute(
            f"SELECT {dd._SELECT} FROM events WHERE kind NOT IN ({placeholders}) ORDER BY event_seq DESC",
            tuple(_HIGH_VOLUME_EVENT_KINDS),
        ))
        events_by_seq: dict[int, dict[str, Any]] = {}
        for row in non_hv_rows:
            ev = dd._event(row)
            events_by_seq[ev["event_seq"]] = ev

        missing_seqs = sorted(ref_seqs - set(events_by_seq.keys()))
        for i in range(0, len(missing_seqs), 500):
            batch = missing_seqs[i:i + 500]
            ph = ",".join("?" for _ in batch)
            for row in conn.execute(f"SELECT {dd._SELECT} FROM events WHERE event_seq IN ({ph})", batch):
                ev = dd._event(row)
                events_by_seq[ev["event_seq"]] = ev

        events = [events_by_seq[s] for s in sorted(events_by_seq.keys(), reverse=True)]
    finally:
        conn.close()

    # Collect unique artifacts referenced by programs, observer reports, and exported events
    # (skip raw server_log_segment JSON blobs and any file > 256 KiB).
    art_hashes: set[str] = set()
    for prog in programs:
        _collect_hashes(prog.get("source_ref"), art_hashes)
    _collect_hashes(observer_reports, art_hashes)
    for ev in events:
        if ev.get("kind") in {"server_log_segment", "model_request", "model_response"}:
            continue
        _collect_hashes(ev.get("payload"), art_hashes)

    artifacts: dict[str, dict[str, Any]] = {}
    artifacts_dir = run_dir / "artifacts"
    skipped_large_artifacts = 0
    for digest in sorted(art_hashes):
        ap = artifacts_dir / digest
        if not ap.is_file() or ap.is_symlink():
            continue
        size = ap.stat().st_size
        if size > _MAX_ARTIFACT_BYTES:
            skipped_large_artifacts += 1
            continue
        raw = ap.read_bytes()
        artifacts[digest] = {
            "content": raw.decode("utf-8", errors="replace"),
            "size_bytes": len(raw),
        }

    # Pre-rendered multi-dimension 3D world maps
    avail_dims = list((figs.get("world") or {}).get("dimensions") or ["overworld"])
    world_views = _extract_world_views(run_dir, pp.get("players") or [], lms, avail_dims) if include_world else {}

    exported_at = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    bundle = {
        "meta": {
            "schema_version": 1,
            "run_id": run_dir.name,
            "run_name": run_dir.parent.name if run_dir.name == "run" else run_dir.name,
            "exported_at": exported_at,
            "elapsed_export_s": round(time.monotonic() - t0, 2),
            "skipped_large_artifacts": skipped_large_artifacts,
            "counts": {
                "chats": len(chats),
                "memory_files": len(memory_files),
                "observer_reports": len(observer_reports),
                "programs": len(programs),
                "jobs": len(jobs),
                "resources": len(resources),
                "events": len(events),
                "artifacts": len(artifacts),
                "world_views": len(world_views),
            },
        },
        "runs": catalog_page,
        "status": st,
        "overview": ov,
        "live_hud": hud,
        "llm_health": llm_h,
        "figures": figs,
        "players": pp,
        "landmarks": lms,
        "observer_notes": obs_notes,
        "report_json_text": report_json_text,
        "report_md_text": report_md_text,
        "chats": chats,
        "chat_meta": chat_meta,
        "memory_index": mem_idx,
        "memory_files": memory_files,
        "observer_reports": observer_reports,
        "observer_meta": obs_meta,
        "resources": resources,
        "resources_meta": res_meta,
        "programs": programs,
        "program_receipts": program_receipts,
        "programs_meta": prog_meta,
        "jobs": jobs,
        "jobs_meta": jobs_meta,
        "events": events,
        "artifacts": artifacts,
        "world_views": world_views,
    }
    return bundle


_OFFLINE_SHIM_JS = r"""
(function() {
  'use strict';
  const assetsMap = window.__OFFLINE_ASSETS__ || {};
  window.__OFFLINE_MODE__ = true;
  window.__OFFLINE_DEFER_BOOT__ = true;
  window.__OFFLINE_ASSET__ = function(path) {
    if (!path) return path;
    const clean = String(path).split('?')[0];
    return assetsMap[clean] || path;
  };
  window.__OFFLINE_DOWNLOAD_URLS__ = {};

  function showLoadStatus(msg, isError) {
    let el = document.getElementById('offline-loader-msg');
    if (el) {
      el.textContent = msg;
      if (isError) el.style.color = '#ff8b8b';
    }
  }

  function removeLoader() {
    const loader = document.getElementById('offline-loader');
    if (loader) loader.remove();
  }

  const SIGNAL_KINDS = new Set([
    'context_compacted','context_handoff','runtime_reset','runtime_soft_reset',
    'operator_alert','observer_report','observer_degraded','observer_infra_confirmed',
    'bot_death','player_death','first_success_verified','run_started','run_finished',
    'model_error','runtime_error','execution_failed','execution_timed_out','job_failed','job_timed_out'
  ]);
  const COMPACTION_KINDS = new Set(['context_compacted','context_handoff','model_usage']);
  const RESET_KINDS = new Set([
    'runtime_reset','runtime_soft_reset','operator_alert','observer_degraded',
    'observer_infra_confirmed','runtime_exit','bot_error','bot_end','model_error','runtime_error'
  ]);
  const ISSUE_STATUSES = new Set(['failed','timed_out','interrupted','cancelled']);

  function matchPreset(ev, preset) {
    const k = String(ev.kind || '');
    if (!preset || preset === 'all') return true;
    if (preset === 'signal') return SIGNAL_KINDS.has(k) || k.includes('advancement') || k.includes('error') || k.includes('failed');
    if (preset === 'compaction') return COMPACTION_KINDS.has(k);
    if (preset === 'reset') return RESET_KINDS.has(k);
    return true;
  }

  function jsonResp(data, status = 200) {
    return new Response(JSON.stringify(data), {
      status,
      headers: { 'Content-Type': 'application/json; charset=utf-8' }
    });
  }

  function safeSlice(str, offset, limit) {
    const s = String(str || '');
    let start = Math.max(0, offset || 0);
    let end = Math.min(s.length, start + Math.max(1, limit || 32000));
    if (end < s.length) {
      const code = s.charCodeAt(end - 1);
      if (code >= 0xD800 && code <= 0xDBFF) end += 1;
    }
    return {
      content: s.slice(start, end),
      offset: start,
      next_offset: end < s.length ? end : null,
      total_characters: s.length,
    };
  }

  function collectHashesClient(obj) {
    const hashes = [];
    const seen = new Set();
    const stack = [obj];
    let steps = 0;
    while (stack.length && steps++ < 1500 && hashes.length < 32) {
      const cur = stack.pop();
      if (!cur || typeof cur !== 'object') continue;
      if (Array.isArray(cur)) {
        for (const v of cur) if (v && typeof v === 'object') stack.push(v);
      } else {
        for (const [k, v] of Object.entries(cur)) {
          if (['sha256','hash','artifact_sha256','source_hash','raw_sha256'].includes(k) && typeof v === 'string' && /^[a-f0-9]{64}$/.test(v) && !seen.has(v)) {
            seen.add(v); hashes.push(v);
          } else if (v && typeof v === 'object') {
            stack.push(v);
          }
        }
      }
    }
    return hashes;
  }

  function initShim(bundle) {
    window.__OFFLINE_EXPORTED_AT__ = bundle.meta?.exported_at || '';
    window.__OFFLINE_CHAT_COUNT__ = (bundle.chats || []).length;

    // Create downloadable blob URLs for saved reports
    if (bundle.report_json_text) {
      try {
        window.__OFFLINE_DOWNLOAD_URLS__['report.json'] = URL.createObjectURL(
          new Blob([bundle.report_json_text], { type: 'application/json;charset=utf-8' })
        );
      } catch {}
    }
    if (bundle.report_md_text) {
      try {
        window.__OFFLINE_DOWNLOAD_URLS__['report.md'] = URL.createObjectURL(
          new Blob([bundle.report_md_text], { type: 'text/markdown;charset=utf-8' })
        );
      } catch {}
    }

    let parsedReport = null;
    if (bundle.report_json_text) {
      try { parsedReport = JSON.parse(bundle.report_json_text); } catch {}
    }

    const events = bundle.events || [];
    const eventsBySeq = new Map();
    const eventsByExec = new Map();
    const eventSearchCache = new Map();
    for (const ev of events) {
      eventsBySeq.set(Number(ev.event_seq), ev);
      if (ev.execution_id) {
        const key = String(ev.actor_id || '') + ':' + String(ev.execution_id);
        let arr = eventsByExec.get(key);
        if (!arr) { arr = []; eventsByExec.set(key, arr); }
        arr.push(ev);
      }
    }

    const programs = bundle.programs || [];
    const programsById = new Map();
    const programSearchText = new Map();
    for (const p of programs) {
      if (p.execution_id) {
        programsById.set(String(p.actor_id || '') + ':' + String(p.execution_id), p);
        if (!programsById.has('exec:' + p.execution_id)) programsById.set('exec:' + p.execution_id, p);
      }
      if (p.request_id) {
        programsById.set(String(p.actor_id || '') + ':request:' + String(p.request_id), p);
        if (!programsById.has('req:' + p.request_id)) programsById.set('req:' + p.request_id, p);
      }
    }

    const chats = bundle.chats || [];
    const observerReports = bundle.observer_reports || [];
    const resources = bundle.resources || [];
    const jobs = bundle.jobs || [];
    const worldViews = bundle.world_views || {};
    const memFiles = bundle.memory_files || {};

    function resolveWorldView(params) {
      const dim = params.dimension || 'overworld';
      const fw = params.full_world === 1 || params.full_world === '1' || params.full_world === true || params.full_world === 'true';
      if (fw) {
        return worldViews[dim + ':wide'] || worldViews[dim + ':default'] || null;
      }
      if (params.cx != null && params.cz != null && params.cx !== '' && params.cz !== '') {
        const cx = Math.round(Number(params.cx));
        const cz = Math.round(Number(params.cz));
        const exact = worldViews[dim + ':center:' + cx + ',' + cz + ':96x96'];
        if (exact) return exact;
        let best = null, bestDist = 36;
        for (const v of Object.values(worldViews)) {
          if (v.dimension !== dim || !v.center) continue;
          const d = Math.hypot(v.center[0] - cx, v.center[1] - cz);
          if (d < bestDist) { bestDist = d; best = v; }
        }
        if (best) return best;
      }
      return worldViews[dim + ':default'] || Object.values(worldViews)[0] || null;
    }

    window.__OFFLINE_WORLD_IMAGE__ = function(params) {
      const v = resolveWorldView(params || {});
      return v ? v.data_uri : '';
    };

    const origFetch = window.fetch.bind(window);
    window.fetch = async function(input, init) {
      const rawUrl = typeof input === 'string' ? input : (input && input.url ? input.url : String(input));
      if (!rawUrl.startsWith('http://offline.local/')) {
        return origFetch(input, init);
      }
      const u = new URL(rawUrl);
      const p = u.pathname;
      const q = u.searchParams;
      const method = ((init && init.method) || 'GET').toUpperCase();

      if (p === '/api/control' || method !== 'GET') {
        return jsonResp({ error: '离线归档模式为只读，无法执行控制操作' }, 403);
      }

      if (p === '/api/runs') return jsonResp(bundle.runs);
      if (p === '/api/status') return jsonResp(bundle.status);
      if (p === '/api/overview') return jsonResp(bundle.overview);
      if (p === '/api/live-hud') return jsonResp(bundle.live_hud);
      if (p === '/api/llm-health') return jsonResp(bundle.llm_health);
      if (p === '/api/figures') return jsonResp(bundle.figures);
      if (p === '/api/players') return jsonResp(bundle.players);
      if (p === '/api/observer/notes') return jsonResp(bundle.observer_notes);
      if (p === '/api/live-report') {
        return parsedReport ? jsonResp({ available: true, report: parsedReport }) : jsonResp({ available: false, error: '无报告' });
      }

      if (p === '/api/world-meta') {
        const params = {
          dimension: q.get('dimension') || 'overworld',
          full_world: q.get('full_world'),
          cx: q.get('cx'),
          cz: q.get('cz'),
        };
        const view = resolveWorldView(params);
        if (!view) return jsonResp({ error: '未打包该维度地形图' }, 404);
        return jsonResp({ metadata: view.metadata, landmarks: bundle.landmarks || [] });
      }

      if (p === '/api/chat') {
        const cursorRaw = q.get('cursor');
        let cSeq = null, cIdx = null;
        if (cursorRaw && /^\d+:\d+$/.test(cursorRaw)) {
          [cSeq, cIdx] = cursorRaw.split(':').map(Number);
        }
        const actor = q.get('actor') || '';
        let labelFilter = q.get('label') || '';
        if (labelFilter === 'lessons') labelFilter = 'lesson';
        const qText = (q.get('q') || '').trim().toLowerCase();
        const limit = Math.min(10000, Math.max(1, Number(q.get('limit') || 50)));
        const filtered = chats.filter(it => {
          if (cSeq !== null && !((it.event_seq < cSeq) || (it.event_seq === cSeq && (it.item_index || 0) < cIdx))) return false;
          if (actor && it.actor_id !== actor) return false;
          if (labelFilter && !(it.labels || []).includes(labelFilter)) return false;
          if (qText && !String(it.message || '').toLowerCase().includes(qText)) return false;
          return true;
        });
        const items = filtered.slice(0, limit);
        const last = items.length ? items[items.length - 1] : null;
        return jsonResp({
          items,
          has_more: filtered.length > items.length,
          next_cursor: last ? (last.event_seq + ':' + (last.item_index || 0)) : null,
          summary: bundle.chat_meta?.summary || { unique_count: chats.length },
          scope: bundle.chat_meta?.scope || {},
          completeness: bundle.chat_meta?.completeness || { history_complete: true },
        });
      }

      if (p === '/api/memory') {
        const qText = (q.get('q') || '').trim().toLowerCase();
        const baseIdx = bundle.memory_index || { sentinels: {}, groups: { team: [], players: {}, observer: [] } };
        if (!qText) return jsonResp(baseIdx);
        const filterList = (arr, scopeKey) => {
          const out = [];
          for (const f of (arr || [])) {
            const actorKey = scopeKey === 'team' ? 'team' : (f.actor || scopeKey);
            const doc = memFiles[f.scope + ':' + actorKey + ':' + f.path];
            const hay = (String(f.path || '') + '\n' + String(doc?.content || '')).toLowerCase();
            let count = 0, idx = hay.indexOf(qText);
            while (idx !== -1) { count++; idx = hay.indexOf(qText, idx + qText.length); }
            if (count > 0) out.push({ ...f, match_count: count });
          }
          return out;
        };
        const team = filterList(baseIdx.groups?.team, 'team');
        const players = {};
        for (const [act, fl] of Object.entries(baseIdx.groups?.players || {})) {
          const res = filterList(fl, act);
          if (res.length) players[act] = res;
        }
        const observer = filterList(baseIdx.groups?.observer, 'observer');
        return jsonResp({
          ...baseIdx,
          groups: { team, players, observer },
          query: q.get('q') || '',
        });
      }

      if (p === '/api/memory/file') {
        const scope = q.get('scope') || '';
        const actor = scope === 'team' ? 'team' : (q.get('actor') || '');
        const rel = q.get('path') || '';
        const doc = memFiles[scope + ':' + actor + ':' + rel];
        if (!doc) return jsonResp({ error: '离线归档中未找到该记忆文件' }, 404);
        return jsonResp(doc);
      }

      if (p === '/api/observer') {
        const cursor = q.get('cursor') ? Number(q.get('cursor')) : null;
        const limit = Math.min(200, Math.max(1, Number(q.get('limit') || 30)));
        const filtered = cursor !== null ? observerReports.filter(it => Number(it.event_seq) < cursor) : observerReports;
        const items = filtered.slice(0, limit);
        const last = items.length ? items[items.length - 1] : null;
        return jsonResp({
          items,
          events: items,
          has_more: filtered.length > items.length,
          next_cursor: last ? last.event_seq : cursor,
          summary: bundle.observer_meta?.summary || {},
          scope: bundle.observer_meta?.scope || {},
          completeness: bundle.observer_meta?.completeness || { history_complete: true },
        });
      }

      if (p === '/api/resources') {
        const cursor = q.get('cursor') ? Number(q.get('cursor')) : null;
        const limit = Math.min(500, Math.max(1, Number(q.get('limit') || 100)));
        const filtered = cursor !== null ? resources.filter(it => Number(it.event_seq) < cursor) : resources;
        const items = filtered.slice(0, limit);
        const last = items.length ? items[items.length - 1] : null;
        return jsonResp({
          items,
          latest: bundle.resources_meta?.latest || (resources[0] || null),
          has_more: filtered.length > items.length,
          next_cursor: last ? last.event_seq : cursor,
          scope: bundle.resources_meta?.scope || {},
          completeness: bundle.resources_meta?.completeness || { history_available: !!resources.length },
        });
      }

      if (p === '/api/programs') {
        const cursor = q.get('cursor') ? Number(q.get('cursor')) : null;
        const actor = q.get('actor') || '';
        const status = q.get('status') || '';
        const qText = (q.get('q') || '').trim().toLowerCase();
        const limit = Math.min(500, Math.max(1, Number(q.get('limit') || 50)));
        const filtered = programs.filter(it => {
          if (cursor !== null && Number(it.cursor) >= cursor) return false;
          if (actor && it.actor_id !== actor) return false;
          if (status && status !== 'all') {
            if (status === 'issues') { if (!ISSUE_STATUSES.has(it.status)) return false; }
            else if (it.status !== status) return false;
          }
          if (qText) {
            let hay = programSearchText.get(it.cursor);
            if (hay === undefined) {
              hay = [it.execution_id, it.request_id, it.summary, it.error_preview, typeof it.error === 'string' ? it.error : JSON.stringify(it.error || ''), (it.fault_tags || []).join(' ')].join(' ').toLowerCase();
              programSearchText.set(it.cursor, hay);
            }
            if (!hay.includes(qText)) return false;
          }
          return true;
        });
        const items = filtered.slice(0, limit);
        const last = items.length ? items[items.length - 1] : null;
        return jsonResp({
          items,
          has_more: filtered.length > items.length,
          next_cursor: last ? last.cursor : cursor,
          scope: bundle.programs_meta?.scope || {},
          completeness: bundle.programs_meta?.completeness || { complete: true },
        });
      }

      if (p.startsWith('/api/programs/')) {
        const ident = decodeURIComponent(p.slice('/api/programs/'.length));
        const actor = q.get('actor') || '';
        let prog = programsById.get(actor + ':' + ident);
        if (!prog) prog = ident.startsWith('request:') ? programsById.get('req:' + ident.slice(8)) : programsById.get('exec:' + ident);
        if (!prog) return jsonResp({ error: '未找到该程序记录' }, 404);
        const receiptKey = String(prog.actor_id || '') + ':' + (prog.execution_id || ('request:' + prog.request_id));
        const receipt = (bundle.program_receipts || {})[receiptKey] || {};
        const relEvents = prog.execution_id ? (eventsByExec.get(String(prog.actor_id || '') + ':' + String(prog.execution_id)) || []).slice(0, 100) : [];
        return jsonResp({
          program: prog,
          receipt,
          events: relEvents,
          source_refs: prog.source_ref ? [prog.source_ref] : [],
          has_more_events: false,
          scope: bundle.programs_meta?.scope || {},
          completeness: { receipt_complete: !receipt.truncated, events_complete: true },
        });
      }

      if (p === '/api/jobs') {
        const cursor = q.get('cursor') ? Number(q.get('cursor')) : null;
        const actor = q.get('actor') || '';
        const status = q.get('status') || '';
        const qText = (q.get('q') || '').trim().toLowerCase();
        const limit = Math.min(200, Math.max(1, Number(q.get('limit') || 50)));
        const filtered = jobs.filter(it => {
          if (cursor !== null && Number(it.last_event_seq) >= cursor) return false;
          if (actor && it.actor_id !== actor) return false;
          if (status && status !== 'all') {
            if (status === 'issues') { if (!ISSUE_STATUSES.has(it.status)) return false; }
            else if (it.status !== status) return false;
          }
          if (qText && !JSON.stringify(it).toLowerCase().includes(qText)) return false;
          return true;
        });
        const items = filtered.slice(0, limit);
        const last = items.length ? items[items.length - 1] : null;
        return jsonResp({
          items,
          has_more: filtered.length > items.length,
          next_cursor: last ? last.last_event_seq : cursor,
          scope: bundle.jobs_meta?.scope || {},
          completeness: bundle.jobs_meta?.completeness || { history_complete: true },
        });
      }

      if (p === '/api/events') {
        const after = q.get('after') ? Number(q.get('after')) : null;
        const before = q.get('before') ? Number(q.get('before')) : null;
        const recent = q.get('recent') !== '0' && q.get('recent') !== 'false';
        const asc = after !== null || !recent;
        const limit = Math.min(200, Math.max(1, Number(q.get('limit') || 50)));
        const preset = q.get('preset') || '';
        const category = q.get('category') || 'all';
        const actor = q.get('actor') || '';
        const kind = q.get('kind') || '';
        const severity = q.get('severity') || '';
        const qRaw = (q.get('q') || '').trim();
        const exactSeq = /^#\d+$/.test(qRaw) ? Number(qRaw.slice(1)) : null;
        const numSeq = /^\d+$/.test(qRaw) ? Number(qRaw) : null;
        const qLow = qRaw.toLowerCase();

        const filtered = events.filter(ev => {
          const seq = Number(ev.event_seq);
          if (after !== null && !(seq > after)) return false;
          if (before !== null && !(seq < before)) return false;
          if (exactSeq !== null) return seq === exactSeq;
          if (preset && !matchPreset(ev, preset)) return false;
          if (category && category !== 'all' && ev.category !== category) return false;
          if (actor && ev.actor_id !== actor) return false;
          if (kind && ev.kind !== kind) return false;
          if (severity && severity !== 'all' && ev.severity !== severity) return false;
          if (qRaw) {
            if (numSeq !== null && seq === numSeq) return true;
            let hay = eventSearchCache.get(seq);
            if (hay === undefined) {
              hay = (String(ev.kind || '') + ' ' + String(ev.actor_id || '') + ' ' + String(ev.execution_id || '') + ' ' + JSON.stringify(ev.payload || {})).toLowerCase();
              eventSearchCache.set(seq, hay);
            }
            if (!hay.includes(qLow)) return false;
          }
          return true;
        });
        const ordered = asc ? [...filtered].reverse() : filtered;
        const items = ordered.slice(0, limit);
        return jsonResp({
          events: items,
          items,
          next_cursor: items.length ? items[items.length - 1].event_seq : (asc ? after : before),
          previous_cursor: items.length ? items[0].event_seq : null,
          has_more: ordered.length > items.length,
          direction: asc ? 'after' : 'before',
          scope: { ledger_through_event_seq: bundle.overview?.scope?.ledger_through_event_seq, read_only: true, selection: 'offline_archive' },
          completeness: { page_complete: true, payload_previews: items.some(it => it.payload_truncated) },
        });
      }

      if (/^\/api\/event\/[1-9][0-9]*$/.test(p)) {
        const seq = Number(p.slice('/api/event/'.length));
        const ev = eventsBySeq.get(seq);
        if (!ev) {
          return jsonResp({ error: '该高频明细事件（如原始模型请求/程序日志）未打包进离线精简归档' }, 404);
        }
        const rawJson = JSON.stringify(ev.payload ?? {}, null, 2);
        const offset = Number(q.get('offset') || 0);
        const limit = Math.min(64000, Math.max(1, Number(q.get('limit') || 64000)));
        const sl = safeSlice(rawJson, offset, limit);
        return jsonResp({
          event: ev,
          payload_page: { ...sl, offset_unit: 'unicode_characters' },
          artifact_refs: collectHashesClient(ev.payload),
        });
      }

      if (p.startsWith('/api/artifact/')) {
        const digest = decodeURIComponent(p.slice('/api/artifact/'.length));
        const art = (bundle.artifacts || {})[digest];
        if (!art) {
          return jsonResp({ error: '该超大原始产物未打包进离线精简归档' }, 404);
        }
        const offset = Number(q.get('offset') || 0);
        const limit = Math.min(64000, Math.max(1, Number(q.get('limit') || 32000)));
        const sl = safeSlice(art.content, offset, limit);
        return jsonResp({
          sha256: digest,
          offset: sl.offset,
          content: sl.content,
          next_offset: sl.next_offset,
          size_bytes: art.size_bytes,
          offset_unit: 'utf8_chars',
        });
      }

      if (p === '/api/report') {
        const format = q.get('format') || 'json';
        const offset = Number(q.get('offset') || 0);
        const limit = Math.min(64000, Math.max(1, Number(q.get('limit') || 32000)));
        const full = format === 'markdown' ? bundle.report_md_text : bundle.report_json_text;
        if (!full) {
          return jsonResp({ available: false, format, content: '', offset, next_offset: null, size_bytes: null });
        }
        const sl = safeSlice(full, offset, limit);
        return jsonResp({
          available: true,
          format,
          content: sl.content,
          offset: sl.offset,
          next_offset: sl.next_offset,
          size_bytes: full.length,
          offset_unit: 'unicode_characters',
          scope: { selection: 'offline_archive', live: false, read_only: true },
        });
      }

      return jsonResp({ error: '离线模式不支持该接口: ' + p }, 404);
    };

    removeLoader();
    if (typeof window.__START_DASHBOARD__ === 'function') {
      window.__START_DASHBOARD__();
    }
  }

  async function bootOffline() {
    try {
      const node = document.getElementById('offline-bundle-gz');
      if (!node) throw new Error('缺少离线数据包节点');
      showLoadStatus('正在解码实验数据归档…');
      const b64 = (node.textContent || '').replace(/\s+/g, '');
      const bin = atob(b64);
      const len = bin.length;
      const bytes = new Uint8Array(len);
      for (let i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
      if (typeof DecompressionStream !== 'function') {
        throw new Error('当前浏览器不支持 DecompressionStream，请使用新版 Chrome / Edge / Firefox / Safari 打开。');
      }
      showLoadStatus('正在解压完整聊天、程序与证据…');
      const ds = new DecompressionStream('gzip');
      const text = await new Response(new Blob([bytes]).stream().pipeThrough(ds)).text();
      showLoadStatus('正在初始化观测台界面…');
      const bundle = JSON.parse(text);
      initShim(bundle);
    } catch (err) {
      showLoadStatus('离线归档加载失败：' + (err && err.message ? err.message : String(err)), true);
      console.error('Offline dashboard boot failed:', err);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bootOffline);
  } else {
    bootOffline();
  }
})();
"""


def assemble_offline_html(bundle: dict[str, Any], *, static_dir: Path = _STATIC_DIR) -> tuple[str, dict[str, int]]:
    """Inline static assets, CSS, JS, shim, and gzip-base64 bundle into one HTML document."""
    assets_map = build_assets_map(static_dir)
    raw_html = (static_dir / "dashboard.html").read_text(encoding="utf-8")
    raw_css = (static_dir / "dashboard.css").read_text(encoding="utf-8")
    raw_js = (static_dir / "dashboard.js").read_text(encoding="utf-8")

    css_inlined = inline_css_assets(raw_css, assets_map)
    js_adapted = transform_dashboard_js(raw_js)
    html_inlined = inline_html_assets(raw_html, assets_map)

    run_name = html.escape(str(bundle["meta"].get("run_name") or bundle["meta"].get("run_id") or "实验"), quote=True)
    html_inlined = html_inlined.replace(
        '<meta name="operator-token" content="__TOKEN__">',
        '<meta name="operator-token" content="">',
    )
    html_inlined = html_inlined.replace(
        "<title>实验观测台 · Minecraft Harness</title>",
        f"<title>离线实验归档 · {run_name} · 实验观测台</title>",
    )
    html_inlined = html_inlined.replace('<link rel="stylesheet" href="/dashboard.css">', "")
    html_inlined = html_inlined.replace('<script src="/dashboard.js" defer></script>', "")

    # Inject inlined CSS + loading overlay styles in <head>
    loader_css = (
        "#offline-loader{position:fixed;inset:0;z-index:99999;display:flex;flex-direction:column;"
        "align-items:center;justify-content:center;gap:14px;background:#16120e;color:#f3e8d2;"
        "font-family:system-ui,-apple-system,sans-serif;text-align:center;padding:24px}"
        "#offline-loader strong{font-size:18px;letter-spacing:.04em}"
        "#offline-loader-msg{font-size:13px;color:#cbb895}"
        ".offline-spinner{width:28px;height:28px;border:3px solid rgba(243,232,210,.2);"
        "border-top-color:#72e3a8;border-radius:50%;animation:offline-spin .8s linear infinite}"
        "@keyframes offline-spin{to{transform:rotate(360deg)}}"
    )
    style_tag = f"<style>\n{_safe_inline_css(css_inlined)}\n{loader_css}\n</style>"
    html_inlined = _replace_exact(html_inlined, "</head>", style_tag + "\n</head>", expected_count=1, label="head_close")

    # Compress bundle JSON with gzip level 9 -> base64
    raw_bundle_bytes = json.dumps(bundle, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gz_bundle_bytes = gzip.compress(raw_bundle_bytes, compresslevel=9)
    b64_gz = base64.b64encode(gz_bundle_bytes).decode("ascii")
    assets_json = json.dumps(assets_map, ensure_ascii=False, separators=(",", ":"))

    loader_html = (
        '<div id="offline-loader" role="status" aria-live="polite">'
        '<div class="offline-spinner" aria-hidden="true"></div>'
        f"<strong>{run_name} · 离线实验观测台</strong>"
        '<div id="offline-loader-msg">正在准备离线数据归档…</div>'
        "</div>"
    )
    footer_scripts = (
        f"{loader_html}\n"
        f'<script id="offline-bundle-gz" type="application/octet-stream">{b64_gz}</script>\n'
        f"<script>window.__OFFLINE_MODE__=true;window.__OFFLINE_DEFER_BOOT__=true;window.__OFFLINE_ASSETS__={_safe_inline_js(assets_json)};</script>\n"
        f"<script>{_safe_inline_js(js_adapted)}</script>\n"
        f"<script>{_safe_inline_js(_OFFLINE_SHIM_JS)}</script>\n"
    )
    html_inlined = _replace_exact(html_inlined, "</body>", footer_scripts + "</body>", expected_count=1, label="body_close")

    stats = {
        "bundle_raw_bytes": len(raw_bundle_bytes),
        "bundle_gz_bytes": len(gz_bundle_bytes),
        "bundle_b64_bytes": len(b64_gz),
        "assets_count": len(assets_map),
        "html_bytes": len(html_inlined.encode("utf-8")),
    }
    return html_inlined, stats


def export_offline_dashboard(run_dir: Path, output_path: Path, *, include_world: bool = True) -> dict[str, Any]:
    bundle = extract_bundle(run_dir, include_world=include_world)
    doc, stats = assemble_offline_html(bundle)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(doc, encoding="utf-8")
    return {"counts": bundle["meta"]["counts"], "skipped_large_artifacts": bundle["meta"]["skipped_large_artifacts"], "sizes": stats, "output": str(output_path)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export a self-contained offline HTML dashboard for a run directory.")
    parser.add_argument("run_dir", type=Path, help="Path to the run directory containing events.sqlite3")
    parser.add_argument("--output", "-o", type=Path, required=True, help="Output .html file path")
    parser.add_argument("--no-world", action="store_true", help="Skip pre-rendering 3D world PNG views")
    args = parser.parse_args(argv)

    result = export_offline_dashboard(args.run_dir, args.output, include_world=not args.no_world)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
