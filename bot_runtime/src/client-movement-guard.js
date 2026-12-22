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
 *    forwards `entity.id` without checking Vanilla/Paper kick conditions
 *    (self-attack, items, experience orbs, arrows/tridents, non-finite
 *    positions, or missing/invalid entity id). Under `ATTACK_GUARD_MODE=anti_kick`
 *    (default), validate ONLY those Vanilla kick conditions and resolve live
 *    tracked entities before passing the real entity to `original.call(this, live)`.
 *    Out-of-range targets pass through (Vanilla 1.20.4 silently ignores them
 *    without kicking) and vanished/just-despawned entities or dead-bot calls
 *    return `undefined` silently as a no-op so standard combat loops do not
 *    crash on knockback, Enderman teleport, or mob death.
 *    Under `ATTACK_GUARD_MODE=off`, the guard is disabled completely.
 *
 * Both helpers are duck-typed (no Mineflayer import) and never throw from
 * bookkeeping. They are installed by worker.js on every new client generation.
 */

const MOVEMENT_PACKETS = new Set(['position', 'position_look', 'flying']);
export const ATTACK_GUARD_MODES = Object.freeze(['anti_kick', 'off']);
// Vanilla/Paper 1.20.4 disconnects with `invalid_entity_attacked` if a client
// sends `use_entity` (attack) for items, experience orbs, arrows, tridents, or self.
const UNATTACKABLE_ENTITY_NAMES = new Set([
  'item',
  'xp_orb',
  'experience_orb',
  'arrow',
  'spectral_arrow',
  'trident',
]);
const UNATTACKABLE_ENTITY_TYPES = new Set(['orb']);

export function normalizeAttackGuardMode(value, fallback = 'anti_kick') {
  if (value === undefined || value === null || value === '') return fallback;
  const normalized = String(value).trim().toLowerCase();
  if (!ATTACK_GUARD_MODES.includes(normalized)) {
    throw new Error(`Invalid ATTACK_GUARD_MODE: ${value} (expected anti_kick or off)`);
  }
  return normalized;
}

function finitePoint(point) {
  return Boolean(point) && typeof point === 'object'
    && Number.isFinite(point.x) && Number.isFinite(point.y) && Number.isFinite(point.z);
}

function isUnattackableEntity(entity) {
  if (!entity || typeof entity !== 'object') return false;
  const entityName = typeof entity.name === 'string' ? entity.name.toLowerCase() : '';
  const entityType = typeof entity.type === 'string' ? entity.type.toLowerCase() : '';
  return UNATTACKABLE_ENTITY_NAMES.has(entityName) || UNATTACKABLE_ENTITY_TYPES.has(entityType);
}

/**
 * Resolve an entity (either a live Mineflayer Entity, a live read-only proxy, or
 * a snapshot from `bot.entities`/`bot.players`/`bot.nearestEntity`) to the live
 * tracked entity in `bot.entities`. Rejects stale/recycled IDs whose identity
 * fields (`uuid`, `name`, `type`) no longer match the live entity.
 */
/**
 * Resolve Ender Dragon multipart sub-entity IDs (`dragon.id + 1 .. dragon.id + 8`)
 * when Mineflayer only tracks the parent `ender_dragon` entity in `bot.entities`.
 */
function resolveDragonPartEntity(bot, entity) {
  if (!bot || !entity || typeof entity !== 'object' || !Number.isInteger(entity.id)) return null;
  if (entity.name !== undefined && entity.name !== 'ender_dragon') return null;
  const self = bot.entity;
  if (self && entity.id === self.id) return null;
  const entities = bot.entities;
  if (!entities || typeof entities !== 'object') return null;
  for (const candidate of Object.values(entities)) {
    if (!candidate || typeof candidate !== 'object') continue;
    if (typeof candidate.name !== 'string' || candidate.name.toLowerCase() !== 'ender_dragon') continue;
    if (!Number.isInteger(candidate.id)) continue;
    if (entity.id >= candidate.id + 1 && entity.id <= candidate.id + 8) {
      if (!finitePoint(candidate.position)) return null;
      return {
        id: entity.id,
        name: 'ender_dragon',
        type: candidate.type ?? 'mob',
        position: candidate.position,
      };
    }
  }
  return null;
}

export function resolveTrackedEntity(bot, entity) {
  if (!bot || !entity || typeof entity !== 'object' || !Number.isInteger(entity.id)) return null;
  const tracked = bot.entities?.[entity.id];
  if (!tracked || typeof tracked !== 'object') return resolveDragonPartEntity(bot, entity);
  if (tracked === entity) return tracked;
  if (entity.uuid !== tracked.uuid) return null;
  if (entity.name !== tracked.name) return null;
  if (entity.type !== tracked.type) return null;
  return tracked;
}

export function isTrackedEntity(bot, entity) {
  return resolveTrackedEntity(bot, entity) !== null;
}

/**
 * Validate `bot.attack(target)` against Vanilla 1.20.4 `invalid_entity_attacked`
 * kick conditions only.
 *
 * - Throws ONLY for Vanilla kick / invalid-argument conditions:
 *   null/non-object target, missing/non-integer id, self-attack, non-attackable
 *   entity (`item`, `xp_orb`, `experience_orb`, `arrow`, `spectral_arrow`,
 *   `trident`, `type === 'orb'`), or non-finite positions.
 * - Returns `null` (silent no-op, never throws) when the bot is dead or the
 *   target has vanished / is no longer a live tracked entity.
 * - Returns the live tracked entity (never throws for distance/range) so
 *   out-of-range targets behave identically to standard Mineflayer + Vanilla 1.20.4.
 */
export function assertAttackable(bot, target) {
  if (!target || typeof target !== 'object') throw new TypeError('attack requires an entity object');
  if (!Number.isInteger(target.id)) throw new TypeError('attack requires an entity with a numeric id');
  const self = bot?.entity;
  if (self && (target === self || target.id === self.id)) throw new Error('cannot attack self');
  if (isUnattackableEntity(target)) {
    throw new Error(`cannot attack non-attackable entity (${target.name ?? target.type})`);
  }
  if (target.position !== undefined && !finitePoint(target.position)) {
    throw new Error('attack target snapshot has non-finite position');
  }
  if (bot?.isAlive === false) return null;
  const live = resolveTrackedEntity(bot, target);
  if (!live) return null;
  if (self && (live === self || live.id === self.id)) throw new Error('cannot attack self');
  if (isUnattackableEntity(live)) {
    throw new Error(`cannot attack non-attackable entity (${live.name ?? live.type})`);
  }
  const selfPosition = self?.position;
  const targetPosition = live.position;
  if (!finitePoint(selfPosition) || !finitePoint(targetPosition)) {
    throw new Error('attack requires finite entity positions');
  }
  return live;
}

/**
 * Wrap `bot.attack` (and therefore the agent-facing proxy) with anti-kick target
 * validation when `mode === 'anti_kick'` (default). Always passes the resolved
 * live entity to the underlying Mineflayer `attack()` implementation.
 * When `mode === 'off'`, leaves `bot.attack` untouched and returns a no-op disposer.
 */
export function installAttackGuard(bot, options = {}) {
  const mode = normalizeAttackGuardMode(options?.mode, 'anti_kick');
  if (mode === 'off' || !bot || typeof bot.attack !== 'function') return () => {};
  const original = bot.attack;
  const guardedAttack = function guardedAttack(target, ...rest) {
    const live = assertAttackable(bot, target);
    if (!live) return undefined;
    return original.call(this, live, ...rest);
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
  let died = false;
  let inDimensionTransition = false;
  const onDeath = () => { died = true; inDimensionTransition = false; };
  const onSpawn = () => { died = false; inDimensionTransition = false; };
  const onHealth = () => {
    if (bot.health > 0 && bot.isAlive) {
      died = false;
      inDimensionTransition = false;
    }
  };
  const onClientRespawn = () => {
    if (!died) inDimensionTransition = true;
  };
  const hasBotEvents = typeof bot.on === 'function' && typeof bot.removeListener === 'function';
  const hasClientEvents = typeof client.on === 'function' && typeof client.removeListener === 'function';
  if (hasBotEvents) {
    bot.on('death', onDeath);
    bot.on('spawn', onSpawn);
    bot.on('health', onHealth);
  }
  if (hasClientEvents) {
    client.on('respawn', onClientRespawn);
  }
  const guardedWrite = function guardedWrite(name, params) {
    if (MOVEMENT_PACKETS.has(name) && bot.isAlive === false && !inDimensionTransition) {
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
      if (hasBotEvents) {
        try { bot.removeListener('death', onDeath); } catch { /* ignore */ }
        try { bot.removeListener('spawn', onSpawn); } catch { /* ignore */ }
        try { bot.removeListener('health', onHealth); } catch { /* ignore */ }
      }
      if (hasClientEvents) {
        try { client.removeListener('respawn', onClientRespawn); } catch { /* ignore */ }
      }
    },
    stats: () => ({ ...stats, byPacket: { ...stats.byPacket } }),
  };
}
