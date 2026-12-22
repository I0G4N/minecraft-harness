import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { createRequire } from 'node:module';

import {
  normalizeColumnSingleValuePalettes,
  installFindBlocksFix,
} from '../src/find-blocks-guard.js';

const require = createRequire(import.meta.url);
const Chunk1204 = require('prismarine-chunk')('1.20.4');
const paletteContainer = require('prismarine-chunk/src/pc/common/PaletteContainer');
const { DirectPaletteContainer } = paletteContainer;

test('normalizeColumnSingleValuePalettes populates palette=[value] for SingleValueContainer only', () => {
  const column = new Chunk1204();
  const airSection = column.sections[0];
  assert.equal(airSection.palette, undefined);
  assert.equal(airSection.data.constructor.name, 'SingleValueContainer');
  assert.equal(airSection.data.value, 0);

  // Set one block at y=0 (section 4 for minY=-64) so it becomes IndirectPaletteContainer.
  column.setBlockStateId({ x: 1, y: 0, z: 1 }, 1);
  const mixedSection = column.sections[4];
  assert.equal(mixedSection.data.constructor.name, 'IndirectPaletteContainer');
  assert.deepEqual(mixedSection.palette, [0, 1]);

  // Simulate a global-palette DirectPaletteContainer section; must remain untouched.
  const directSection = {
    palette: undefined,
    data: Object.create(DirectPaletteContainer.prototype),
  };
  column.sections.push(directSection);

  const count = normalizeColumnSingleValuePalettes(column);
  assert.ok(count >= 1);
  assert.deepEqual(airSection.palette, [0]);
  assert.equal(directSection.palette, undefined);

  // Transitioning a normalized SingleValueContainer via section.set() must replace palette cleanly.
  column.setBlockStateId({ x: 0, y: -64, z: 0 }, 9);
  assert.equal(airSection.data.constructor.name, 'IndirectPaletteContainer');
  assert.deepEqual(airSection.palette, [0, 9]);
});

test('installFindBlocksFix skips uniform air sections on chunkColumnLoad and findBlocks and disposes cleanly', () => {
  const column = new Chunk1204();
  const bot = new EventEmitter();
  bot.world = {
    columns: { '0,0': column },
    getColumnAt: () => column,
  };
  let sawPaletteAtSearch = null;
  const originalFindBlocks = function (opts) {
    sawPaletteAtSearch = column.sections[0].palette;
    return [opts.point];
  };
  bot.findBlocks = originalFindBlocks;

  const dispose = installFindBlocksFix(bot);
  assert.deepEqual(column.sections[0].palette, [0]);

  const freshCol = new Chunk1204();
  assert.equal(freshCol.sections[0].palette, undefined);
  bot.world.columns['1,0'] = freshCol;
  bot.world.getColumnAt = () => freshCol;
  bot.emit('chunkColumnLoad', { x: 16, y: 0, z: 0 });
  assert.deepEqual(freshCol.sections[0].palette, [0]);

  // Even a column inserted without chunkColumnLoad gets normalized right before findBlocks runs.
  const sneakyCol = new Chunk1204();
  bot.world.columns['2,0'] = sneakyCol;
  const result = bot.findBlocks({ point: { x: 0, y: 64, z: 0 } });
  assert.deepEqual(result, [{ x: 0, y: 64, z: 0 }]);
  assert.deepEqual(sawPaletteAtSearch, [0]);
  assert.deepEqual(sneakyCol.sections[0].palette, [0]);

  dispose();
  assert.equal(bot.findBlocks, originalFindBlocks);
  assert.equal(bot.listenerCount('chunkColumnLoad'), 0);
});
