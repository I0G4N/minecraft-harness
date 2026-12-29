import asyncio
import json
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

from minecraft_harness.config import load_config, validate_config
from minecraft_harness.ownership import RuntimeOwnership
from minecraft_harness.cli import _run_with_signals, _OperatorInterrupted, run_status
from minecraft_harness.recorder import Recorder, enqueue_control


class LongRunConfigurationTests(unittest.TestCase):
    def test_defaults_and_longrun_template_are_valid(self):
        config = validate_config({})
        self.assertEqual(config['supervision']['recovery_attempts'], 3)
        self.assertEqual(config['runtime']['lease_timeout_s'], 30)
        self.assertEqual(config['storage']['max_event_bytes'], 4 * 1024 ** 2)
        self.assertEqual(config['storage']['max_run_bytes'], 100 * 1024 ** 3)
        self.assertEqual(config['agents']['model_request_timeout_s'], 95)
        template = Path(__file__).resolve().parents[1] / 'configs/strict/minecraft-longrun.yaml'
        loaded = load_config(template)
        self.assertEqual(loaded['budgets']['wall_time_minutes'], 1440)
        self.assertEqual(loaded['storage']['max_run_bytes'], 100 * 1024 ** 3)

    def test_pi_alignment_defaults_and_paper_runner_template(self):
        config = validate_config({})
        self.assertEqual(config['model']['max_request_bytes'], 4_000_000)
        self.assertIsNone(config['budgets']['max_web_calls'])
        self.assertEqual(config['supervision']['agent_failure_policy'], 'isolate')
        self.assertEqual(config['supervision']['observer_failure_policy'], 'degrade')
        self.assertEqual(config['runtime']['runner_rpc_timeout_s'], 120)
        template = load_config(Path(__file__).resolve().parents[1] /
                               'configs/paper/minecraft-paper-runner-20261022.yaml')
        self.assertEqual(template['model']['max_request_bytes'], 4_000_000)
        self.assertEqual(template['budgets']['max_web_calls'], 2000)
        self.assertEqual(template['supervision']['agent_failure_policy'], 'isolate')
        self.assertEqual(template['supervision']['observer_failure_policy'], 'degrade')
        self.assertEqual(template['runtime']['runner_rpc_timeout_s'], 120)
        self.assertTrue(template['agents']['paper_single_program'])
        self.assertTrue(template['agents']['paper_tight_interface'])
        self.assertTrue(template['agents']['paper_shell_cli'])
        self.assertTrue(template['agents']['paper_cli_output'])
        self.assertTrue(template['experiment']['stop_on_success'])

    def test_all_checked_in_configs_load_and_paper_defaults_hold(self):
        repo_root = Path(__file__).resolve().parents[1]
        configs_dir = repo_root / 'configs'
        yaml_files = sorted(configs_dir.rglob('*.yaml'))
        self.assertEqual(len(yaml_files), 16, [str(p.relative_to(configs_dir)) for p in yaml_files])
        for path in yaml_files:
            with self.subTest(config=str(path.relative_to(configs_dir))):
                loaded = load_config(path)
                self.assertIn('experiment', loaded)
                if loaded['runtime']['mode'] == 'minecraft':
                    self.assertEqual(
                        Path(loaded['server']['world_dir']),
                        (repo_root / 'infra' / 'server-data' / 'world').resolve(),
                    )
                    self.assertEqual(
                        Path(loaded['server']['log_path']),
                        (repo_root / 'infra' / 'server-data' / 'logs' / 'latest.log').resolve(),
                    )
        defaults = validate_config({})
        self.assertIsNone(defaults['experiment']['seed'])
        self.assertTrue(defaults['experiment']['stop_on_success'])

        paper_configs = [
            'paper/minecraft-paper-aligned.yaml',
            'paper/minecraft-paper-runner-20261022.yaml',
            'legacy/minecraft-paper-replication-20261022.yaml',
            'legacy/minecraft-paper-stable-20261022.yaml',
            'paper/minecraft-paper-whole-session.yaml',
            'legacy/minecraft-paper-final-20261022.yaml',
            'paper/minecraft-paper-codex-gpt62-sol.yaml',
            'paper/minecraft-paper-codex-deepseek-v41-flash.yaml',
            'paper/minecraft-paper-dsh-deepseek-v41-flash.yaml',
            'paper/minecraft-paper-zhizengzeng-deepseek-v41-flash.yaml',
            'smoke/minecraft-smoke-zhizengzeng-deepseek-v41-flash.yaml',
        ]
        for name in paper_configs:
            with self.subTest(paper_config=name):
                cfg = load_config(configs_dir / name)
                self.assertTrue(cfg['experiment']['stop_on_success'])
                self.assertEqual(cfg['runtime']['viewer_ports'], {})
                self.assertEqual(cfg['collaboration']['chat_delivery'], 'program_output')
                self.assertEqual(cfg['runtime']['leftover_policy'], 'allow')
                self.assertTrue(cfg['agents']['paper_single_program'])
        final_cfg = load_config(configs_dir / 'legacy/minecraft-paper-final-20261022.yaml')
        self.assertEqual(final_cfg['budgets']['max_web_calls'], 2000)

        for name, expected_wall, expected_calls, expected_turns, expected_reviews, expected_effort, expected_web_count, expected_need_content, expected_web_bytes, expected_hosts in (
            (
                'paper/minecraft-paper-zhizengzeng-deepseek-v41-flash.yaml',
                525600, 10000000, 100000, 100000, 'high',
                5, True, 512000,
                ['github.com', 'raw.githubusercontent.com', 'docs.github.com', 'prismarinejs.github.io', 'nodejs.org', 'minecraft.wiki', 'minecraft.fandom.com', 'www.minecraft.net'],
            ),
            (
                'smoke/minecraft-smoke-zhizengzeng-deepseek-v41-flash.yaml',
                4, 60, 8, 8, 'medium',
                10, False, 128000,
                ['github.com', 'prismarinejs.github.io', 'nodejs.org', 'minecraft.wiki', 'minecraft.fandom.com'],
            ),
        ):
            with self.subTest(zhizengzeng_config=name):
                zcfg = load_config(configs_dir / name)
                self.assertEqual(zcfg['model']['base_url'], 'https://api.zhizengzeng.com/v1')
                self.assertEqual(zcfg['model']['api_key_env'], 'ZHIZENGZENG_API_KEY')
                self.assertEqual(zcfg['model']['model'], 'deepseek-v4.1-flash-1214')
                self.assertEqual(
                    zcfg['model']['extra_body'],
                    {'thinking': {'type': 'enabled'}, 'reasoning_effort': expected_effort},
                )
                self.assertEqual(zcfg['model']['timeout_s'], 300)
                self.assertEqual(zcfg['runtime']['container_runtime'], 'podman')
                self.assertEqual(zcfg['runtime']['runner_mode'], 'container')
                self.assertEqual(zcfg['runtime']['runner_runtime'], 'pi')
                self.assertEqual(zcfg['runtime']['viewer_ports'], {})
                self.assertTrue(zcfg['web']['enabled'])
                self.assertEqual(zcfg['web']['provider'], 'deepseek')
                self.assertEqual(zcfg['web']['search_url'], 'https://api.deepseek.com/v1/tools/search')
                self.assertEqual(zcfg['web']['fetch_url'], 'https://api.deepseek.com/v1/tools/fetch')
                self.assertEqual(zcfg['web']['api_key_env'], 'DEEPSEEK_API_KEY')
                self.assertEqual(zcfg['web']['count'], expected_web_count)
                self.assertIs(zcfg['web']['need_content'], expected_need_content)
                self.assertEqual(zcfg['web']['timeout_s'], 30)
                self.assertEqual(zcfg['web']['max_response_bytes'], expected_web_bytes)
                self.assertEqual(zcfg['web']['allowed_hosts'], expected_hosts)
                self.assertEqual(zcfg['budgets']['wall_time_minutes'], expected_wall)
                self.assertEqual(zcfg['budgets']['total_model_calls'], expected_calls)
                self.assertIsNone(zcfg['budgets']['max_cost_usd'])
                self.assertIsNone(zcfg['budgets']['max_web_calls'])
                self.assertNotIn('max_input_tokens', zcfg['budgets'])
                self.assertEqual(zcfg['budgets']['prices_per_million'], {
                    'input': 0.30,
                    'cached_input': 0.006,
                    'output': 1.20,
                })
                self.assertEqual(zcfg['agents']['max_turns'], expected_turns)
                self.assertEqual(zcfg['model']['max_request_bytes'], 8_000_000)
                self.assertEqual(zcfg['model']['max_output_tokens'], 65536)
                self.assertEqual(zcfg['runtime']['pi_context_window'], 256000)
                self.assertEqual(zcfg['runtime']['pi_compaction_trigger_tokens'], 170000 if 'paper' in name else 112000)
                self.assertEqual(zcfg['observer']['interval_s'], 600 if 'paper' in name else 60)
                self.assertTrue(zcfg['observer']['fresh_session_per_review'])
                self.assertEqual(zcfg['observer']['max_review_tool_calls'], 20)
                self.assertEqual(zcfg['observer']['max_reviews'], expected_reviews)
                self.assertLessEqual(zcfg['observer']['max_reviews'], 100000)
                self.assertEqual(zcfg['server']['save_interval_s'], 300)

    def test_paper_aligned_defaults_and_rejects_mismatched_interface_flags(self):
        minimal = validate_config({
            'experiment': {'profile': 'paper_aligned'},
            'runtime': {'lifecycle': 'paper_aligned'},
        })
        self.assertEqual(minimal['collaboration']['chat_delivery'], 'program_output')
        self.assertEqual(minimal['runtime']['leftover_policy'], 'allow')
        self.assertTrue(minimal['agents']['paper_single_program'])

        for override in (
            {'collaboration': {'chat_delivery': 'events'}},
            {'runtime': {'lifecycle': 'paper_aligned', 'leftover_policy': 'reset'}},
            {'agents': {'paper_single_program': False}},
        ):
            payload = {
                'experiment': {'profile': 'paper_aligned'},
                'runtime': {'lifecycle': 'paper_aligned'},
            }
            for k, v in override.items():
                payload.setdefault(k, {}).update(v)
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    validate_config(payload)

    def test_pi_alignment_limits_fail_before_start(self):
        invalid = [
            {'runtime': {'pi_context_window': 64000, 'pi_compaction_trigger_tokens': 1024}},
            {'runtime': {'pi_context_window': 64000, 'pi_compaction_trigger_tokens': 64000}},
            {'runtime': {'pi_context_window': 64000, 'pi_compaction_trigger_tokens': 63500}},
            {'supervision': {'agent_failure_policy': 'continue'}},
            {'supervision': {'observer_failure_policy': 'ignore'}},
            {'budgets': {'max_web_calls': -1}},
            {'budgets': {'max_web_calls': True}},
            {'runtime': {'runner_rpc_timeout_s': 0}},
            # 4000 characters need 3*4000 + 64 KiB bytes; 70000 is below that.
            {'model': {'kind': 'chat_completions', 'base_url': 'https://example.test',
                       'model': 'm', 'max_request_bytes': 70000},
             'agents': {'context_chars': 4000}},
        ]
        for configuration in invalid:
            with self.subTest(configuration=configuration):
                with self.assertRaises(ValueError):
                    validate_config(configuration)

    def test_invalid_longrun_limits_fail_before_start(self):
        invalid = [
            {'agents': {'context_chars':3999}},
            {'agents': {'retry_base_s':10,'retry_max_s':1}},
            {'agents': {'max_model_failures':True}},
            {'agents': {'max_event_failures':0}},
            {'agents': {'max_workspace_bytes':0}},
            {'agents': {'ids':'player1'}},
            {'agents': {'count':1.0}},
            {'model': {'max_retries':1}},
            {'model': {'max_retries':False}},
            {'model': {'max_response_bytes':100}},
            {'model': {'kind':'chat_completions','base_url':'https://example.test','model':'m','max_request_bytes':100000}, 'agents': {'context_chars':200000}},
            {'model': {'kind':'chat_completions','base_url':'https://example.test','model':'m','max_request_bytes':100000}, 'observer': {'context_chars':200000}},
            {'observer': {'context_chars':3999}},
            {'storage': {'max_event_bytes':0}},
            {'storage': {'min_free_disk_bytes':-1}},
            {'storage': {'max_artifact_bytes':110*1024**3}},
            {'supervision': {'recovery_base_s':3,'recovery_max_s':1}},
            {'supervision': {'recovery_attempts':-1}},
            {'runtime': {'request_timeout_s':False}},
            {'runtime': {'heartbeat_interval_s':15,'lease_timeout_s':30}},
            {'runtime': {'urls': {'typo_agent':'http://localhost:3101'}}},
            {'server': {'managed_container':'$(malformed)'}},
            {'experiment': {'task': {'name':'obtain_logs','min_count':0}}},
            {'web': {'mode': 'unsupported_mode'}},
            {'model': {'server_tools': ['not_a_real_tool']}},
            {'model': {'server_tools': [{'type': 'deepseek_web_search', 'name': 'wrong'}]}},
        ]
        for value in (float('nan'),float('inf'),-float('inf')):
            invalid.extend({'supervision':{key:value}} for key in ('poll_interval_s','recovery_base_s','shutdown_timeout_s'))
            invalid.extend({'runtime':{key:value}} for key in ('request_timeout_s','heartbeat_interval_s','program_timeout_default_s'))
        for configuration in invalid:
            with self.subTest(configuration=configuration):
                with self.assertRaises(ValueError):
                    validate_config(configuration)

    def test_distinct_runtime_endpoints_cannot_share_managed_world_or_container(self):
        with tempfile.TemporaryDirectory() as directory:
            world = Path(directory) / 'world'
            world.mkdir()
            for common in ({'world_dir':str(world)}, {'managed_container':'longrun-test-' + str(os.getpid())}):
                first=RuntimeOwnership({'url':'http://localhost:23101'},common)
                second=RuntimeOwnership({'url':'http://localhost:23102'},common)
                first.acquire()
                try:
                    with self.assertRaisesRegex(RuntimeError,'already owned'):
                        second.acquire()
                    self.assertFalse(second.handles)
                finally:
                    first.close()
                second.acquire()
                second.close()

    def test_localhost_aliases_and_world_symlinks_do_not_bypass_ownership(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / 'data'
            (data / 'world').mkdir(parents=True)
            (root / 'alias').symlink_to(data, target_is_directory=True)
            pairs = [
                (RuntimeOwnership({'url':'http://127.0.0.1:23110/'}),RuntimeOwnership({'url':'http://LOCALHOST:23110'})),
                (RuntimeOwnership({}, {'world_dir':str(data/'world')}), RuntimeOwnership({}, {'world_dir':str(root/'alias/world')})),
            ]
            for first,second in pairs:
                first.acquire()
                try:
                    with self.assertRaises(RuntimeError):
                        second.acquire()
                finally:
                    first.close()
                    second.close()

    def test_status_exposes_control_ids_and_persisted_results(self):
        with tempfile.TemporaryDirectory() as directory:
            recorder = Recorder(directory)
            try:
                identity=enqueue_control(directory,'pause',{})
                report=run_status(directory)
                self.assertEqual(report['controls'][0]['control_id'],identity)
                self.assertEqual(report['control_counts'],{'queued':1})
                with recorder.db:
                    recorder.db.execute("UPDATE controls SET state='succeeded',result_json=? WHERE control_id=?",(json.dumps({'status':'paused'}),identity))
                self.assertEqual(run_status(directory)['controls'][0]['result'],{'status':'paused'})
            finally:
                recorder.close()

    def test_web_mode_and_server_tools_defaults_and_runner_wiring(self):
        from minecraft_harness.pi_model_proxy import DEFAULT_DEEPSEEK_NATIVE_SERVER_TOOLS
        from minecraft_harness.runners import RunnerManager

        defaults = validate_config({})
        self.assertNotIn('mode', defaults['web'])
        self.assertNotIn('server_tools', defaults['model'])

        bridge = validate_config({'web': {'enabled': True, 'mode': 'bridge'}})
        self.assertEqual(bridge['web']['mode'], 'bridge')
        native = validate_config({
            'web': {'enabled': True, 'mode': 'deepseek_native'},
            'runtime': {'runner_runtime': 'pi'},
            'model': {
                'kind': 'chat_completions',
                'base_url': 'https://api.example.test/v1',
                'model': 'deepseek-v4.1-flash-1214',
                'server_tools': ['deepseek_web_search'],
            },
            'budgets': {'max_web_calls': None},
        })
        self.assertEqual(native['web']['mode'], 'deepseek_native')
        self.assertEqual(native['model']['server_tools'], [
            {'type': 'deepseek_web_search', 'name': 'deepseek_web_search'},
        ])

        for bad_native in (
            {
                'web': {'enabled': True, 'mode': 'deepseek_native'},
                'runtime': {'runner_runtime': 'python'},
                'model': {
                    'kind': 'chat_completions',
                    'base_url': 'https://api.example.test/v1',
                    'model': 'deepseek-v4.1-flash-1214',
                },
            },
            {
                'web': {'enabled': True, 'mode': 'deepseek_native'},
                'runtime': {'runner_runtime': 'pi'},
                'model': {'kind': 'fake'},
            },
            {
                'web': {'enabled': True, 'mode': 'deepseek_native'},
                'runtime': {'runner_runtime': 'pi'},
                'model': {
                    'kind': 'chat_completions',
                    'base_url': 'https://api.example.test/v1',
                    'model': 'deepseek-v4.1-flash-1214',
                },
                'budgets': {'max_web_calls': 10},
            },
        ):
            with self.subTest(bad_native=bad_native):
                with self.assertRaises(ValueError):
                    validate_config(bad_native)

        mgr = object.__new__(RunnerManager)
        mgr.config = {
            'web': {'enabled': True, 'mode': 'deepseek_native'},
            'model': {'kind': 'chat_completions', 'model': 'deepseek-v4.1-flash-1214',
                      'base_url': 'https://api.example.test/v1'},
        }
        mgr.specs = {'player1': {}, 'observer': {}}
        mgr.roles = {'player1': 'player', 'observer': 'observer'}
        mgr._agent_egress = lambda _agent: None
        self.assertTrue(mgr._web_native_deepseek())
        self.assertEqual(
            mgr._pi_model_with_forwarder('player1')['server_tools'],
            [dict(tool) for tool in DEFAULT_DEEPSEEK_NATIVE_SERVER_TOOLS],
        )
        # Observer must NOT receive auto-injected server_tools.
        self.assertNotIn('server_tools', mgr._pi_model_with_forwarder('observer'))
        # Explicit empty server_tools must not be overwritten.
        mgr.specs['player1'] = {'pi_model': {
            'model': 'deepseek-v4.1-flash-1214',
            'base_url': 'https://api.example.test/v1',
            'server_tools': [],
        }}
        self.assertEqual(mgr._pi_model_with_forwarder('player1')['server_tools'], [])


class SignalShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_sigterm_and_sigint_wait_for_supervisor_cleanup(self):
        for signum in (signal.SIGTERM,signal.SIGINT):
            callbacks={}
            cleaned=[]
            class SupervisorFixture:
                async def run(self):
                    try:
                        callbacks[signum]()
                        await asyncio.sleep(60)
                    finally:
                        await asyncio.sleep(.01)
                        cleaned.append(True)
            loop=asyncio.get_running_loop()
            def add_handler(number,callback,*arguments):
                callbacks[number]=lambda:callback(*arguments)
            with patch.object(loop,'add_signal_handler',side_effect=add_handler),patch.object(loop,'remove_signal_handler'):
                with self.assertRaises(_OperatorInterrupted) as raised:
                    await _run_with_signals(SupervisorFixture())
            self.assertEqual(raised.exception.signum,signum)
            self.assertEqual(cleaned,[True])
