import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

import { start } from '../src/server.js';
import { modulePolicy } from '../src/capabilities.js';
import { MAX_IPC_FRAME_BYTES } from '../src/limits.js';

const admin = 'paper-fidelity-supervisor-token-123';

async function fixture(t, options = {}) {
  const runtime = await start({
    port: 0,
    mode: 'fake',
    token: admin,
    startupTimeoutMs: 4000,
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
    return { base: `/v1/sessions/${agent}`, session: created.body };
  }
  async function submit(base, source, extra = {}) {
    const submitted = await req('POST', `${base}/programs`, {
      source,
      request_id: extra.request_id ?? randomUUID(),
      timeout_ms: extra.timeout_ms ?? 2000,
      world_epoch: extra.world_epoch ?? 1,
      run_id: extra.run_id ?? 'development',
    });
    assert.equal(submitted.status, 202, JSON.stringify(submitted));
    return submitted.body;
  }
  async function wait(base, id, timeout = 8000) {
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

test('VM exposes global === globalThis and standard Node 22 globals across programs', async t => {
  const f = await fixture(t, { lifecycle: 'paper_aligned', paperSingleProgram: true, leftoverPolicy: 'allow' });
  const { base } = await f.createSession();

  const first = await f.wait(base, (await f.submit(base, `
    global.stopCounter = (global.stopCounter || 0) + 1;
    const ac = new AbortController();
    const et = new EventTarget();
    let fired = false;
    et.addEventListener('ping', () => { fired = true; });
    et.dispatchEvent(new Event('ping'));
    let microRan = false;
    await new Promise(resolve => queueMicrotask(() => { microRan = true; resolve(); }));
    return {
      globalType: typeof global,
      globalSelfRef: global.global === global,
      globalThisSelfRef: globalThis.global === globalThis,
      sharedStorage: global.stopCounter === globalThis.stopCounter && stopCounter === global.stopCounter,
      buf: Buffer.from('dragon').toString('hex'),
      url: new URL('https://example.test/a?k=v').searchParams.get('k'),
      usp: new URLSearchParams('x=42').get('x'),
      utf8: new TextDecoder().decode(new TextEncoder().encode('ender')),
      abortSignal: ac.signal instanceof AbortSignal,
      eventFired: fired,
      perfType: typeof performance.now(),
      microRan,
      cloned: structuredClone({ nested: [1, 2, 3] }),
      b64: atob(btoa('minecraft')),
      uuidLen: crypto.randomUUID().length,
      counter: global.stopCounter,
    };
  `)).execution_id);

  assert.equal(first.status, 'succeeded', JSON.stringify(first.error));
  assert.equal(first.result.globalType, 'object');
  assert.equal(first.result.globalSelfRef, true);
  assert.equal(first.result.globalThisSelfRef, true);
  assert.equal(first.result.sharedStorage, true);
  assert.equal(first.result.buf, '647261676f6e');
  assert.equal(first.result.url, 'v');
  assert.equal(first.result.usp, '42');
  assert.equal(first.result.utf8, 'ender');
  assert.equal(first.result.abortSignal, true);
  assert.equal(first.result.eventFired, true);
  assert.equal(first.result.perfType, 'number');
  assert.equal(first.result.microRan, true);
  assert.deepEqual(first.result.cloned, { nested: [1, 2, 3] });
  assert.equal(first.result.b64, 'minecraft');
  assert.equal(first.result.uuidLen, 36);
  assert.equal(first.result.counter, 1);

  const second = await f.wait(base, (await f.submit(base, `
    global.stopCounter += 1;
    return { fromGlobal: global.stopCounter, fromGlobalThis: globalThis.stopCounter, bare: stopCounter };
  `)).execution_id);
  assert.equal(second.status, 'succeeded', JSON.stringify(second.error));
  assert.deepEqual(second.result, { fromGlobal: 2, fromGlobalThis: 2, bare: 2 });
});

test('agent code defining const isCancelled and let jobs never hits SyntaxError in paperSingleProgram or legacy mode', async t => {
  // Paper single-program mode: neither isCancelled nor jobs injected.
  const paper = await fixture(t, { lifecycle: 'paper_aligned', paperSingleProgram: true, leftoverPolicy: 'allow' });
  const { base: paperBase } = await paper.createSession();

  const undefCheck = await paper.wait(paperBase, (await paper.submit(paperBase, `
    return { hasIsCancelled: typeof isCancelled, hasJobs: typeof jobs };
  `)).execution_id);
  assert.equal(undefCheck.status, 'succeeded', JSON.stringify(undefCheck.error));
  assert.deepEqual(undefCheck.result, { hasIsCancelled: 'undefined', hasJobs: 'undefined' });

  // Verbatim Paper p. 9 stop-counter pattern: const isCancelled = () => ...
  const paperPattern = await paper.wait(paperBase, (await paper.submit(paperBase, `
    const token = (global.stopCounter = (global.stopCounter || 0) + 1);
    const isCancelled = () => global.stopCounter !== token;
    let jobs = ['mine', 'craft'];
    let ticks = 0;
    while (!isCancelled() && ticks < 3) {
      ticks += 1;
    }
    return { ticks, cancelled: isCancelled(), jobs };
  `)).execution_id);
  assert.equal(paperPattern.status, 'succeeded', JSON.stringify(paperPattern.error));
  assert.deepEqual(paperPattern.result, { ticks: 3, cancelled: false, jobs: ['mine', 'craft'] });

  // Legacy mode (paperSingleProgram: false): jobs is still available AND const isCancelled / let jobs still work!
  const legacy = await fixture(t, { lifecycle: 'paper_aligned', paperSingleProgram: false });
  const { base: legacyBase } = await legacy.createSession();

  const legacyShadow = await legacy.wait(legacyBase, (await legacy.submit(legacyBase, `
    const isCancelled = () => 'agent-owned';
    let jobs = ['local-list'];
    return { c: isCancelled(), jobs };
  `)).execution_id);
  assert.equal(legacyShadow.status, 'succeeded', JSON.stringify(legacyShadow.error));
  assert.deepEqual(legacyShadow.result, { c: 'agent-owned', jobs: ['local-list'] });

  const legacyJobsStillWork = await legacy.wait(legacyBase, (await legacy.submit(legacyBase, `
    return { hasJobsStart: typeof jobs.start, hasIsCancelled: typeof isCancelled };
  `)).execution_id);
  assert.equal(legacyJobsStillWork.status, 'succeeded', JSON.stringify(legacyJobsStillWork.error));
  assert.deepEqual(legacyJobsStillWork.result, { hasJobsStart: 'function', hasIsCancelled: 'function' });
});

test('WeakMap-cached live read-only entity proxy preserves identity, GoalFollow updates, metadata, and blocks mutation', async t => {
  const f = await fixture(t, { lifecycle: 'paper_aligned', paperSingleProgram: true, leftoverPolicy: 'allow' });
  const { base } = await f.createSession();

  const record = await f.wait(base, (await f.submit(base, `
    // 1. Entity identity checks: e === bot.entity MUST hold!
    const selfFromMap = bot.entities[bot.entity.id];
    const selfFromPlayers = bot.players[bot.username].entity;
    const sameFromMap = selfFromMap === bot.entity;
    const sameFromPlayers = selfFromPlayers === bot.entity;

    // Standard teammate lookup MUST NOT match self when alone, and MUST find a teammate when spawned.
    const aloneOtherPlayer = Object.values(bot.entities).find(e => e !== bot.entity && e.type === 'player') ?? null;
    bot.fake.spawnEntity({ id: 42, name: 'player', type: 'player', username: 'gyldenia', position: { x: 5, y: 64, z: 0 } });
    const foundTeammate = Object.values(bot.entities).find(e => e !== bot.entity && e.type === 'player');

    // 2. GoalFollow-style cached entity reference sees live updating position (both in-place and replaced Vec3) + Vec3 methods!
    const goalFollow = { entity: foundTeammate, range: 2 };
    const posRef = goalFollow.entity.position;
    const startX = goalFollow.entity.position.x;
    const distBefore = goalFollow.entity.position.distanceTo(bot.entity.position);
    const offsetPos = goalFollow.entity.position.offset(0, 1, 0);
    const clonedPos = goalFollow.entity.position.clone();

    // Move teammate in-place:
    bot.fake.moveEntity(42, 12.6, 64, 0, false);
    const afterInPlace = { x: goalFollow.entity.position.x, posRefX: posRef.x, flooredX: goalFollow.entity.position.floored().x };

    // Move teammate by replacing entity.position with a new Vec3 instance:
    bot.fake.moveEntity(42, 25.2, 65, -3.4, true);
    const afterReplace = { x: goalFollow.entity.position.x, posRefX: posRef.x, y: goalFollow.entity.position.y, flooredZ: goalFollow.entity.position.floored().z };

    // 3. Dragon metadata[9] and metadata[16] stay live while mutation is blocked.
    const dragon = bot.nearestEntity(e => e.name === 'ender_dragon');
    const dragonSame = dragon === bot.entities[dragon.id];
    const metaStart = [dragon.metadata[9], dragon.metadata[16]];
    bot.fake.setEntityMetadata(dragon.id, 9, 145);
    bot.fake.setEntityMetadata(dragon.id, 16, 6);
    const metaUpdated = [dragon.metadata[9], dragon.metadata[16]];

    // 4. Accidental mutations are blocked without corrupting live Mineflayer state.
    bot.entity.position.x = Number.NaN;
    let setThrew = false;
    try { bot.entity.position.set(Number.NaN, 0, 0); } catch { setThrew = true; }
    bot.entity.health = 0;
    dragon.metadata[9] = 0;
    let pushThrew = false;
    try { dragon.metadata.push(999); } catch { pushThrew = true; }
    bot.entities[999] = { id: 999 };
    delete bot.entities[2];

    return {
      sameFromMap,
      sameFromPlayers,
      aloneOtherPlayer,
      teammateId: foundTeammate?.id,
      startX,
      distBefore,
      offsetY: offsetPos.y,
      clonedX: clonedPos.x,
      afterInPlace,
      afterReplace,
      dragonSame,
      metaStart,
      metaUpdated,
      liveSelfX: bot.entity.position.x,
      liveDragonHp: dragon.metadata[9],
      setThrew,
      pushThrew,
      hasFake999: 999 in bot.entities,
      hasZombie2: 2 in bot.entities,
    };
  `)).execution_id);

  assert.equal(record.status, 'succeeded', JSON.stringify(record.error));
  assert.equal(record.result.sameFromMap, true);
  assert.equal(record.result.sameFromPlayers, true);
  assert.equal(record.result.aloneOtherPlayer, null);
  assert.equal(record.result.teammateId, 42);
  assert.equal(record.result.startX, 5);
  assert.equal(record.result.distBefore, 5);
  assert.equal(record.result.offsetY, 65);
  assert.equal(record.result.clonedX, 5);
  assert.deepEqual(record.result.afterInPlace, { x: 12.6, posRefX: 12.6, flooredX: 12 });
  assert.deepEqual(record.result.afterReplace, { x: 25.2, posRefX: 25.2, y: 65, flooredZ: -4 });
  assert.equal(record.result.dragonSame, true);
  assert.deepEqual(record.result.metaStart, [200, 3]);
  assert.deepEqual(record.result.metaUpdated, [145, 6]);
  assert.equal(record.result.liveSelfX, 0);
  assert.equal(record.result.liveDragonHp, 145);
  assert.equal(record.result.setThrew, true);
  assert.equal(record.result.pushThrew, true);
  assert.equal(record.result.hasFake999, false);
  assert.equal(record.result.hasZombie2, true);
});

test('mcWindowCheck scopes to current foreground execution so leftover keep-afloat loops survive another program deadline', async t => {
  const f = await fixture(t, { lifecycle: 'paper_aligned', paperSingleProgram: true, leftoverPolicy: 'allow' });
  const { base } = await f.createSession();

  // Program 1 starts a persistent background setInterval containing an instrumented for-loop.
  const bg = await f.wait(base, (await f.submit(base, `
    global.keepAfloatTicks = 0;
    global.keepAfloatErrors = 0;
    global.keepAfloatTimer = setInterval(() => {
      try {
        let sum = 0;
        for (let i = 0; i < 10; i++) sum += i;
        if (sum === 45) global.keepAfloatTicks += 1;
      } catch (err) {
        global.keepAfloatErrors += 1;
      }
    }, 10);
    return 'started';
  `)).execution_id);
  assert.equal(bg.status, 'succeeded', JSON.stringify(bg.error));

  // Program 2 waits across its entire checkDeadline window (last 150ms) and times out cleanly.
  const fgTimeout = await f.wait(base, (await f.submit(base, `
    await bot.fake.wait(3000);
    return 'never';
  `, { timeout_ms: 350 })).execution_id);
  assert.equal(fgTimeout.status, 'timed_out');

  // Give leftover loop more ticks after Program 2 timed out.
  await delay(80);

  // Program 3 verifies leftover loop never threw TimeoutError, never triggered softReset, and is still ticking!
  const verify = await f.wait(base, (await f.submit(base, `
    const before = global.keepAfloatTicks;
    await bot.fake.wait(60);
    const after = global.keepAfloatTicks;
    clearInterval(global.keepAfloatTimer);
    return { before, after, errors: global.keepAfloatErrors };
  `)).execution_id);
  assert.equal(verify.status, 'succeeded', JSON.stringify(verify.error));
  assert.equal(verify.runtime_epoch, 1);
  assert.equal(verify.result.errors, 0, 'leftover loop must never receive foreground TimeoutError');
  assert.ok(verify.result.before >= 10, `expected leftover ticks during fg timeout, got ${verify.result.before}`);
  assert.ok(verify.result.after > verify.result.before, 'leftover loop must still be alive after fg timeout');

  const events = (await f.req('GET', `${base}/events?limit=1000`)).body.events;
  assert.equal(events.some(e => e.kind === 'runtime_soft_reset'), false, 'must not trigger softReset');
  assert.equal(events.some(e => e.kind === 'runtime_reset'), false, 'must not trigger hard reset');
});

test('worker-stdio truncates huge return payloads cleanly with output_truncated: true instead of exit(73)', async t => {
  const workerStdioPath = fileURLToPath(new URL('../src/worker-stdio.js', import.meta.url));
  const workerConfig = {
    mode: 'fake',
    username: 'alice',
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    // Simulate compose.paper.yaml 64 MiB MAX_RESULT_BYTES (> 4 MiB IPC frame limit).
    maxResultBytes: 64 * 1024 * 1024,
    maxLogs: 128,
    maxLogBytes: 262144,
  };
  const child = spawn(process.execPath, [workerStdioPath], {
    env: { PATH: process.env.PATH, BOT_WORKER_CONFIG: JSON.stringify(workerConfig) },
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  t.after(() => { try { child.kill('SIGKILL'); } catch {} });

  const messages = [];
  const rawSizes = [];
  let buf = '';
  child.stdout.setEncoding('utf8');
  child.stdout.on('data', chunk => {
    buf += chunk;
    let nl;
    while ((nl = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, nl);
      buf = buf.slice(nl + 1);
      rawSizes.push(Buffer.byteLength(line));
      messages.push(JSON.parse(line));
    }
  });
  let exited = null;
  child.once('exit', (code, signal) => { exited = { code, signal }; });

  const waitMsg = async (pred, timeoutMs = 6000) => {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const hit = messages.find(pred);
      if (hit) return hit;
      if (exited) throw new Error(`worker exited unexpectedly: ${JSON.stringify(exited)}`);
      await delay(15);
    }
    throw new Error('timed out waiting for worker-stdio message');
  };

  await waitMsg(m => m.type === 'ready');

  // 1. Return a 10 MiB string (would crash 1 MiB / 4 MiB frame if unclamped).
  const id1 = randomUUID();
  child.stdin.write(JSON.stringify({
    type: 'execute',
    execution_id: id1,
    timeout_ms: 5000,
    source: `global.survived = 'yes-still-here'; return 'z'.repeat(10 * 1024 * 1024);`,
  }) + '\n');
  const res1 = await waitMsg(m => m.type === 'completed' && m.execution_id === id1);
  assert.equal(res1.error ?? null, null);
  assert.equal(res1.output_truncated, true);
  assert.equal(typeof res1.result, 'string');
  assert.ok(rawSizes.every(sz => sz <= MAX_IPC_FRAME_BYTES), `every IPC frame must be <= ${MAX_IPC_FRAME_BYTES}`);
  assert.equal(exited, null, 'worker must NOT exit(73)');

  // 2. Return a huge nested array and verify global state survived!
  const id2 = randomUUID();
  child.stdin.write(JSON.stringify({
    type: 'execute',
    execution_id: id2,
    timeout_ms: 5000,
    source: `return { marker: global.survived, big: Array.from({ length: 4000 }, (_, i) => ({ i, s: 'a'.repeat(2000) })) };`,
  }) + '\n');
  const res2 = await waitMsg(m => m.type === 'completed' && m.execution_id === id2);
  assert.equal(res2.error ?? null, null);
  assert.equal(res2.output_truncated, true);
  assert.equal(res2.result.marker, 'yes-still-here');
  assert.equal(exited, null, 'worker must remain alive with globals intact');
});

test('capabilities allow missing safe Node built-ins and installed Prismarine packages in paper_aligned', async t => {
  const policy = modulePolicy('paper_aligned');
  const expectedBuiltins = [
    'perf_hooks', 'assert/strict', 'stream/promises', 'stream/consumers',
    'util/types', 'path/posix', 'readline', 'constants', 'console',
  ];
  const expectedPrismarine = [
    'prismarine-recipe', 'prismarine-chat', 'prismarine-world', 'prismarine-chunk',
    'prismarine-nbt', 'prismarine-physics', 'prismarine-registry', 'prismarine-biome',
  ];
  for (const mod of expectedBuiltins) {
    assert.ok(policy.allowed.includes(mod), `missing bare built-in ${mod}`);
    assert.ok(policy.allowed.includes(`node:${mod}`), `missing node:${mod}`);
  }
  for (const pkg of expectedPrismarine) {
    assert.ok(policy.allowed.includes(pkg), `missing Prismarine package ${pkg}`);
  }

  // Verify every new Node built-in loads cleanly inside a live paper_aligned worker.
  const f = await fixture(t, { lifecycle: 'paper_aligned', paperSingleProgram: true });
  const { base } = await f.createSession();
  const res = await f.wait(base, (await f.submit(base, `
    const mods = ['perf_hooks', 'node:perf_hooks', 'assert/strict', 'node:assert/strict',
      'stream/promises', 'node:stream/promises', 'stream/consumers', 'node:stream/consumers',
      'util/types', 'node:util/types', 'path/posix', 'node:path/posix',
      'readline', 'node:readline', 'constants', 'node:constants', 'console', 'node:console'];
    return Object.fromEntries(mods.map(name => [name, typeof require(name)]));
  `)).execution_id);
  assert.equal(res.status, 'succeeded', JSON.stringify(res.error));
  for (const [name, type] of Object.entries(res.result)) {
    assert.ok(type === 'object' || type === 'function', `${name} failed to load (${type})`);
  }
});

test('bot.attack in worker never throws on out-of-range or vanished mobs while blocking Vanilla kick targets', async t => {
  const f = await fixture(t, { lifecycle: 'paper_aligned', paperSingleProgram: true });
  const { base } = await f.createSession();

  const res = await f.wait(base, (await f.submit(base, `
    // Out-of-range mob (100m away) -> must NOT throw!
    bot.fake.spawnEntity({ id: 50, name: 'enderman', type: 'mob', position: { x: 100, y: 64, z: 0 } });
    const farEnderman = bot.entities[50];
    const farAttackOk = Boolean(bot.attack(farEnderman));

    // Vanished / despawned mob -> silent no-op (returns undefined, no throw!).
    bot.fake.despawnEntity(50);
    const vanishedReturn = bot.attack(farEnderman);

    // Self and item -> still throw locally (anti_kick).
    bot.fake.spawnEntity({ id: 51, name: 'item', type: 'object', position: { x: 1, y: 64, z: 0 } });
    const errs = [];
    for (const bad of [bot.entity, bot.entities[51], null]) {
      try { bot.attack(bad); errs.push('allowed'); }
      catch (err) { errs.push(err.name); }
    }
    return { farAttackOk, vanishedIsUndefined: vanishedReturn === undefined, errs };
  `)).execution_id);
  assert.equal(res.status, 'succeeded', JSON.stringify(res.error));
  assert.equal(res.result.farAttackOk, true);
  assert.equal(res.result.vanishedIsUndefined, true);
  assert.deepEqual(res.result.errs, ['Error', 'Error', 'TypeError']);
});

test('stability airbags are configurable, disclosed in /health and session, and disable cleanly when turned off', async t => {
  // 1. Default ON disclosure in /health and session metadata.
  const def = await fixture(t);
  const healthDef = (await def.req('GET', '/health')).body;
  assert.deepEqual(healthDef.stability_guards, {
    physics_guard: true,
    pathfinder_rejection_guard: true,
    soft_reset_enabled: true,
    attack_guard_mode: 'anti_kick',
  });
  const { session: sessDef } = await def.createSession();
  assert.deepEqual(sessDef.stability_guards, healthDef.stability_guards);

  // 2. All airbags turned OFF (using env-style '0'/'false'/'off' strings too).
  const off = await fixture(t, {
    physicsGuard: '0',
    pathfinderRejectionGuard: 'false',
    softResetEnabled: '0',
    attackGuardMode: 'off',
  });
  const healthOff = (await off.req('GET', '/health')).body;
  assert.deepEqual(healthOff.stability_guards, {
    physics_guard: false,
    pathfinder_rejection_guard: false,
    soft_reset_enabled: false,
    attack_guard_mode: 'off',
  });
  const { base: offBase, session: sessOff } = await off.createSession();
  assert.deepEqual(sessOff.stability_guards, healthOff.stability_guards);

  // With ATTACK_GUARD_MODE=off, bot.attack is unwrapped so even self-attack is NOT blocked locally.
  const unwrapped = await off.wait(offBase, (await off.submit(offBase, `
    const res = bot.attack(bot.entity);
    return { attackedSelfId: res?.id ?? null };
  `)).execution_id);
  assert.equal(unwrapped.status, 'succeeded', JSON.stringify(unwrapped.error));
  assert.equal(unwrapped.result.attackedSelfId, 1);

  // With SOFT_RESET_ENABLED=0 and PATHFINDER_REJECTION_GUARD=0, an unhandled PathStopped rejection
  // is NOT ignored and triggers a hard worker restart (runtime_epoch -> 2) instead of soft reset!
  const crash = await off.wait(offBase, (await off.submit(offBase, `
    global.beforeCrash = 'gone-after-hard-reset';
    Promise.reject(Object.assign(new Error('stopped'), { name: 'PathStopped' }));
    await bot.fake.wait(2000);
  `, { timeout_ms: 4000 })).execution_id);
  assert.equal(crash.status, 'interrupted');
  const afterCrash = await off.wait(offBase, (await off.submit(offBase, `return typeof global.beforeCrash`)).execution_id);
  assert.equal(afterCrash.status, 'succeeded');
  assert.equal(afterCrash.result, 'undefined');
  assert.equal(afterCrash.runtime_epoch, 2);
  const events = (await off.req('GET', `${offBase}/events?limit=1000`)).body.events;
  assert.equal(events.some(e => e.kind === 'runtime_soft_reset'), false);
  assert.equal(events.some(e => e.kind === 'runtime_reset'), true);

  // Contrast: with PATHFINDER_REJECTION_GUARD=1 (default), unhandled PathStopped is safely ignored.
  const { base: defBase } = await def.createSession('bob');
  const ignored = await def.wait(defBase, (await def.submit(defBase, `
    global.stillAlive = 'yes';
    Promise.reject(Object.assign(new Error('stopped'), { name: 'PathStopped' }));
    await bot.fake.wait(30);
    return global.stillAlive;
  `)).execution_id);
  assert.equal(ignored.status, 'succeeded', JSON.stringify(ignored.error));
  assert.equal(ignored.result, 'yes');
  assert.equal(ignored.runtime_epoch, 1);

  // 3. Env var parsing directly through process.env when camelCase options are omitted.
  const prevEnv = {
    PHYSICS_GUARD: process.env.PHYSICS_GUARD,
    PATHFINDER_REJECTION_GUARD: process.env.PATHFINDER_REJECTION_GUARD,
    SOFT_RESET_ENABLED: process.env.SOFT_RESET_ENABLED,
    ATTACK_GUARD_MODE: process.env.ATTACK_GUARD_MODE,
  };
  process.env.PHYSICS_GUARD = '0';
  process.env.PATHFINDER_REJECTION_GUARD = 'false';
  process.env.SOFT_RESET_ENABLED = '0';
  process.env.ATTACK_GUARD_MODE = 'off';
  try {
    const fromEnv = await fixture(t);
    const envHealth = (await fromEnv.req('GET', '/health')).body;
    assert.deepEqual(envHealth.stability_guards, {
      physics_guard: false,
      pathfinder_rejection_guard: false,
      soft_reset_enabled: false,
      attack_guard_mode: 'off',
    });
    const { session: envSess } = await fromEnv.createSession('carol');
    assert.deepEqual(envSess.stability_guards, envHealth.stability_guards);
  } finally {
    for (const [k, v] of Object.entries(prevEnv)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  }
});

test('program_output chat delivery suppresses self-chat echo, collapses repeats, and bounds backlog to latest 20', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    chatDelivery: 'program_output',
  });
  const { base: aliceBase } = await f.createSession('alice');
  const { base: bobBase } = await f.createSession('bob');

  // 1. Alice sends a chat message: ledger retains it, Alice does NOT get self-echo, Bob DOES receive it.
  const aliceSend = await f.wait(aliceBase, (await f.submit(aliceBase, `
    bot.chat('self-note');
    return 'sent';
  `)).execution_id);
  assert.equal(aliceSend.status, 'succeeded', JSON.stringify(aliceSend.error));
  await delay(50);

  const aliceEvents = (await f.req('GET', `${aliceBase}/events?limit=1000`)).body.events;
  assert.ok(
    aliceEvents.some(e => e.kind === 'bot_chat' && Array.isArray(e.payload) && e.payload[0] === 'alice' && e.payload[1] === 'self-note'),
    'ledger must still record self-sent bot_chat event',
  );

  const aliceAfterSelf = await f.wait(aliceBase, (await f.submit(aliceBase, `return 'ok';`)).execution_id);
  const aliceLogsAfterSelf = (aliceAfterSelf.logs || []).map(l => l.message);
  assert.equal(aliceLogsAfterSelf.some(m => m.includes('self-note')), false, `unexpected self-chat echo: ${JSON.stringify(aliceLogsAfterSelf)}`);

  const bobAfterAlice = await f.wait(bobBase, (await f.submit(bobBase, `return 'ok';`)).execution_id);
  const bobLogsAfterAlice = (bobAfterAlice.logs || []).map(l => l.message);
  assert.deepEqual(bobLogsAfterAlice, ['[chat] alice: self-note']);

  // 2. Bob sends 3 identical messages -> Alice sees a single collapsed "(x3)" line.
  const bobRepeat = await f.wait(bobBase, (await f.submit(bobBase, `
    bot.chat('repeated');
    bot.chat('repeated');
    bot.chat('repeated');
    return 'done';
  `)).execution_id);
  assert.equal(bobRepeat.status, 'succeeded', JSON.stringify(bobRepeat.error));
  await delay(50);

  const aliceAfterRepeat = await f.wait(aliceBase, (await f.submit(aliceBase, `return 'ok';`)).execution_id);
  assert.deepEqual((aliceAfterRepeat.logs || []).map(l => l.message), ['[chat] bob: repeated (x3)']);

  // 3. Bob sends 25 distinct messages -> Alice sees omitted banner + latest 20 (msg-6..msg-25), zero spillover next run.
  const bobBurst = await f.wait(bobBase, (await f.submit(bobBase, `
    for (let i = 1; i <= 25; i++) bot.chat('msg-' + i);
    return 'burst';
  `)).execution_id);
  assert.equal(bobBurst.status, 'succeeded', JSON.stringify(bobBurst.error));
  await delay(50);

  const aliceAfterBurst = await f.wait(aliceBase, (await f.submit(aliceBase, `return 'ok';`)).execution_id);
  const burstLogs = (aliceAfterBurst.logs || []).map(l => l.message);
  assert.equal(burstLogs[0], '[chat] (... 5 earlier teammate message(s) omitted)');
  assert.equal(burstLogs.length, 21);
  assert.equal(burstLogs[1], '[chat] bob: msg-6');
  assert.equal(burstLogs[20], '[chat] bob: msg-25');

  const aliceNext = await f.wait(aliceBase, (await f.submit(aliceBase, `return 'ok';`)).execution_id);
  assert.equal((aliceNext.logs || []).filter(l => l.message.startsWith('[chat]')).length, 0);
});

test('agent-facing bot.chat clips overlong messages to 256 chars with a warning and preserves 256-char messages', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    chatDelivery: 'program_output',
  });
  const { base: aliceBase } = await f.createSession('alice');
  const { base: bobBase } = await f.createSession('bob');

  const res = await f.wait(aliceBase, (await f.submit(aliceBase, `
    bot.chat('short hello\\nworld');
    bot.chat('a'.repeat(256));
    bot.chat('x'.repeat(270));
    return 'ok';
  `)).execution_id);
  assert.equal(res.status, 'succeeded', JSON.stringify(res.error));
  const warnLogs = (res.logs || []).filter(l => l.level === 'warn').map(l => l.message);
  assert.ok(warnLogs.some(m => m.includes('[chat] message clipped from 270 to 256')), JSON.stringify(warnLogs));
  await delay(50);

  const bobRun = await f.wait(bobBase, (await f.submit(bobBase, `return 'ok';`)).execution_id);
  const bobChats = (bobRun.logs || []).map(l => l.message).filter(m => m.startsWith('[chat] alice:'));
  assert.equal(bobChats.length, 3, JSON.stringify(bobChats));
  assert.equal(bobChats[0], '[chat] alice: short hello world');
  assert.equal(bobChats[1], '[chat] alice: ' + 'a'.repeat(256));
  assert.equal(bobChats[2], '[chat] alice: ' + 'x'.repeat(253) + '...');
});

test('retained leftover background timer delivers [bg] logs to next execution after creating program completes', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const start = await f.wait(base, (await f.submit(base, `
    globalThis.__bgTimer = setInterval(() => console.log('guard ok'), 20);
    return 'started';
  `)).execution_id);
  assert.equal(start.status, 'succeeded', JSON.stringify(start.error));
  await delay(110);

  const check = await f.wait(base, (await f.submit(base, `
    clearInterval(globalThis.__bgTimer);
    return 'checked';
  `)).execution_id);
  assert.equal(check.status, 'succeeded', JSON.stringify(check.error));
  const bgLogs = (check.logs || []).map(l => l.message).filter(m => m.startsWith('[bg]'));
  assert.ok(bgLogs.some(m => m === '[bg] guard ok' || /^\[bg\] guard ok \(x\d+\)$/.test(m)), JSON.stringify(check.logs));
});

test('softReset clears retained leftover timers and surfaces [runtime] notice while preserving globalThis', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const start = await f.wait(base, (await f.submit(base, `
    globalThis.guardFlag = 'still-here';
    setInterval(() => console.log('stale tick'), 25);
    return 'armed';
  `)).execution_id);
  assert.equal(start.status, 'succeeded', JSON.stringify(start.error));
  await delay(40);

  const boom = await f.wait(base, (await f.submit(base, `
    Promise.reject(new Error('synthetic_soft_reset'));
    await bot.fake.wait(300);
    return 'survived';
  `, { timeout_ms: 4000 })).execution_id);
  assert.ok(boom.status === 'failed' || boom.status === 'succeeded', JSON.stringify(boom));

  // Wait for soft reset completion event.
  let ready = false;
  for (let i = 0; i < 40; i += 1) {
    const events = (await f.req('GET', `${base}/events?limit=1000`)).body.events;
    if (events.some(e => e.kind === 'runtime_soft_reset_ready')) {
      ready = true;
      break;
    }
    await delay(100);
  }
  assert.equal(ready, true, 'expected runtime_soft_reset_ready');

  const after = await f.wait(base, (await f.submit(base, `
    return globalThis.guardFlag;
  `)).execution_id);
  assert.equal(after.status, 'succeeded', JSON.stringify(after.error));
  assert.equal(after.result, 'still-here');
  const notices = (after.logs || []).map(l => l.message).filter(m => m.startsWith('[runtime]'));
  assert.ok(
    notices.some(m => /\[runtime\] Bot reconnected \(.*\); 1 background timer\(s\) and \d+ listener\(s\) were cleared while globalThis values persisted\./.test(m)),
    JSON.stringify(after.logs),
  );
});

test('paperSingleProgram cancel completes immediately without killing worker or clearing globals', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const bg = await f.wait(base, (await f.submit(base, `
    globalThis.bgCount = 0;
    globalThis.bgTimer = setInterval(() => { globalThis.bgCount += 1; }, 20);
    return 'armed';
  `)).execution_id);
  assert.equal(bg.status, 'succeeded');
  await delay(30);

  const longExec = await f.submit(base, `
    globalThis.cancelMarker = 'kept';
    bot.setControlState('forward', true);
    await bot.fake.wait(5000);
    return 'never';
  `, { timeout_ms: 10000 });
  // Wait until running before cancelling.
  const startedDeadline = Date.now() + 2000;
  while (Date.now() < startedDeadline) {
    const cur = (await f.req('GET', `${base}/programs/${longExec.execution_id}`)).body;
    if (cur.status === 'running') break;
    await delay(10);
  }
  const t0 = Date.now();
  const cancelled = await f.req('POST', `${base}/programs/${longExec.execution_id}/cancel`, {});
  const elapsedMs = Date.now() - t0;
  assert.equal(cancelled.body.status, 'cancelled');
  assert.ok(elapsedMs < 700, `expected fast cooperative cancel, took ${elapsedMs}ms`);

  const check = await f.wait(base, (await f.submit(base, `
    const c = globalThis.bgCount;
    clearInterval(globalThis.bgTimer);
    return { marker: globalThis.cancelMarker, bgCount: c, forward: bot.controlState.forward };
  `)).execution_id);
  assert.equal(check.status, 'succeeded', JSON.stringify(check.error));
  assert.equal(check.runtime_epoch, 1);
  assert.equal(check.result.marker, 'kept');
  assert.ok(check.result.bgCount >= 1);
  assert.equal(check.result.forward, false);
});

test('makeAgentFacingBot fixes Vec3 clone methods, constructor name, listener wrapping, removeAllListeners, protected methods, and subpath require', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const res = await f.wait(base, (await f.submit(base, `
    // Constructor preservation
    const entityCtor = bot.entity.constructor.name;
    // Clone-mutating Vec3 methods do not mutate live entity
    const beforeX = bot.entity.position.x;
    const floored = bot.entity.position.floored();
    // Listener wrapping + off() + removeAllListeners() safety
    let sawSelfIdentity = false;
    const handler = (e) => { if (e === bot.entity) sawSelfIdentity = true; };
    bot.on('customEntity', handler);
    bot.emit('customEntity', bot.entity);
    bot.off('customEntity', handler);
    const countAfterOff = bot.listenerCount('customEntity');
    // Internal worker chat listener count must survive agent removeAllListeners()
    const chatCountBefore = bot.listenerCount('chat');
    bot.on('chat', () => {});
    bot.removeAllListeners();
    const chatCountAfter = bot.listenerCount('chat');
    // Core method delete blocked
    const deleteChat = Reflect.deleteProperty(bot, 'chat');
    // Allowed package subpath require works; traversal rejected
    const movements = require('mineflayer-pathfinder/lib/movements');
    let traversalBlocked = false;
    try { require('mineflayer-pathfinder/../../package.json'); } catch { traversalBlocked = true; }
    // Read-only bot.physics exposed
    const hasPhysics = typeof bot.physics === 'object' && bot.physics !== null;
    const setPhysicsProp = Reflect.set(bot.physics, '_fakePhysics', false);
    return {
      entityCtor,
      beforeX,
      flooredX: floored.x,
      sawSelfIdentity,
      countAfterOff,
      chatCountBefore,
      chatCountAfter,
      deleteChat,
      movementsType: typeof movements,
      traversalBlocked,
      hasPhysics,
      setPhysicsProp,
      liveFakePhysics: bot.physics._fakePhysics,
    };
  `)).execution_id);
  assert.equal(res.status, 'succeeded', JSON.stringify(res.error));
  assert.equal(res.result.entityCtor, 'Object');
  assert.equal(res.result.beforeX, 0);
  assert.equal(res.result.flooredX, 0);
  assert.equal(res.result.sawSelfIdentity, true);
  assert.equal(res.result.countAfterOff, 0);
  assert.equal(res.result.chatCountAfter, res.result.chatCountBefore);
  assert.equal(res.result.deleteChat, false);
  assert.equal(res.result.movementsType, 'function');
  assert.equal(res.result.traversalBlocked, true);
  assert.equal(res.result.hasPhysics, true);
  assert.equal(res.result.setPhysicsProp, false);
  assert.equal(res.result.liveFakePhysics, true);
});

test('maxSyncBlockMs aborts post-await synchronous event-loop spin without resetting globals', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    maxSyncBlockMs: 200,
  });
  const { base } = await f.createSession('alice');

  const seed = await f.wait(base, (await f.submit(base, `
    globalThis.keepAliveMarker = 'intact';
    return 'seeded';
  `, { timeout_ms: 4000 })).execution_id);
  assert.equal(seed.status, 'succeeded', JSON.stringify(seed.error));

  const startedAt = Date.now();
  const spin = await f.wait(base, (await f.submit(base, `
    await Promise.resolve();
    const t0 = Date.now();
    while (Date.now() - t0 < 5000) {}
    return 'unreachable';
  `, { timeout_ms: 4000 })).execution_id);
  const elapsedMs = Date.now() - startedAt;

  assert.equal(spin.status, 'failed');
  assert.equal(spin.error?.name, 'EventLoopBlockedError', JSON.stringify(spin.error));
  assert.ok(elapsedMs < 1500, `expected fast EventLoopBlockedError, took ${elapsedMs}ms`);

  const after = await f.wait(base, (await f.submit(base, `
    return { marker: globalThis.keepAliveMarker };
  `, { timeout_ms: 4000 })).execution_id);
  assert.equal(after.status, 'succeeded', JSON.stringify(after.error));
  assert.equal(after.result.marker, 'intact');
  assert.equal(after.runtime_epoch, 1);
});

test('maxSyncBlockMs permits loops that yield to the event loop', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    maxSyncBlockMs: 200,
  });
  const { base } = await f.createSession('alice');

  const ok = await f.wait(base, (await f.submit(base, `
    const t0 = Date.now();
    let ticks = 0;
    while (Date.now() - t0 < 450) {
      await new Promise(r => setTimeout(r, 20));
      ticks += 1;
    }
    return { ticks };
  `, { timeout_ms: 4000 })).execution_id);
  assert.equal(ok.status, 'succeeded', JSON.stringify(ok.error));
  assert.ok(ok.result.ticks >= 5, `expected yielding ticks, got ${ok.result.ticks}`);
});

test('consecutive duplicate program_log entries coalesce after 3 and flush on change or completion', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const res = await f.wait(base, (await f.submit(base, `
    console.log('three');
    console.log('three');
    console.log('three');
    console.log('distinct-1');
    console.log('distinct-2');
    for (let i = 0; i < 250; i++) console.log('spam');
    console.log('after-spam');
    for (let i = 0; i < 12; i++) console.log('tail');
    return 'done';
  `, { timeout_ms: 4000 })).execution_id);

  assert.equal(res.status, 'succeeded', JSON.stringify(res.error));
  const messages = (res.logs || []).map(entry => entry.message);
  assert.deepEqual(messages, [
    'three',
    'three',
    'three',
    'distinct-1',
    'distinct-2',
    'spam',
    'spam',
    'spam',
    'spam (repeated 247 more times)',
    'after-spam',
    'tail',
    'tail',
    'tail',
    'tail (repeated 9 more times)',
  ]);

  const events = (await f.req('GET', `${base}/events?limit=1000`)).body.events;
  const progLogs = events.filter(e => e.kind === 'program_log' && e.execution_id === res.execution_id).map(e => e.payload.message);
  assert.deepEqual(progLogs, messages);
});

test('bot_chat and bot_whisper strip prismarine-chat AST args to [sender, message]', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const res = await f.wait(base, (await f.submit(base, `
    const hugeAst = { json: { translate: '<%s> %s', extra: 'x'.repeat(3000) }, hoverEvent: { value: 'big' } };
    bot.emit('chat', 'bob', 'hello team', '<%s> %s', hugeAst, null);
    bot.emit('whisper', 'carol', 'psst secret', '<%s> %s', hugeAst, { extra: true });
    return 'emitted';
  `, { timeout_ms: 4000 })).execution_id);

  assert.equal(res.status, 'succeeded', JSON.stringify(res.error));
  const events = (await f.req('GET', `${base}/events?limit=1000`)).body.events;
  const chatEvent = events.find(e => e.kind === 'bot_chat' && e.payload?.[0] === 'bob');
  const whisperEvent = events.find(e => e.kind === 'bot_whisper' && e.payload?.[0] === 'carol');
  assert.ok(chatEvent, 'expected bot_chat event');
  assert.ok(whisperEvent, 'expected bot_whisper event');
  assert.deepEqual(chatEvent.payload, ['bob', 'hello team']);
  assert.deepEqual(whisperEvent.payload, ['carol', 'psst secret']);
});

test('mid-execution chat and Vanilla [game] system/game_info messages drain at execution end without duplicating player chat', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    chatDelivery: 'program_output',
  });
  const { base: aliceBase } = await f.createSession('alice');
  const { base: bobBase } = await f.createSession('bob');

  const aliceExec = await f.submit(aliceBase, `
    bot.emit('messagestr', 'player2 was slain by Zombie', 'system');
    bot.emit('messagestr', '2/4 players sleeping', 'game_info');
    bot.emit('messagestr', 'chat-pos-ignored', 'chat');
    bot.emit('messagestr', '<bob> dup-from-system', 'system');
    await bot.fake.wait(180);
    return 'done';
  `, { timeout_ms: 4000 });

  await delay(30);
  const bobSend = await f.wait(bobBase, (await f.submit(bobBase, `
    bot.chat('mid-exec-msg');
    return 'sent';
  `)).execution_id);
  assert.equal(bobSend.status, 'succeeded', JSON.stringify(bobSend.error));

  const aliceDone = await f.wait(aliceBase, aliceExec.execution_id);
  assert.equal(aliceDone.status, 'succeeded', JSON.stringify(aliceDone.error));
  const messages = (aliceDone.logs || []).map(l => l.message);
  assert.ok(messages.includes('[game] player2 was slain by Zombie'), JSON.stringify(messages));
  assert.ok(messages.includes('[game] 2/4 players sleeping'), JSON.stringify(messages));
  assert.ok(messages.includes('[chat] bob: mid-exec-msg'), JSON.stringify(messages));
  assert.equal(messages.some(m => m.includes('chat-pos-ignored')), false, JSON.stringify(messages));
  assert.equal(messages.some(m => m.includes('dup-from-system')), false, JSON.stringify(messages));

  const aliceNext = await f.wait(aliceBase, (await f.submit(aliceBase, `return 'clean';`)).execution_id);
  const nextMsgs = (aliceNext.logs || []).map(l => l.message);
  assert.equal(nextMsgs.some(m => m.startsWith('[chat]') || m.startsWith('[game]')), false, JSON.stringify(nextMsgs));
});

test('abortExecution timeout stops timed-out scope movement controls, preserves globals/bg timers, and notifies next exec', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const seed = await f.wait(base, (await f.submit(base, `
    globalThis.bgAlive = 0;
    globalThis.bgHandle = setInterval(() => { globalThis.bgAlive += 1; }, 20);
    return 'seeded';
  `)).execution_id);
  assert.equal(seed.status, 'succeeded', JSON.stringify(seed.error));

  const timedOut = await f.wait(base, (await f.submit(base, `
    globalThis.afterTimeout = 'kept';
    bot.setControlState('forward', true);
    setTimeout(() => {}, 5000);
    await bot.fake.wait(5000);
    return 'unreachable';
  `, { timeout_ms: 200 })).execution_id);
  assert.equal(timedOut.status, 'timed_out');

  const after = await f.wait(base, (await f.submit(base, `
    const alive = globalThis.bgAlive;
    clearInterval(globalThis.bgHandle);
    return { marker: globalThis.afterTimeout, forward: bot.controlState.forward, alive };
  `)).execution_id);
  assert.equal(after.status, 'succeeded', JSON.stringify(after.error));
  assert.equal(after.runtime_epoch, 1);
  assert.equal(after.result.marker, 'kept');
  assert.equal(after.result.forward, false);
  assert.ok(after.result.alive >= 1, JSON.stringify(after.result));
  const notices = (after.logs || []).map(l => l.message).filter(m => m.startsWith('[runtime]'));
  assert.ok(
    notices.some(m => /Previous execution timed out with \d+ pending action\(s\) and \d+ timer\(s\) still active; its movement controls were stopped/.test(m)),
    JSON.stringify(after.logs),
  );
});

test('softReset with zero leftover timers still emits [runtime] reconnect notice', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const boom = await f.wait(base, (await f.submit(base, `
    globalThis.guardFlag = 'still-here';
    Promise.reject(new Error('synthetic_soft_reset_clean'));
    await bot.fake.wait(300);
    return 'survived';
  `, { timeout_ms: 4000 })).execution_id);
  assert.ok(boom.status === 'failed' || boom.status === 'succeeded', JSON.stringify(boom));

  let ready = false;
  for (let i = 0; i < 40; i += 1) {
    const events = (await f.req('GET', `${base}/events?limit=1000`)).body.events;
    if (events.some(e => e.kind === 'runtime_soft_reset_ready')) {
      ready = true;
      break;
    }
    await delay(100);
  }
  assert.equal(ready, true, 'expected runtime_soft_reset_ready');

  const after = await f.wait(base, (await f.submit(base, `return globalThis.guardFlag;`)).execution_id);
  assert.equal(after.status, 'succeeded', JSON.stringify(after.error));
  assert.equal(after.result, 'still-here');
  const notices = (after.logs || []).map(l => l.message).filter(m => m.startsWith('[runtime]'));
  assert.ok(
    notices.some(m => /\[runtime\] Bot reconnected \(.*\); prior connection listeners were cleared while globalThis values persisted\./.test(m)),
    JSON.stringify(after.logs),
  );
});

test('cross-program clearInterval reclaims leftover scopes so persistent daemon survives >maxLeftoverScopes turns', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    maxLeftoverScopes: 4,
  });
  const { base } = await f.createSession('alice');

  // Seed oldest persistent daemon in turn 1.
  const seed = await f.wait(base, (await f.submit(base, `
    globalThis.daemonTicks = 0;
    globalThis.daemonHandle = setInterval(() => { globalThis.daemonTicks += 1; }, 20);
    return 'seeded';
  `)).execution_id);
  assert.equal(seed.status, 'succeeded', JSON.stringify(seed.error));

  // Create and clear 8 cross-program intervals (> maxLeftoverScopes=4).
  for (let i = 0; i < 8; i += 1) {
    const create = await f.wait(base, (await f.submit(base, `
      globalThis.tmpTimer = setInterval(() => {}, 5000);
      return 'created';
    `)).execution_id);
    assert.equal(create.status, 'succeeded', JSON.stringify(create.error));
    const clear = await f.wait(base, (await f.submit(base, `
      clearInterval(globalThis.tmpTimer);
      return 'cleared';
    `)).execution_id);
    assert.equal(clear.status, 'succeeded', JSON.stringify(clear.error));
  }
  await delay(60);
  const check = await f.wait(base, (await f.submit(base, `
    const before = globalThis.daemonTicks;
    await bot.fake.wait(70);
    const after = globalThis.daemonTicks;
    clearInterval(globalThis.daemonHandle);
    return { before, after };
  `)).execution_id);
  assert.equal(check.status, 'succeeded', JSON.stringify(check.error));
  assert.ok(check.result.after > check.result.before, `persistent daemon was evicted: ${JSON.stringify(check.result)}`);
});

test('whisper delivers in program_output at tail after stdout and checkDeadline timeout stops movement controls', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    chatDelivery: 'program_output',
  });
  const { base } = await f.createSession('alice');

  const res = await f.wait(base, (await f.submit(base, `
    bot.emit('whisper', 'bob', 'meet at portal');
    console.log('script-body-line');
    return 'ok';
  `)).execution_id);
  assert.equal(res.status, 'succeeded', JSON.stringify(res.error));
  const msgs = (res.logs || []).map(l => l.message);
  const bodyIdx = msgs.indexOf('script-body-line');
  const whisperIdx = msgs.indexOf('[chat] bob: [whisper] meet at portal');
  assert.ok(bodyIdx >= 0 && whisperIdx > bodyIdx, `expected whisper after body logs: ${JSON.stringify(msgs)}`);

  // checkDeadline timeout inside a loop must stop movement controls just like abortExecution.
  const loopTimeout = await f.wait(base, (await f.submit(base, `
    bot.setControlState('forward', true);
    while (true) {
      await bot.fake.wait(15);
    }
  `, { timeout_ms: 260 })).execution_id);
  assert.equal(loopTimeout.status, 'timed_out');

  const after = await f.wait(base, (await f.submit(base, `return bot.controlState.forward;`)).execution_id);
  assert.equal(after.status, 'succeeded', JSON.stringify(after.error));
  assert.equal(after.result, false, 'checkDeadline timeout must stop forward controlState');
});

test('bot.dig abort via stopScopeMotion and Block not in view never trigger softReset and stopDigging stays wrapped', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const seed = await f.wait(base, (await f.submit(base, `
    globalThis.keptAcrossDig = 'alive';
    return 'ok';
  `)).execution_id);
  assert.equal(seed.status, 'succeeded', JSON.stringify(seed.error));

  // Case 1: Block not in view caught by caller must not emit unhandledRejection/softReset.
  const viewErr = await f.wait(base, (await f.submit(base, `
    let caught = null;
    try { await bot.dig({ obstructed: true }); } catch (err) { caught = err.message; }
    await bot.fake.wait(60);
    return { caught, kept: globalThis.keptAcrossDig };
  `)).execution_id);
  assert.equal(viewErr.status, 'succeeded', JSON.stringify(viewErr.error));
  assert.deepEqual(viewErr.result, { caught: 'Block not in view', kept: 'alive' });

  // Case 2: Timeout while digging -> stopScopeMotion calls bot.stopDigging() -> Digging aborted must NOT softReset.
  const timedDig = await f.wait(base, (await f.submit(base, `
    await bot.dig({ name: 'obsidian', digMs: 5000 });
    return 'unreachable';
  `, { timeout_ms: 150 })).execution_id);
  assert.equal(timedDig.status, 'timed_out');

  await delay(80);
  const after = await f.wait(base, (await f.submit(base, `
    return {
      kept: globalThis.keptAcrossDig,
      digging: Boolean(bot.targetDigBlock),
      stopDiggingName: bot.stopDigging.name,
    };
  `)).execution_id);
  assert.equal(after.status, 'succeeded', JSON.stringify(after.error));
  assert.equal(after.runtime_epoch, 1);
  assert.equal(after.result.kept, 'alive');
  assert.equal(after.result.digging, false);
  assert.equal(after.result.stopDiggingName, 'bound stopDigging', 'bot.stopDigging must stay wrapped after digging overwrites it');

  const events = (await f.req('GET', `${base}/events?limit=1000`)).body.events;
  assert.equal(events.some(e => e.kind === 'runtime_soft_reset'), false, JSON.stringify(events.filter(e => e.kind.includes('reset'))));
});

test('priority tail notices survive maxLogs cap on server.js', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    chatDelivery: 'program_output',
    maxLogs: 5,
  });
  const { base } = await f.createSession('alice');

  const res = await f.wait(base, (await f.submit(base, `
    for (let i = 0; i < 12; i++) console.log('line-' + i);
    bot.emit('chat', 'bob', 'critical-team-msg');
    bot.emit('messagestr', 'player2 fell from a high place', 'system');
    return 'done';
  `)).execution_id);
  assert.equal(res.status, 'succeeded', JSON.stringify(res.error));
  const msgs = (res.logs || []).map(l => l.message);
  assert.equal(msgs.filter(m => m.startsWith('line-')).length, 5, JSON.stringify(msgs));
  assert.ok(msgs.includes('[chat] bob: critical-team-msg'), JSON.stringify(msgs));
  assert.ok(msgs.includes('[game] player2 fell from a high place'), JSON.stringify(msgs));
});

test('trackPromise logs async leftover rejections to [bg], ignores pathfinder rejections, and reclaims leftover scopes', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    maxLeftoverScopes: 3,
  });
  const { base } = await f.createSession('alice');

  const seed = await f.wait(base, (await f.submit(base, `
    globalThis.daemonCount = 0;
    globalThis.daemonTimer = setInterval(() => { globalThis.daemonCount += 1; }, 20);
    return 'seeded';
  `)).execution_id);
  assert.equal(seed.status, 'succeeded', JSON.stringify(seed.error));

  // Spawn 6 fire-and-forget promises (> maxLeftoverScopes=3), including 1 async rejection and 1 pathfinder rejection.
  const bgErr = await f.wait(base, (await f.submit(base, `
    setTimeout(async () => { throw new Error('async-bg-boom'); }, 15);
    setTimeout(async () => { const e = new Error('stopped'); e.name = 'PathStopped'; throw e; }, 20);
    return 'scheduled';
  `)).execution_id);
  assert.equal(bgErr.status, 'succeeded', JSON.stringify(bgErr.error));

  const allMsgs = [];
  for (let i = 0; i < 6; i += 1) {
    const r = await f.wait(base, (await f.submit(base, `
      bot.fake.wait(10);
      return ${i};
    `)).execution_id);
    assert.equal(r.status, 'succeeded', JSON.stringify(r.error));
    for (const entry of r.logs || []) allMsgs.push(entry.message);
  }
  await delay(80);
  const check = await f.wait(base, (await f.submit(base, `
    const before = globalThis.daemonCount;
    await bot.fake.wait(70);
    const after = globalThis.daemonCount;
    clearInterval(globalThis.daemonTimer);
    return { before, after };
  `)).execution_id);
  assert.equal(check.status, 'succeeded', JSON.stringify(check.error));
  assert.ok(check.result.after > check.result.before, `daemon was evicted: ${JSON.stringify(check.result)}`);
  for (const entry of check.logs || []) allMsgs.push(entry.message);
  assert.ok(allMsgs.some(m => m.includes('async-bg-boom')), JSON.stringify(allMsgs));
  assert.equal(allMsgs.some(m => m.includes('stopped')), false, `PathStopped should be ignored: ${JSON.stringify(allMsgs)}`);
});

test('timed-out program marks scope aborted so detached async retry loop stops while interval daemon survives', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const seed = await f.wait(base, (await f.submit(base, `
    globalThis.bgAlive = 0;
    globalThis.bgId = setInterval(() => { globalThis.bgAlive += 1; }, 20);
    return 'seeded';
  `)).execution_id);
  assert.equal(seed.status, 'succeeded');

  const timed = await f.wait(base, (await f.submit(base, `
    globalThis.retryTicks = 0;
    (async () => {
      for (let i = 0; i < 40; i++) {
        await bot.fake.wait(25);
        globalThis.retryTicks += 1;
      }
    })();
    while (true) {
      await bot.fake.wait(20);
    }
  `, { timeout_ms: 200 })).execution_id);
  assert.equal(timed.status, 'timed_out');

  await delay(120);
  const s1 = await f.wait(base, (await f.submit(base, `return { ticks: globalThis.retryTicks, bg: globalThis.bgAlive };`)).execution_id);
  await delay(120);
  const s2 = await f.wait(base, (await f.submit(base, `
    clearInterval(globalThis.bgId);
    return { ticks: globalThis.retryTicks, bg: globalThis.bgAlive };
  `)).execution_id);
  assert.equal(s2.result.ticks, s1.result.ticks, `detached async retry loop kept running after timeout: ${s1.result.ticks} -> ${s2.result.ticks}`);
  assert.ok(s2.result.bg > s1.result.bg, `intentional setInterval daemon must survive timeout: ${s1.result.bg} -> ${s2.result.bg}`);
});

test('entityView exposes read-only passengers mapped through entityView', async t => {
  const f = await fixture(t, {
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
  });
  const { base } = await f.createSession('alice');

  const res = await f.wait(base, (await f.submit(base, `
    'use strict';
    bot.fake.spawnEntity({ id: 50, name: 'boat', type: 'object', position: { x: 1, y: 64, z: 1 }, passengers: [{ id: 51, name: 'villager', type: 'mob', position: { x: 1, y: 65, z: 1 } }] });
    const boat = bot.entities[50];
    const p0 = boat.passengers[0];
    let mutated = false;
    try { p0.name = 'hacked'; mutated = true; } catch {}
    let pushed = false;
    try { boat.passengers.push({}); pushed = true; } catch {}
    return { name: p0.name, len: boat.passengers.length, mutated, pushed };
  `)).execution_id);
  assert.equal(res.status, 'succeeded', JSON.stringify(res.error));
  assert.deepEqual(res.result, { name: 'villager', len: 1, mutated: false, pushed: false });
});
