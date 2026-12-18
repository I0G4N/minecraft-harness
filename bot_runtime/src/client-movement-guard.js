/**
 * Client movement-packet guards (worker-internal, diagnostic + safety).
 *
 * Two independent pre-existing Mineflayer behaviours showed up in the 60-minute
 * validation:
 *
 * 1. `moved too quickly!` warning bursts around death/respawn. Paper rejects a
 *    client movement packet, sends a `position` correction; Mineflayer's
 *    physics plugin applies it and *immediately echoes* a client position
 *    packet, which can produce a network-speed correction loop (hundreds of
 *    warnings in one second). A dead player has no legitimate movement to send:
 *    minflayer's own `updatePosition()` stops after ~20 dead ticks, but the
 *    immediate echo in the `position` handler is not gated by death. Suppress
 *    outgoing position packets while `bot.isAlive === false`; keep
 *    `teleport_confirm` and all non-movement packets untouched. Physics resumes
 *    normally on respawn because the server sends a fresh position packet.
 *
 * 2. `multiplayer.disconnect.invalid_entity_attacked`: `bot.attack(entity)`
 *    forwards `entity.id` without checking that the target is still a tracked,
 *    non-self, in-range entity. After respawn/soft reset, a stale or self
 *    entity object can be submitted and Paper kicks the bot. Validate targets
 *    before sending `use_entity`.
 *
 * Both helpers are duck-typed (no Mineflayer import) and never throw from
 * bookkeeping. They are installed by worker.js on every new client generation.
 */

const MOVEMENT_PACKETS = new Set(['position', 'position_look', 'flying']);
const ATTACK_RANGE = 6.5;
// Vanilla/Paper 1.20.4 disconnects with `invalid_entity_attacked` if a client
// sends `use_entity` (attack) for items, experience orbs, arrows, or self.
const UNATTACKABLE_ENTITY_NAMES = new Set([
  'item',
  'xp_orb',
  'experience_orb',
  'arrow',
  'spectral_arrow',
  'trident',
]);
const UNATTACKABLE_ENTITY_TYPES = new Set(['orb']);
// Large/multipart entities whose center can be > 6.5m from player feet while
// still in legitimate melee range (e.g. 16x8x16 Ender Dragon head/wings and
// End Crystals hit from below per arXiv:2610.22319v1 Fig. 11). Vanilla/Paper
// silently ignores out-of-range attacks without kicking.
const RANGE_EXEMPT_ENTITY_NAMES = new Set([
  'ender_dragon',
  'end_crystal',
  'ender_crystal',
]);

function finitePoint(point) {
  return Boolean(point) && typeof point === 'object'
    && Number.isFinite(point.x) && Number.isFinite(point.y) && Number.isFinite(point.z);
}

/**
 * Resolve an entity (either a live Mineflayer Entity or a cloned agent-facing
 * snapshot from `bot.entities`/`bot.players`/`bot.nearestEntity`) to the live
 * tracked entity in `bot.entities`. Rejects stale/recycled IDs whose identity
 * fields (`uuid`, `name`, `type`) no longer match the live entity.
 */
export function resolveTrackedEntity(bot, entity) {
  if (!bot || !entity || typeof entity !== 'object' || !Number.isInteger(entity.id)) return null;
  const tracked = bot.entities?.[entity.id];
  if (!tracked || typeof tracked !== 'object') return null;
  if (tracked === entity) return tracked;
  if (entity.uuid !== tracked.uuid) return null;
  if (entity.name !== tracked.name) return null;
  if (entity.type !== tracked.type) return null;
  return tracked;
}

export function isTrackedEntity(bot, entity) {
  return resolveTrackedEntity(bot, entity) !== null;
}

export function assertAttackable(bot, target) {
  if (!target || typeof target !== 'object') throw new TypeError('attack requires an entity object');
  if (!Number.isInteger(target.id)) throw new TypeError('attack requires an entity with a numeric id');
  const live = resolveTrackedEntity(bot, target);
  if (!live) throw new Error('attack target is not a live tracked entity');
  if (bot.isAlive === false) throw new Error('cannot attack while dead');
  const self = bot.entity;
  if (self && (live === self || live.id === self.id)) throw new Error('cannot attack self');
  const entityName = typeof live.name === 'string' ? live.name.toLowerCase() : '';
  const entityType = typeof live.type === 'string' ? live.type.toLowerCase() : '';
  if (UNATTACKABLE_ENTITY_NAMES.has(entityName) || UNATTACKABLE_ENTITY_TYPES.has(entityType)) {
    throw new Error(`cannot attack non-attackable entity (${live.name ?? live.type})`);
  }
  const selfPosition = self?.position;
  const targetPosition = live.position;
  if (!finitePoint(selfPosition) || !finitePoint(targetPosition)) {
    throw new Error('attack requires finite entity positions');
  }
  if (target.position !== undefined && !finitePoint(target.position)) {
    throw new Error('attack target snapshot has non-finite position');
  }
  if (!RANGE_EXEMPT_ENTITY_NAMES.has(entityName)) {
    const dx = targetPosition.x - selfPosition.x;
    const dy = targetPosition.y - selfPosition.y;
    const dz = targetPosition.z - selfPosition.z;
    const hitboxPad = (Number.isFinite(live.width) && live.width > 0 ? live.width / 2 : 0)
      + (Number.isFinite(live.height) && live.height > 0 ? live.height / 2 : 0);
    if (Math.sqrt(dx * dx + dy * dy + dz * dz) > ATTACK_RANGE + hitboxPad) {
      throw new Error('attack target is out of reach');
    }
  }
  return live;
}

/**
 * Wrap `bot.attack` (and therefore the agent-facing proxy) with target
 * validation. Always passes the resolved live entity to the underlying
 * Mineflayer `attack()` implementation. Returns a disposer.
 */
export function installAttackGuard(bot) {
  if (!bot || typeof bot.attack !== 'function') return () => {};
  const original = bot.attack;
  const guardedAttack = function guardedAttack(target) {
    const live = assertAttackable(bot, target);
    return original.call(this, live);
  };
  bot.attack = guardedAttack;
  return () => {
    if (bot.attack === guardedAttack) bot.attack = original;
  };
}

/**
 * Drop outgoing position packets while the bot is dead. Returns
 * `{uninstall, stats}`; `stats.suppressed` counts dropped packets and
 * `stats.byPacket` counts per packet name.
 */
export function installDeathMovementSuppression(bot, options = {}) {
  const onSuppressed = typeof options.onSuppressed === 'function' ? options.onSuppressed : null;
  const client = bot?._client;
  if (!client || typeof client.write !== 'function') {
    return { uninstall: () => {}, stats: () => ({ installed: false, suppressed: 0, byPacket: {} }) };
  }
  const original = client.write.bind(client);
  const stats = { installed: true, suppressed: 0, byPacket: {} };
  const guardedWrite = function guardedWrite(name, params) {
    if (MOVEMENT_PACKETS.has(name) && bot.isAlive === false) {
      stats.suppressed += 1;
      stats.byPacket[name] = (stats.byPacket[name] ?? 0) + 1;
      if (onSuppressed) {
        try { onSuppressed({ name, total: stats.suppressed, byPacket: stats.byPacket }); } catch { /* diagnostics */ }
      }
      return true;
    }
    return original(name, params);
  };
  client.write = guardedWrite;
  return {
    uninstall() {
      if (client.write === guardedWrite) client.write = original;
    },
    stats: () => ({ ...stats, byPacket: { ...stats.byPacket } }),
  };
}
