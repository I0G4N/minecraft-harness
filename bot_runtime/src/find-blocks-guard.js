/**
 * Runtime guard for prismarine-chunk@1.41.0 + mineflayer `bot.findBlocks`.
 *
 * In MC 1.20.4, uniform (e.g. all-air) chunk sections use SingleValueContainer
 * with `section.palette === undefined`. Mineflayer's `isBlockInSection()` treats
 * `palette === undefined` as a global palette and scans all 4,096 blocks per
 * section, freezing Node's event loop and triggering Vanilla keep-alive kicks.
 *
 * Populating `section.palette = [section.data.value]` for SingleValueContainer
 * sections lets Mineflayer skip non-matching uniform sections in O(1) without
 * mutating `node_modules/`.
 */

export function normalizeColumnSingleValuePalettes(column) {
  const sections = column?.sections;
  if (!Array.isArray(sections)) return 0;
  let normalized = 0;
  for (let i = 0; i < sections.length; i += 1) {
    const section = sections[i];
    if (!section || section.palette !== undefined) continue;
    const data = section.data;
    if (
      data
      && Number.isInteger(data.value)
      && data.constructor?.name === 'SingleValueContainer'
    ) {
      section.palette = [data.value];
      normalized += 1;
    }
  }
  return normalized;
}

export function normalizeWorldSingleValuePalettes(world) {
  if (!world || typeof world !== 'object') return 0;
  let normalized = 0;
  // prismarine-world WorldSync exposes columns via getColumns() and async.columns,
  // whereas plain mocks / World expose world.columns directly.
  if (typeof world.getColumns === 'function') {
    const entries = world.getColumns();
    if (Array.isArray(entries)) {
      for (let i = 0; i < entries.length; i += 1) {
        const entry = entries[i];
        normalized += normalizeColumnSingleValuePalettes(entry?.column ?? entry);
      }
      return normalized;
    }
  }
  const columns = world.async?.columns ?? world.columns;
  if (!columns || typeof columns !== 'object') return 0;
  for (const column of Object.values(columns)) {
    normalized += normalizeColumnSingleValuePalettes(column);
  }
  return normalized;
}

export function installFindBlocksFix(bot) {
  if (!bot) return () => {};
  normalizeWorldSingleValuePalettes(bot.world);

  const onChunkLoad = (point) => {
    try {
      const column = bot.world?.getColumnAt?.(point);
      if (column) normalizeColumnSingleValuePalettes(column);
    } catch { /* best-effort normalization */ }
  };
  const hasEmitter = typeof bot.on === 'function' && typeof bot.removeListener === 'function';
  if (hasEmitter) {
    bot.on('chunkColumnLoad', onChunkLoad);
  }

  const originalFindBlocks = typeof bot.findBlocks === 'function' ? bot.findBlocks : null;
  let wrappedFindBlocks = null;
  if (originalFindBlocks) {
    wrappedFindBlocks = function guardedFindBlocks(options) {
      try { normalizeWorldSingleValuePalettes(bot.world); } catch { /* ignore */ }
      return originalFindBlocks.call(this, options);
    };
    bot.findBlocks = wrappedFindBlocks;
  }

  return () => {
    if (hasEmitter) {
      try { bot.removeListener('chunkColumnLoad', onChunkLoad); } catch { /* ignore */ }
    }
    if (wrappedFindBlocks && bot.findBlocks === wrappedFindBlocks) {
      bot.findBlocks = originalFindBlocks;
    }
  };
}
