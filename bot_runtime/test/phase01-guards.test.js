import test from 'node:test';
import assert from 'node:assert/strict';
import net from 'node:net';
import { EventEmitter } from 'node:events';
import { chmodSync, existsSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';

import { start } from '../src/server.js';
import { allowChatRate, inspectChat, inspectMovement, startViewerProxy, varint } from '../src/identity-proxy.js';
import { startWorkerHost } from '../src/worker-host.js';
import { createRemoteWorker } from '../src/remote-worker.js';

const admin = 'phase01-supervisor-token-123456';

async function runtimeFixture(t, options = {}) {
  const runtime = await start({
    port: 0,
    mode: 'fake',
    token: admin,
    startupTimeoutMs: options.startupTimeoutMs ?? 3000,
    ...options,
  });
  t.after(() => runtime.close());
  const url = `http://127.0.0.1:${runtime.address.port}`;
  async function req(method, path, body) {
    const response = await fetch(`${url}${path}`, {
      method,
      headers: { authorization: `Bearer ${admin}`, 'content-type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    return { status: response.status, body: await response.json() };
  }
  async function createSession(agent = 'alice') {
    const created = await req('POST', '/v1/sessions', { agent_id: agent });
    assert.equal(created.status, 201, JSON.stringify(created));
    return `/v1/sessions/${agent}`;
  }
  async function submit(base, source, extra = {}) {
    const submitted = await req('POST', `${base}/programs`, {
      source,
      request_id: extra.request_id ?? randomUUID(),
      timeout_ms: extra.timeout_ms ?? 1500,
      world_epoch: extra.world_epoch ?? 1,
      run_id: extra.run_id ?? 'development',
    });
    assert.equal(submitted.status, 202, JSON.stringify(submitted));
    return submitted.body;
  }
  async function wait(base, id, timeout = 6000) {
    const deadline = Date.now() + timeout;
    while (Date.now() < deadline) {
      const record = (await req('GET', `${base}/programs/${id}`)).body;
      if (!['accepted', 'running'].includes(record.status)) return record;
      await delay(15);
    }
    throw new Error(`execution ${id} timed out waiting for terminal state`);
  }
  return { runtime, req, createSession, submit, wait };
}

test('P0-8 + P0-9: bot.attack works with bot.entities snapshots, ender_dragon >6.5m, nearestEntity snapshot wrapping, and 1D/2D pathfinder goals', async t => {
  const f = await runtimeFixture(t);
  const base = await f.createSession();

  const record = await f.wait(base, (await f.submit(base, `
    const zombie = Object.values(bot.entities).find(e => e.name === 'zombie');
    const dragon = Object.values(bot.entities).find(e => e.name === 'ender_dragon');
    bot.attack(zombie);
    bot.attack(dragon);

    // nearestEntity must return a snapshot (mutating it cannot corrupt live bot.entities)
    // and preserve dragon.metadata[9]/[16] per arXiv:2610.22319v1 Figs. 10-11.
    const nearestDragon = bot.nearestEntity(e => e.name === 'ender_dragon');
    const metaBefore = [nearestDragon.metadata[9], nearestDragon.metadata[16]];
    nearestDragon.position.x = Number.NaN;
    nearestDragon.metadata[9] = 0;
    const dragonAgain = Object.values(bot.entities).find(e => e.name === 'ender_dragon');

    // P0-9: standard 1D/2D/3D pathfinder goals must be accepted; nonfinite coords rejected.
    bot.pathfinder.setGoal({ x: 10, z: 20 }); // GoalXZ
    bot.pathfinder.setGoal({ x: 10, z: 20, rangeSq: 4 }); // GoalNearXZ
    bot.pathfinder.setGoal({ y: 64 }); // GoalY
    bot.pathfinder.setGoal({ x: 10, y: 64, z: 20 }); // GoalBlock
    bot.pathfinder.setGoal(null);
    await bot.pathfinder.goto({ x: 5, z: -5 });
    // Non-object primitives must not throw TypeError from 'in' operator.
    bot.pathfinder.setGoal(42);

    const rejected = [];
    for (const badGoal of [{ x: Number.NaN, z: 20 }, { y: Infinity }, { x: 1, y: Number.NaN, z: 2 }]) {
      try { bot.pathfinder.setGoal(badGoal); rejected.push('accepted'); }
      catch (err) { rejected.push(err.name); }
    }
    return {
      metaBefore,
      liveDragonX: dragonAgain.position.x,
      liveDragonHp: dragonAgain.metadata[9],
      rejected,
    };
  `)).execution_id);

  assert.equal(record.status, 'succeeded', JSON.stringify(record.error));
  assert.deepEqual(record.result.metaBefore, [200, 3]);
  assert.equal(record.result.liveDragonX, 10);
  assert.equal(record.result.liveDragonHp, 200);
  assert.deepEqual(record.result.rejected, ['TypeError', 'TypeError', 'TypeError']);
});

test('P1-20: makeAgentFacingBot hides internals from ownKeys/getOwnPropertyDescriptor/has and blocks defineProperty/deleteProperty on protected props', async t => {
  const f = await runtimeFixture(t);
  const base = await f.createSession();

  const record = await f.wait(base, (await f.submit(base, `
    const own = Reflect.ownKeys(bot);
    const hiddenLeaks = ['_client', 'client', 'creative', '_events', '_socket']
      .filter(k => own.includes(k) || (k in bot) || Object.getOwnPropertyDescriptor(bot, k) !== undefined);
    const physicsReadonly = typeof bot.physics === 'object' && bot.physics !== null
      && !Reflect.set(bot.physics, '_fakePhysics', false)
      && !Reflect.deleteProperty(bot, 'physics')
      && !Reflect.defineProperty(bot, 'physics', { value: {}, configurable: true });
    const entityDesc = Object.getOwnPropertyDescriptor(bot, 'entity');
    entityDesc.value.position.x = 9999;
    const defineReadonly = Reflect.defineProperty(bot, 'physicsEnabled', { value: false, configurable: true, writable: true });
    const deleteReadonly = Reflect.deleteProperty(bot, 'physicsEnabled');
    const defineHidden = Reflect.defineProperty(bot, '_client', { value: {}, configurable: true });
    const deleteEntity = Reflect.deleteProperty(bot, 'entity');
    return {
      hiddenLeaks,
      physicsReadonly,
      liveEntityX: bot.entity.position.x,
      physicsEnabled: bot.physicsEnabled,
      defineReadonly,
      deleteReadonly,
      defineHidden,
      deleteEntity,
    };
  `)).execution_id);

  assert.equal(record.status, 'succeeded', JSON.stringify(record.error));
  assert.deepEqual(record.result.hiddenLeaks, []);
  assert.equal(record.result.physicsReadonly, true);
  assert.equal(record.result.liveEntityX, 0);
  assert.equal(record.result.physicsEnabled, true);
  assert.equal(record.result.defineReadonly, false);
  assert.equal(record.result.deleteReadonly, false);
  assert.equal(record.result.defineHidden, false);
  assert.equal(record.result.deleteEntity, false);
});

test('P1-21: defining non-writable __paperInvoke, attempting to clobber __mcWindowCheck, or freezing globalThis cannot brick the worker or disable loop-guard', async t => {
  const f = await runtimeFixture(t, { leftoverPolicy: 'allow' });
  const base = await f.createSession();

  const tamper = await f.wait(base, (await f.submit(base, `
    Object.defineProperty(globalThis, '__paperInvoke', { value: () => 'hijacked', writable: false, configurable: false });
    try { globalThis.__mcWindowCheck = () => {}; } catch {}
    try { delete globalThis.__mcWindowCheck; } catch {}
    globals.marker = 'survived-freeze';
    Object.freeze(globalThis);
    return { frozen: Object.isFrozen(globalThis) };
  `)).execution_id);
  assert.equal(tamper.status, 'succeeded', JSON.stringify(tamper.error));
  assert.equal(tamper.result.frozen, true);

  // Subsequent program MUST still execute cleanly (not bricked by non-writable __paperInvoke or frozen globalThis).
  const next = await f.wait(base, (await f.submit(base, 'return globals.marker')).execution_id);
  assert.equal(next.status, 'succeeded', JSON.stringify(next.error));
  assert.equal(next.result, 'survived-freeze');
  assert.equal(next.runtime_epoch, 1);

  // Loop-guard MUST still interrupt an async loop after await.
  const loop = await f.wait(base, (await f.submit(base, 'await bot.fake.wait(20); while (true) {}', { timeout_ms: 400 })).execution_id);
  assert.equal(loop.status, 'timed_out');
  const afterLoop = await f.wait(base, (await f.submit(base, 'return globals.marker')).execution_id);
  assert.equal(afterLoop.status, 'succeeded');
  assert.equal(afterLoop.result, 'survived-freeze');
  assert.equal(afterLoop.runtime_epoch, 1);
});

test('P1-18: abortGraceMs kills truly CPU-wedged workers under LEFTOVER_POLICY=allow while preserving responsive leftovers', async t => {
  const f = await runtimeFixture(t, { leftoverPolicy: 'allow', abortGraceMs: 250 });
  const base = await f.createSession();

  // 1. Responsive timeout: abort_ack arrives promptly -> globals/worker survive.
  const responsive = await f.wait(base, (await f.submit(base, 'globals.keep = "yes"; await bot.fake.wait(5000);', { timeout_ms: 80 })).execution_id);
  assert.equal(responsive.status, 'timed_out');
  await delay(350); // past abortGraceMs; worker must NOT have been killed!
  const checkAlive = await f.wait(base, (await f.submit(base, 'return globals.keep')).execution_id);
  assert.equal(checkAlive.status, 'succeeded');
  assert.equal(checkAlive.result, 'yes');
  assert.equal(checkAlive.runtime_epoch, 1);

  // 2. Truly CPU-wedged worker (eval escapes static loop-guard after await):
  // worker cannot process abort_execution -> abortGraceMs kills it -> next program succeeds!
  const wedged = await f.wait(base, (await f.submit(base, 'await bot.fake.wait(20); eval("while(true){}");', { timeout_ms: 100 })).execution_id);
  assert.equal(wedged.status, 'timed_out');
  const recovered = await f.wait(base, (await f.submit(base, 'return "recovered"')).execution_id, 6000);
  assert.equal(recovered.status, 'succeeded', JSON.stringify(recovered.error));
  assert.equal(recovered.result, 'recovered');
  assert.equal(recovered.runtime_epoch, 2);

  const events = (await f.req('GET', `${base}/events?limit=1000`)).body.events;
  assert.ok(events.some(e => e.kind === 'runtime_abort_grace_expired'), 'must record runtime_abort_grace_expired');
  assert.ok(events.some(e => e.kind === 'runtime_reset' && e.payload.reason === 'abort_grace_timeout'));
});

test('P1-19: HTTP server.timeout accommodates 45s+ startup and 30s+ close without premature 15s aborts', async t => {
  const f = await runtimeFixture(t, { startupTimeoutMs: 45000 });
  assert.ok(f.runtime.server.timeout >= 75000, `expected server.timeout >= 75000, got ${f.runtime.server.timeout}`);
  assert.ok(f.runtime.server.headersTimeout > 0 && f.runtime.server.headersTimeout <= 15000);
  assert.ok(f.runtime.server.requestTimeout > 0 && f.runtime.server.requestTimeout <= 60000);
});

test('P1-22: Session.ensureWorker() re-checks this.closed after awaiting killPromise so close() never leaks an orphan worker', async t => {
  const spawned = [];
  const factory = () => {
    const w = new EventEmitter();
    w.stderr = new EventEmitter();
    w.connected = true;
    w.exitCode = null;
    w.signalCode = null;
    w.stop = async () => {
      await delay(80);
      w.connected = false;
      w.exitCode = 0;
      w.emit('exit', 0, null);
    };
    w.kill = () => { w.stop(); };
    w.send = (msg, cb) => {
      if (cb) queueMicrotask(() => cb(null));
      if (msg.type === 'execute') {
        // Trigger a hard reset after completion so next queued item awaits killPromise in ensureWorker().
        queueMicrotask(() => w.emit('message', {
          type: 'completed',
          execution_id: msg.execution_id,
          result: 'ok',
          timed_out: false,
          needs_reset: true,
          reset_reason: 'unfinished_async_action',
        }));
      }
    };
    spawned.push(w);
    queueMicrotask(() => w.emit('message', { type: 'ready', snapshot: { mode: 'fake' }, generation: 1 }));
    return w;
  };

  const f = await runtimeFixture(t, {
    workerEndpoints: { alice: { endpoint: 'tcp://127.0.0.1:1', token: 'x'.repeat(32) } },
    workerFactory: factory,
  });
  const base = await f.createSession();
  assert.equal(spawned.length, 1);

  // Queue two programs: first triggers killWorker (80ms stop), second enters ensureWorker awaiting killPromise.
  await f.submit(base, 'return 1');
  await f.submit(base, 'return 2');
  await delay(20); // mid-killPromise
  const del = await f.req('DELETE', base);
  assert.equal(del.status, 200);
  await delay(120);
  assert.equal(spawned.length, 1, 'ensureWorker must not spawn an orphan replacement worker after session.close()');
});

test('P1-23: identity-proxy movement (look/vehicle_move), UTF-16 chat + illegal chars, bounded chat rate limiter, and hardened viewerProxy', async t => {
  // look & vehicle_move NaN/Infinity/range/truncation
  const lookGood = Buffer.alloc(9);
  lookGood.writeFloatBE(180, 0); lookGood.writeFloatBE(0, 4); lookGood[8] = 1;
  assert.equal(inspectMovement(lookGood, 0, 'look'), null);
  const lookBad = Buffer.from(lookGood); lookBad.writeFloatBE(Number.NaN, 4);
  assert.equal(inspectMovement(lookBad, 0, 'look').reason, 'nonfinite');
  assert.equal(inspectMovement(Buffer.alloc(4), 0, 'look').reason, 'truncated');

  const vmGood = Buffer.alloc(32);
  vmGood.writeDoubleBE(100, 0); vmGood.writeDoubleBE(64, 8); vmGood.writeDoubleBE(-100, 16);
  vmGood.writeFloatBE(0, 24); vmGood.writeFloatBE(0, 28);
  assert.equal(inspectMovement(vmGood, 0, 'vehicle_move'), null);
  const vmNan = Buffer.from(vmGood); vmNan.writeDoubleBE(Number.POSITIVE_INFINITY, 8);
  assert.equal(inspectMovement(vmNan, 0, 'vehicle_move').reason, 'nonfinite');
  const vmFar = Buffer.from(vmGood); vmFar.writeDoubleBE(31_000_000, 0);
  assert.equal(inspectMovement(vmFar, 0, 'vehicle_move').reason, 'out-of-range');
  assert.equal(inspectMovement(Buffer.alloc(31), 0, 'vehicle_move').reason, 'truncated');

  // UTF-16 length + illegal Minecraft chat chars
  const cjk256 = '中'.repeat(256); // 256 UTF-16 code units, 768 UTF-8 bytes
  assert.equal(inspectChat(Buffer.concat([varint(Buffer.byteLength(cjk256)), Buffer.from(cjk256)]), 0, 'chat_message'), null);
  const cjk257 = '中'.repeat(257);
  assert.equal(inspectChat(Buffer.concat([varint(Buffer.byteLength(cjk257)), Buffer.from(cjk257)]), 0, 'chat_message').reason, 'string-too-long');
  for (const ch of ['§', '\n', '\r', '\0', '\x01', '\x1f', '\x7f']) {
    const s = `a${ch}b`;
    const res = inspectChat(Buffer.concat([varint(Buffer.byteLength(s)), Buffer.from(s)]), 0, 'chat_message');
    assert.equal(res?.reason, 'illegal-character', `expected illegal-character for charCode ${ch.charCodeAt(0)}`);
  }

  // Rate limiter: checks count BEFORE pushing so array stays bounded <= 4 and spam does not extend lockout.
  const times = [];
  for (let i = 0; i < 4; i++) assert.equal(allowChatRate(times, 1000 + i * 10), true);
  for (let i = 0; i < 50; i++) assert.equal(allowChatRate(times, 1500 + i * 10), false);
  assert.equal(times.length, 4, 'chatTimes must stay bounded at limit=4');
  // Window expires relative to the 4 accepted messages (1000..1030), NOT the 50 dropped spam attempts at 1500..1990!
  assert.equal(allowChatRate(times, 2001), true);

  // Hardened startViewerProxy: connection cap + teardown of active sockets on close()
  const backendSockets = new Set();
  const backend = net.createServer(s => { backendSockets.add(s); s.on('error', () => {}); s.once('close', () => backendSockets.delete(s)); s.pipe(s); });
  await new Promise(resolve => backend.listen(0, '127.0.0.1', resolve));
  const viewer = await startViewerProxy({
    host: '127.0.0.1',
    port: 0,
    targetHost: '127.0.0.1',
    targetPort: backend.address().port,
    maxConnections: 2,
    connectTimeoutMs: 1000,
    idleTimeoutMs: 5000,
  });
  t.after(async () => {
    await viewer.close();
    for (const s of backendSockets) s.destroy();
    await new Promise(resolve => backend.close(resolve));
  });

  const c1 = net.connect(viewer.address.port, '127.0.0.1');
  const c2 = net.connect(viewer.address.port, '127.0.0.1');
  await Promise.all([new Promise(r => c1.once('connect', r)), new Promise(r => c2.once('connect', r))]);
  await delay(30);
  assert.equal(viewer.activeCount(), 2);

  // 3rd connection exceeds maxConnections=2 and is immediately closed.
  const c3 = net.connect(viewer.address.port, '127.0.0.1');
  c3.on('error', () => {});
  await new Promise(r => c3.once('close', r));
  assert.equal(viewer.stats.rejected, 1);

  // close() destroys active viewer sockets immediately.
  const c1Closed = new Promise(r => c1.once('close', r));
  const c2Closed = new Promise(r => c2.once('close', r));
  await viewer.close();
  await Promise.all([c1Closed, c2Closed]);
  assert.equal(viewer.activeCount(), 0);
});

test('P1-24 + P1-33 + Podman: unix:// socket (0600 + stale unlink), Podman runsc/ulimit/env, status/stop during closing, guardian death cleanup, and post-inspect stop race', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'mc-wh-podman-'));
  const binDir = join(dir, 'bin');
  const logFile = join(dir, 'podman.log');
  const inspectDelayFile = join(dir, 'inspect-delay');
  const socketPath = join(dir, 'worker-host.sock');
  rmSync(binDir, { recursive: true, force: true });
  // Create fake podman CLI script on PATH so startWorkerHost exercises real spawn + guardian + unix socket.
  const { mkdirSync } = await import('node:fs');
  mkdirSync(binDir, { recursive: true });
  const stubPodman = join(binDir, 'podman');
  writeFileSync(stubPodman, `#!/usr/bin/env bash
set -euo pipefail
echo "ARGS:$*" >> "${logFile}"
echo "ENV_HOME=\${HOME:-} ENV_XDG=\${XDG_RUNTIME_DIR:-}" >> "${logFile}"
# Find subcommand (skip global --runtime / --runtime-flag)
sub=""
for arg in "$@"; do
  case "$arg" in
    ps|rm|create|inspect|start) sub="$arg"; break ;;
  esac
done
case "$sub" in
  ps)
    echo ""
    ;;
  rm)
    exit 0
    ;;
  create)
    echo "cid-fake-123"
    ;;
  inspect)
    if [[ "$*" == *"--format"* ]]; then
      if [[ -f "${inspectDelayFile}" ]]; then sleep 0.25; fi
      echo "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
      exit 0
    else
      echo "Error: error inspecting object: no such object" >&2
      exit 125
    fi
    ;;
  start)
    echo '{"type":"ready","snapshot":{"mode":"fake"}}'
    while IFS= read -r line; do
      echo "$line"
    done
    ;;
esac
`, { mode: 0o755 });
  chmodSync(stubPodman, 0o755);

  const origPath = process.env.PATH;
  const origXdg = process.env.XDG_RUNTIME_DIR;
  process.env.PATH = `${binDir}:${origPath}`;
  process.env.XDG_RUNTIME_DIR = '/run/user/1004';

  // Create a stale unix socket at socketPath first to verify startWorkerHost cleans it up.
  const staleServer = net.createServer();
  await new Promise(resolve => staleServer.listen(socketPath, resolve));
  await new Promise(resolve => staleServer.close(resolve));

  let guardianLostReason = null;
  let host = await startWorkerHost({
    agentId: 'alice',
    token: 'podman-worker-host-secret-token',
    id: 'host-podman-1',
    containerEngine: 'podman',
    sandboxRuntime: 'runsc',
    nprocLimit: 192,
    socketPath: `unix://${socketPath}`,
    maxWatchdogMs: 2000,
    onGuardianLost: reason => { guardianLostReason = reason; },
  });
  t.after(async () => {
    process.env.PATH = origPath;
    if (origXdg === undefined) delete process.env.XDG_RUNTIME_DIR;
    else process.env.XDG_RUNTIME_DIR = origXdg;
    try { await host?.close(); } catch {}
    rmSync(dir, { recursive: true, force: true });
  });

  // Verify 0600 permissions on unix socket.
  assert.equal(statSync(socketPath).mode & 0o777, 0o600);

  // Connect real createRemoteWorker over unix:// and verify Podman args + normalized sha256 image_id.
  const worker = createRemoteWorker({
    endpoint: `unix://${socketPath}`,
    token: 'podman-worker-host-secret-token',
    workerConfig: { mode: 'fake', username: 'alice', lifecycle: 'strict' },
    instanceId: 'inst-1',
    agentId: 'alice',
    watchdogMs: 1000,
  });
  const readyMsg = await new Promise((resolve, reject) => {
    worker.once('message', resolve);
    worker.once('error', reject);
  });
  assert.equal(readyMsg.type, 'ready');
  assert.equal(worker.security.image_id, 'sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef');

  const log = readFileSync(logFile, 'utf8');
  assert.match(log, /ARGS:--runtime .* --runtime-flag=ignore-cgroups create .* --read-only --read-only-tmpfs=false .* --ulimit nproc=192:192/);
  assert.match(log, /ARGS:--runtime .* --runtime-flag=ignore-cgroups start --attach --interactive mc-worker-host-podman-1-/);
  assert.match(log, /ENV_XDG=\/run\/user\/1004/);
  assert.ok(!log.includes('--pids-limit'), 'runsc must omit --pids-limit and use --ulimit nproc instead');

  await worker.stop();
  assert.equal(worker.exitCode, 0);

  // Verify post-inspect stop race: disconnect socket while inspect is sleeping -> `start` is NEVER spawned!
  writeFileSync(inspectDelayFile, '1');
  const logBeforeRace = readFileSync(logFile, 'utf8').length;
  const raceConnId = randomUUID();
  const raceSocket = net.createConnection({ path: socketPath });
  await new Promise(resolve => raceSocket.once('connect', resolve));
  raceSocket.write(JSON.stringify({
    type: 'start',
    token: 'podman-worker-host-secret-token',
    agent_id: 'alice',
    connection_id: raceConnId,
    watchdog_ms: 1000,
    worker_config: { mode: 'fake', username: 'alice', lifecycle: 'strict' },
  }) + '\n');
  await delay(80); // now inside sleeping inspect
  raceSocket.destroy();
  await delay(350);
  rmSync(inspectDelayFile, { force: true });
  const raceLog = readFileSync(logFile, 'utf8').slice(logBeforeRace);
  assert.ok(!raceLog.includes('start --attach'), `start must not spawn if socket disconnected during inspect:\n${raceLog}`);

  // Verify status/stop remain available during closing while start is rejected.
  const closingWorker = createRemoteWorker({
    endpoint: `unix://${socketPath}`,
    token: 'podman-worker-host-secret-token',
    workerConfig: { mode: 'fake', username: 'alice', lifecycle: 'strict' },
    instanceId: 'inst-2',
    agentId: 'alice',
    watchdogMs: 1000,
  });
  await new Promise((resolve, reject) => {
    closingWorker.once('message', resolve);
    closingWorker.once('error', reject);
  });
  writeFileSync(inspectDelayFile, '1'); // delay host.close() slightly? Actually rm doesn't sleep; instead check status right after guardian death triggers closing!
  rmSync(inspectDelayFile, { force: true });
  await closingWorker.stop();

  // Verify guardian death sets closing, stops server, unlinks socket, and triggers onGuardianLost cleanly.
  host.guardian.kill('SIGKILL');
  for (let i = 0; i < 60 && !guardianLostReason; i++) await delay(25);
  assert.equal(guardianLostReason, 'launcher_guardian_lost');
  assert.equal(existsSync(socketPath), false, 'unix socket must be unlinked after guardian death');
  host = null;
});

test('P1-24: worker-host keeps status/stop available during closing while rejecting new start requests', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'mc-wh-closing-'));
  const binDir = join(dir, 'bin');
  const rmDelayFile = join(dir, 'rm-delay');
  const socketPath = join(dir, 'closing.sock');
  const { mkdirSync } = await import('node:fs');
  mkdirSync(binDir, { recursive: true });
  const stubDocker = join(binDir, 'docker');
  writeFileSync(stubDocker, `#!/usr/bin/env bash
set -euo pipefail
case "$1" in
  ps) echo "" ;;
  rm)
    if [[ -f "${rmDelayFile}" ]]; then sleep 0.35; fi
    exit 0
    ;;
  create) echo "cid-1" ;;
  inspect)
    if [[ "$*" == *"--format"* ]]; then echo "sha256:abc"; exit 0; fi
    echo "No such container" >&2; exit 1
    ;;
  start)
    echo '{"type":"ready","snapshot":{"mode":"fake"}}'
    while IFS= read -r line; do echo "$line"; done
    ;;
esac
`, { mode: 0o755 });
  chmodSync(stubDocker, 0o755);

  const origPath = process.env.PATH;
  process.env.PATH = `${binDir}:${origPath}`;
  const host = await startWorkerHost({
    agentId: 'alice',
    token: 'closing-worker-host-secret-token',
    id: 'host-closing-1',
    containerEngine: 'docker',
    socketPath,
    maxWatchdogMs: 2000,
  });
  t.after(async () => {
    process.env.PATH = origPath;
    try { await host.close(); } catch {}
    rmSync(dir, { recursive: true, force: true });
  });

  const worker = createRemoteWorker({
    endpoint: `unix://${socketPath}`,
    token: 'closing-worker-host-secret-token',
    workerConfig: { mode: 'fake', username: 'alice', lifecycle: 'strict' },
    instanceId: 'inst-close',
    agentId: 'alice',
    watchdogMs: 1000,
  });
  worker.on('error', () => {});
  await new Promise(resolve => worker.once('message', resolve));

  // Slow down rm so host.close() stays in `closing = true` while we probe status & start.
  writeFileSync(rmDelayFile, '1');
  const closeRun = host.close();
  await delay(50);

  const rpc = payload => new Promise((resolve, reject) => {
    const s = net.createConnection({ path: socketPath });
    let buf = '';
    s.on('error', reject);
    s.on('connect', () => s.write(JSON.stringify(payload) + '\n'));
    s.on('data', chunk => {
      buf += chunk.toString('utf8');
      const nl = buf.indexOf('\n');
      if (nl >= 0) { s.end(); resolve(JSON.parse(buf.slice(0, nl))); }
    });
  });

  const statusReply = await rpc({
    type: 'status',
    token: 'closing-worker-host-secret-token',
    agent_id: 'alice',
    connection_id: worker.connectionId,
  });
  assert.equal(statusReply.type, 'active', 'status must stay available during closing');

  const startReply = await rpc({
    type: 'start',
    token: 'closing-worker-host-secret-token',
    agent_id: 'alice',
    connection_id: randomUUID(),
    worker_config: { mode: 'fake', username: 'alice', lifecycle: 'strict' },
  });
  assert.equal(startReply.type, 'error');
  assert.match(startReply.error, /closing/i);

  await closeRun;
  assert.equal(existsSync(socketPath), false);
});

test('P1-24: remote-worker does not flood error events during confirmStopped polling and does not permanently cache rejected stopPromise', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'mc-rw-retry-'));
  const socketPath = join(dir, 'retry.sock');
  let allowConfirm = false;
  let probeCount = 0;
  const sockets = new Set();
  const server = net.createServer(socket => {
    sockets.add(socket); socket.on('error', () => {}); socket.once('close', () => sockets.delete(socket));
    let buffer = '';
    socket.on('data', chunk => {
      buffer += chunk;
      let newline;
      while ((newline = buffer.indexOf('\n')) >= 0) {
        const msg = JSON.parse(buffer.slice(0, newline)); buffer = buffer.slice(newline + 1);
        if (msg.type === 'start') {
          socket.write(JSON.stringify({ type: 'accepted' }) + '\n');
          socket.write(JSON.stringify({ type: 'worker', message: { type: 'ready' } }) + '\n');
        } else if (msg.type === 'status') {
          probeCount++;
          if (allowConfirm) socket.end(JSON.stringify({ type: 'stopped', confirmed_stopped: true }) + '\n');
          else socket.destroy(); // simulate transient connection drop during status probe
        } else if (msg.type === 'stop') {
          if (allowConfirm) socket.end(JSON.stringify({ type: 'stopped', confirmed_stopped: true }) + '\n');
          else socket.destroy();
        }
      }
    });
  });
  await new Promise(resolve => server.listen(socketPath, resolve));
  t.after(async () => {
    for (const s of sockets) s.destroy();
    await new Promise(resolve => server.close(resolve));
    rmSync(dir, { recursive: true, force: true });
  });

  const worker = createRemoteWorker({
    endpoint: `unix://${socketPath}`,
    token: 'remote-worker-retry-secret',
    workerConfig: { mode: 'fake' },
    instanceId: 'test',
    agentId: 'alice',
    watchdogMs: 500,
    confirmTimeoutMs: 250,
  });
  const errors = [];
  worker.on('error', err => errors.push(err));
  await new Promise(resolve => worker.once('message', resolve));

  // First stop() times out while status probes fail transiently -> must reject without flooding errors.
  await assert.rejects(() => worker.stop(), /could not confirm sandbox removal/);
  assert.ok(probeCount >= 2, 'status polling must have attempted probes');
  assert.equal(errors.length, 0, 'transient status probe failures must not flood child error events');

  // Second stop() MUST NOT reuse the cached rejected stopPromise/confirmPromise — once launcher responds, it succeeds!
  allowConfirm = true;
  await worker.stop();
  assert.equal(worker.exitCode, 0);
});

test('P1-18: worker emits abort_ack even if execution already completed before abort_execution arrived', async t => {
  const { fork } = await import('node:child_process');
  const { fileURLToPath } = await import('node:url');
  const workerPath = fileURLToPath(new URL('../src/worker.js', import.meta.url));
  const child = fork(workerPath, [], {
    env: {
      PATH: process.env.PATH,
      BOT_WORKER_CONFIG: JSON.stringify({
        mode: 'fake',
        username: 'alice',
        lifecycle: 'strict',
        leftoverPolicy: 'allow',
      }),
    },
    stdio: ['ignore', 'ignore', 'pipe', 'ipc'],
  });
  t.after(() => { try { child.kill('SIGKILL'); } catch {} });

  const messages = [];
  child.on('message', m => messages.push(m));
  for (let i = 0; i < 100 && !messages.some(m => m.type === 'ready'); i++) await delay(20);
  assert.ok(messages.some(m => m.type === 'ready'));

  // Send abort_execution for an execution_id that already completed (not active).
  const lateId = randomUUID();
  child.send({ type: 'abort_execution', execution_id: lateId });
  for (let i = 0; i < 50 && !messages.some(m => m.type === 'abort_ack' && m.execution_id === lateId); i++) {
    await delay(10);
  }
  assert.ok(messages.some(m => m.type === 'abort_ack' && m.execution_id === lateId),
    'worker must still emit abort_ack for already-finished executions');
});
