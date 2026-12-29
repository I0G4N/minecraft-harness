"""Operator-facing run selection, static delivery and scoped control boundaries."""
import errno
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import minecraft_harness.dashboard as dashboard_module
from minecraft_harness.dashboard import _validate_bind_host, artifact_page, create_dashboard, world_image
from minecraft_harness.dashboard_catalog import RunCatalog
from minecraft_harness.cli import run_status
from minecraft_harness.recorder import Recorder, atomic_json


def make_run(root, identity, created='2026-10-21T00:00:00+00:00'):
    path = root / identity
    recorder = Recorder(path)
    recorder.set_state('status', 'stopped')
    recorder.append('run_started', {'mode': 'fake'})
    recorder.close()
    atomic_json(path / 'manifest.json', {'created_at': created, 'diagnostic_only': True,
        'config': {'experiment': {'name': '<script>unsafe name</script>', 'profile': 'paper_aligned',
                                  'goal': 'Read-only diagnostic experiment'},
                   'model': {'kind': 'fake'}, 'agents': {'ids': ['player1', 'player2']}}})
    return path


class RunCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.first = make_run(self.root, 'one')
        self.second = make_run(self.root, 'two', '2026-10-22T00:00:00+00:00')

    def test_collection_only_discovers_real_direct_runs_and_pages_them(self):
        (self.root / 'frozen-source').mkdir()
        (self.root / 'alias').symlink_to(self.second, target_is_directory=True)
        catalog = RunCatalog(self.root)
        page = catalog.list(limit=1)
        self.assertEqual([run['id'] for run in page['runs']], ['two'])
        self.assertTrue(page['has_more'])
        self.assertTrue(page['runs'][0]['diagnostic_only'])
        self.assertEqual(catalog.list(cursor=page['next_cursor'], limit=1)['runs'][0]['id'], 'one')
        self.assertEqual(catalog.resolve(), self.second)
        self.assertEqual(page['total'], 2)

    def test_untrusted_paths_cannot_expand_selected_scope(self):
        catalog = RunCatalog(self.root)
        for identity in ['..', '../two', '/two', 'two/../one', 'two\\other', 'two\x00']:
            with self.assertRaises(ValueError):
                catalog.resolve(identity)
        (self.root / 'alias').symlink_to(self.second, target_is_directory=True)
        with self.assertRaises(ValueError):
            catalog.resolve('alias')
        single = RunCatalog(self.first)
        self.assertEqual(single.resolve('one'), self.first)
        with self.assertRaises(ValueError):
            single.resolve('two')

    def test_catalog_never_changes_ledger_or_requires_mutable_lock(self):
        before = hashlib.sha256((self.first / 'events.sqlite3').read_bytes()).hexdigest()
        (self.first / '.supervisor.lock').touch(mode=0o400)
        self.assertFalse(RunCatalog(self.first).list()['runs'][0]['active'])
        self.assertEqual(before, hashlib.sha256((self.first / 'events.sqlite3').read_bytes()).hexdigest())

    def test_dashboard_status_projects_summary_instead_of_execution_receipt_state(self):
        with sqlite3.connect(self.first / 'events.sqlite3') as connection:
            connection.executemany('INSERT INTO state(key,value_json) VALUES(?,?)',
                [(f'execution_finished:{index}', json.dumps({'receipt': 'x' * 1000})) for index in range(2000)])
        result = run_status(self.first, dashboard=True)
        self.assertEqual(result['status'], 'stopped')
        self.assertEqual(result['event_count'], 1)
        self.assertLess(len(json.dumps(result)), 10000)
        self.assertFalse(any(key.startswith('execution_finished:') for key in result))

    def test_artifact_pages_preserve_chinese_and_emoji_at_byte_boundaries(self):
        original = '中文源码🙂abc🧪' * 10
        recorder = Recorder(self.first)
        ref = recorder.put_artifact(original.encode())
        recorder.close()
        for limit in (1, 2, 3, 7, 17):
            offset, parts = 0, []
            for _ in range(1000):
                page = artifact_page(self.first, ref['hash'], offset, limit)
                parts.append(page['content'])
                if page['next_offset'] is None:
                    break
                self.assertGreater(page['next_offset'], offset)
                offset = page['next_offset']
            self.assertEqual(''.join(parts), original)


class DashboardPlatformHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.one = make_run(self.root, 'one')
        self.two = make_run(self.root, 'two')
        self.controls = []
        self.server = create_dashboard(self.root, 0,
            lambda path: {'status': 'stopped', 'supervisor_active': False, 'label': path.name, 'budget': {'cost_usd': None}},
            lambda path, command: self.controls.append((path.name, command)) or 'queued-one')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def request(self, route, *, method='GET', body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            connection.request(method, route, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_local_assets_are_separate_and_do_not_need_inline_javascript(self):
        code, headers, page = self.request('/')
        self.assertEqual(code, 200)
        self.assertIn('operator-token', page.decode())
        self.assertIn("script-src 'self';", headers['Content-Security-Policy'])
        self.assertNotIn("script-src 'self' 'unsafe-inline'", headers['Content-Security-Policy'])
        self.assertIn("frame-src 'self' http://127.0.0.1:* http://localhost:*;", headers['Content-Security-Policy'])
        self.assertNotIn("frame-src 'self' http:;", headers['Content-Security-Policy'])
        self.assertNotIn('Cross-Origin-Embedder-Policy', headers)
        for route, content_type in [('/dashboard.css', 'text/css'), ('/dashboard.js', 'text/javascript'), ('/favicon.svg', 'image/svg+xml')]:
            code, headers, body = self.request(route)
            self.assertEqual(code, 200)
            self.assertTrue(headers['Content-Type'].startswith(content_type))
            self.assertGreater(len(body), 20)
        self.assertEqual(self.request('/../dashboard.py')[0], 404)

    def test_switching_runs_changes_reads_and_never_writes_a_control(self):
        self.assertEqual(self.request('/api/runs')[0], 200)
        for identity in ['one', 'two']:
            code, _, body = self.request('/api/status?' + urlencode({'run': identity}))
            self.assertEqual(code, 200)
            data = json.loads(body)
            self.assertEqual(data['label'], identity)
            self.assertIsNone(data['budget']['cost_usd'])
        self.assertEqual(self.controls, [])
        self.assertEqual(self.request('/api/status?run=one&run=two')[0], 400)
        self.assertEqual(self.request('/api/status?' + urlencode({'run': '../one'}))[0], 400)

    def test_program_request_identifiers_are_decoded_then_validated(self):
        with sqlite3.connect(self.one / 'events.sqlite3') as connection:
            connection.execute('INSERT INTO submissions VALUES(?,?,?,?)', ('player1', 'pending-one', 'digest',
                json.dumps({'request_id': 'pending-one', 'status': 'unknown'})))
        code, _, body = self.request('/api/programs/request%3Apending-one?run=one&actor=player1')
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)['program']['request_id'], 'pending-one')
        self.assertEqual(self.request('/api/programs/request%3A..%2Fone?run=one')[0], 400)

    def test_control_is_explicit_and_scoped_to_selected_run(self):
        _, _, body = self.request('/')
        token = re.search(r'<meta name="operator-token" content="([^"]+)">', body.decode()).group(1)
        headers = {'Content-Type': 'application/json', 'X-Control-Token': token}
        payload = json.dumps({'run': 'two', 'command': 'stop'})
        code, _, response = self.request('/api/control', method='POST', body=payload, headers=headers)
        self.assertEqual(code, 202)
        self.assertEqual(json.loads(response)['state'], 'queued')
        self.assertEqual(self.controls, [('two', 'stop')])
        self.assertEqual(self.request('/api/control', method='POST', body=json.dumps({'run': '../one', 'command': 'stop'}), headers=headers)[0], 400)
        self.assertEqual(self.controls, [('two', 'stop')])

    def test_control_accepts_mismatched_port_ssh_tunnel_origin_and_rejects_foreign_origin(self):
        _, _, body = self.request('/')
        token = re.search(r'<meta name="operator-token" content="([^"]+)">', body.decode()).group(1)
        payload = json.dumps({'run': 'one', 'command': 'pause'})
        tunnel_headers = {
            'Host': '127.0.0.1:18896',
            'Origin': 'http://127.0.0.1:18896',
            'Content-Type': 'application/json',
            'X-Control-Token': token,
        }
        code, _, response = self.request('/api/control', method='POST', body=payload, headers=tunnel_headers)
        self.assertEqual(code, 202, response)
        self.assertEqual(self.controls, [('one', 'pause')])

        foreign_headers = {
            'Host': '127.0.0.1:18896',
            'Origin': 'http://evil.example:18896',
            'Content-Type': 'application/json',
            'X-Control-Token': token,
        }
        self.assertEqual(self.request('/api/control', method='POST', body=payload, headers=foreign_headers)[0], 403)
        self.assertEqual(self.controls, [('one', 'pause')])

    def test_world_image_zero_width_returns_400_and_never_grows_locks(self):
        before = len(dashboard_module._WORLD_IMAGE_LOCKS)
        code, _, _ = self.request('/api/world-image?run=one&w=0&d=160')
        self.assertEqual(code, 400)
        code_meta, _, _ = self.request('/api/world-meta?run=one&w=999&d=160')
        self.assertEqual(code_meta, 400)
        self.assertEqual(len(dashboard_module._WORLD_IMAGE_LOCKS), before)

    def test_report_download_preserves_original_bytes_and_refuses_symlinks(self):
        reports = self.one / 'reports'
        reports.mkdir()
        raw = b'{"unknown_cost":null,"diagnostic_only":true}\n'
        (reports / 'report.json').write_bytes(raw)
        code, headers, body = self.request('/download/report.json?run=one')
        self.assertEqual(code, 200)
        self.assertEqual(body, raw)
        self.assertIn('attachment', headers['Content-Disposition'])
        (reports / 'report.json').unlink()
        (reports / 'report.json').symlink_to(self.two / 'manifest.json')
        self.assertEqual(self.request('/download/report.json?run=one')[0], 400)

    def test_http11_keepalive_gzip_and_static_caching(self):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            connection.request('GET', '/', headers={'Accept-Encoding': 'gzip'})
            resp1 = connection.getresponse()
            body1 = resp1.read()
            self.assertEqual(resp1.status, 200)
            self.assertEqual(resp1.version, 11)
            self.assertEqual(resp1.getheader('Cache-Control'), 'no-store')
            self.assertEqual(resp1.getheader('Content-Encoding'), 'gzip')
            html_text = gzip.decompress(body1).decode('utf-8')
            css_match = re.search(r'href="(/dashboard\.css\?v=[a-f0-9]+)"', html_text)
            js_match = re.search(r'src="(/dashboard\.js\?v=[a-f0-9]+)"', html_text)
            self.assertIsNotNone(css_match)
            self.assertIsNotNone(js_match)

            # Reuse same HTTP/1.1 connection for versioned JS with gzip and ETag/304.
            connection.request('GET', js_match.group(1), headers={'Accept-Encoding': 'gzip'})
            resp2 = connection.getresponse()
            body2 = resp2.read()
            self.assertEqual(resp2.status, 200)
            self.assertEqual(resp2.getheader('Content-Encoding'), 'gzip')
            self.assertIn('immutable', resp2.getheader('Cache-Control'))
            etag = resp2.getheader('ETag')
            self.assertTrue(etag)
            self.assertGreater(len(gzip.decompress(body2)), len(body2))

            connection.request('GET', js_match.group(1), headers={'If-None-Match': etag, 'Accept-Encoding': 'gzip'})
            resp3 = connection.getresponse()
            body3 = resp3.read()
            self.assertEqual(resp3.status, 304)
            self.assertEqual(body3, b'')

            # Unversioned JS falls back to revalidation caching.
            connection.request('GET', '/dashboard.css', headers={'Accept-Encoding': 'gzip'})
            resp4 = connection.getresponse()
            resp4.read()
            self.assertEqual(resp4.status, 200)
            self.assertEqual(resp4.getheader('Cache-Control'), 'private, no-cache')

            # API JSON responses >= 1 KiB compress cleanly while remaining no-store.
            rec = Recorder(self.one)
            try:
                for _ in range(15):
                    rec.append('bot_chat', {'message': 'hello ' * 40}, actor_id='player1', source='client')
            finally:
                rec.close()
            connection.request('GET', '/api/events?run=one&limit=20', headers={'Accept-Encoding': 'gzip'})
            resp5 = connection.getresponse()
            body5 = resp5.read()
            self.assertEqual(resp5.status, 200)
            self.assertEqual(resp5.getheader('Cache-Control'), 'no-store')
            self.assertEqual(resp5.getheader('Content-Encoding'), 'gzip')
            self.assertIn('events', json.loads(gzip.decompress(body5)))
        finally:
            connection.close()


class WorldImageCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_world_image_cache_never_writes_into_run_dir(self):
        # The dashboard must remain strictly read-only with respect to run_dir
        # (never mutating run_dir/reports or run_dir/renders) and cache atomically
        # in an external bounded directory.
        run = make_run(self.root, 'image')
        world = run / 'world'
        world.mkdir()
        external_cache = self.root / 'ext-render-cache'
        manifest = json.loads((run / 'manifest.json').read_text())
        manifest['config']['server'] = {'world_dir': str(world)}
        (run / 'manifest.json').write_text(json.dumps(manifest))
        with patch.dict(os.environ, {'MC_DASHBOARD_RENDER_CACHE_DIR': str(external_cache)}), \
             patch('minecraft_harness.dashboard.world_fingerprint',
                   return_value={'sha256': 'fingerprint'}), \
             patch('minecraft_harness.dashboard.render_world',
                   side_effect=lambda path, png, **kwargs: (png.write_bytes(b'PNG'), {'projection': {'ok': True}})[1]):
            png, metadata = world_image(run)
        self.assertEqual(png, b'PNG')
        self.assertEqual(metadata['view']['width'], 160)
        self.assertFalse((run / 'reports').exists())
        self.assertFalse((run / 'renders').exists())
        self.assertTrue(list(external_cache.glob('*world_render_mesh_160.png')))
        self.assertTrue(list(external_cache.glob('*world_render_mesh_160.json')))

    def test_world_image_validates_bounds_before_lock_insertion_and_bounds_lock_lru(self):
        run = make_run(self.root, 'bounds')
        world = run / 'world'
        world.mkdir()
        manifest = json.loads((run / 'manifest.json').read_text())
        manifest['config']['server'] = {'world_dir': str(world)}
        (run / 'manifest.json').write_text(json.dumps(manifest))
        with patch.object(dashboard_module, '_WORLD_IMAGE_LOCKS', dashboard_module.OrderedDict()):
            for bad_kwargs in ({'width': 0}, {'depth': 0}, {'width': 15}, {'depth': 257}, {'width': True}, {'center': (30_000_001, 0)}):
                with self.assertRaises(ValueError):
                    world_image(run, **bad_kwargs)
            self.assertEqual(len(dashboard_module._WORLD_IMAGE_LOCKS), 0)
            for idx in range(dashboard_module._WORLD_IMAGE_MAX_LOCKS + 20):
                dashboard_module._get_world_image_lock(('run', 'mesh', f's{idx}'))
            self.assertLessEqual(len(dashboard_module._WORLD_IMAGE_LOCKS), dashboard_module._WORLD_IMAGE_MAX_LOCKS)

    def test_world_image_ttl_cache_avoids_rerender_on_burst(self):
        run = make_run(self.root, 'ttl')
        world = run / 'world'
        world.mkdir()
        external_cache = self.root / 'ext-ttl-cache'
        manifest = json.loads((run / 'manifest.json').read_text())
        manifest['config']['server'] = {'world_dir': str(world)}
        (run / 'manifest.json').write_text(json.dumps(manifest))
        calls = {'fp': 0, 'render': 0}

        def fake_fp(*args, **kwargs):
            calls['fp'] += 1
            return {'sha256': f'fp-{calls["fp"]}'}

        def fake_render(path, png, **kwargs):
            calls['render'] += 1
            png.write_bytes(b'PNG')
            return {'projection': {'ok': True}}

        with patch.dict(os.environ, {'MC_DASHBOARD_RENDER_CACHE_DIR': str(external_cache), 'MC_DASHBOARD_WORLD_CACHE_TTL_S': '30'}), \
             patch('minecraft_harness.dashboard.world_fingerprint', side_effect=fake_fp), \
             patch('minecraft_harness.dashboard.render_world', side_effect=fake_render):
            png1, _ = world_image(run)
            png2, _ = world_image(run)
        self.assertEqual(png1, b'PNG')
        self.assertEqual(png2, b'PNG')
        self.assertEqual(calls, {'fp': 1, 'render': 1})

    def test_dashboard_js_fixes_chat_clear_omissions_and_viewer_sandbox(self):
        js_path = Path(__file__).resolve().parents[1] / 'src' / 'minecraft_harness' / 'static' / 'dashboard.js'
        source = js_path.read_text(encoding='utf-8')
        chat_idx = source.index('function renderFigChat()')
        self.assertIn('body.replaceChildren();', source[chat_idx:chat_idx + 220])
        self.assertNotIn('number(value) > 0', source)
        self.assertIn('(num(value) || 0) > 0', source)
        self.assertIn("frame.setAttribute('sandbox'", source)

    def test_display_prices_cli_loader_and_overview_endpoint(self):
        import urllib.request
        from minecraft_harness.cli import _load_display_prices
        from minecraft_harness.dashboard import create_dashboard
        from minecraft_harness.recorder import Recorder
        cfg_path = Path(__file__).resolve().parents[1] / 'configs' / 'paper' / 'minecraft-paper-zhizengzeng-deepseek-v41-flash.yaml'
        rates = _load_display_prices(cfg_path)
        self.assertEqual(rates, {'input': 0.30, 'cached_input': 0.006, 'output': 1.20})
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            rec = Recorder(run)
            (run / 'manifest.json').write_text(json.dumps({'config': {'experiment': {'name': 'dp-test'}, 'budgets': {'wall_time_minutes': 1}}}), encoding='utf-8')
            rec.append('model_usage', {
                'normalized_usage': {
                    'usage_version': 'usage-v2',
                    'input_tokens': 1_000_000,
                    'reported_input_tokens': 1_000_000,
                    'cached_input_tokens': 0,
                    'noncached_input_tokens': 1_000_000,
                    'cached_input_included': True,
                    'output_tokens': 0,
                    'reported_output_tokens': 0,
                    'reasoning_tokens': 0,
                    'visible_output_tokens': 0,
                    'reasoning_included_in_output': True,
                },
                'cost': {'cost_usd': None, 'complete': False},
            }, actor_id='player1')
            rec.close()
            server = create_dashboard(run, 0, lambda p: {'status': 'running'}, lambda p, c: 'id', display_prices=rates)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/api/overview', timeout=5) as resp:
                    payload = json.loads(resp.read().decode('utf-8'))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
            self.assertTrue(payload['completeness']['pricing_configured'])
            self.assertTrue(payload['completeness']['display_prices_active'])
            self.assertEqual(payload['costs']['cost_source'], 'display_prices')
            self.assertAlmostEqual(payload['costs']['cost_usd'], 0.30, places=9)

    def test_v2_readonly_apis_mojang_textures_and_viewer_proxy_csp_isolation(self):
        # Set up a team memory file and mock viewers in status provider
        one = make_run(self.root, 'one')
        team_dir = one / 'memory' / 'team'
        team_dir.mkdir(parents=True)
        (team_dir / 'plan.md').write_text('# Plan\nPortal (40, 64, 50)\n', encoding='utf-8')
        server = create_dashboard(
            self.root, 0,
            lambda path: {'status': 'running', 'supervisor_active': False, 'viewers': {'player1': 34141}},
            lambda path, cmd: 'queued',
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def req(route, headers=None):
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=15)
                try:
                    conn.request('GET', route, headers=headers or {})
                    resp = conn.getresponse()
                    return resp.status, dict(resp.getheaders()), resp.read()
                finally:
                    conn.close()

            # Strict DENY preserved on /
            code, hdrs, _ = req('/?run=one')
            self.assertEqual(code, 200)
            self.assertEqual(hdrs['X-Frame-Options'], 'DENY')
            self.assertIn("frame-ancestors 'none'", hdrs['Content-Security-Policy'])

            # New read-only API endpoints
            for ep in ['/api/memory?run=one', '/api/llm-health?run=one', '/api/live-hud?run=one', '/api/observer/notes?run=one']:
                c, _, b = req(ep)
                self.assertEqual(c, 200, ep)
                self.assertIsInstance(json.loads(b), dict)

            c, _, b = req('/api/memory/file?run=one&scope=team&path=plan.md')
            self.assertEqual(c, 200)
            self.assertIn('Portal', json.loads(b)['content'])
            self.assertEqual(req('/api/memory/file?run=one&scope=team&path=../manifest.json')[0], 400)

            # Viewer proxy HTML + shared /viewer-assets/* (including large gzipped worker.js & blocksStates)
            vc, vhdrs, vbody = req('/viewer-proxy/player1/?run=one')
            self.assertEqual(vc, 200)
            self.assertEqual(vhdrs['X-Frame-Options'], 'SAMEORIGIN')
            self.assertIn("frame-ancestors 'self'", vhdrs['Content-Security-Policy'])
            self.assertIn("connect-src 'self' ws://127.0.0.1:* ws://localhost:*;", vhdrs['Content-Security-Policy'])
            self.assertNotIn("ws://[::1]:*", vhdrs['Content-Security-Policy'])
            self.assertIn(b'/viewer.css?v=', vbody)
            self.assertIn(b'/viewer-client.js?v=', vbody)
            self.assertIn(b'/viewer-assets/index.js', vbody)
            self.assertEqual(req('/viewer-proxy/unknown/?run=one')[0], 404)

            ic, ihdrs, ibody = req('/viewer-assets/index.js')
            if dashboard_module._prismarine_public_dir() is not None:
                self.assertEqual(ic, 200, ibody[:200])
                self.assertIn(b'/viewer-assets/index.js?v=', vbody)
                self.assertEqual(ihdrs.get('Cache-Control'), 'private, no-cache')
                idx_ver = ihdrs['ETag'].strip('"')
                ic_v, ihdrs_v, _ = req(f'/viewer-assets/index.js?v={idx_ver}')
                self.assertEqual(ic_v, 200)
                self.assertIn('immutable', ihdrs_v.get('Cache-Control', ''))
                self.assertIn(b'__MC_VIEWER_BOOT__', ibody)
                self.assertIn(b'Vec3:', ibody)
                self.assertIn(b'/viewer-assets/worker.js?v=', ibody)
                self.assertEqual(ibody.count(b'for(let i=-64;i<320;i+=16)'), 2)
                self.assertIn(b'constructor(t,e=1)', ibody)
                self.assertIn(b't.parent&&i[t.parent]', ibody)
                self.assertIn(b'Object.values(r.textures||{})[0]', ibody)
                self.assertIn(b'e==="default"?Object.values(r.textures||{})[0]:null', ibody)
                self.assertIn(b'mcFallbackEntity', ibody)
                self.assertNotIn(b'const a=new n.Mesh', ibody)
                self.assertIn(b'Object.assign(new n.Mesh(i,r),{userData:{mcFallbackEntity:', ibody)
                self.assertNotIn(b'color:16711935', ibody)
                node_bin = shutil.which('node')
                if node_bin:
                    m8773 = re.search(rb'8773:\(t,e,i\)=>\{(.*?)\},823:', ibody)
                    self.assertIsNotNone(m8773, 'module 8773 not found in patched index.js')
                    mod_body = m8773.group(1).decode('utf-8')
                    script = (
                        'const mod = { exports: {} };\n'
                        'const req = (id) => {\n'
                        '  if (id === 8964) return {\n'
                        '    BoxGeometry: class { translate() {} },\n'
                        '    MeshBasicMaterial: class { constructor(o) { Object.assign(this, o); } },\n'
                        '    MeshLambertMaterial: class { constructor(o) { Object.assign(this, o); } },\n'
                        '    Mesh: class { constructor(g, m) { this.geometry = g; this.material = m; } },\n'
                        '    Texture: class {}, SpriteMaterial: class {}, Sprite: class { constructor() { this.position = { y: 0 }; } },\n'
                        '  };\n'
                        '  if (id === 484) return { Tween: class { to() { return this; } start() {} } };\n'
                        '  if (id === 823) return function MockEntity(ver, name) {\n'
                        '    if (name === "item") throw new Error("Unknown entity item");\n'
                        '    this.mesh = { kind: "real_entity", ver, name, children: [], add(c) { this.children.push(c); } };\n'
                        '  };\n'
                        '  if (id === 9505) return { dispose3() {} };\n'
                        '  if (id === 7793) return { createCanvas: () => ({ getContext: () => ({ fillText() {} }) }) };\n'
                        '  throw new Error("unexpected require " + id);\n'
                        '};\n'
                        f'((t,e,i)=>{{{mod_body}}})(mod, mod.exports, req);\n'
                        'const scene = { items: [], add(x) { this.items.push(x); }, remove() {} };\n'
                        'const ents = new mod.exports.Entities(scene);\n'
                        'ents.update({ id: 1, name: "husk", width: 0.6, height: 1.95 });\n'
                        'ents.update({ id: 2, name: "item", width: 0.25, height: 0.25 });\n'
                        'console.log(JSON.stringify({ e1: ents.entities[1], e2Fallback: ents.entities[2]?.userData?.mcFallbackEntity }));\n'
                    )
                    res = subprocess.run([node_bin, '-e', script], capture_output=True, text=True, check=True)
                    out = json.loads(res.stdout.strip().splitlines()[-1])
                    self.assertEqual(out['e1']['kind'], 'real_entity')
                    self.assertEqual(out['e1']['ver'], '1.16.4')
                    self.assertEqual(out['e1']['name'], 'husk')
                    self.assertNotIn('userData', out['e1'])
                    self.assertEqual(out['e2Fallback'], 'item')

                    m823 = re.search(rb'823:\(t,e,i\)=>\{(.*?)\},1644:', ibody)
                    m628 = re.search(rb',628:(t=>\{"use strict";t\.exports=JSON\.parse\(\'.*?\'\)\})\},e=\{\};', ibody)
                    self.assertIsNotNone(m823, 'module 823 not found in patched index.js')
                    self.assertIsNotNone(m628, 'module 628 not found in patched index.js')
                    mod823_body = m823.group(1).decode('utf-8')
                    mod628_expr = m628.group(1).decode('utf-8')
                    entity_script = (
                        'globalThis.THREE = {\n'
                        '  Euler: class { constructor(x=0,y=0,z=0){ this.x=x; this.y=y; this.z=z; } },\n'
                        '  Vector3: class {\n'
                        '    constructor(x=0,y=0,z=0){ this.x=x; this.y=y; this.z=z; }\n'
                        '    applyEuler(){ return this; }\n'
                        '    sub(v){ this.x-=v.x; this.y-=v.y; this.z-=v.z; return this; }\n'
                        '    add(v){ this.x+=v.x; this.y+=v.y; this.z+=v.z; return this; }\n'
                        '  },\n'
                        '  Bone: class { constructor(){ this.position={x:0,y:0,z:0}; this.rotation={x:0,y:0,z:0}; this.children=[]; } add(...xs){ this.children.push(...xs); } },\n'
                        '  Skeleton: class { constructor(bones){ this.bones=bones; } },\n'
                        '  BufferGeometry: class { constructor(){ this.attrs={}; } setAttribute(k,v){ this.attrs[k]=v; } setIndex(idx){ this.index=idx; } },\n'
                        '  Float32BufferAttribute: class { constructor(arr, itemSize){ this.array=arr; this.itemSize=itemSize; } },\n'
                        '  Uint16BufferAttribute: class { constructor(arr, itemSize){ this.array=arr; this.itemSize=itemSize; } },\n'
                        '  MeshLambertMaterial: class { constructor(o){ Object.assign(this, o); } },\n'
                        '  SkinnedMesh: class { constructor(geo, mat){ this.geometry=geo; this.material=mat; this.scale={ set(x,y,z){ this.x=x; this.y=y; this.z=z; } }; this.children=[]; } add(...xs){ this.children.push(...xs); } bind(sk){ this.skeleton=sk; } },\n'
                        '  Object3D: class { constructor(){ this.children=[]; } add(x){ this.children.push(x); } },\n'
                        '  NearestFilter: 1003,\n'
                        '  RepeatWrapping: 1000,\n'
                        '};\n'
                        'const mod628 = { exports: {} };\n'
                        f'({mod628_expr})(mod628);\n'
                        'let loadedTex = [];\n'
                        'const texLoader = { loadTexture(url, cb){ loadedTex.push(url); cb({ magFilter:0, minFilter:0, flipY:true, wrapS:0, wrapT:0 }); } };\n'
                        'const mod823 = { exports: {} };\n'
                        'const req823 = (id) => {\n'
                        '  if (id === 628) return mod628.exports;\n'
                        '  if (id === 2281 || id === 3225) return texLoader;\n'
                        '  throw new Error("unexpected require " + id);\n'
                        '};\n'
                        f'((t,e,i)=>{{{mod823_body}}})(mod823, mod823.exports, req823);\n'
                        'const Entity = mod823.exports;\n'
                        'const names = ["zombie","husk","sheep","llama_spit","player","creeper","villager","zombie_villager","horse","cat"];\n'
                        'const results = {};\n'
                        'for (const name of names) {\n'
                        '  loadedTex = [];\n'
                        '  const ent = new Entity("1.16.4", name, {});\n'
                        '  const meshes = ent.mesh.children.map((m) => {\n'
                        '    const uvs = m.geometry.attrs.uv.array;\n'
                        '    let minV = Infinity, maxV = -Infinity;\n'
                        '    for (let k = 1; k < uvs.length; k += 2) {\n'
                        '      if (uvs[k] < minV) minV = uvs[k];\n'
                        '      if (uvs[k] > maxV) maxV = uvs[k];\n'
                        '    }\n'
                        '    return { minV, maxV };\n'
                        '  });\n'
                        '  results[name] = { meshCount: meshes.length, textures: loadedTex.slice(), meshes };\n'
                        '}\n'
                        'console.log(JSON.stringify(results));\n'
                    )
                    ent_res = subprocess.run([node_bin, '-'], input=entity_script, capture_output=True, text=True, check=True)
                    ent_out = json.loads(ent_res.stdout.strip().splitlines()[-1])
                    for zname in ('zombie', 'husk'):
                        self.assertEqual(ent_out[zname]['meshCount'], 1, zname)
                        self.assertEqual(ent_out[zname]['meshes'][0]['minV'], 0, zname)
                        self.assertLessEqual(ent_out[zname]['meshes'][0]['maxV'], 0.5001, zname)
                        self.assertGreaterEqual(ent_out[zname]['meshes'][0]['maxV'], 0.499, zname)
                    self.assertEqual(ent_out['sheep']['meshCount'], 2)
                    self.assertIn('/viewer-assets/textures/1.16.4/entity/sheep/sheep_fur.png', ent_out['sheep']['textures'])
                    self.assertIn('/viewer-assets/textures/1.16.4/entity/sheep/sheep.png', ent_out['sheep']['textures'])
                    sheep_fur_idx = ent_out['sheep']['textures'].index('/viewer-assets/textures/1.16.4/entity/sheep/sheep_fur.png')
                    sheep_sheared_idx = ent_out['sheep']['textures'].index('/viewer-assets/textures/1.16.4/entity/sheep/sheep.png')
                    self.assertEqual(ent_out['sheep']['meshes'][sheep_sheared_idx]['maxV'], 1.0)
                    self.assertGreater(ent_out['sheep']['meshes'][sheep_fur_idx]['maxV'], 1.8)
                    self.assertEqual(ent_out['llama_spit']['meshCount'], 1)
                    self.assertAlmostEqual(ent_out['llama_spit']['meshes'][0]['maxV'], 0.125, places=5)
                    self.assertEqual(ent_out['player']['meshCount'], 1)
                    self.assertEqual(ent_out['creeper']['meshCount'], 1)
                    self.assertEqual(ent_out['villager']['meshCount'], 1)
                    self.assertEqual(ent_out['villager']['textures'], ['/viewer-assets/textures/1.16.4/entity/villager/villager.png'])
                    self.assertEqual(ent_out['zombie_villager']['meshCount'], 1)
                    self.assertEqual(ent_out['zombie_villager']['textures'], ['/viewer-assets/textures/1.16.4/entity/zombie_villager/zombie_villager.png'])
                    self.assertEqual(ent_out['horse']['meshCount'], 1)
                    self.assertEqual(ent_out['cat']['meshCount'], 1)
                wc, whdrs, wbody = req('/viewer-assets/worker.js', headers={'Accept-Encoding': 'gzip'})
                self.assertEqual(wc, 200)
                self.assertEqual(whdrs.get('Content-Encoding'), 'gzip')
                self.assertLess(len(wbody), 6 * 1024 * 1024)
                wraw = gzip.decompress(wbody)
                self.assertIn(b'i&&i.sections[(i.co||0)+Math.floor(a/16)]', wraw)
                self.assertIn(b'l&&l.sections[(l.co||0)+Math.floor(n/16)]', wraw)
                self.assertNotIn(b'i.sections[Math.floor(a/16)]', wraw)
                bc, bhdrs, bbody = req('/viewer-assets/blocksStates/1.20.1.json', headers={'Accept-Encoding': 'gzip'})
                self.assertEqual(bc, 200)
                self.assertEqual(bhdrs.get('Content-Encoding'), 'gzip')
                self.assertIn(b'"', gzip.decompress(bbody)[:64])
                bc21, bhdrs21, bbody21 = req('/viewer-assets/blocksStates/1.21.1.json', headers={'Accept-Encoding': 'gzip'})
                self.assertEqual(bc21, 200)
                self.assertEqual(bhdrs21.get('Content-Encoding'), 'gzip')
                self.assertIn(b'short_grass', gzip.decompress(bbody21))
                txc, _, txbody = req('/viewer-assets/textures/1.20.1.png')
                self.assertEqual(txc, 200)
                self.assertTrue(txbody.startswith(b'\x89PNG'))
                txc21, _, txbody21 = req('/viewer-assets/textures/1.21.1.png')
                self.assertEqual(txc21, 200)
                self.assertTrue(txbody21.startswith(b'\x89PNG'))
                for skin in ('steve', 'alex', 'ari', 'kai'):
                    sc, _, sbody = req(f'/viewer-assets/textures/1.20.1/entity/player/wide/{skin}.png')
                    self.assertEqual(sc, 200)
                    self.assertTrue(sbody.startswith(b'\x89PNG'))
                pc, _, _ = req('/viewer-proxy/player1/blocksStates/1.20.1.json', headers={'Accept-Encoding': 'gzip'})
                self.assertEqual(pc, 200)
            vc_js, _, vc_js_body = req('/viewer-client.js')
            self.assertEqual(vc_js, 200)
            self.assertIn(b'applyPlayerSkinAndTag', vc_js_body)
            self.assertIn(b'(1 / 16) * 0.9', vc_js_body)
            self.assertIn(b'entity/player/wide/kai.png', vc_js_body)
            self.assertIn(b"type: 'version', version", vc_js_body)
            self.assertIn(b'magma_block', vc_js_body)
            self.assertIn(b'THREE.Fog', vc_js_body)
            self.assertIn(b'end_crystal', vc_js_body)
            self.assertIn(b'droppedItem', vc_js_body)
            self.assertIn(b'itemTexturePending', vc_js_body)
            self.assertIn(b'mcDisposed', vc_js_body)
            self.assertIn(b'computeEnvTag', vc_js_body)
            sig_line = next(ln for ln in vc_js_body.decode('utf-8').splitlines() if 'const sig = JSON.stringify(' in ln)
            self.assertNotIn('hud.timeOfDay', sig_line)
            self.assertNotIn('s8 实测槽位快照'.encode('utf-8'), vc_js_body)

            djs_code, _, djs_body = req('/dashboard.js')
            self.assertEqual(djs_code, 200)
            self.assertIn(b'livePendingInv', djs_body)
            self.assertIn(b'syncSingleLiveFrame', djs_body)

            vc_css, _, vc_css_body = req('/viewer.css')
            self.assertEqual(vc_css, 200)
            self.assertIn(b'body.inv-open', vc_css_body)
            self.assertIn(b'.mc-mojang-slot .abbr', vc_css_body)
            self.assertIn(b'.v-hurt-flash', vc_css_body)
            self.assertGreaterEqual(server._connections._initial_value, 256)
            self.assertIn(req('/viewer-assets/../dashboard.py')[0], (400, 404))

            # Mojang dual-version texture route & traversal guard
            if dashboard_module._prismarine_public_dir() is not None:
                for tex_rel in (
                    'items/diamond_pickaxe.png',
                    'blocks/magma.png',
                    'blocks/tuff_bricks.png',
                    'items/compass_16.png',
                    'gui/container/inventory.png',
                ):
                    tc, thdrs, tpng = req(f'/mc-textures/{tex_rel}')
                    self.assertEqual(tc, 200, tex_rel)
                    self.assertTrue(thdrs['Content-Type'].startswith('image/png'), tex_rel)
                    self.assertTrue(tpng.startswith(b'\x89PNG'), tex_rel)
            self.assertIn(req('/mc-textures/../../etc/passwd')[0], (400, 404))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


class DashboardLanReadOnlyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.one = make_run(self.root, 'one')
        self.controls = []

    def _request(self, host, port, route, *, method='GET', body=None, headers=None):
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request(method, route, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_validate_bind_host_allows_loopback_and_private_and_rejects_wildcard_or_public(self):
        self.assertEqual(_validate_bind_host('127.0.0.1'), ('127.0.0.1', True))
        self.assertEqual(_validate_bind_host('localhost'), ('127.0.0.1', True))
        self.assertEqual(_validate_bind_host('192.168.1.237'), ('192.168.1.237', False))
        self.assertEqual(_validate_bind_host('10.0.0.5'), ('10.0.0.5', False))
        for bad in ('0.0.0.0', '::', '8.8.8.8', '125.35.101.133', 'evil.com'):
            with self.assertRaises(ValueError, msg=bad):
                _validate_bind_host(bad)

    def test_read_only_loopback_hides_token_and_blocks_control(self):
        server = create_dashboard(
            self.root, 0,
            lambda path: {'status': 'running', 'supervisor_active': False, 'viewers': {'player1': 34141}},
            lambda path, cmd: self.controls.append((path.name, cmd)) or 'queued',
            read_only=True,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            code, _, body = self._request('127.0.0.1', server.server_port, '/')
            self.assertEqual(code, 200)
            self.assertIn('<meta name="operator-token" content="">', body.decode())
            self.assertEqual(self._request('127.0.0.1', server.server_port, '/api/overview?run=one')[0], 200)
            pcode, _, pbody = self._request(
                '127.0.0.1', server.server_port, '/api/control',
                method='POST',
                body=json.dumps({'run': 'one', 'command': 'stop'}),
                headers={'Content-Type': 'application/json', 'X-Control-Token': 'anything'},
            )
            self.assertEqual(pcode, 403)
            self.assertIn('read-only', pbody.decode())
            self.assertEqual(self.controls, [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_private_lan_bind_forces_read_only_updates_csp_and_rejects_spoofed_host(self):
        lan_ip = '192.168.1.237'
        try:
            server = create_dashboard(
                self.root, 0,
                lambda path: {'status': 'running', 'supervisor_active': False, 'viewers': {'player1': 34141}},
                lambda path, cmd: self.controls.append((path.name, cmd)) or 'queued',
                host=lan_ip,
                read_only=False,
            )
        except OSError as exc:
            if exc.errno == errno.EADDRNOTAVAIL:
                self.skipTest(f'{lan_ip} not bound on this host')
            raise
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_port
            code, hdrs, body = self._request(lan_ip, port, '/', headers={'Host': f'{lan_ip}:{port}'})
            self.assertEqual(code, 200)
            self.assertIn('<meta name="operator-token" content="">', body.decode())
            self.assertIn(f'http://{lan_ip}:*', hdrs['Content-Security-Policy'])

            vcode, vhdrs, _ = self._request(lan_ip, port, '/viewer-proxy/player1/?run=one',
                                            headers={'Host': f'{lan_ip}:{port}'})
            self.assertEqual(vcode, 200)
            self.assertIn(f'ws://{lan_ip}:*', vhdrs['Content-Security-Policy'])

            pcode, _, pbody = self._request(
                lan_ip, port, '/api/control',
                method='POST',
                body=json.dumps({'run': 'one', 'command': 'stop'}),
                headers={
                    'Host': f'{lan_ip}:{port}',
                    'Origin': f'http://{lan_ip}:{port}',
                    'Content-Type': 'application/json',
                    'X-Control-Token': 'forged',
                },
            )
            self.assertEqual(pcode, 403)
            self.assertIn('read-only', pbody.decode())
            self.assertEqual(self.controls, [])

            spoof_code, _, _ = self._request(lan_ip, port, '/', headers={'Host': 'evil.com'})
            self.assertEqual(spoof_code, 403)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_live_report_terminal_fast_path_and_fallback(self):
        import minecraft_harness.observer.report as report_module

        server = create_dashboard(
            self.root, 0,
            lambda path: {'status': 'stopped', 'supervisor_active': False, 'label': path.name},
            lambda path, cmd: 'queued',
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1) Finalized report newer than events.sqlite3 -> fast path without build_report()
            reports_dir = self.one / 'reports'
            reports_dir.mkdir(parents=True, exist_ok=True)
            report_path = reports_dir / 'report.json'
            terminal_doc = {'run_id': 'one', 'run_status': 'stopped', 'sentinel': 'fast'}
            report_path.write_text(json.dumps(terminal_doc), encoding='utf-8')
            db_mtime = (self.one / 'events.sqlite3').stat().st_mtime_ns
            future_ns = db_mtime + 5_000_000_000
            os.utime(report_path, ns=(future_ns, future_ns))

            with patch.object(report_module, 'build_report', side_effect=AssertionError('should not call build_report')) as mock_build:
                code, _, body = self._request('127.0.0.1', server.server_port, '/api/live-report?run=one')
                self.assertEqual(code, 200)
                payload = json.loads(body)
                self.assertTrue(payload['available'])
                self.assertEqual(payload['report']['sentinel'], 'fast')
                mock_build.assert_not_called()

            # 2) Non-terminal report ('running') on run 'two' -> falls back to build_report()
            two = make_run(self.root, 'two', '2026-10-22T00:00:00+00:00')
            reports_two = two / 'reports'
            reports_two.mkdir(parents=True, exist_ok=True)
            rp_two = reports_two / 'report.json'
            rp_two.write_text(json.dumps({'run_id': 'two', 'run_status': 'running', 'sentinel': 'stale'}), encoding='utf-8')
            db2_mtime = (two / 'events.sqlite3').stat().st_mtime_ns
            os.utime(rp_two, ns=(db2_mtime + 5_000_000_000, db2_mtime + 5_000_000_000))

            with patch.object(report_module, 'build_report', return_value={'run_id': 'two', 'run_status': 'running', 'sentinel': 'built'}) as mock_build:
                code, _, body = self._request('127.0.0.1', server.server_port, '/api/live-report?run=two')
                self.assertEqual(code, 200)
                payload = json.loads(body)
                self.assertTrue(payload['available'])
                self.assertEqual(payload['report']['sentinel'], 'built')
                mock_build.assert_called_once()

            # 3) Terminal report OLDER than events.sqlite3-wal -> falls back to build_report()
            three = make_run(self.root, 'three', '2026-10-23T00:00:00+00:00')
            reports_three = three / 'reports'
            reports_three.mkdir(parents=True, exist_ok=True)
            rp_three = reports_three / 'report.json'
            rp_three.write_text(json.dumps({'run_id': 'three', 'run_status': 'stopped', 'sentinel': 'old'}), encoding='utf-8')
            db3_mtime = (three / 'events.sqlite3').stat().st_mtime_ns
            os.utime(rp_three, ns=(db3_mtime, db3_mtime))
            wal_three = three / 'events.sqlite3-wal'
            wal_three.write_bytes(b'wal')
            os.utime(wal_three, ns=(db3_mtime + 10_000_000_000, db3_mtime + 10_000_000_000))

            with patch.object(report_module, 'build_report', return_value={'run_id': 'three', 'run_status': 'stopped', 'sentinel': 'rebuilt'}) as mock_build:
                code, _, body = self._request('127.0.0.1', server.server_port, '/api/live-report?run=three')
                self.assertEqual(code, 200)
                payload = json.loads(body)
                self.assertTrue(payload['available'])
                self.assertEqual(payload['report']['sentinel'], 'rebuilt')
                mock_build.assert_called_once()

            # 4) Terminal report 1s older than events.sqlite3 + empty 0-byte future WAL, matching event_count -> fast path
            four = make_run(self.root, 'four', '2026-10-24T00:00:00+00:00')
            reports_four = four / 'reports'
            reports_four.mkdir(parents=True, exist_ok=True)
            rp_four = reports_four / 'report.json'
            rp_four.write_text(json.dumps({'run_id': 'four', 'run_status': 'stopped', 'event_count': 1, 'sentinel': 'race_ok'}), encoding='utf-8')
            db4_mtime = (four / 'events.sqlite3').stat().st_mtime_ns
            os.utime(rp_four, ns=(db4_mtime - 1_000_000_000, db4_mtime - 1_000_000_000))
            wal_four = four / 'events.sqlite3-wal'
            wal_four.write_bytes(b'')
            os.utime(wal_four, ns=(db4_mtime + 10_000_000_000, db4_mtime + 10_000_000_000))

            with patch.object(report_module, 'build_report', side_effect=AssertionError('should not call build_report')) as mock_build:
                code, _, body = self._request('127.0.0.1', server.server_port, '/api/live-report?run=four')
                self.assertEqual(code, 200)
                payload = json.loads(body)
                self.assertTrue(payload['available'])
                self.assertEqual(payload['report']['sentinel'], 'race_ok')
                mock_build.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
