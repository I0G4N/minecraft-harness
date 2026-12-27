import test from 'node:test';
import assert from 'node:assert/strict';

import {
  resolveTrackedEntity,
  isTrackedEntity,
  assertAttackable,
  installAttackGuard,
  installChatAntiKickGuard,
  installDeathMovementSuppression,
  normalizeAttackGuardMode,
} from '../src/client-movement-guard.js';

function makeBot() {
  const writes = [];
  const bot = {
    isAlive: true,
    entity: { id: 7, name: 'player', type: 'player', position: { x: 0, y: 64, z: 0 } },
    entities: {
      7: undefined, // filled below
      9: { id: 9, name: 'zombie', type: 'mob', position: { x: 2, y: 64, z: 0 } },
      10: { id: 10, name: 'far', type: 'mob', position: { x: 100, y: 64, z: 0 } },
    },
    _client: {
      write(name, params) { writes.push({ name, params }); return true; },
    },
    attack(target) { writes.push({ name: 'attack', target }); return true; },
  };
  bot.entities[7] = bot.entity;
  return { bot, writes };
}

test('tracked entity validation throws only for Vanilla kick conditions; vanished/dead/out-of-range never throw', () => {
  const { bot } = makeBot();
  assert.equal(isTrackedEntity(bot, bot.entities[9]), true);
  assert.equal(isTrackedEntity(bot, { id: 9, name: 'stale' }), false);

  // Hard invalid / Vanilla invalid_entity_attacked kick conditions still throw.
  assert.throws(() => assertAttackable(bot, null), TypeError);
  assert.throws(() => assertAttackable(bot, { id: '9' }), TypeError);
  assert.throws(() => assertAttackable(bot, bot.entity), /cannot attack self/);
  assert.throws(() => assertAttackable(bot, { id: 7, name: 'self-copy', position: bot.entity.position }), /cannot attack self/);

  // Vanished / just-despawned / stale target and dead bot silently return null (no-op).
  assert.equal(assertAttackable(bot, { id: 9, name: 'stale' }), null);
  assert.equal(assertAttackable(bot, { id: 999, name: 'despawned_zombie', type: 'mob' }), null);
  bot.isAlive = false;
  assert.equal(assertAttackable(bot, bot.entities[9]), null);
  bot.isAlive = true;

  // Out-of-range live targets (e.g. knockback / Enderman teleport) NEVER throw locally.
  assert.equal(assertAttackable(bot, bot.entities[10]), bot.entities[10]);
  assert.equal(assertAttackable(bot, bot.entities[9]), bot.entities[9]);
});

test('installAttackGuard silently no-ops vanished/dead targets, passes through out-of-range, supports mode=off, and uninstalls cleanly', () => {
  const { bot, writes } = makeBot();
  const original = bot.attack;
  const dispose = installAttackGuard(bot);

  // Vanished / stale entity returns undefined silently without calling original.
  assert.equal(bot.attack({ id: 9, name: 'stale' }), undefined);
  assert.equal(bot.attack({ id: 404, name: 'zombie', type: 'mob' }), undefined);
  assert.equal(writes.length, 0);

  // Dead bot returns undefined silently without calling original.
  bot.isAlive = false;
  assert.equal(bot.attack(bot.entities[9]), undefined);
  assert.equal(writes.length, 0);
  bot.isAlive = true;

  // In-range and out-of-range live entities pass live entity to original.
  bot.attack(bot.entities[9]);
  assert.equal(writes.at(-1).target, bot.entities[9]);
  bot.attack(bot.entities[10]);
  assert.equal(writes.at(-1).target, bot.entities[10]);

  assert.equal(bot.attack === original, false);
  dispose();
  assert.equal(bot.attack, original, 'uninstall restores the original attack method');

  // mode: 'off' leaves bot.attack completely untouched.
  const disposeOff = installAttackGuard(bot, { mode: 'off' });
  assert.equal(bot.attack, original);
  disposeOff();
  assert.equal(normalizeAttackGuardMode('anti_kick'), 'anti_kick');
  assert.equal(normalizeAttackGuardMode('off'), 'off');
  assert.throws(() => normalizeAttackGuardMode('invalid'), /Invalid ATTACK_GUARD_MODE/);
});

test('P0-8: snapshot and live-proxy entities resolve to live tracked entity and block only Vanilla kick targets', () => {
  const { bot, writes } = makeBot();
  const dragon = { id: 20, name: 'ender_dragon', type: 'mob', position: { x: 12, y: 70, z: 0 }, metadata: Object.assign([], { 9: 200, 16: 3 }) };
  const crystal = { id: 21, name: 'end_crystal', type: 'object', position: { x: 0, y: 72, z: 0 } };
  const droppedItem = { id: 22, name: 'item', type: 'object', position: { x: 1, y: 64, z: 0 } };
  const xpOrb = { id: 23, name: 'experience_orb', type: 'orb', position: { x: 1, y: 64, z: 0 } };
  const arrow = { id: 24, name: 'arrow', type: 'projectile', position: { x: 1, y: 64, z: 0 } };
  const spectralArrow = { id: 26, name: 'spectral_arrow', type: 'projectile', position: { x: 1, y: 64, z: 0 } };
  const trident = { id: 27, name: 'trident', type: 'projectile', position: { x: 1, y: 64, z: 0 } };
  const nanMob = { id: 25, name: 'zombie', type: 'mob', position: { x: Number.NaN, y: 64, z: 0 } };
  bot.entities[20] = dragon;
  bot.entities[21] = crystal;
  bot.entities[22] = droppedItem;
  bot.entities[23] = xpOrb;
  bot.entities[24] = arrow;
  bot.entities[25] = nanMob;
  bot.entities[26] = spectralArrow;
  bot.entities[27] = trident;

  const dispose = installAttackGuard(bot);
  try {
    // Snapshot clones and read-only proxies resolve to live entity references.
    const zombieSnapshot = { ...bot.entities[9], position: { ...bot.entities[9].position } };
    const zombieProxy = new Proxy(bot.entities[9], { set: () => false });
    assert.equal(resolveTrackedEntity(bot, zombieSnapshot), bot.entities[9]);
    assert.equal(resolveTrackedEntity(bot, zombieProxy), bot.entities[9]);
    assert.equal(isTrackedEntity(bot, zombieSnapshot), true);
    bot.attack(zombieSnapshot);
    assert.equal(writes.at(-1).target, bot.entities[9], 'original attack must receive the LIVE entity');
    bot.attack(zombieProxy);
    assert.equal(writes.at(-1).target, bot.entities[9], 'original attack must receive the LIVE entity from proxy');

    // Paper #21: Ender Dragon (>6.5m center) and End Crystal (>6.5m center) must be attackable.
    const dragonSnapshot = { ...dragon, position: { ...dragon.position }, metadata: dragon.metadata.slice() };
    const crystalSnapshot = { ...crystal, position: { ...crystal.position } };
    bot.attack(dragonSnapshot);
    assert.equal(writes.at(-1).target, dragon);
    bot.attack(crystalSnapshot);
    assert.equal(writes.at(-1).target, crystal);

    // Snapshot of self is still rejected as self-attack.
    const selfSnapshot = { ...bot.entity, position: { ...bot.entity.position } };
    assert.throws(() => bot.attack(selfSnapshot), /cannot attack self/);

    // Vanilla/Paper kick entity types must be rejected locally.
    assert.throws(() => bot.attack(droppedItem), /non-attackable/);
    assert.throws(() => bot.attack(xpOrb), /non-attackable/);
    assert.throws(() => bot.attack(arrow), /non-attackable/);
    assert.throws(() => bot.attack(spectralArrow), /non-attackable/);
    assert.throws(() => bot.attack(trident), /non-attackable/);

    // Non-finite positions must never silently bypass validation.
    assert.throws(() => bot.attack(nanMob), /finite/);
    assert.throws(() => bot.attack({ ...zombieSnapshot, position: { x: Number.NaN, y: 64, z: 0 } }), /non-finite/);
    bot.entity.position.x = Number.NaN;
    assert.throws(() => bot.attack(dragonSnapshot), /finite/);
  } finally {
    dispose();
  }
});

test('dead bots do not send position/position_look/flying packets, but keep teleport_confirm', () => {
  const { bot, writes } = makeBot();
  let suppressed = 0;
  const guard = installDeathMovementSuppression(bot, { onSuppressed: () => { suppressed += 1; } });
  bot.isAlive = false;
  bot._client.write('position', { x: 1 });
  bot._client.write('position_look', { x: 1 });
  bot._client.write('flying', { onGround: false });
  bot._client.write('teleport_confirm', { teleportId: 3 });
  assert.deepEqual(writes.map(item => item.name), ['teleport_confirm']);
  assert.equal(guard.stats().suppressed, 3);
  assert.deepEqual(guard.stats().byPacket, { position: 1, position_look: 1, flying: 1 });
  assert.equal(suppressed, 3);

  bot.isAlive = true;
  bot._client.write('position', { x: 2 });
  assert.deepEqual(writes.map(item => item.name), ['teleport_confirm', 'position']);
  guard.uninstall();
  bot.isAlive = false;
  bot._client.write('position', { x: 3 });
  assert.deepEqual(writes.map(item => item.name), ['teleport_confirm', 'position', 'position']);
});

test('death movement suppression is a no-op without a protocol client', () => {
  const bot = { isAlive: false };
  const guard = installDeathMovementSuppression(bot);
  assert.equal(guard.stats().installed, false);
  guard.uninstall();
});

test('movement suppression only drops position packets while dead', () => {
  const { bot, writes } = makeBot();
  const guard = installDeathMovementSuppression(bot);
  bot.isAlive = true;
  bot._client.write('position', { x: 1 });
  bot._client.write('look', { yaw: 0 });
  bot.isAlive = false;
  bot._client.write('look', { yaw: 1 });
  assert.deepEqual(writes.map(item => item.name), ['position', 'look', 'look']);
  guard.uninstall();
});

test('dimension-change respawn exempts movement suppression while real death suppresses until spawn', async () => {
  const { EventEmitter } = await import('node:events');
  const writes = [];
  const client = new EventEmitter();
  client.write = (name, params) => { writes.push({ name, params }); return true; };
  const bot = new EventEmitter();
  bot.isAlive = true;
  bot.health = 20;
  bot._client = client;

  const guard = installDeathMovementSuppression(bot);
  try {
    // Dimension transition: server sends respawn WITHOUT prior death event.
    client.emit('respawn');
    bot.isAlive = false;
    bot._client.write('position', { x: 1 });
    assert.equal(writes.length, 1, 'dimension transition must not suppress position');

    // Real death: death event arms suppression until spawn.
    bot.emit('spawn');
    bot.emit('death');
    bot.isAlive = false;
    bot._client.write('position', { x: 2 });
    assert.equal(writes.length, 1, 'real death must suppress position');

    bot.emit('spawn');
    bot.isAlive = true;
    bot._client.write('position', { x: 3 });
    assert.equal(writes.length, 2);
  } finally {
    guard.uninstall();
  }
});

test('ender dragon multipart sub-IDs (id+1..id+8) resolve and attack cleanly', () => {
  const { bot, writes } = makeBot();
  const dragon = { id: 20, name: 'ender_dragon', type: 'mob', position: { x: 10, y: 70, z: 0 } };
  bot.entities[20] = dragon;
  const dispose = installAttackGuard(bot);
  try {
    for (const subId of [21, 24, 28]) {
      const part = resolveTrackedEntity(bot, { id: subId });
      assert.ok(part, `expected part ${subId} to resolve`);
      assert.equal(part.id, subId);
      assert.equal(part.name, 'ender_dragon');
      bot.attack({ id: subId });
      assert.equal(writes.at(-1).target.id, subId);
    }
    // Outside multipart range (+9) or mismatched explicit name must NOT resolve.
    assert.equal(resolveTrackedEntity(bot, { id: 29 }), null);
    assert.equal(resolveTrackedEntity(bot, { id: 21, name: 'zombie' }), null);
  } finally {
    dispose();
  }
});

test('installChatAntiKickGuard paces bursts verbatim in FIFO order without exceeding disconnect.spam threshold', () => {
  let nowMs = 0;
  let nextId = 1;
  const timers = new Map();
  const sent = [];
  const delayedEvents = [];
  const bot = {
    chat(msg) {
      sent.push({ at: nowMs, msg });
    },
  };
  const original = bot.chat;

  const setTimer = (fn, delay) => {
    const id = nextId++;
    timers.set(id, { fn, at: nowMs + delay });
    return id;
  };
  const clearTimer = (id) => {
    timers.delete(id);
  };

  // Normal (<8) messages send synchronously without delay.
  const guard = installChatAntiKickGuard(bot, {
    now: () => nowMs,
    setTimer,
    clearTimer,
    onDelayed: (ev) => delayedEvents.push(ev),
  });
  for (let i = 1; i <= 7; i += 1) {
    bot.chat(`normal-${i}`);
  }
  assert.equal(sent.length, 7);
  assert.equal(guard.stats().delayed, 0);
  assert.equal(timers.size, 0);

  // Reset to t=20s so counter decays to 0, then burst 12 messages at once.
  nowMs = 20_000;
  sent.length = 0;
  const expected = [];
  for (let i = 1; i <= 12; i += 1) {
    const msg = `burst-${i}: exact text stays untouched!`;
    expected.push(msg);
    bot.chat(msg);
  }
  assert.equal(sent.length, 8, 'first 8 messages fit within 160 ticks synchronously');
  assert.equal(guard.stats().delayed, 4);
  assert.equal(guard.stats().queued, 4);
  assert.equal(delayedEvents.length, 4);

  // Drain deterministic timers while checking simulated Vanilla counter stays <= 160 (< 200 kick).
  let simCounter = 0;
  let lastAt = nowMs;
  for (const item of sent) {
    simCounter = Math.max(0, simCounter - (item.at - lastAt) / 50) + 20;
    lastAt = item.at;
    assert.ok(simCounter <= 160, `counter exceeded safe cap: ${simCounter}`);
  }
  while (timers.size > 0) {
    const [id, entry] = [...timers.entries()].sort((a, b) => a[1].at - b[1].at)[0];
    timers.delete(id);
    nowMs = entry.at;
    const prevLen = sent.length;
    entry.fn();
    for (let i = prevLen; i < sent.length; i += 1) {
      simCounter = Math.max(0, simCounter - (sent[i].at - lastAt) / 50) + 20;
      lastAt = sent[i].at;
      assert.ok(simCounter <= 160, `counter exceeded safe cap: ${simCounter}`);
    }
  }
  assert.deepEqual(sent.map((item) => item.msg), expected);
  assert.equal(guard.stats().droppedOverflow, 0);
  assert.equal(guard.stats().queued, 0);

  // uninstall restores original and cancels pending timers.
  for (let i = 1; i <= 10; i += 1) {
    bot.chat(`cleanup-${i}`);
  }
  assert.ok(timers.size > 0);
  guard.uninstall();
  assert.equal(timers.size, 0);
  assert.equal(bot.chat, original);

  // mode: 'off' leaves bot.chat completely untouched.
  const offGuard = installChatAntiKickGuard(bot, { mode: 'off' });
  assert.equal(bot.chat, original);
  assert.equal(offGuard.stats().installed, false);
  offGuard.uninstall();

  // Delayed flush runs via runRaw and catches closed-scope errors instead of throwing uncaught.
  let rawRuns = 0;
  let delayedSent = 0;
  const timers2 = new Map();
  let tId2 = 0;
  let now2 = 0;
  const bot2 = {
    chat(msg) {
      if (msg === 'throw-on-flush') throw new Error('Execution has ended');
      delayedSent += 1;
    },
  };
  const guard2 = installChatAntiKickGuard(bot2, {
    maxCounter: 40,
    now: () => now2,
    setTimer: (fn, ms) => { const id = ++tId2; timers2.set(id, { fn, at: now2 + ms }); return id; },
    clearTimer: (id) => timers2.delete(id),
    runRaw: (fn) => { rawRuns += 1; return fn(); },
  });
  bot2.chat('m1');
  bot2.chat('m2');
  bot2.chat('throw-on-flush');
  bot2.chat('m4');
  assert.equal(delayedSent, 2);
  while (timers2.size > 0) {
    const [id, entry] = [...timers2.entries()].sort((a, b) => a[1].at - b[1].at)[0];
    timers2.delete(id);
    now2 = entry.at;
    assert.doesNotThrow(() => entry.fn());
  }
  assert.equal(rawRuns, 2);
  assert.equal(delayedSent, 3);
  guard2.uninstall();
});

test('installChatAntiKickGuard paces bot.whisper with shared counter and adds jitterPadMs', () => {
  let nowMs = 10000;
  let nextId = 1;
  const timers = new Map();
  const sent = [];
  const bot = {
    chat(msg) { sent.push({ kind: 'chat', at: nowMs, msg }); },
    whisper(user, msg) { sent.push({ kind: 'whisper', at: nowMs, user, msg }); },
  };
  const origChat = bot.chat;
  const origWhisper = bot.whisper;
  const guard = installChatAntiKickGuard(bot, {
    maxCounter: 80,
    jitterPadMs: 50,
    now: () => nowMs,
    setTimer: (fn, ms) => { const id = nextId++; timers.set(id, { fn, at: nowMs + ms, delay: ms }); return id; },
    clearTimer: (id) => timers.delete(id),
  });
  bot.chat('c1');
  bot.chat('c2');
  bot.whisper('bob', 'w1');
  bot.whisper('bob', 'w2');
  bot.whisper('bob', 'w3');
  bot.chat('c3');
  assert.equal(sent.length, 4, 'first 4 chat+whisper messages share the 80-tick burst cap');
  assert.equal(guard.stats().delayed, 2);
  assert.equal([...timers.values()][0].delay, 1050, 'msg 5 waits 1000ms + 50ms jitter pad');
  while (timers.size > 0) {
    const [id, entry] = [...timers.entries()].sort((a, b) => a[1].at - b[1].at)[0];
    timers.delete(id);
    nowMs = entry.at;
    entry.fn();
  }
  assert.deepEqual(sent.map(item => item.kind === 'chat' ? item.msg : `w:${item.msg}`), ['c1', 'c2', 'w:w1', 'w:w2', 'w:w3', 'c3']);
  guard.uninstall();
  assert.equal(bot.chat, origChat);
  assert.equal(bot.whisper, origWhisper);
});
