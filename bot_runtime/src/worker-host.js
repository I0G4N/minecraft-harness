// Privileged launcher service. Keep this outside every generated-code namespace.
// Fixed per-agent image/network; never accepts container options or mounts over RPC.
import net from 'node:net';
import { chmodSync, existsSync, lstatSync, unlinkSync } from 'node:fs';
import { spawn, fork } from 'node:child_process';
import { timingSafeEqual, randomUUID } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { resolve } from 'node:path';
import { MAX_IPC_FRAME_BYTES } from './limits.js';
import { ATTACK_GUARD_MODES } from './client-movement-guard.js';

export const SUPPORTED_CONTAINER_ENGINES = Object.freeze(['docker', 'podman']);
export const PODMAN_PRESERVED_ENV_KEYS = Object.freeze([
  'HOME',
  'XDG_RUNTIME_DIR',
  'XDG_CONFIG_HOME',
  'XDG_DATA_HOME',
  'CONTAINER_HOST',
  'CONTAINERS_CONF',
  'CONTAINERS_STORAGE_CONF',
  'TMPDIR',
]);
export const DEFAULT_WORKER_NPROC_LIMIT = 256;
const DEFAULT_RUNSC_PATH = '/usr/local/bin/runsc';

export function containerEngineEnv(engine = 'docker', sourceEnv = process.env) {
  if (!SUPPORTED_CONTAINER_ENGINES.includes(engine)) {
    throw new Error('CONTAINER_ENGINE must be docker or podman');
  }
  const env = { PATH: sourceEnv.PATH ?? '/usr/bin:/bin' };
  if (engine === 'docker') {
    if (sourceEnv.DOCKER_HOST) env.DOCKER_HOST = sourceEnv.DOCKER_HOST;
    return env;
  }
  for (const key of PODMAN_PRESERVED_ENV_KEYS) {
    if (sourceEnv[key]) env[key] = sourceEnv[key];
  }
  return env;
}

export function normalizeSocketPath(value) {
  if (value === undefined || value === null || value === '') return '';
  if (typeof value !== 'string') throw new Error('WORKER_HOST_SOCKET must be a string path or unix:// URI');
  let socketPath = value;
  if (socketPath.startsWith('unix://')) {
    const url = new URL(socketPath);
    if (url.hostname || url.port || url.username || url.password || url.search || url.hash) {
      throw new Error('WORKER_HOST_SOCKET unix URI must be unix:///absolute/path');
    }
    socketPath = decodeURIComponent(url.pathname);
  }
  if (!socketPath.startsWith('/') || socketPath.length < 2 || socketPath.includes('\0') || Buffer.byteLength(socketPath) > 107) {
    throw new Error('WORKER_HOST_SOCKET must be an absolute path of at most 107 UTF-8 bytes');
  }
  return socketPath;
}

export function resolveSandboxRuntime(engine, sandboxRuntime, existsSyncFn = existsSync) {
  if (!sandboxRuntime) return '';
  if (engine === 'podman' && sandboxRuntime === 'runsc' && existsSyncFn(DEFAULT_RUNSC_PATH)) {
    return DEFAULT_RUNSC_PATH;
  }
  return sandboxRuntime;
}

export function buildEngineGlobalArgs(config, existsSyncFn = existsSync) {
  const engine = config.containerEngine ?? 'docker';
  const runtimePath = resolveSandboxRuntime(engine, config.sandboxRuntime, existsSyncFn);
  // On Rootless Podman 3.4.4, `--runtime` and `--runtime-flag=ignore-cgroups`
  // are global flags placed BEFORE both `create` and `start` (Podman 3.4.4
  // does not persist `--runtime-flag=ignore-cgroups` across create -> start).
  return engine === 'podman' && runtimePath
    ? ['--runtime', runtimePath, '--runtime-flag=ignore-cgroups']
    : [];
}

export function buildContainerStartArgs(config, { name, existsSyncFn = existsSync }) {
  return [
    ...buildEngineGlobalArgs(config, existsSyncFn),
    'start', '--attach', '--interactive', name,
  ];
}

export function resolveWorkerCpus(config) {
  const explicit = config?.workerCpus;
  if (explicit !== undefined && explicit !== null && explicit !== '') {
    const num = Number(explicit);
    if (!Number.isFinite(num) || num < 0.25 || num > 8) {
      throw new Error('WORKER_CPUS must be a finite number between 0.25 and 8');
    }
    return String(num);
  }
  return Number(config?.viewerPort) > 0 ? '2' : '1';
}

export function buildContainerCreateArgs(config, { name, label, safeWorker, existsSyncFn = existsSync }) {
  const engine = config.containerEngine ?? 'docker';
  const runtimePath = resolveSandboxRuntime(engine, config.sandboxRuntime, existsSyncFn);
  const globalArgs = buildEngineGlobalArgs(config, existsSyncFn);
  const dockerRuntimeArgs = engine !== 'podman' && runtimePath
    ? ['--runtime', runtimePath]
    : [];
  const readOnlyArgs = engine === 'podman'
    ? ['--read-only', '--read-only-tmpfs=false']
    : ['--read-only'];
  const resourceLimits = ['--memory', config.maxWorkerMemory, '--cpus', resolveWorkerCpus(config)];
  // runsc rejects --pids-limit (unsupported cgroup knob) and would fail to
  // create the sandbox. Keep --pids-limit 64 under runc/crun, and apply
  // --ulimit nproc=<N>:<N> whenever an OCI sandbox runtime is active so
  // untrusted code cannot mount a thread-bomb DoS (P1-33).
  if (!runtimePath) {
    resourceLimits.push('--pids-limit', '64');
  } else {
    const nproc = config.nprocLimit ?? DEFAULT_WORKER_NPROC_LIMIT;
    resourceLimits.push('--ulimit', `nproc=${nproc}:${nproc}`);
  }
  const viewerArgs = config.viewerPort ? ['--env', `VIEWER_PORT=${config.viewerPort}`, '--env', 'VIEWER_BIND=0.0.0.0', '--env', 'VIEWER_FIRST_PERSON=true', '--env', 'VIEWER_VIEW_DISTANCE=4'] : [];
  return [
    ...globalArgs,
    'create',
    '--name', name,
    '--label', label,
    ...readOnlyArgs,
    '--cap-drop', 'ALL',
    '--security-opt', 'no-new-privileges',
    '--user', '1000:1000',
    ...resourceLimits,
    ...viewerArgs,
    ...(config.workerIp ? ['--ip', config.workerIp] : []),
    '--network', config.network,
    ...dockerRuntimeArgs,
    '--interactive', '--attach', 'stdin', '--attach', 'stdout', '--attach', 'stderr',
    '--log-driver', 'none',
    '--env', `BOT_WORKER_CONFIG=${JSON.stringify(safeWorker)}`,
    config.image,
  ];
}

function runContainerCommand(engine, env, args, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const proc = spawn(engine, args, { stdio: ['ignore', 'pipe', 'pipe'], env });
    let stdout = '', stderr = '';
    let settled = false;
    const done = (fn, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      fn(value);
    };
    const timer = setTimeout(() => {
      try { proc.kill('SIGKILL'); } catch {}
      done(reject, new Error(`${engine} operation timed out`));
    }, timeoutMs);
    proc.stdout.on('data', chunk => { stdout = (stdout + chunk).slice(-65536); });
    proc.stderr.on('data', chunk => { stderr = (stderr + chunk).slice(-8192); });
    proc.once('error', error => done(reject, error));
    // Resolve on 'close' (not 'exit') so stdout/stderr pipes have drained completely.
    proc.once('close', code => done(resolve, { code, stdout, stderr }));
  });
}
const equalToken = (a, b) => typeof a === 'string' && Buffer.byteLength(a) === Buffer.byteLength(b) && timingSafeEqual(Buffer.from(a), Buffer.from(b));

// Fields the launcher is allowed to forward from the supervisor-supplied
// worker_config. Everything else is dropped; the game identity/network target
// always comes from this launcher's fixed configuration.
export const SAFE_WORKER_FIELDS = Object.freeze(['mode', 'username', 'version', 'lifecycle', 'maxBackgroundJobs', 'remainingRunMs', 'runDeadlineAt', 'maxLogs', 'maxLogBytes', 'maxResultBytes', 'leftoverPolicy', 'chatDelivery', 'maxLeftoverScopes', 'paperSingleProgram', 'physicsGuard', 'pathfinderRejectionGuard', 'softResetEnabled', 'attackGuardMode']);
export const PHYSICS_STALL_MS_MIN = 3000;
export const PHYSICS_STALL_MS_MAX = 60000;
export const PHYSICS_STALL_MS_DEFAULT = 15000;
export const MAX_SYNC_BLOCK_MS_MIN = 100;
export const MAX_SYNC_BLOCK_MS_MAX = 60000;
export const MAX_SYNC_BLOCK_MS_DEFAULT = 10000;

// Pure allowlist copy + validation (no docker/process access) so the worker
// receives a bounded physics-stall watchdog interval and cannot smuggle
// arbitrary launcher fields through worker_config.
export function copySafeWorkerConfig(worker, fixed = {}) {
  if (!worker || typeof worker !== 'object' || Array.isArray(worker)) throw new Error('Worker configuration must be an object');
  const physicsStallMs = worker.physicsStallMs === undefined ? PHYSICS_STALL_MS_DEFAULT : worker.physicsStallMs;
  if (!Number.isSafeInteger(physicsStallMs) || physicsStallMs < PHYSICS_STALL_MS_MIN || physicsStallMs > PHYSICS_STALL_MS_MAX) throw new Error(`physicsStallMs must be a safe integer between ${PHYSICS_STALL_MS_MIN} and ${PHYSICS_STALL_MS_MAX}`);
  const maxSyncBlockMs = worker.maxSyncBlockMs === undefined ? MAX_SYNC_BLOCK_MS_DEFAULT : worker.maxSyncBlockMs;
  if (!Number.isSafeInteger(maxSyncBlockMs) || (maxSyncBlockMs !== 0 && (maxSyncBlockMs < MAX_SYNC_BLOCK_MS_MIN || maxSyncBlockMs > MAX_SYNC_BLOCK_MS_MAX))) throw new Error(`maxSyncBlockMs must be 0 or a safe integer between ${MAX_SYNC_BLOCK_MS_MIN} and ${MAX_SYNC_BLOCK_MS_MAX}`);
  for (const boolKey of ['physicsGuard', 'pathfinderRejectionGuard', 'softResetEnabled']) {
    if (worker[boolKey] !== undefined && typeof worker[boolKey] !== 'boolean') {
      throw new Error(`${boolKey} must be a boolean`);
    }
  }
  const attackGuardMode = worker.attackGuardMode === undefined ? 'anti_kick' : worker.attackGuardMode;
  if (typeof attackGuardMode !== 'string' || !ATTACK_GUARD_MODES.includes(attackGuardMode)) {
    throw new Error(`attackGuardMode must be one of ${ATTACK_GUARD_MODES.join(', ')}`);
  }
  const safeWorker = Object.fromEntries(SAFE_WORKER_FIELDS.map(key => [key, worker[key]]));
  safeWorker.physicsStallMs = physicsStallMs;
  safeWorker.maxSyncBlockMs = maxSyncBlockMs;
  safeWorker.physicsGuard = worker.physicsGuard ?? true;
  safeWorker.pathfinderRejectionGuard = worker.pathfinderRejectionGuard ?? true;
  safeWorker.softResetEnabled = worker.softResetEnabled ?? true;
  safeWorker.attackGuardMode = attackGuardMode;
  if (fixed.host !== undefined) safeWorker.host = fixed.host;
  if (fixed.port !== undefined) safeWorker.port = fixed.port;
  return safeWorker;
}

export async function startWorkerHost(options = {}) {
  const config = {
    agentId: options.agentId ?? process.env.WORKER_AGENT_ID,
    token: options.token ?? process.env.WORKER_HOST_TOKEN,
    id: options.id ?? process.env.WORKER_HOST_ID,
    containerEngine: options.containerEngine ?? process.env.CONTAINER_ENGINE ?? 'docker',
    image: options.image ?? process.env.WORKER_SANDBOX_IMAGE ?? 'minecraft-harness-worker:research',
    network: options.network ?? process.env.WORKER_NETWORK ?? 'none',
    bind: options.bind ?? process.env.WORKER_BIND ?? '127.0.0.1',
    port: Number(options.port ?? process.env.WORKER_PORT ?? 3901),
    socketPath: normalizeSocketPath(options.socketPath ?? process.env.WORKER_HOST_SOCKET ?? ''),
    identityProxy: options.identityProxy ?? process.env.WORKER_IDENTITY_PROXY === 'true',
    mcHost: options.mcHost ?? process.env.WORKER_MC_HOST,
    mcPort: Number(options.mcPort ?? process.env.WORKER_MC_PORT ?? 25565),
    maxWatchdogMs: Number(options.maxWatchdogMs ?? 10000),
    maxWorkerMemory: options.maxWorkerMemory ?? process.env.WORKER_MAX_MEMORY ?? '512m',
    workerCpus: options.workerCpus ?? process.env.WORKER_CPUS ?? '',
    sandboxRuntime: options.sandboxRuntime ?? process.env.WORKER_SANDBOX_RUNTIME ?? '',
    nprocLimit: Number(options.nprocLimit ?? process.env.WORKER_NPROC_LIMIT ?? DEFAULT_WORKER_NPROC_LIMIT),
    viewerPort: Number(options.viewerPort ?? process.env.WORKER_VIEWER_PORT ?? 0),
    workerIp: options.workerIp ?? process.env.WORKER_IP ?? '',
    createTimeoutMs: Number(options.createTimeoutMs ?? 15000),
    onGuardianLost: typeof options.onGuardianLost === 'function' ? options.onGuardianLost : null,
  };
  if (!SUPPORTED_CONTAINER_ENGINES.includes(config.containerEngine)) throw new Error('CONTAINER_ENGINE must be docker or podman');
  if (!/^[A-Za-z0-9_]{1,16}$/.test(config.agentId ?? '') || !/^[A-Za-z0-9_-]{1,48}$/.test(config.id ?? '') || typeof config.token !== 'string' || config.token.length < 16) throw new Error('Fixed WORKER_AGENT_ID, stable WORKER_HOST_ID and strong WORKER_HOST_TOKEN required');
  if (!/^[A-Za-z0-9][A-Za-z0-9_.:/@-]*$/.test(config.image) || !/^[A-Za-z0-9][A-Za-z0-9_.-]*$/.test(config.network)) throw new Error('Invalid fixed worker image/network');
  if (config.sandboxRuntime && !(/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(config.sandboxRuntime) || (/^\/[A-Za-z0-9_./-]{1,127}$/.test(config.sandboxRuntime) && !config.sandboxRuntime.includes('..')))) throw new Error('Invalid OCI sandbox runtime name');
  if (!Number.isSafeInteger(config.nprocLimit) || config.nprocLimit < 1 || config.nprocLimit > 65536) throw new Error('Invalid WORKER_NPROC_LIMIT');
  if (!(config.viewerPort === 0 || (Number.isInteger(config.viewerPort) && config.viewerPort >= 1024 && config.viewerPort <= 65535))) throw new Error('Invalid WORKER_VIEWER_PORT');
  if (config.workerIp && !/^(?:\d{1,3}\.){3}\d{1,3}$/.test(config.workerIp)) throw new Error('Invalid WORKER_IP');
  if (!Number.isSafeInteger(config.maxWatchdogMs) || config.maxWatchdogMs < 100 || config.maxWatchdogMs > 60000) throw new Error('Invalid worker watchdog');
  if (!Number.isSafeInteger(config.createTimeoutMs) || config.createTimeoutMs < 1000 || config.createTimeoutMs > 120000) throw new Error('Invalid create timeout');
  const engineEnv = containerEngineEnv(config.containerEngine);
  const engineExec = (args, timeoutMs = config.createTimeoutMs) => runContainerCommand(config.containerEngine, engineEnv, args, timeoutMs);
  const label = `mc-harness.worker-host=${config.id}`;
  // A launcher crash must not strand a sandbox before a replacement connects.
  const prior = await engineExec(['ps', '-aq', '--filter', `label=${label}`]);
  if (prior.code !== 0) throw new Error('Cannot enumerate old worker containers');
  for (const id of prior.stdout.trim().split(/\s+/).filter(Boolean)) {
    const removed = await engineExec(['rm', '-f', id]);
    if (removed.code !== 0) throw new Error('Cannot remove old worker container');
  }
  const guardian = fork(fileURLToPath(new URL('./worker-host-guardian.js', import.meta.url)), [], {
    detached: true,
    env: {
      ...engineEnv,
      CONTAINER_ENGINE: config.containerEngine,
      WORKER_HOST_GUARD_ID: config.id,
      WORKER_HOST_GUARD_MS: String(config.maxWatchdogMs),
    },
    stdio: ['ignore', 'ignore', 'ignore', 'ipc'],
  });
  let guardianExpectedExit = false;
  let guardianDeathHandled = false;
  const guardianPulse = setInterval(() => { if (guardian.connected) guardian.send({ type: 'pulse' }, () => {}); }, Math.max(25, Math.min(1000, config.maxWatchdogMs / 4)));
  guardianPulse.unref();
  const active = new Map();
  const sockets = new Set();
  const receipts = new Map();
  let closing = false;
  let serverClosed = false;
  function send(socket, value) {
    if (!socket || socket.destroyed) return;
    const line = JSON.stringify(value);
    if (Buffer.byteLength(line) > MAX_IPC_FRAME_BYTES + 4096 || socket.writableLength > MAX_IPC_FRAME_BYTES * 2) { socket.destroy(); return; }
    socket.write(line + '\n');
  }
  function unlinkSocketFile() {
    if (!config.socketPath) return;
    try { unlinkSync(config.socketPath); } catch (error) { if (error?.code !== 'ENOENT') throw error; }
  }
  async function closeServerOnly() {
    if (serverClosed) return;
    serverClosed = true;
    for (const socket of sockets) socket.destroy();
    await new Promise(resolve => server.close(() => resolve()));
    try { unlinkSocketFile(); } catch {}
  }
  async function stop(record, reason = 'control_stopped') {
    console.error('WORKER_STOP', reason, record.name);
    if (record.stopping) return record.stopping;
    const stopPromise = (async () => {
      clearInterval(record.guard); record.guard = null;
      // Finish create before remove: a disconnected control stream must not
      // race an in-flight container create that starts after an absence check.
      if (record.creating) await record.creating;
      clearInterval(record.guard); record.guard = null;
      // Do not rely on the attach CLI exiting to prove container exit.
      const removed = await engineExec(['rm', '-f', record.name]);
      const checked = await engineExec(['inspect', record.name]);
      if (checked.code === 0 || (removed.code !== 0 && !/No such (container|object)/i.test(removed.stderr + checked.stderr))) throw new Error('Sandbox removal could not be confirmed');
      if (record.proc && record.proc.exitCode === null && record.proc.signalCode === null) record.proc.kill('SIGKILL');
      active.delete(record.connectionId);
      const receipt = { type: 'stopped', confirmed_stopped: true, connection_id: record.connectionId, reason, code: record.proc?.exitCode ?? 0, signal: record.proc?.signalCode ?? null };
      receipts.set(record.connectionId, receipt);
      while (receipts.size > 128) receipts.delete(receipts.keys().next().value);
      send(record.socket, receipt);
      record.socket?.end();
      return receipt;
    })();
    record.stopping = stopPromise;
    stopPromise.catch(() => { if (record.stopping === stopPromise) record.stopping = null; });
    return stopPromise;
  }
  async function handleGuardianDeath(reason) {
    if (guardianDeathHandled) return;
    guardianDeathHandled = true;
    closing = true;
    clearInterval(guardianPulse);
    await Promise.allSettled([...active.values()].map(record => stop(record, reason)));
    await closeServerOnly();
    config.onGuardianLost?.(reason);
  }
  guardian.on('error', () => { handleGuardianDeath('launcher_guardian_error').catch(() => {}); });
  guardian.once('exit', () => { clearInterval(guardianPulse); if (!guardianExpectedExit) handleGuardianDeath('launcher_guardian_lost').catch(() => {}); });
  const server = net.createServer(socket => {
    sockets.add(socket); if (!config.socketPath) socket.setNoDelay(true); socket.setEncoding('utf8'); socket.setTimeout(15000);
    let buffer = ''; let authenticated = false; let attached; let handling = Promise.resolve(); let queuedFrames = 0;
    const fail = error => { send(socket, { type: 'error', error: String(error?.message ?? error).slice(0, 1024) }); socket.end(); };
    async function handle(message) {
      if (!authenticated) {
        if (!equalToken(message.token, config.token) || message.agent_id !== config.agentId || typeof message.connection_id !== 'string' || !/^[a-f0-9-]{36}$/.test(message.connection_id)) throw new Error('Forbidden');
        authenticated = true;
        // Keep status/stop available during closing so remote-worker.confirmStopped()
        // can confirm container removal cleanly while shutting down.
        if (message.type === 'status') {
          const record = active.get(message.connection_id);
          send(socket, record ? { type: 'active', connection_id: record.connectionId } : receipts.get(message.connection_id) ?? { type: 'stopped', confirmed_stopped: true, reason: 'no_live_sandbox_after_startup_cleanup', connection_id: message.connection_id });
          socket.end(); return;
        }
        if (message.type === 'stop') {
          const record = active.get(message.connection_id);
          send(socket, record ? await stop(record) : { type: 'stopped', confirmed_stopped: true, connection_id: message.connection_id });
          socket.end(); return;
        }
        if (closing) throw new Error('Launcher closing');
        if (message.type !== 'start' || receipts.has(message.connection_id) || active.size) throw new Error('Old sandbox must be confirmed stopped before another is created');
        const worker = message.worker_config;
        if (!worker || worker.username !== config.agentId || !['fake', 'minecraft'].includes(worker.mode) || !['strict', 'paper_aligned'].includes(worker.lifecycle)) throw new Error('Worker identity or lifecycle invalid');
        if (worker.mode === 'minecraft' && (config.network === 'none' || !config.mcHost || !config.identityProxy)) throw new Error('Minecraft worker requires fixed identity-proxy network and target');
        const watchdog = Math.min(config.maxWatchdogMs, Math.max(100, Number(message.watchdog_ms) || config.maxWatchdogMs));
        // Raise socket timeout to cover create + inspect before remote-worker starts pulsing.
        socket.setTimeout(Math.max(45000, config.createTimeoutMs * 2 + 15000));
        // Copy only declared fields. No incoming environment / container flags.
        const safeWorker = copySafeWorkerConfig(worker, { host: config.mcHost, port: config.mcPort });
        const name = `mc-worker-${config.id}-${randomUUID().slice(0, 8)}`;
        const args = buildContainerCreateArgs(config, { name, label, safeWorker });
        const record = { name, proc: null, guard: null, connectionId: message.connection_id, socket, lastPulse: performance.now(), watchdog, stopping: null };
        attached = record; active.set(record.connectionId, record);
        record.creating = engineExec(args);
        const created = await record.creating;
        if (created.code !== 0) { await stop(record, 'sandbox_create_failed'); throw new Error('Could not create worker sandbox'); }
        if (record.stopping || socket.destroyed || closing) { await stop(record, 'control_lost_during_create'); return; }
        const inspected = await engineExec(['inspect', '--format', '{{.Image}}', name]);
        if (inspected.code !== 0) { await stop(record, 'sandbox_inspection_failed'); throw new Error('Cannot inspect worker image'); }
        // Re-check after inspect so a concurrent stop/disconnect/shutdown cannot
        // launch the container or leak record.guard permanently.
        if (record.stopping || socket.destroyed || closing) { await stop(record, 'control_lost_during_inspect'); return; }
        const rawImageId = inspected.stdout.trim();
        const imageId = /^[a-f0-9]{64}$/i.test(rawImageId) ? `sha256:${rawImageId}` : rawImageId;
        const startArgs = buildContainerStartArgs(config, { name });
        const proc = spawn(config.containerEngine, startArgs, { stdio: ['pipe', 'pipe', 'pipe'], env: engineEnv });
        record.proc = proc;
        record.lastPulse = performance.now();
        socket.setTimeout(Math.max(15000, watchdog * 2));
        record.guard = setInterval(() => { if (performance.now() - record.lastPulse >= watchdog) stop(record, 'control_watchdog_expired').catch(fail); }, Math.max(25, Math.min(1000, watchdog / 4)));
        record.guard.unref();
        let output = '';
        proc.stdout.setEncoding('utf8');
        proc.stdout.on('data', chunk => {
          output += chunk.toString('utf8');
          if (Buffer.byteLength(output) > MAX_IPC_FRAME_BYTES * 2) { stop(record, 'worker_output_limit').catch(fail); return; }
          let newline;
          while ((newline = output.indexOf('\n')) >= 0) {
            const line = output.slice(0, newline); output = output.slice(newline + 1);
            try { send(socket, { type: 'worker', message: JSON.parse(line) }); }
            catch { stop(record, 'invalid_worker_frame').catch(fail); return; }
          }
        });
        proc.stderr.on('data', chunk => send(socket, { type: 'stderr', text: chunk.toString('utf8').slice(-8192) }));
        proc.on('error', () => stop(record, 'container_attach_error').catch(fail));
        proc.stdin.on('error', () => stop(record, 'container_input_error').catch(fail));
        proc.once('close', () => stop(record, 'sandbox_exit').catch(fail));
        send(socket, { type: 'accepted', connection_id: record.connectionId, security: { separate_container: true, read_only: true, no_host_mounts: true, no_control_credentials: true, native_filter_expected: true, identity_bound: Boolean(config.identityProxy), network: config.network, image_id: imageId } });
      } else if (attached && !attached.stopping) {
        if (message.type === 'pulse') attached.lastPulse = performance.now();
        else if (message.type === 'stop') await stop(attached);
        else if (message.type === 'worker') {
          const encoded = JSON.stringify(message.message);
          if (Buffer.byteLength(encoded) > MAX_IPC_FRAME_BYTES || attached.proc.stdin.writableLength > MAX_IPC_FRAME_BYTES * 2) throw new Error('Worker input limit');
          attached.proc.stdin.write(encoded + '\n');
        } else throw new Error('Unknown control message');
      }
    }
    socket.on('data', chunk => {
      buffer += chunk.toString('utf8');
      if (Buffer.byteLength(buffer) > MAX_IPC_FRAME_BYTES * 2) { socket.destroy(); return; }
      let newline;
      while ((newline = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, newline); buffer = buffer.slice(newline + 1);
        if (++queuedFrames > 64) { socket.destroy(); return; }
        handling = handling.then(() => handle(JSON.parse(line))).catch(fail).finally(() => queuedFrames--);
      }
    });
    socket.on('timeout', () => socket.destroy());
    socket.on('error', () => {});
    socket.once('close', () => { sockets.delete(socket); if (attached) stop(attached, 'control_disconnected').catch(() => {}); });
  });
  if (config.socketPath) {
    try {
      const existing = lstatSync(config.socketPath);
      if (!existing.isSocket()) throw new Error(`Refusing to overwrite non-socket path: ${config.socketPath}`);
      unlinkSync(config.socketPath);
    } catch (error) {
      if (error?.code !== 'ENOENT') throw error;
    }
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(config.socketPath, () => {
        server.removeListener('error', reject);
        resolve();
      });
    });
    chmodSync(config.socketPath, 0o600);
  } else {
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(config.port, config.bind, () => {
        server.removeListener('error', reject);
        resolve();
      });
    });
  }
  return { address: server.address(), socketPath: config.socketPath || null, guardian, async close() {
    closing = true;
    await Promise.all([...active.values()].map(record => stop(record, 'launcher_stopped')));
    guardianExpectedExit = true; clearInterval(guardianPulse);
    if (guardian.connected) guardian.send({ type: 'stop' }, () => {});
    if (guardian.exitCode === null && guardian.signalCode === null) await new Promise(resolve => guardian.once('exit', resolve));
    await closeServerOnly();
  } };
}
if (process.argv[1] && fileURLToPath(import.meta.url) === resolve(process.argv[1])) {
  const host = await startWorkerHost({ onGuardianLost: () => process.exit(1) });
  for (const signal of ['SIGTERM', 'SIGINT']) process.once(signal, () => host.close().then(() => process.exit(0), () => process.exit(1)));
  process.stdout.write(JSON.stringify({ worker_host: 'ready', address: host.address }) + '\n');
}
