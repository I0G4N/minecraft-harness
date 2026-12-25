import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { setTimeout as delay } from 'node:timers/promises';

import {
  clientState,
  stateIsFinite,
  nonfiniteFields,
  installPhysicsGuard,
  installVelocityPacketNormalizer,
  normalizeVelocityPacket,
  normalizeExplosionPacket,
  sanitizeEntityVelocities,
  rateLimitDecision,
  DEFAULT_STALL_MS,
  CONSECUTIVE_BAD_LIMIT,
} from '../src/physics-guard.js';

class FakeVec3 {
  constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
  set(x, y, z) { this.x = x; this.y = y; this.z = z; return this; }
  clone() { return new FakeVec3(this.x, this.y, this.z); }
}

function makeBot({ physics = true, position = [1, 64, 1] } = {}) {
  const bot = new EventEmitter();
  bot.username = 'fake-player';
  bot.version = '1.20.4';
  bot.isAlive = true;
  bot.physicsEnabled = true;
  bot.entity = {
    position: new FakeVec3(...position),
    velocity: new FakeVec3(0, 0, 0),
    yaw: 0.5,
    pitch: 0.25,
    onGround: true,
  };
  if (physics) {
    bot.__nextState = () => ({
      pos: new FakeVec3(bot.entity.position.x, bot.entity.position.y, bot.entity.position.z),
      vel: new FakeVec3(0, 0, 0),
      yaw: bot.entity.yaw,
      pitch: bot.entity.pitch,
      onGround: bot.entity.onGround,
      apply(target) {
        target.entity.position = this.pos;
        target.entity.velocity = this.vel;
        target.entity.onGround = this.onGround;
      },
    });
    bot.physics = {
      simulatePlayer(_input, _world) {
        return bot.__nextState();
      },
    };
    bot.__originalSimulate = bot.physics.simulatePlayer;
  }
  return bot;
}

function badState(bot) {
  return {
    pos: new FakeVec3(Number.NaN, 64, 1),
    vel: new FakeVec3(Number.NaN, Number.NaN, Number.NaN),
    yaw: bot.entity.yaw,
    pitch: bot.entity.pitch,
    onGround: true,
    apply(target) {
      target.entity.position = this.pos;
      target.entity.velocity = this.vel;
    },
  };
}

function finiteTriple(vector) {
  return Number.isFinite(vector.x) && Number.isFinite(vector.y) && Number.isFinite(vector.z);
}

test('clientState/stateIsFinite/nonfiniteFields expose the physics boundary', () => {
  const bot = makeBot();
  const state = clientState(bot.entity);
  assert.deepEqual(state.pos, { x: 1, y: 64, z: 1 });
  assert.ok(stateIsFinite(state));
  assert.deepEqual(nonfiniteFields(state), []);

  const bad = clientState({ position: new FakeVec3(Number.NaN, 1, 2), velocity: new FakeVec3(0, Number.POSITIVE_INFINITY, 0), yaw: Number.NaN, pitch: 0 });
  assert.equal(stateIsFinite(bad), false);
  assert.deepEqual(nonfiniteFields(bad).sort(), ['pos.x', 'vel.y', 'yaw'].sort());
});

test('nonfinite simulatePlayer output is replaced with the last good state before apply', t => {
  const bot = makeBot();
  const prevented = [];
  const repeated = [];
  const guard = installPhysicsGuard(bot, {
    onPrevented: payload => prevented.push(payload),
    onRepeated: stats => repeated.push(stats),
  });
  t.after(() => guard.uninstall());
  assert.equal(guard.installed, true);

  bot.__nextState = () => badState(bot);
  const output = bot.physics.simulatePlayer({}, {});
  assert.ok(finiteTriple(output.pos), 'position must be sanitized before apply');
  assert.ok(finiteTriple(output.vel), 'velocity must be sanitized before apply');
  assert.deepEqual([output.pos.x, output.pos.y, output.pos.z], [1, 64, 1]);
  assert.deepEqual([output.vel.x, output.vel.y, output.vel.z], [0, 0, 0]);

  output.apply(bot);
  assert.ok(finiteTriple(bot.entity.position));
  assert.ok(finiteTriple(bot.entity.velocity));
  assert.equal(bot.entity.position.x, 1);

  assert.equal(prevented.length, 1);
  assert.ok(prevented[0].badFields.includes('pos.x'));
  assert.ok(prevented[0].badFields.includes('vel.y'));
  assert.equal(prevented[0].restored, true);
});

test('nonfinite entity yaw/pitch is restored even when the output position is finite', t => {
  const bot = makeBot();
  const prevented = [];
  const guard = installPhysicsGuard(bot, { onPrevented: payload => prevented.push(payload) });
  t.after(() => guard.uninstall());

  bot.entity.yaw = Number.NaN;
  bot.entity.pitch = Number.POSITIVE_INFINITY;
  const output = bot.physics.simulatePlayer({}, {});
  assert.ok(Number.isFinite(output.yaw));
  assert.ok(Number.isFinite(output.pitch));
  assert.ok(Number.isFinite(bot.entity.yaw));
  assert.ok(Number.isFinite(bot.entity.pitch));
  assert.equal(bot.entity.yaw, 0.5);
  assert.equal(prevented.length, 1);
  assert.ok(prevented[0].badFields.includes('yaw'));
  assert.ok(prevented[0].badFields.includes('pitch'));
});

test('consecutive bad ticks fire onRepeated once and a good physicsTick resets the counter', t => {
  const bot = makeBot();
  const repeated = [];
  const guard = installPhysicsGuard(bot, { onRepeated: stats => repeated.push(stats) });
  t.after(() => guard.uninstall());

  bot.__nextState = () => badState(bot);
  bot.physics.simulatePlayer({}, {});
  bot.physics.simulatePlayer({}, {});
  assert.equal(repeated.length, 0);
  bot.physics.simulatePlayer({}, {});
  assert.equal(repeated.length, 1, `onRepeated after ${CONSECUTIVE_BAD_LIMIT} consecutive bad ticks`);
  bot.physics.simulatePlayer({}, {});
  assert.equal(repeated.length, 1, 'onRepeated is once per bad episode');

  // A good tick (finite entity state) resets the episode.
  bot.entity.position = new FakeVec3(2, 64, 2);
  bot.entity.velocity = new FakeVec3(0, 0, 0);
  bot.entity.yaw = 0.5;
  bot.entity.pitch = 0.25;
  bot.emit('physicsTick');
  bot.__nextState = () => badState(bot);
  bot.physics.simulatePlayer({}, {});
  bot.physics.simulatePlayer({}, {});
  assert.equal(repeated.length, 1, 'good tick reset the consecutive counter');
  bot.physics.simulatePlayer({}, {});
  assert.equal(repeated.length, 2, 'a second bad episode escalates again');
  assert.ok(repeated[1].consecutive >= CONSECUTIVE_BAD_LIMIT);
});

test('regression P0-7: repaired ticks followed by apply() + physicsTick still escalate to onRepeated', t => {
  const bot = makeBot();
  const prevented = [];
  const repeated = [];
  const guard = installPhysicsGuard(bot, {
    onPrevented: payload => prevented.push(payload),
    onRepeated: stats => repeated.push(stats),
  });
  t.after(() => guard.uninstall());

  // Mirror real Mineflayer tick order: simulatePlayer().apply(bot); emit('physicsTick').
  bot.__nextState = () => badState(bot);
  for (let tick = 0; tick < CONSECUTIVE_BAD_LIMIT; tick += 1) {
    const out = bot.physics.simulatePlayer({}, {});
    out.apply(bot);
    bot.emit('physicsTick');
  }
  assert.equal(prevented.length, CONSECUTIVE_BAD_LIMIT);
  assert.equal(repeated.length, 1, 'consecutive repaired NaN ticks must escalate even when physicsTick fires each tick');
  assert.equal(repeated[0].consecutive, CONSECUTIVE_BAD_LIMIT);

  // A genuine finite tick (simulatePlayer clean -> apply -> physicsTick) resets the episode.
  bot.__nextState = () => ({
    pos: new FakeVec3(1, 64, 1),
    vel: new FakeVec3(0, 0, 0),
    yaw: 0.5,
    pitch: 0.25,
    onGround: true,
    apply(target) {
      target.entity.position = this.pos;
      target.entity.velocity = this.vel;
    },
  });
  const clean = bot.physics.simulatePlayer({}, {});
  clean.apply(bot);
  bot.emit('physicsTick');
  assert.equal(guard.stats().consecutive, 0);
  assert.equal(guard.stats().repeatedFired, false);

  // Intermittent NaN (1 bad tick, 1 good tick) still reaches BAD_WINDOW_LIMIT (10/60s).
  for (let i = 0; i < 10; i += 1) {
    bot.__nextState = () => badState(bot);
    const bad = bot.physics.simulatePlayer({}, {});
    bad.apply(bot);
    bot.emit('physicsTick');
    if (i < 9) {
      bot.__nextState = () => ({
        pos: new FakeVec3(1, 64, 1),
        vel: new FakeVec3(0, 0, 0),
        yaw: 0.5,
        pitch: 0.25,
        onGround: true,
        apply(target) {
          target.entity.position = this.pos;
          target.entity.velocity = this.vel;
        },
      });
      const ok = bot.physics.simulatePlayer({}, {});
      ok.apply(bot);
      bot.emit('physicsTick');
    }
  }
  assert.equal(repeated.length, 2, '10 intermittent repaired ticks in 60s must escalate via BAD_WINDOW_LIMIT');
  assert.equal(repeated[1].inWindow, 10);
});

test('nonfinite simulate output with no last-good state escalates immediately', () => {
  // First-tick corruption with no finite state to restore: the bad PlayerState
  // is about to be applied, so the guard must escalate immediately. For a
  // position NaN the real Mineflayer tickPhysics early-returns on the
  // blockAt(NaN) gate and never calls simulatePlayer again, so waiting for the
  // 3-consecutive threshold or the 15 s stall watchdog is too late.
  const bot = makeBot({ position: [Number.NaN, 64, 1] });
  let repeated = null;
  const guard = installPhysicsGuard(bot, {
    intervalMs: 10000,
    stallMs: 60000,
    onRepeated: stats => { repeated = stats; },
  });
  try {
    assert.equal(guard.installed, true);
    bot.__nextState = () => badState(bot);
    const output = bot.physics.simulatePlayer({}, {});
    assert.ok(repeated, 'onRepeated must fire on the first unrecoverable bad tick');
    assert.equal(repeated.noLastGood, true);
    assert.ok(repeated.badFields.includes('pos.x'));
    assert.ok(repeated.consecutive >= CONSECUTIVE_BAD_LIMIT);
    assert.ok(Number.isNaN(output.pos.x), 'no finite state exists to restore; output is untouched');
  } finally {
    guard.uninstall();
  }
});

test('a nonfinite physicsTick does not silently clear the bad-episode counters', () => {
  const bot = makeBot({ position: [Number.NaN, 64, 1] });
  let repeated = null;
  const guard = installPhysicsGuard(bot, {
    intervalMs: 10000,
    stallMs: 60000,
    onRepeated: stats => { repeated = stats; },
  });
  try {
    for (let index = 0; index < CONSECUTIVE_BAD_LIMIT; index += 1) bot.emit('physicsTick');
    assert.ok(repeated, 'repeated escalation must fire even without a last-good state');
    assert.ok(repeated.badFields.includes('pos.x'));
  } finally {
    guard.uninstall();
  }
});

test('stall watchdog fires once per stall episode after a missing physicsTick', async t => {
  const bot = makeBot();
  const stalled = [];
  const guard = installPhysicsGuard(bot, {
    stallMs: 80,
    intervalMs: 20,
    onStalled: payload => stalled.push(payload),
  });
  t.after(() => guard.uninstall());

  await delay(180);
  assert.equal(stalled.length, 1, 'stall fires once while physicsTick is missing');
  assert.ok(stalled[0].msSinceTick >= 60);
  assert.equal(stalled[0].reason, 'physics_stalled');

  await delay(120);
  assert.equal(stalled.length, 1, 'no stall spam while the episode continues');

  bot.emit('physicsTick');
  await delay(180);
  assert.equal(stalled.length, 2, 'a fresh episode after recovery fires again');
});

test('stall watchdog respects isReady/isAlive and never throws without physics', async t => {
  const bot = makeBot({ physics: false });
  const stalled = [];
  const guard = installPhysicsGuard(bot, {
    stallMs: 60,
    intervalMs: 20,
    isReady: () => false,
    onStalled: payload => stalled.push(payload),
  });
  t.after(() => guard.uninstall());
  assert.equal(guard.installed, false);
  await delay(120);
  assert.equal(stalled.length, 0, 'not ready means no stall action');
  assert.doesNotThrow(() => guard.stats());
  assert.doesNotThrow(() => guard.uninstall());
  assert.doesNotThrow(() => guard.uninstall());
});

test('uninstall restores the original simulatePlayer and stops the watchdog', async t => {
  const bot = makeBot();
  const stalled = [];
  const guard = installPhysicsGuard(bot, {
    stallMs: 50,
    intervalMs: 15,
    onStalled: payload => stalled.push(payload),
  });
  const wrapped = bot.physics.simulatePlayer;
  assert.notEqual(wrapped, bot.__originalSimulate);
  guard.uninstall();
  assert.equal(bot.physics.simulatePlayer, bot.__originalSimulate);
  await delay(120);
  assert.equal(stalled.length, 0, 'uninstalled guard has no watchdog');
  t.after(() => bot.removeAllListeners());
});

test('default stall threshold is the documented 15 s', () => {
  assert.equal(DEFAULT_STALL_MS, 15000);
});

test('rateLimitDecision allows 6 resets per 600 s and then refuses', () => {
  let times = [];
  for (let index = 0; index < 6; index++) {
    const decision = rateLimitDecision(times, { now: 1000 + index, limit: 6, windowMs: 600000 });
    assert.equal(decision.allowed, true, `reset ${index + 1} allowed`);
    times = decision.times;
  }
  const denied = rateLimitDecision(times, { now: 2000, limit: 6, windowMs: 600000 });
  assert.equal(denied.allowed, false);
  assert.equal(denied.used, 6);
  // Window rollover frees the old attempts.
  const afterWindow = rateLimitDecision(times, { now: 700000, limit: 6, windowMs: 600000 });
  assert.equal(afterWindow.allowed, true);
  assert.equal(afterWindow.used, 0);
});

test('death/respawn transition ignores nonfinite state ticks and resets stale episodes on spawn', t => {
  const bot = makeBot({ position: [Number.NaN, 64, Number.NaN] });
  const repeated = [];
  const prevented = [];
  const guard = installPhysicsGuard(bot, {
    intervalMs: 10000,
    stallMs: 60000,
    onPrevented: payload => prevented.push(payload),
    onRepeated: stats => repeated.push(stats),
  });
  t.after(() => guard.uninstall());

  // Repeated nonfinite ticks while dead (isAlive === false) must not escalate or rate-limit.
  bot.emit('death');
  bot.isAlive = false;
  bot.__nextState = () => badState(bot);
  for (let i = 0; i < 10; i += 1) {
    bot.physics.simulatePlayer({}, {});
    bot.emit('physicsTick');
  }
  assert.equal(prevented.length, 0);
  assert.equal(repeated.length, 0);

  // Even if death event fired slightly before isAlive flips, stay suppressed until spawn/respawn.
  bot.isAlive = true;
  bot.physics.simulatePlayer({}, {});
  assert.equal(repeated.length, 0);

  // Respawn with valid finite position clears suppression; genuine live NaN still escalates.
  bot.entity.position = new FakeVec3(1, 64, 1);
  bot.entity.velocity = new FakeVec3(0, 0, 0);
  bot.emit('respawn');
  bot.emit('spawn');
  for (let i = 0; i < CONSECUTIVE_BAD_LIMIT; i += 1) {
    const out = bot.physics.simulatePlayer({}, {});
    out.apply(bot);
    bot.emit('physicsTick');
  }
  assert.equal(repeated.length, 1);
  assert.equal(repeated[0].reason, 'nonfinite_bot_state');
});

test('velocity packet normalizer fixes MC 1.20.4 vec3i16 packets before mineflayer listeners', () => {
  const client = new EventEmitter();
  const bot = makeBot();
  bot._client = client;
  bot.entities = {
    2: { velocity: new FakeVec3(Number.NaN, 0, Number.POSITIVE_INFINITY) },
  };
  bot.entity.velocity = new FakeVec3(Number.NaN, Number.NaN, 0);

  // Register a Mineflayer entities.js-style listener BEFORE installing our normalizer.
  let lastEntityVel = null;
  const entitiesListener = packet => {
    const notchVel = new FakeVec3(packet.velocityX, packet.velocityY, packet.velocityZ);
    lastEntityVel = new FakeVec3(notchVel.x / 8000, notchVel.y / 8000, notchVel.z / 8000);
    bot.entity.velocity = lastEntityVel;
  };
  let lastExplosion = null;
  const explosionListener = packet => {
    lastExplosion = { ...packet };
  };
  client.on('entity_velocity', entitiesListener);
  client.on('spawn_entity', entitiesListener);
  client.on('explosion', explosionListener);

  const first = installVelocityPacketNormalizer(bot);
  const second = installVelocityPacketNormalizer(bot);
  assert.equal(first.installed, true);
  assert.equal(second, first, 'normalizer install must be idempotent per client');
  assert.deepEqual(
    [bot.entity.velocity.x, bot.entity.velocity.y, bot.entity.velocity.z],
    [0, 0, 0],
  );
  assert.deepEqual(
    [bot.entities[2].velocity.x, bot.entities[2].velocity.y, bot.entities[2].velocity.z],
    [0, 0, 0],
  );

  // Verify entity_velocity with nested vec3i16 produces exact finite velocity.
  client.emit('entity_velocity', { entityId: 1, velocity: { x: 1600, y: 3200, z: -800 } });
  assert.deepEqual([lastEntityVel.x, lastEntityVel.y, lastEntityVel.z], [0.2, 0.4, -0.1]);

  // Verify spawn_entity with nested vec3i16 produces exact finite velocity.
  client.emit('spawn_entity', { entityId: 9, velocity: { x: 800, y: -1600, z: 2400 } });
  assert.deepEqual([lastEntityVel.x, lastEntityVel.y, lastEntityVel.z], [0.1, -0.2, 0.3]);

  // Legacy flat packet stays unchanged.
  const legacy = { entityId: 1, velocityX: 400, velocityY: 0, velocityZ: -400 };
  assert.equal(normalizeVelocityPacket(legacy), false);
  assert.deepEqual([legacy.velocityX, legacy.velocityY, legacy.velocityZ], [400, 0, -400]);

  // Malformed packet with missing/nonfinite velocity falls back to zero.
  const malformed = { entityId: 1, velocity: { x: Number.NaN, y: 1, z: Number.POSITIVE_INFINITY } };
  assert.equal(normalizeVelocityPacket(malformed), true);
  assert.deepEqual([malformed.velocityX, malformed.velocityY, malformed.velocityZ], [0, 0, 0]);
  assert.deepEqual(malformed.velocity, { x: 0, y: 1, z: 0 });

  // Malformed explosion packets have nonfinite axes zeroed.
  const exp = { playerMotionX: Number.NaN, playerMotionY: 0.5, playerMotionZ: 0, playerKnockback: { x: 0.1, y: Number.NaN, z: -0.2 } };
  client.emit('explosion', exp);
  assert.equal(lastExplosion.playerMotionX, 0);
  assert.equal(lastExplosion.playerMotionY, 0.5);
  assert.equal(lastExplosion.playerKnockback.y, 0);
  assert.equal(normalizeExplosionPacket({ playerMotionX: 0.1, playerMotionY: 0.2, playerMotionZ: 0 }), false);

  // sanitizeEntityVelocities handles missing entities cleanly.
  assert.equal(sanitizeEntityVelocities({ entity: { velocity: new FakeVec3(1, Number.NaN, 2) } }), true);

  // uninstall removes exactly our listeners while keeping Mineflayer's listeners.
  const countBefore = client.listenerCount('entity_velocity');
  first.uninstall();
  assert.equal(client.listenerCount('entity_velocity'), countBefore - 1);
  assert.equal(client.listenerCount('spawn_entity'), 1);
  assert.equal(client.listenerCount('explosion'), 1);
});

test('vehicle exemption prevents physics_stalled and speculative simulatePlayer calls do not trip onRepeated', async t => {
  const bot = makeBot();
  bot.controlState = { forward: false };
  bot.vehicle = { id: 77 };
  let stalled = 0;
  let repeated = 0;
  let now = 1000;
  const guard = installPhysicsGuard(bot, {
    stallMs: 50,
    intervalMs: 15,
    now: () => now,
    onStalled: () => { stalled += 1; },
    onRepeated: () => { repeated += 1; },
  });
  t.after(() => guard.uninstall());

  // Advance clock well past stallMs while mounted in a vehicle -> must NOT stall.
  now += 5000;
  await delay(40);
  assert.equal(stalled, 0);

  // Speculative pathfinder simulatePlayer calls (distinct control object) must bypass guard counters.
  bot.__nextState = () => badState(bot);
  const specControl = { forward: true };
  for (let i = 0; i < CONSECUTIVE_BAD_LIMIT + 2; i += 1) {
    bot.physics.simulatePlayer({ control: specControl }, {});
  }
  assert.equal(repeated, 0);
  assert.equal(guard.stats().consecutive, 0);
});

test('real Mineflayer accessor bot.controlState guards live ticks on tick 1+ while bypassing speculative pathfinder', () => {
  const bot = makeBot();
  const privateControl = { forward: false, back: false, left: false, right: false, jump: false, sprint: false, sneak: false };
  bot.controlState = {};
  for (const key of Object.keys(privateControl)) {
    Object.defineProperty(bot.controlState, key, {
      enumerable: true,
      get() { return privateControl[key]; },
      set(v) { privateControl[key] = v; },
    });
  }
  const prevented = [];
  const guard = installPhysicsGuard(bot, { onPrevented: p => prevented.push(p) });
  try {
    // Speculative call BEFORE tick 1 (distinct control, never calls .apply(bot)) -> bypassed.
    bot.__nextState = () => badState(bot);
    bot.physics.simulatePlayer({ control: { ...privateControl, forward: true } }, {});
    assert.equal(prevented.length, 0);

    // Live tick 1 (Mineflayer passes privateControl and calls .apply(bot)) -> repaired BEFORE apply & learns liveControlRef.
    const out1 = bot.physics.simulatePlayer({ control: privateControl }, {});
    out1.apply(bot);
    assert.equal(prevented.length, 1);
    assert.ok(finiteTriple(bot.entity.position));

    // Speculative call AFTER tick 1 -> bypassed.
    bot.physics.simulatePlayer({ control: { ...privateControl, jump: true } }, {});
    assert.equal(prevented.length, 1);

    // Live tick 2 -> repaired immediately BEFORE return.
    const out2 = bot.physics.simulatePlayer({ control: privateControl }, {});
    assert.equal(prevented.length, 2);
    assert.ok(finiteTriple(out2.pos));
  } finally {
    guard.uninstall();
  }
});
