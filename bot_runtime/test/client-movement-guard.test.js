import test from 'node:test';
import assert from 'node:assert/strict';

import {
  resolveTrackedEntity,
  isTrackedEntity,
  assertAttackable,
  installAttackGuard,
  installDeathMovementSuppression,
} from '../src/client-movement-guard.js';

function makeBot() {
  const writes = [];
  const bot = {
    isAlive: true,
    entity: { id: 7, position: { x: 0, y: 64, z: 0 } },
    entities: {
      7: undefined, // filled below
      9: { id: 9, name: 'zombie', position: { x: 2, y: 64, z: 0 } },
      10: { id: 10, name: 'far', position: { x: 100, y: 64, z: 0 } },
    },
    _client: {
      write(name, params) { writes.push({ name, params }); return true; },
    },
    attack(target) { writes.push({ name: 'attack', target }); return true; },
  };
  bot.entities[7] = bot.entity;
  return { bot, writes };
}

test('tracked entity validation rejects stale/self/out-of-range targets', () => {
  const { bot } = makeBot();
  assert.equal(isTrackedEntity(bot, bot.entities[9]), true);
  assert.equal(isTrackedEntity(bot, { id: 9, name: 'stale' }), false);
  assert.throws(() => assertAttackable(bot, null), TypeError);
  assert.throws(() => assertAttackable(bot, { id: '9' }), TypeError);
  assert.throws(() => assertAttackable(bot, { id: 9, name: 'stale' }), /not a live tracked/);
  bot.isAlive = false;
  assert.throws(() => assertAttackable(bot, bot.entities[9]), /cannot attack while dead/);
  bot.isAlive = true;
  assert.throws(() => assertAttackable(bot, bot.entity), /cannot attack self/);
  assert.throws(() => assertAttackable(bot, { id: 7, name: 'self-copy', position: bot.entity.position }), /not a live tracked/);
  assert.throws(() => assertAttackable(bot, bot.entities[10]), /out of reach/);
  assert.equal(assertAttackable(bot, bot.entities[9]), bot.entities[9]);
});

test('installAttackGuard blocks invalid targets before use_entity and uninstalls cleanly', () => {
  const { bot } = makeBot();
  const original = bot.attack;
  const dispose = installAttackGuard(bot);
  assert.throws(() => bot.attack({ id: 9, name: 'stale' }), /not a live tracked/);
  bot.attack(bot.entities[9]);
  assert.equal(bot.attack === original, false);
  dispose();
  assert.equal(bot.attack, original, 'uninstall restores the original attack method');
});

test('P0-8: cloned snapshot entities resolve to live tracked entity and bypass 6.5m clamp for ender_dragon and end_crystal', () => {
  const { bot, writes } = makeBot();
  const dragon = { id: 20, name: 'ender_dragon', type: 'mob', position: { x: 12, y: 70, z: 0 }, metadata: Object.assign([], { 9: 200, 16: 3 }) };
  const crystal = { id: 21, name: 'end_crystal', type: 'object', position: { x: 0, y: 72, z: 0 } };
  const droppedItem = { id: 22, name: 'item', type: 'object', position: { x: 1, y: 64, z: 0 } };
  const xpOrb = { id: 23, name: 'experience_orb', type: 'orb', position: { x: 1, y: 64, z: 0 } };
  const arrow = { id: 24, name: 'arrow', type: 'projectile', position: { x: 1, y: 64, z: 0 } };
  const nanMob = { id: 25, name: 'zombie', type: 'mob', position: { x: Number.NaN, y: 64, z: 0 } };
  bot.entities[20] = dragon;
  bot.entities[21] = crystal;
  bot.entities[22] = droppedItem;
  bot.entities[23] = xpOrb;
  bot.entities[24] = arrow;
  bot.entities[25] = nanMob;

  const dispose = installAttackGuard(bot);
  try {
    // Snapshot clones from makeAgentFacingBot resolve to live entity references.
    const zombieSnapshot = { ...bot.entities[9], position: { ...bot.entities[9].position } };
    assert.equal(resolveTrackedEntity(bot, zombieSnapshot), bot.entities[9]);
    assert.equal(isTrackedEntity(bot, zombieSnapshot), true);
    bot.attack(zombieSnapshot);
    assert.equal(writes.at(-1).target, bot.entities[9], 'original attack must receive the LIVE entity');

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
