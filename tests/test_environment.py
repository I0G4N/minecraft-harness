import gzip
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest

from minecraft_harness.config import validate_config
from minecraft_harness.environment import inspect_environment, provision_world, read_level


def text(value):
    raw = value.encode()
    return struct.pack('>H', len(raw)) + raw


def nbt_compound(fields):
    result = b''
    for name, value in fields.items():
        if isinstance(value, dict):
            kind, body = 10, nbt_compound(value)
        elif isinstance(value, str):
            kind, body = 8, text(value)
        elif name in {'Difficulty', 'hardcore', 'allowCommands'}:
            kind, body = 1, struct.pack('>b', value)
        elif name == 'seed':
            kind, body = 4, struct.pack('>q', value)
        else:
            kind, body = 3, struct.pack('>i', value)
        result += bytes([kind]) + text(name) + body
    return result + b'\0'


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / 'data'
        provision_world(self.data, seed=42)
        (self.data / 'world').mkdir()
        self.document = {'Version': {'Name': '1.20.4'}, 'WorldGenSettings': {'seed': 42},
                         'GameType': 0, 'Difficulty': 1, 'hardcore': 0, 'allowCommands': 0}
        self.write_world()
        self.config = validate_config({'experiment': {'profile': 'paper_aligned'},
            'runtime': {'mode': 'minecraft', 'lifecycle': 'paper_aligned', 'url': 'http://127.0.0.1:3001'},
            'server': {'world_dir': str(self.data / 'world'), 'require_fresh_world': True},
            'workspace': {'provision': True}, 'observer': {'mode': 'llm'}})

    def write_world(self):
        raw = bytes([10]) + text('') + nbt_compound({'Data': self.document})
        (self.data / 'world' / 'level.dat').write_bytes(gzip.compress(raw))

    def inspect(self, run_id='run1', resume=False):
        return inspect_environment(self.config, run_id=run_id, resume=resume)

    def test_actual_world_is_bound_and_resume_requires_same_run(self):
        result = self.inspect()
        self.assertTrue(result['verified'])
        self.assertEqual(result['actual']['seed'], 42)
        self.assertEqual(result['deviations'], ['fixed_seed'])
        self.assertEqual(self.inspect(resume=True)['world_id'], result['world_id'])
        with self.assertRaisesRegex(ValueError, 'another experiment'):
            self.inspect('run2')
        with self.assertRaisesRegex(ValueError, 'reuse'):
            self.inspect()

    def test_config_seed_and_actual_rules_cannot_diverge(self):
        self.document['WorldGenSettings']['seed'] = 43
        self.write_world()
        with self.assertRaisesRegex(ValueError, 'seed'):
            self.inspect()
        self.document['WorldGenSettings']['seed'] = 42
        self.document['allowCommands'] = 1
        self.write_world()
        with self.assertRaisesRegex(ValueError, 'cheats'):
            self.inspect()
        self.assertIsNone(json.loads((self.data / '.harness-world.json').read_text())['run_id'])

    def test_existing_player_progress_and_unprovisioned_world_are_rejected(self):
        directory = self.data / 'world' / 'stats'
        directory.mkdir()
        (directory / 'old.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'player progress'):
            self.inspect()
        (self.data / '.harness-world.json').unlink()
        with self.assertRaisesRegex(ValueError, 'origin marker'):
            self.inspect()

    def test_random_provision_does_not_accept_eula_or_start_server(self):
        directory = self.root / 'random'
        first = provision_world(directory)
        self.assertEqual(first['origin'], 'new_random')
        self.assertIs(type(first['seed']), int)
        self.assertFalse((directory / 'eula.txt').exists())
        self.assertFalse((directory / 'world').exists())
        self.assertIn(f"level-seed={first['seed']}", (directory / 'server.properties').read_text())
        with self.assertRaises(FileExistsError):
            provision_world(directory)

    def test_corrupt_nbt_and_symlinks_are_refused(self):
        path = self.data / 'world' / 'level.dat'
        path.write_bytes(gzip.compress(b'\x0a\x00\x00\x0a\x00\x04Data\x07\x00\x01x\x7f\xff\xff\xff'))
        with self.assertRaises(ValueError):
            read_level(path)
        path.unlink()
        path.symlink_to(self.data / 'server.properties')
        with self.assertRaises(ValueError):
            read_level(path)

    def test_profiles_and_legacy_semantics(self):
        self.assertEqual(validate_config({})['experiment']['profile'], 'strict')
        with self.assertRaisesRegex(ValueError, 'four players'):
            validate_config({'experiment': {'profile': 'paper_aligned'}, 'agents': {'count': 1}})
        with self.assertRaisesRegex(ValueError, '300'):
            validate_config({'experiment': {'profile': 'paper_aligned'}, 'runtime': {'lifecycle': 'paper_aligned'}, 'server': {'save_interval_s': 60}})

    def test_malformed_or_symlinked_origin_markers_fail_without_binding(self):
        marker = self.data / '.harness-world.json'
        marker.write_text('[]')
        with self.assertRaisesRegex(ValueError, 'Malformed'):
            self.inspect()
        marker.unlink()
        marker.symlink_to(self.data / 'server.properties')
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.inspect()

    def test_empty_symlinked_player_progress_is_never_treated_as_fresh(self):
        outside = self.root / 'outside-progress'
        outside.mkdir()
        (self.data / 'world' / 'stats').symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlinked player progress'):
            self.inspect()

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'requires POSIX FIFO')
    def test_fifo_environment_inputs_fail_immediately_instead_of_blocking(self):
        from minecraft_harness.environment import read_properties
        fifo = self.root / 'fifo'
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, 'regular file'):
            read_level(fifo)
        with self.assertRaisesRegex(ValueError, 'regular file'):
            read_properties(fifo)

    def test_actual_gamerules_and_nonsecret_server_properties_are_declared(self):
        self.document['GameRules'] = {'keepInventory': 'false', 'doDaylightCycle': 'true', 'randomTickSpeed': '3'}
        self.write_world()
        with (self.data / 'server.properties').open('a') as stream:
            stream.write('\npvp=true\nview-distance=10\nrcon.password=private-rcon-key\nresource-pack=https://asset.invalid/?token=secret\n')
        result = self.inspect()
        self.assertEqual(result['actual']['game_rules'], self.document['GameRules'])
        self.assertEqual(result['server_properties']['pvp'], 'true')
        self.assertEqual(result['server_properties']['view-distance'], '10')
        self.assertNotIn('rcon.password', result['server_properties'])
        self.assertNotIn('resource-pack', result['server_properties'])
        self.assertNotIn('private-rcon-key', json.dumps(result))
        self.assertNotIn('token=secret', json.dumps(result))

    def test_vanilla_server_defaults_and_no_dead_spigot_yml(self):
        from minecraft_harness.environment import read_properties
        repo_root = Path(__file__).resolve().parents[1]
        props = read_properties(repo_root / 'infra' / 'server.properties')
        self.assertEqual(props['view-distance'], '10')
        self.assertEqual(props['simulation-distance'], '10')
        self.assertEqual(props['gamemode'], 'survival')
        self.assertEqual(props['difficulty'], 'easy')
        self.assertEqual(props['enable-command-block'], 'false')
        self.assertFalse((repo_root / 'infra' / 'spigot.yml').exists())
        self.assertNotIn('spigot.yml', (repo_root / 'infra' / 'server.Dockerfile').read_text(encoding='utf-8'))
        self.assertNotIn('spigot.yml', (repo_root / 'infra' / 'server-entrypoint.sh').read_text(encoding='utf-8'))
        self.assertNotIn('spigot.yml', (repo_root / 'infra' / '.dockerignore').read_text(encoding='utf-8'))
        env_example_lines = (repo_root / 'infra' / '.env.example').read_text(encoding='utf-8').splitlines()
        self.assertIn('MC_SEED=', env_example_lines)
        self.assertNotIn('MC_SEED=42', env_example_lines)

    def test_server_entrypoint_allows_empty_seed_and_validates_signed_integers(self):
        import subprocess
        repo_root = Path(__file__).resolve().parents[1]
        entrypoint = (repo_root / 'infra' / 'server-entrypoint.sh').read_text(encoding='utf-8')
        # Rewrite container paths /data, /opt/minecraft, and final exec java for hermetic testing.
        for seed_val, expected_rc, expected_line in (
            ('', 0, 'level-seed='),
            ('42', 0, 'level-seed=42'),
            ('-9223372036854775808', 0, 'level-seed=-9223372036854775808'),
            ('-', 64, None),
            ('abc', 64, None),
            ('1-2', 64, None),
        ):
            with self.subTest(seed=seed_val):
                case_dir = Path(tempfile.mkdtemp(dir=self.root))
                data_dir = case_dir / 'data'
                opt_dir = case_dir / 'opt'
                ctrl_dir = case_dir / 'ctrl'
                data_dir.mkdir()
                opt_dir.mkdir()
                (opt_dir / 'server.properties').write_text(
                    (repo_root / 'infra' / 'server.properties').read_text(encoding='utf-8'),
                    encoding='utf-8',
                )
                patched = (
                    entrypoint
                    .replace('/data', str(data_dir))
                    .replace('/opt/minecraft', str(opt_dir))
                    .replace('exec java ', 'exit 0 # ')
                )
                script_path = case_dir / 'entry.sh'
                script_path.write_text(patched, encoding='utf-8')
                env = {
                    'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                    'ACCEPT_EULA': 'true',
                    'HARNESS_CONTROL_DIR': str(ctrl_dir),
                    'MC_SEED': seed_val,
                }
                proc = subprocess.run(['sh', str(script_path)], env=env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, expected_rc, proc.stderr)
                if expected_line is not None:
                    lines = (data_dir / 'server.properties').read_text(encoding='utf-8').splitlines()
                    self.assertIn(expected_line, lines)

    def test_explicit_config_seed_reports_fixed_seed_deviation(self):
        random_dir = self.root / 'rand-explicit'
        identity = provision_world(random_dir)
        (random_dir / 'world').mkdir()
        doc = {'Version': {'Name': '1.20.4'}, 'WorldGenSettings': {'seed': identity['seed']},
               'GameType': 0, 'Difficulty': 1, 'hardcore': 0, 'allowCommands': 0}
        raw = bytes([10]) + text('') + nbt_compound({'Data': doc})
        (random_dir / 'world' / 'level.dat').write_bytes(gzip.compress(raw))

        # True random world with experiment.seed=None has zero deviations.
        cfg_rand = validate_config({
            'experiment': {'profile': 'paper_aligned', 'seed': None},
            'runtime': {'mode': 'minecraft', 'lifecycle': 'paper_aligned', 'url': 'http://127.0.0.1:3001'},
            'server': {'world_dir': str(random_dir / 'world'), 'require_fresh_world': True},
            'workspace': {'provision': True}, 'observer': {'mode': 'llm'},
        })
        res_rand = inspect_environment(cfg_rand, run_id='run-rand')
        self.assertEqual(res_rand['deviations'], [])

        # Explicitly fixing experiment.seed flags fixed_seed even if marker says new_random.
        cfg_fixed = validate_config({
            'experiment': {'profile': 'paper_aligned', 'seed': identity['seed']},
            'runtime': {'mode': 'minecraft', 'lifecycle': 'paper_aligned', 'url': 'http://127.0.0.1:3001'},
            'server': {'world_dir': str(random_dir / 'world'), 'require_fresh_world': True},
            'workspace': {'provision': True}, 'observer': {'mode': 'llm'},
        })
        res_fixed = inspect_environment(cfg_fixed, run_id='run-rand', resume=True)
        self.assertEqual(res_fixed['deviations'], ['fixed_seed'])

    def test_prepare_world_marker_never_stamps_fixed_seed_as_new_random(self):
        import subprocess
        import sys
        repo_root = Path(__file__).resolve().parents[1]
        run_paper = (repo_root / 'run-paper.sh').read_text(encoding='utf-8')
        # Extract the Python snippet embedded in prepare_world_marker.
        start = run_paper.index("<<'PYMARK'\n") + len("<<'PYMARK'\n")
        end = run_paper.index("\nPYMARK", start)
        snippet = run_paper[start:end]

        def run_marker(seed_val, *, cfg_seed=None, props_seed='', env_seed='', env_origin=''):
            case_dir = Path(tempfile.mkdtemp(dir=self.root))
            world_dir = case_dir / 'world'
            world_dir.mkdir()
            doc = {'Version': {'Name': '1.20.4'}, 'WorldGenSettings': {'seed': seed_val},
                   'GameType': 0, 'Difficulty': 1, 'hardcore': 0, 'allowCommands': 0}
            raw = bytes([10]) + text('') + nbt_compound({'Data': doc})
            (world_dir / 'level.dat').write_bytes(gzip.compress(raw))
            (case_dir / 'server.properties').write_text(f'level-seed={props_seed}\n', encoding='utf-8')
            cfg_path = case_dir / 'config.yaml'
            cfg_path.write_text(
                f"experiment:\n  profile: strict\n  seed: {'null' if cfg_seed is None else cfg_seed}\n",
                encoding='utf-8',
            )
            env = {
                'PATH': os.environ.get('PATH', '/usr/bin'),
                'PYTHONPATH': str(repo_root / 'src'),
                'MC_SEED': env_seed,
                'MC_SEED_ORIGIN': env_origin,
            }
            proc = subprocess.run(
                [sys.executable, '-c', snippet, str(world_dir), str(cfg_path)],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(proc.returncode, 0)
            return json.loads((case_dir / '.harness-world.json').read_text(encoding='utf-8'))

        # 1. Fixed seed=42 from server.properties or env must NEVER be new_random.
        self.assertEqual(run_marker(42, props_seed='42', env_seed='42')['origin'], 'new_seeded')
        self.assertEqual(run_marker(42, props_seed='42', env_seed='42', env_origin='new_random')['origin'], 'new_seeded')
        # 2. Explicitly configured fixed seed in config.yaml -> new_seeded.
        self.assertEqual(run_marker(987654321, cfg_seed=987654321)['origin'], 'new_seeded')
        # 3. Blank MC_SEED + blank level-seed (Vanilla random generation) -> new_random.
        self.assertEqual(run_marker(1234567890123456, props_seed='', env_seed='')['origin'], 'new_random')
        # 4. prepare_deployment.py freshly generated random seed -> new_random.
        self.assertEqual(
            run_marker(-987654321012345, props_seed='-987654321012345',
                       env_seed='-987654321012345', env_origin='new_random')['origin'],
            'new_random',
        )
