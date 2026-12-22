import test from 'node:test';
import assert from 'node:assert/strict';
import {
  buildContainerCreateArgs,
  buildContainerStartArgs,
  buildEngineGlobalArgs,
  containerEngineEnv,
  copySafeWorkerConfig,
  DEFAULT_WORKER_NPROC_LIMIT,
  MAX_SYNC_BLOCK_MS_DEFAULT,
  MAX_SYNC_BLOCK_MS_MAX,
  MAX_SYNC_BLOCK_MS_MIN,
  normalizeSocketPath,
  PHYSICS_STALL_MS_DEFAULT,
  PHYSICS_STALL_MS_MAX,
  PHYSICS_STALL_MS_MIN,
  resolveSandboxRuntime,
  SAFE_WORKER_FIELDS,
} from '../src/worker-host.js';

function workerConfig(overrides = {}) {
  return {
    mode: 'fake', username: 'alice', version: '1.20.4', lifecycle: 'strict',
    maxBackgroundJobs: 8, remainingRunMs: 1000, runDeadlineAt: 123456,
    maxLogs: 128, maxLogBytes: 262144, maxResultBytes: 262144,
    leftoverPolicy: 'reset', chatDelivery: 'events', maxLeftoverScopes: 256,
    paperSingleProgram: false, physicsStallMs: 30000,
    // Fields the launcher must never forward from an untrusted worker_config.
    host: 'evil.example.test', port: 31337, env: { SECRET: 'leak' },
    image: 'custom:latest', network: 'host', mounts: ['/:/host'],
    ...overrides,
  };
}

const fixed = { host: '127.0.0.1', port: 25565 };

test('safe worker config copies only declared fields and fixes the game target', () => {
  const safe = copySafeWorkerConfig(workerConfig(), fixed);
  assert.deepEqual(Object.keys(safe).sort(), [...SAFE_WORKER_FIELDS, 'physicsStallMs', 'maxSyncBlockMs', 'host', 'port'].sort());
  assert.equal(safe.host, '127.0.0.1');
  assert.equal(safe.port, 25565);
  assert.equal(safe.env, undefined);
  assert.equal(safe.image, undefined);
  assert.equal(safe.network, undefined);
  assert.equal(safe.mounts, undefined);
  assert.equal(safe.username, 'alice');
  assert.equal(safe.mode, 'fake');
});

test('physicsStallMs is copied as a validated integer', () => {
  for (const value of [PHYSICS_STALL_MS_MIN, 15000, PHYSICS_STALL_MS_MAX]) {
    assert.equal(copySafeWorkerConfig(workerConfig({ physicsStallMs: value }), fixed).physicsStallMs, value);
  }
  // Missing (e.g. an older supervisor) defaults to the documented interval.
  assert.equal(copySafeWorkerConfig(workerConfig({ physicsStallMs: undefined }), fixed).physicsStallMs,
    PHYSICS_STALL_MS_DEFAULT);
});

test('physicsStallMs outside the supported range is rejected', () => {
  for (const value of [PHYSICS_STALL_MS_MIN - 1, PHYSICS_STALL_MS_MAX + 1, 0, -1,
    15000.5, '15000', true, null, NaN, Infinity]) {
    assert.throws(() => copySafeWorkerConfig(workerConfig({ physicsStallMs: value }), fixed),
      /physicsStallMs/, `physicsStallMs=${String(value)} must be rejected`);
  }
});

test('maxSyncBlockMs defaults, accepts 0 or bounded ints, and rejects invalid values', () => {
  assert.equal(
    copySafeWorkerConfig(workerConfig({ maxSyncBlockMs: undefined }), fixed).maxSyncBlockMs,
    MAX_SYNC_BLOCK_MS_DEFAULT,
  );
  assert.equal(MAX_SYNC_BLOCK_MS_DEFAULT, 10000);
  for (const value of [0, MAX_SYNC_BLOCK_MS_MIN, 250, MAX_SYNC_BLOCK_MS_MAX]) {
    assert.equal(copySafeWorkerConfig(workerConfig({ maxSyncBlockMs: value }), fixed).maxSyncBlockMs, value);
  }
  for (const value of [50, MAX_SYNC_BLOCK_MS_MIN - 1, 99999, MAX_SYNC_BLOCK_MS_MAX + 1, -1, 250.5, 'bad', '250', true, null, NaN, Infinity]) {
    assert.throws(() => copySafeWorkerConfig(workerConfig({ maxSyncBlockMs: value }), fixed),
      /maxSyncBlockMs/, `maxSyncBlockMs=${String(value)} must be rejected`);
  }
});

test('a non-object worker configuration is rejected', () => {
  for (const value of [null, undefined, 'worker', 42, []]) {
    assert.throws(() => copySafeWorkerConfig(value, fixed), /object/i);
  }
});

test('stability guard flags default cleanly and validate types in copySafeWorkerConfig', () => {
  const defaults = copySafeWorkerConfig(workerConfig(), fixed);
  assert.equal(defaults.physicsGuard, true);
  assert.equal(defaults.pathfinderRejectionGuard, true);
  assert.equal(defaults.softResetEnabled, true);
  assert.equal(defaults.attackGuardMode, 'anti_kick');

  const disabled = copySafeWorkerConfig(workerConfig({
    physicsGuard: false,
    pathfinderRejectionGuard: false,
    softResetEnabled: false,
    attackGuardMode: 'off',
  }), fixed);
  assert.equal(disabled.physicsGuard, false);
  assert.equal(disabled.pathfinderRejectionGuard, false);
  assert.equal(disabled.softResetEnabled, false);
  assert.equal(disabled.attackGuardMode, 'off');

  assert.throws(() => copySafeWorkerConfig(workerConfig({ physicsGuard: '0' }), fixed), /physicsGuard/);
  assert.throws(() => copySafeWorkerConfig(workerConfig({ pathfinderRejectionGuard: 0 }), fixed), /pathfinderRejectionGuard/);
  assert.throws(() => copySafeWorkerConfig(workerConfig({ softResetEnabled: 'false' }), fixed), /softResetEnabled/);
  assert.throws(() => copySafeWorkerConfig(workerConfig({ attackGuardMode: 'strict' }), fixed), /attackGuardMode/);
});

test('containerEngineEnv preserves rootless Podman env and strips secrets', () => {
  const source = {
    PATH: '/usr/local/bin:/usr/bin',
    DOCKER_HOST: 'unix:///var/run/docker.sock',
    HOME: '/home/logan',
    XDG_RUNTIME_DIR: '/run/user/1004',
    XDG_CONFIG_HOME: '/home/logan/.config',
    XDG_DATA_HOME: '/home/logan/.local/share',
    CONTAINER_HOST: 'unix:///run/user/1004/podman/podman.sock',
    CONTAINERS_CONF: '/etc/containers/containers.conf',
    CONTAINERS_STORAGE_CONF: '/etc/containers/storage.conf',
    TMPDIR: '/ssd_data1/users/logan/tmp',
    WORKER_HOST_TOKEN: 'super-secret-token-value',
    OPENAI_API_KEY: 'sk-secret',
  };
  const dockerEnv = containerEngineEnv('docker', source);
  assert.deepEqual(dockerEnv, { PATH: source.PATH, DOCKER_HOST: source.DOCKER_HOST });

  const podmanEnv = containerEngineEnv('podman', source);
  assert.equal(podmanEnv.PATH, source.PATH);
  assert.equal(podmanEnv.HOME, source.HOME);
  assert.equal(podmanEnv.XDG_RUNTIME_DIR, source.XDG_RUNTIME_DIR);
  assert.equal(podmanEnv.XDG_CONFIG_HOME, source.XDG_CONFIG_HOME);
  assert.equal(podmanEnv.XDG_DATA_HOME, source.XDG_DATA_HOME);
  assert.equal(podmanEnv.CONTAINER_HOST, source.CONTAINER_HOST);
  assert.equal(podmanEnv.CONTAINERS_CONF, source.CONTAINERS_CONF);
  assert.equal(podmanEnv.CONTAINERS_STORAGE_CONF, source.CONTAINERS_STORAGE_CONF);
  assert.equal(podmanEnv.TMPDIR, source.TMPDIR);
  assert.equal(podmanEnv.WORKER_HOST_TOKEN, undefined);
  assert.equal(podmanEnv.OPENAI_API_KEY, undefined);
  assert.equal(podmanEnv.DOCKER_HOST, undefined);

  assert.throws(() => containerEngineEnv('nerdctl', source), /docker or podman/);
});

test('buildContainerCreateArgs emits Docker/Podman read-only, runsc, and P1-33 nproc ulimit flags', () => {
  const baseConfig = {
    containerEngine: 'docker',
    maxWorkerMemory: '512m',
    sandboxRuntime: '',
    nprocLimit: DEFAULT_WORKER_NPROC_LIMIT,
    viewerPort: 0,
    workerIp: '172.24.0.11',
    network: 'mc_worker1',
    image: 'minecraft-harness-worker:research',
  };
  const safeWorker = copySafeWorkerConfig(workerConfig(), fixed);

  // Docker + default (runc): --pids-limit 64, no --read-only-tmpfs=false.
  const dockerDefault = buildContainerCreateArgs(baseConfig, { name: 'w1', label: 'l=1', safeWorker });
  assert.equal(dockerDefault[0], 'create');
  assert.ok(dockerDefault.includes('--pids-limit'));
  assert.ok(!dockerDefault.includes('--read-only-tmpfs=false'));
  assert.ok(!dockerDefault.includes('--ulimit'));

  // Docker + runsc: omits --pids-limit, adds --ulimit nproc=256:256 and --runtime runsc after create.
  const dockerRunsc = buildContainerCreateArgs({ ...baseConfig, sandboxRuntime: 'runsc' }, { name: 'w1', label: 'l=1', safeWorker });
  assert.equal(dockerRunsc[0], 'create');
  assert.ok(!dockerRunsc.includes('--pids-limit'));
  assert.equal(dockerRunsc[dockerRunsc.indexOf('--ulimit') + 1], 'nproc=256:256');
  assert.equal(dockerRunsc[dockerRunsc.indexOf('--runtime') + 1], 'runsc');

  // Podman + default (crun): adds --read-only-tmpfs=false + --pids-limit 64 + --cpus 1.
  const podmanDefault = buildContainerCreateArgs({ ...baseConfig, containerEngine: 'podman' }, { name: 'w1', label: 'l=1', safeWorker });
  assert.equal(podmanDefault[0], 'create');
  assert.ok(podmanDefault.includes('--read-only-tmpfs=false'));
  assert.ok(podmanDefault.includes('--pids-limit'));
  assert.equal(podmanDefault[podmanDefault.indexOf('--cpus') + 1], '1');

  // Viewer enabled bumps default worker CPUs to 2; explicit workerCpus overrides both.
  const withViewer = buildContainerCreateArgs({ ...baseConfig, containerEngine: 'podman', viewerPort: 34141 }, { name: 'w1', label: 'l=1', safeWorker });
  assert.equal(withViewer[withViewer.indexOf('--cpus') + 1], '2');
  const explicitCpus = buildContainerCreateArgs({ ...baseConfig, containerEngine: 'podman', viewerPort: 34141, workerCpus: '3' }, { name: 'w1', label: 'l=1', safeWorker });
  assert.equal(explicitCpus[explicitCpus.indexOf('--cpus') + 1], '3');

  // Podman + runsc: global --runtime /usr/local/bin/runsc --runtime-flag=ignore-cgroups BEFORE create + --ulimit nproc=128:128.
  const podmanRunsc = buildContainerCreateArgs(
    { ...baseConfig, containerEngine: 'podman', sandboxRuntime: 'runsc', nprocLimit: 128 },
    { name: 'w1', label: 'l=1', safeWorker, existsSyncFn: p => p === '/usr/local/bin/runsc' },
  );
  const createIndex = podmanRunsc.indexOf('create');
  assert.equal(createIndex, 3);
  assert.deepEqual(podmanRunsc.slice(0, 3), ['--runtime', '/usr/local/bin/runsc', '--runtime-flag=ignore-cgroups']);
  assert.ok(podmanRunsc.includes('--read-only-tmpfs=false'));
  assert.ok(!podmanRunsc.includes('--pids-limit'));
  assert.equal(podmanRunsc[podmanRunsc.indexOf('--ulimit') + 1], 'nproc=128:128');

  assert.equal(resolveSandboxRuntime('podman', 'runsc', () => false), 'runsc');
  assert.equal(normalizeSocketPath('unix:///tmp/mc-worker.sock'), '/tmp/mc-worker.sock');
  assert.equal(normalizeSocketPath('/tmp/mc-worker.sock'), '/tmp/mc-worker.sock');
  assert.throws(() => normalizeSocketPath('relative.sock'), /absolute path/);

  // Podman + runsc must also prepend global --runtime / --runtime-flag=ignore-cgroups before `start`.
  const podmanRunscStart = buildContainerStartArgs(
    { ...baseConfig, containerEngine: 'podman', sandboxRuntime: 'runsc' },
    { name: 'w1', existsSyncFn: p => p === '/usr/local/bin/runsc' },
  );
  assert.deepEqual(podmanRunscStart, [
    '--runtime', '/usr/local/bin/runsc', '--runtime-flag=ignore-cgroups',
    'start', '--attach', '--interactive', 'w1',
  ]);
  assert.deepEqual(
    buildEngineGlobalArgs({ ...baseConfig, containerEngine: 'docker', sandboxRuntime: 'runsc' }),
    [],
  );
  assert.deepEqual(
    buildContainerStartArgs({ ...baseConfig, containerEngine: 'docker', sandboxRuntime: 'runsc' }, { name: 'w1' }),
    ['start', '--attach', '--interactive', 'w1'],
  );
  assert.deepEqual(
    buildContainerStartArgs({ ...baseConfig, containerEngine: 'podman', sandboxRuntime: '' }, { name: 'w1' }),
    ['start', '--attach', '--interactive', 'w1'],
  );
});
