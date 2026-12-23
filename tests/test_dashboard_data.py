"""Operator data views: filtering precedes paging and evidence stays read-only."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from minecraft_harness import dashboard_data as data
from minecraft_harness.recorder import Recorder


class DashboardDataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.recorder = Recorder(self.path)
        (self.path / 'manifest.json').write_text(json.dumps({'run_id': 'test-run', 'config': {
            'experiment': {'profile': 'strict'}, 'runtime': {'mode': 'fake'},
            'budgets': {'total_model_calls': 200}}, 'created_at': '2026-10-21T00:00:00Z'}))

    def tearDown(self):
        self.recorder.close()
        self.temp.cleanup()

    def append(self, kind, payload=None, actor='alice', **kwargs):
        return self.recorder.append(kind, payload or {}, actor_id=actor, **kwargs)

    def submission(self, request, execution=None, status='unknown', actor='alice', **fields):
        record = {'request_id': request, 'execution_id': execution, 'status': status,
                  'agent_id': actor, **fields}
        self.recorder.submission(actor, request, digest='digest:' + request, value=record)
        return record

    def test_filters_are_applied_before_limit_and_cursors_are_filtered(self):
        first = self.append('execution_failed', {'message': 'needle'}, 'alice')
        for _ in range(150): self.append('bot_chat', {'message': 'noise'}, 'bob')
        second = self.append('execution_failed', {'message': 'needle2'}, 'alice')
        third = self.append('execution_failed', {'message': 'needle3'}, 'alice')
        self.append('execution_failed', {'message': 'other'}, 'bob')
        page = data.events_page(self.path, after=0, limit=2, category='program', actor='alice', severity='error', q='needle')
        self.assertEqual([item['event_seq'] for item in page['items']], [first['event_seq'], second['event_seq']])
        self.assertTrue(page['has_more'])
        tail = data.events_page(self.path, after=page['next_cursor'], category='program', actor='alice', severity='error', q='needle')
        self.assertEqual([item['event_seq'] for item in tail['items']], [third['event_seq']])
        self.assertFalse(tail['has_more'])

    def test_recent_before_and_time_range(self):
        for n in range(4): self.append('program_log', {'n': n})
        page = data.events_page(self.path, limit=2)
        self.assertEqual([item['event_seq'] for item in page['items']], [4, 3])
        self.assertEqual(data.events_page(self.path, before=page['next_cursor'])['items'][0]['event_seq'], 2)
        self.assertEqual(data.events_page(self.path, start='2030-01-01T00:00:00Z')['items'], [])
        for kwargs in [{'after': 0, 'before': 3}, {'limit': 101}, {'severity': 'made_up'}, {'start': 'yesterday'}, {'category': "all';DROP TABLE events;--"}]:
            with self.assertRaises(ValueError): data.events_page(self.path, **kwargs)
        self.assertEqual(len(data.events_page(self.path, q="';DROP TABLE events;--")['items']), 0)

    def test_large_payload_has_complete_original_unicode_pages(self):
        digest = 'a' * 64
        payload = {'text': '实验数据🙂' * 10000, 'artifact_sha256': digest}
        event = self.append('program_log', payload)
        page = data.events_page(self.path)
        self.assertTrue(page['items'][0]['payload_truncated'])
        detail = data.event_detail(self.path, event['event_seq'], limit=1000)
        self.assertEqual(detail['artifact_refs'], [digest])
        raw, offset = detail['payload_page']['content'], detail['payload_page']['next_offset']
        while offset is not None:
            chunk = data.event_detail(self.path, event['event_seq'], offset, 64000)['payload_page']
            raw += chunk['content']; offset = chunk['next_offset']
        self.assertEqual(json.loads(raw), payload)
        self.assertLess(len(json.dumps(detail, ensure_ascii=False).encode()), 512000)

    def test_byte_limited_event_pages_keep_filtered_cursor_correct(self):
        for n in range(12): self.append('program_log', {'text': '中' * 15000, 'n': n})
        page = data.events_page(self.path, after=0, limit=12)
        self.assertLess(len(page['items']), 12)
        self.assertTrue(page['has_more'])
        self.assertLess(len(json.dumps(page, ensure_ascii=False).encode()), 512000)
        next_page = data.events_page(self.path, after=page['next_cursor'], limit=12)
        self.assertEqual(next_page['items'][0]['event_seq'], page['items'][-1]['event_seq'] + 1)

    def test_large_observer_report_retains_structured_preview_and_original(self):
        findings = [{'status': 'insufficient_evidence', 'claim': '中' * 3000, 'evidence_refs': [{'event_seq': 1}]} for _ in range(10)]
        event = self.append('observer_report', {'findings': findings}, 'observer')
        page = data.observer_page(self.path)
        self.assertEqual(len(page['items'][0]['findings']), 4)
        self.assertTrue(page['items'][0]['findings'][0]['preview'])
        self.assertTrue(page['items'][0]['payload_truncated'])
        self.assertEqual(data.event_detail(self.path, event['event_seq'])['payload_page']['total_characters'], len(json.dumps({'findings': findings}, ensure_ascii=False)))

    def test_budget_unknown_cost_remains_null_and_roles_split(self):
        self.recorder.set_state('budget', {'calls': 2, 'cost_usd': .3, 'pending': {}})
        self.append('model_usage', {'role': 'player', 'purpose': 'agent_decision', 'normalized_usage': {'input_tokens': 12, 'output_tokens': 3, 'cached_input_tokens': 5}, 'cost': {'cost_usd': .3}})
        self.append('model_usage', {'role': 'observer', 'purpose': 'context_compaction', 'normalized_usage': {'input_tokens': 5, 'output_tokens': 1}}, 'observer')
        self.append('model_response', {'usage': {'cost_usd': 1000}})
        value = data.overview(self.path)
        self.assertIsNone(value['costs']['cost_usd'])
        self.assertEqual(value['costs']['known_cost_usd'], .3)
        self.assertEqual(value['costs']['unknown_cost_calls'], 1)
        self.assertEqual(len(value['costs']['groups']), 2)
        self.assertEqual(sum(item['calls'] for item in value['costs']['groups']), 2)
        self.assertEqual(value['run']['run_id'], 'test-run')
        self.assertTrue(value['run']['diagnostic_only'])

    def test_boolean_usage_is_unknown_and_zero_cost_is_known(self):
        self.append('model_usage', {'normalized_usage': {'input_tokens': True, 'output_tokens': 0}, 'cost': {'cost_usd': 0}})
        value = data.overview(self.path)
        group = value['costs']['groups'][0]
        self.assertIsNone(group['input_tokens'])
        self.assertEqual(group['input_tokens_sum'], 0)
        self.assertEqual(group['input_tokens_unknown'], 1)
        self.assertEqual(value['costs']['cost_usd'], 0)
        self.assertEqual(group['output_tokens'], 0)
        self.assertEqual(group['output_tokens_unknown'], 0)
        self.assertFalse(value['completeness']['pricing_configured'])
        self.assertFalse(value['completeness']['report_stale'])

    def test_pricing_configured_detects_budgets_prices_per_million(self):
        manifest_path = self.path / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['config'] = {'budgets': {'prices_per_million': {'input': 0.3, 'cached_input': 0.006, 'output': 1.2}}}
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        self.append('model_usage', {'normalized_usage': {'input_tokens': 1000, 'output_tokens': 100}, 'cost': {'cost_usd': 0.00042}})
        value = data.overview(self.path)
        self.assertTrue(value['completeness']['pricing_configured'])
        self.assertTrue(value['completeness']['ledger_pricing_configured'])
        self.assertFalse(value['completeness']['display_prices_active'])

    def test_display_prices_estimates_without_mutating_ledger_and_keeps_unknown(self):
        self.append('model_usage', {
            'normalized_usage': {
                'usage_version': 'usage-v2',
                'input_tokens': 1_000_000,
                'reported_input_tokens': 1_000_000,
                'cached_input_tokens': 800_000,
                'noncached_input_tokens': 200_000,
                'cached_input_included': True,
                'output_tokens': 100_000,
                'reported_output_tokens': 100_000,
                'reasoning_tokens': 0,
                'visible_output_tokens': 100_000,
                'reasoning_included_in_output': True,
            },
            'cost': {'cost_usd': None, 'complete': False},
        })
        self.append('model_usage', {'normalized_usage': {'input_tokens': None, 'output_tokens': None}, 'cost': {'cost_usd': None}})
        after_append = (self.path / 'events.sqlite3').read_bytes()
        rates = {'input': 0.30, 'cached_input': 0.006, 'output': 1.20}
        plain = data.overview(self.path)
        self.assertFalse(plain['completeness']['pricing_configured'])
        self.assertIsNone(plain['costs']['cost_usd'])
        estimated = data.overview(self.path, display_prices=rates)
        self.assertTrue(estimated['completeness']['pricing_configured'])
        self.assertFalse(estimated['completeness']['ledger_pricing_configured'])
        self.assertTrue(estimated['completeness']['display_prices_active'])
        self.assertEqual(estimated['costs']['cost_source'], 'display_prices')
        expected = 0.2 * 0.30 + 0.8 * 0.006 + 0.1 * 1.20
        self.assertAlmostEqual(estimated['costs']['known_cost_usd'], expected, places=9)
        self.assertEqual(estimated['costs']['unknown_cost_calls'], 1)
        self.assertIsNone(estimated['costs']['cost_usd'])
        self.assertEqual((self.path / 'events.sqlite3').read_bytes(), after_append)
        # Once manifest freezes ledger pricing, display_prices must not override it.
        manifest_path = self.path / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        manifest['config'] = {'budgets': {'prices_per_million': {'input': 1.0, 'output': 2.0}}}
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')
        data._CACHE.clear()
        self.append('model_usage', {'normalized_usage': {'input_tokens': 1000, 'output_tokens': 100}, 'cost': {'cost_usd': 0.0012}})
        overridden = data.overview(self.path, display_prices=rates)
        self.assertEqual(overridden['costs']['cost_source'], 'ledger')
        self.assertTrue(overridden['completeness']['ledger_pricing_configured'])
        self.assertFalse(overridden['completeness']['display_prices_active'])
        self.assertAlmostEqual(overridden['costs']['known_cost_usd'], 0.0012, places=9)

    def test_resumed_run_unfreezes_live_duration_and_flags_stale_saved_report(self):
        from minecraft_harness.observer.report import build_report
        rows = [
            ('run_started', {'agents': ['player1'], 'mode': 'minecraft'}, 'supervisor', '2026-12-18T18:00:00+00:00'),
            ('execution_running', {'execution_id': 'e1', 'record': {'execution_id': 'e1', 'started_at': '2026-12-18T18:00:10+00:00'}}, 'player1', '2026-12-18T18:00:10+00:00'),
            ('run_finished', {'status': 'stopped'}, 'supervisor', '2026-12-18T18:10:00+00:00'),
            ('run_resumed', {'agents': ['player1'], 'mode': 'minecraft'}, 'supervisor', '2026-12-18T18:11:00+00:00'),
            ('execution_succeeded', {'execution_id': 'e1', 'record': {'execution_id': 'e1', 'started_at': '2026-12-18T18:00:10+00:00', 'finished_at': '2026-12-18T18:20:00+00:00', 'status': 'succeeded'}}, 'player1', '2026-12-18T18:20:00+00:00'),
        ]
        for kind, payload, actor, ts in rows:
            ev = self.append(kind, payload, actor=actor)
            with sqlite3.connect(self.path / 'events.sqlite3') as db:
                db.execute('UPDATE events SET received_at=? WHERE event_seq=?', (ts, ev['event_seq']))
        reports_dir = self.path / 'reports'
        reports_dir.mkdir(exist_ok=True)
        (reports_dir / 'report.json').write_text(json.dumps({'event_count': 3, 'metrics': {}}))
        rec = Recorder(self.path)
        rec.set_state('status', 'running')
        rec.close()
        ov = data.overview(self.path)
        self.assertTrue(ov['completeness']['report_stale'])
        report = build_report(self.path)
        full = report['paper_metrics']['full_session']
        self.assertGreater(full['duration_s'], 1100)
        p1 = next(p for p in full['players'] if p['actor_id'] == 'player1')
        self.assertEqual(p1['program_duration_s']['known_count'], 1)
        self.assertEqual(p1['program_duration_s']['censored_count'], 0)

    def test_fake_model_with_real_runtime_is_diagnostic(self):
        manifest = json.loads((self.path / 'manifest.json').read_text())
        manifest['config']['runtime']['mode'] = 'minecraft'
        manifest['model_kind'] = 'fake'
        manifest['diagnostic_only'] = False
        (self.path / 'manifest.json').write_text(json.dumps(manifest))
        self.assertTrue(data.overview(self.path)['run']['diagnostic_only'])

    def test_player_claim_and_observer_cannot_establish_success(self):
        self.append('observer_report', {'findings': [{'status': 'verified', 'claim': 'won'}]}, 'observer')
        self.append('program_log', {'text': 'game complete'})
        value = data.overview(self.path)
        self.assertIsNone(value['evaluation'])
        self.assertIsNone(value['first_success'])
        self.assertTrue(data.observer_page(self.path)['items'][0]['advisory'])
        self.append('run_finished', {'evaluation': {'status': 'diagnostic_pass', 'capability_success': None}}, 'supervisor')
        with data._LOCK: data._CACHE.clear()
        self.assertEqual(data.overview(self.path)['evaluation']['status'], 'diagnostic_pass')

    def test_program_rows_merge_submission_and_terminal_and_keep_unknown(self):
        self.submission('r1', 'e1', 'succeeded', started_at='2026-10-21T00:00:00Z', finished_at='2026-10-21T00:00:02Z', source_ref={'sha256': 'a' * 64})
        self.append('execution_accepted', {'status': 'accepted'}, execution_id='e1')
        self.append('execution_finished', {'status': 'succeeded'}, execution_id='e1')
        self.submission('r2')
        page = data.programs_page(self.path, limit=1)
        self.assertEqual(len(page['items']), 1)
        self.assertEqual(page['items'][0]['status'], 'unknown')
        self.assertTrue(page['has_more'])
        next_page = data.programs_page(self.path, cursor=page['next_cursor'])
        self.assertEqual(len(next_page['items']), 1)
        self.assertEqual(next_page['items'][0]['execution_id'], 'e1')
        self.assertEqual(next_page['items'][0]['duration_ms'], 2000)
        self.assertEqual(next_page['items'][0]['last_event_seq'], 2)
        detail = data.program_detail(self.path, 'e1', actor='alice')
        self.assertEqual(len(detail['events']), 2)
        self.assertEqual(detail['source_refs'], [{'sha256': 'a' * 64}])
        self.assertEqual(data.program_detail(self.path, 'request:r2')['program']['status'], 'unknown')

    def test_program_big_receipt_does_not_hide_terminal_status(self):
        self.submission('r', 'big', 'succeeded', result={'text': 'x' * 300000})
        page = data.programs_page(self.path)
        self.assertEqual(page['items'][0]['status'], 'succeeded')
        detail = data.program_detail(self.path, 'big')
        self.assertTrue(detail['receipt']['truncated'])
        self.assertLess(len(json.dumps(detail).encode()), 512000)

    def test_job_lifecycle_merged_and_is_not_claimed_as_live(self):
        self.append('job_started', {'payload': {'job': {'job_id': 'j', 'status': 'running', 'ttl_ms': 5000}}}, execution_id='e')
        self.append('job_log', {'payload': {'job_id': 'j', 'message': 'work'}}, execution_id='e')
        self.append('job_finished', {'payload': {'job': {'job_id': 'j', 'status': 'cancelled', 'cancel_reason': 'pause'}}}, execution_id='e')
        page = data.jobs_page(self.path)
        self.assertEqual(len(page['items']), 1)
        self.assertEqual(page['items'][0]['status'], 'cancelled')
        self.assertEqual(page['items'][0]['ttl_ms'], 5000)
        self.assertFalse(page['completeness']['live_state'])

    def test_interrupted_job_keeps_creation_epoch_and_reset_reason(self):
        self.append('job_started', {'payload': {'job': {'job_id': 'j', 'status': 'running', 'runtime_epoch': 1}}}, runtime_epoch=1)
        self.append('job_interrupted', {'payload': {'job': {'job_id': 'j', 'status': 'interrupted', 'runtime_epoch': 1, 'reset_reason': 'worker_exit'}}}, runtime_epoch=2)
        job = data.jobs_page(self.path)['items'][0]
        self.assertEqual(job['runtime_epoch'], 1)
        self.assertEqual(job['last_event_runtime_epoch'], 2)
        self.assertEqual(job['cancel_reason'], 'worker_exit')

    def test_server_chat_dedup_preserves_repeated_messages_at_distinct_locations(self):
        stamp = '2026-10-21T01:02:03Z'
        messages = [{'kind': 'chat', 'actor_id': 'alice', 'message': 'hello', 'source_time': stamp,
                     'source': {'generation': 'g', 'offset_start': n, 'offset_end': n + 10}} for n in (0, 10)]
        document = {'complete': True, 'normalizer_version': 'test', 'events': messages}
        raw = json.dumps(document).encode(); digest = hashlib.sha256(raw).hexdigest()
        (self.path / 'artifacts' / digest).write_bytes(raw)
        server = self.recorder.append_server_event('server_log_segment', {'artifact_sha256': digest}, actor_id='server_collector')
        client = self.append('bot_chat', {'payload': ['alice', 'hello']}, 'bob')
        self.recorder.db.execute('UPDATE events SET received_at=? WHERE event_seq=?', (stamp, client['event_seq'])); self.recorder.db.commit()
        page = data.chat_page(self.path, limit=1)
        self.assertEqual(page['items'][0]['verification'], 'server_normalized')
        self.assertTrue(page['has_more'])
        next_page = data.chat_page(self.path, cursor=page['next_cursor'])
        self.assertEqual(len(next_page['items']), 1)
        self.assertFalse(next_page['has_more'])
        self.assertEqual(page['items'][0]['event_seq'], server['event_seq'])
        self.assertNotEqual(page['items'][0]['item_index'], next_page['items'][0]['item_index'])

    def test_client_delivery_dedup_is_explicitly_heuristic(self):
        for actor in ['alice', 'bob', 'carol']:
            event = self.append('bot_chat', {'payload': ['alice', 'hi']}, actor)
            self.recorder.db.execute('UPDATE events SET received_at=? WHERE event_seq=?', ('2026-10-21T01:02:03Z', event['event_seq']))
        self.recorder.db.commit()
        page = data.chat_page(self.path)
        self.assertEqual(len(page['items']), 1)
        self.assertEqual(page['items'][0]['duplicate_deliveries'], 2)
        self.assertIn('heuristic', page['items'][0]['deduplication'])
        self.assertEqual(page['items'][0]['verification'], 'client_delivery')

    def test_readonly_report_paging_and_symlinks_rejected(self):
        reports = self.path / 'reports'; reports.mkdir()
        content = json.dumps({'text': '中文🙂' * 300}, ensure_ascii=False)
        (reports / 'report.json').write_text(content)
        page = data.report_page(self.path, limit=100)
        self.assertEqual(page['content'], content[:100])
        self.assertEqual(data.report_page(self.path, offset=page['next_offset'], limit=100)['content'], content[100:200])
        (reports / 'report.md').symlink_to(reports / 'report.json')
        with self.assertRaises(ValueError): data.report_page(self.path, format='markdown')
        with self.assertRaises(ValueError): data.report_page(self.path, format='../../manifest')

    def test_missing_report_and_state_only_resources_are_explicit(self):
        self.recorder.set_state('resources', {'python_rss_bytes': 1000, 'sampled_at': '2026-10-21T00:00:00Z'})
        self.assertFalse(data.report_page(self.path)['available'])
        page = data.resources_page(self.path)
        self.assertEqual(page['items'], [])
        self.assertFalse(page['completeness']['history_available'])
        self.assertEqual(page['latest']['python_rss_bytes'], 1000)

    def test_all_views_do_not_mutate_ledger(self):
        self.append('run_started')
        self.submission('r', 'e', 'succeeded')
        self.recorder.close()
        database = self.path / 'events.sqlite3'
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        for function in [data.events_page, data.overview, data.programs_page, data.jobs_page, data.chat_page, data.observer_page, data.resources_page, data.report_page, data.memory_index, data.llm_health, data.live_hud, data.observer_notes]:
            function(self.path)
        data.event_detail(self.path, 1)
        data.program_detail(self.path, 'e')
        self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), before)

    def test_memory_index_and_file_audit_symlinks_and_reject_traversal(self):
        team_dir = self.path / 'memory' / 'team'
        team_dir.mkdir(parents=True)
        (team_dir / 'intel.md').write_text('# Team Intel\nLava pool at (55, 63, 61)\n', encoding='utf-8')
        p1_priv = self.path / 'workspaces' / 'player1' / 'memory' / 'private'
        p1_priv.mkdir(parents=True)
        (p1_priv / 'notes.md').write_text('My diamond spot (12, -54, 88)\n', encoding='utf-8')
        obs_priv = self.path / 'workspaces' / 'observer' / 'memory' / 'private'
        obs_priv.mkdir(parents=True)
        (obs_priv / 'notes.md').write_text('Latest cursor seen: 63823\n', encoding='utf-8')
        # Set up valid symlinks for player1 & observer
        (self.path / 'workspaces' / 'player1' / 'memory' / 'team').symlink_to('/memory/team')
        (self.path / 'workspaces' / 'observer' / 'memory' / 'team').symlink_to('/memory/team')
        for a in ['player1', 'observer']:
            hmem = self.path / 'agents' / a / 'home' / 'memory'
            hmem.mkdir(parents=True)
            (hmem / 'team').symlink_to('/memory/team')
            (hmem / 'private').symlink_to('/workspace/memory/private')
        full_idx = data.memory_index(self.path)
        self.assertEqual(full_idx['sentinels']['total_files'], 3)
        self.assertEqual(full_idx['sentinels']['observer_cursor_seq'], 63823)
        self.assertTrue(full_idx['sentinels']['observer_single_file_ok'])
        idx = data.memory_index(self.path, q='lava')
        self.assertEqual(idx['sentinels']['total_files'], 1)
        self.assertEqual(idx['sentinels']['observer_cursor_seq'], 63823)
        self.assertEqual(idx['groups']['team'][0]['match_count'], 1)
        self.assertEqual(idx['groups']['team'][0]['coord_count'], 1)
        f = data.memory_file(self.path, 'team', '', 'intel.md')
        self.assertIn('Lava pool', f['content'])
        self.assertEqual(len(f['coords']), 1)
        self.assertEqual(f['coords'][0]['x'], 55.0)
        obs = data.observer_notes(self.path)
        self.assertTrue(obs['available'])
        self.assertIn('63823', obs['content'])
        # Traversal & symlink rejection
        for bad in ['../manifest.json', '/etc/passwd', 'sub/../../x', 'bad\x00name']:
            with self.assertRaises(ValueError):
                data.memory_file(self.path, 'team', '', bad)
        (team_dir / 'evil_link.md').symlink_to(self.path / 'manifest.json')
        with self.assertRaises(ValueError):
            data.memory_file(self.path, 'team', '', 'evil_link.md')

    def test_llm_health_sawtooth_compactions_reasoning_and_sentinels(self):
        self.append('model_usage', {
            'role': 'player', 'purpose': 'agent_decision', 'latency_ms': 2500,
            'normalized_usage': {'input_tokens': 105000, 'cached_input_tokens': 95000, 'output_tokens': 400, 'reasoning_tokens': 250},
            'cost': {'cost_usd': 0.02},
        }, 'player1')
        self.append('context_compacted', {'reason': 'threshold', 'tokens_before': 105000}, 'player1')
        self.append('model_usage', {
            'role': 'player', 'purpose': 'agent_decision', 'latency_ms': 1200,
            'normalized_usage': {'input_tokens': 28000, 'cached_input_tokens': 20000, 'output_tokens': 1, 'reasoning_tokens': 0},
            'cost': {'cost_usd': 0.01},
        }, 'player1')
        self.append('model_usage', {
            'role': 'player', 'purpose': 'agent_decision',
            'normalized_usage': {'input_tokens': None, 'output_tokens': None},
        }, 'player2')
        lh = data.llm_health(self.path)
        self.assertEqual(len(lh['sawtooth']), 2)
        self.assertEqual(len(lh['compactions']), 1)
        self.assertEqual(lh['compactions'][0]['before_prompt_tokens'], 105000)
        self.assertEqual(lh['compactions'][0]['after_prompt_tokens'], 28000)
        self.assertEqual(lh['sentinels']['loop_1tok_calls'], 1)
        self.assertEqual(lh['sentinels']['unknown_usage_calls'], 1)
        self.assertGreater(lh['cache_stats']['hit_rate'], 0.8)
        self.assertEqual(len(lh['reasoning_stats']['histogram']), 5)

    def test_llm_health_handles_null_compaction_artifacts_and_cache_hit_fallbacks(self):
        import hashlib
        art_dir = self.path / 'artifacts'
        art_dir.mkdir(parents=True, exist_ok=True)
        null_bytes = b'null'
        null_sha = hashlib.sha256(null_bytes).hexdigest()
        (art_dir / null_sha).write_bytes(null_bytes)
        ok_bytes = json.dumps({'result': {'tokensBefore': 120000, 'summary': 'ok summary'}}).encode('utf-8')
        ok_sha = hashlib.sha256(ok_bytes).hexdigest()
        (art_dir / ok_sha).write_bytes(ok_bytes)

        self.append('model_usage', {
            'role': 'player', 'purpose': 'agent_decision',
            'usage': {'prompt_tokens': 10000, 'prompt_cache_hit_tokens': 8500, 'completion_tokens': 200},
        }, 'player1')
        for _ in range(50):
            self.append('context_compacted', {'reason': 'threshold', 'result_ref': {'path': f'artifacts/{null_sha}', 'sha256': null_sha}}, 'player1')
        self.append('context_compacted', {'reason': 'threshold', 'result_ref': {'path': f'artifacts/{ok_sha}', 'sha256': ok_sha}}, 'player1')

        lh = data.llm_health(self.path)
        self.assertEqual(len(lh['compactions']), 1)
        self.assertEqual(lh['compactions'][0]['before_prompt_tokens'], 120000)
        self.assertEqual(lh['compactions'][0]['summary_chars'], 10)
        self.assertEqual(lh['sentinels']['null_compaction_events'], 50)
        p1 = next(row for row in lh['by_actor'] if row['actor_id'] == 'player1')
        self.assertEqual(p1['compactions'], 1)
        self.assertEqual(p1['null_compactions'], 50)
        self.assertEqual(lh['cache_stats']['total_cached_tokens'], 8500)

    def test_live_hud_presets_program_issues_and_chat_labels(self):
        self.append('resource_sample', {'python_rss_bytes': 123456}, 'supervisor')
        ef = self.append('execution_finished', {
            'status': 'succeeded',
            'before': {'health': 18, 'food': 16, 'dimension': 'overworld', 'position': {'x': 1, 'y': 64, 'z': 2},
                       'inventory': [{'slot': 36, 'name': 'stone_pickaxe', 'count': 1}]},
            'after': {'health': 20, 'food': 20, 'dimension': 'overworld', 'position': {'x': 10, 'y': 64, 'z': 20},
                      'inventory': [{'slot': 36, 'name': 'diamond_pickaxe', 'count': 1}, {'slot': 45, 'name': 'shield', 'count': 1}]},
        }, 'player1', execution_id='e-hud')
        self.submission('r-fail', 'e-fail', 'failed', actor='player1',
                        error={'message': "SyntaxError: Identifier 'bot' has already been declared"})
        self.append('bot_chat', {'payload': ['player1', 'watch out zombie at (12, 64, 22)']}, 'player1')
        sig = data.events_page(self.path, preset='signal')
        self.assertTrue(all(ev['kind'] != 'resource_sample' for ev in sig['items']))
        jump = data.events_page(self.path, q=f"#{ef['event_seq']}")
        self.assertEqual([ev['event_seq'] for ev in jump['items']], [ef['event_seq']])
        # #seq exact jump must bypass preset filter (e.g. signal)
        rs_ev = self.append('resource_sample', {'python_rss_bytes': 999}, 'supervisor')
        jump_bypass = data.events_page(self.path, preset='signal', q=f"#{rs_ev['event_seq']}")
        self.assertEqual([ev['event_seq'] for ev in jump_bypass['items']], [rs_ev['event_seq']])
        # jobs_page supports status='issues'
        self.append('job_started', {'payload': {'job': {'job_id': 'j-ok', 'status': 'running'}}}, 'player1')
        self.append('job_started', {'payload': {'job': {'job_id': 'j-bad', 'status': 'running'}}}, 'player1')
        self.append('job_finished', {'payload': {'job': {'job_id': 'j-bad', 'status': 'cancelled'}}}, 'player1')
        self.assertEqual([j['job_id'] for j in data.jobs_page(self.path, status='issues')['items']], ['j-bad'])
        issues = data.programs_page(self.path, status='issues')
        self.assertEqual(len(issues['items']), 1)
        self.assertIn('变量重声明', issues['items'][0]['fault_tags'])
        hud = data.live_hud(self.path)
        p1 = hud['players']['player1']
        self.assertTrue(p1['available'])
        self.assertEqual(p1['health'], 20)
        self.assertIn(45, p1['changed_slots'])
        chat = data.chat_page(self.path, label='coordinates')
        self.assertEqual(chat['summary']['unique_count'], 1)
        self.assertEqual(len(chat['items']), 1)
        # lesson / lessons normalization
        self.append('bot_chat', {'payload': ['player2', 'remember never dig straight down']}, 'player2')
        with data._LOCK: data._CACHE.clear()
        self.assertEqual(len(data.chat_page(self.path, label='lesson')['items']), 1)
        self.assertEqual(len(data.chat_page(self.path, label='lessons')['items']), 1)


if __name__ == '__main__':
    unittest.main()
