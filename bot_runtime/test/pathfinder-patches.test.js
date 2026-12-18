import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const BOT_RUNTIME_ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const PATCH_SCRIPT = join(BOT_RUNTIME_ROOT, 'scripts', 'patch-pathfinder.mjs');

const SAMPLE_MOVEMENTS = `class Movements {
  getMoveDiagonal (node, dir, neighbors) {
    const blockC = this.getBlock(node, dir.x, 0, dir.z) // Landing block or standing on block when jumping up by 1
    const y = blockC.physical ? 1 : 0
    const blockB1 = this.getBlock(node, 0, y + 1, dir.z)
    const blockC1 = this.getBlock(node, 0, y, dir.z)
    const blockD1 = this.getBlock(node, 0, y - 1, dir.z)
    cost1 += this.safeOrBreak(blockB1, toBreak1)
    const blockB2 = this.getBlock(node, dir.x, y + 1, 0)
    const blockC2 = this.getBlock(node, dir.x, y, 0)
    const blockD2 = this.getBlock(node, dir.x, y - 1, 0)
    cost2 += this.safeOrBreak(blockB2, toBreak2)
    if (cost1 < cost2) {
      cost += cost1
      toBreak.push(...toBreak1)
    }
  }
}
`;

const SAMPLE_PHYSICS = `const { PlayerState } = require('prismarine-physics')

class Physics {
  simulateUntil (goal, controller = () => {}, ticks = 1, state = null) {
    if (!state) {
      const simulationControl = {
        forward: this.bot.controlState.forward,
        back: this.bot.controlState.back,
        left: this.bot.controlState.left,
        right: this.bot.controlState.right,
        jump: this.bot.controlState.jump,
        sprint: this.bot.controlState.sprint,
        sneak: this.bot.controlState.sneak
      }
      state = new PlayerState(this.bot, simulationControl)
    }
    return state
  }

  canStraightLine (path, sprint = false) {
    const reached = this.getReached(path)
    const state = this.simulateUntil(reached, this.getController(path[0], false, sprint), 200)
    if (reached(state)) return true
    return false
  }
}
`;

function createSyntheticPathfinderRoot(t) {
  const dir = mkdtempSync(join(tmpdir(), 'mc-pf-patch-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const libDir = join(dir, 'node_modules', 'mineflayer-pathfinder', 'lib');
  mkdirSync(libDir, { recursive: true });
  writeFileSync(join(dir, 'node_modules', 'mineflayer-pathfinder', 'package.json'), JSON.stringify({ name: 'mineflayer-pathfinder', version: '2.4.5' }));
  writeFileSync(join(libDir, 'movements.js'), SAMPLE_MOVEMENTS);
  writeFileSync(join(libDir, 'physics.js'), SAMPLE_PHYSICS);
  return { dir, movementsPath: join(libDir, 'movements.js'), physicsPath: join(libDir, 'physics.js') };
}

test('package.json postinstall leaves mineflayer-pathfinder unmodified by default (Paper §7)', () => {
  const pkg = JSON.parse(readFileSync(join(BOT_RUNTIME_ROOT, 'package.json'), 'utf8'));
  assert.equal(pkg.scripts.postinstall, 'node scripts/canvas-shim.mjs');
  assert.match(pkg.scripts['patch:pathfinder'], /--apply/);
});

test('patch-pathfinder.mjs is OFF by default and only patches on --apply or PATCH_PATHFINDER=1', t => {
  const { dir, movementsPath, physicsPath } = createSyntheticPathfinderRoot(t);
  const envClean = { ...process.env };
  delete envClean.PATCH_PATHFINDER;

  // Default run: exits 0 and leaves files completely untouched.
  const defRun = spawnSync(process.execPath, [PATCH_SCRIPT, '--root', dir], { env: envClean, encoding: 'utf8' });
  assert.equal(defRun.status, 0, defRun.stderr);
  assert.match(defRun.stdout, /skipped/i);
  assert.equal(readFileSync(movementsPath, 'utf8'), SAMPLE_MOVEMENTS);
  assert.equal(readFileSync(physicsPath, 'utf8'), SAMPLE_PHYSICS);

  // PATCH_PATHFINDER=0 also skips.
  const zeroRun = spawnSync(process.execPath, [PATCH_SCRIPT, '--root', dir], {
    env: { ...envClean, PATCH_PATHFINDER: '0' },
    encoding: 'utf8',
  });
  assert.equal(zeroRun.status, 0, zeroRun.stderr);
  assert.equal(readFileSync(movementsPath, 'utf8'), SAMPLE_MOVEMENTS);

  // --check reports unpatched state with exit code 1 without modifying files.
  const checkBefore = spawnSync(process.execPath, [PATCH_SCRIPT, '--check', '--root', dir], { env: envClean, encoding: 'utf8' });
  assert.equal(checkBefore.status, 1);
  assert.equal(readFileSync(movementsPath, 'utf8'), SAMPLE_MOVEMENTS);

  // --apply explicitly applies all patches and is idempotent.
  const applyRun = spawnSync(process.execPath, [PATCH_SCRIPT, '--apply', '--root', dir], { env: envClean, encoding: 'utf8' });
  assert.equal(applyRun.status, 0, applyRun.stderr);
  assert.match(readFileSync(movementsPath, 'utf8'), /if \(y === 1\) return/);
  assert.match(readFileSync(physicsPath, 'utf8'), /collides\s*\(pos\)/);

  const checkAfter = spawnSync(process.execPath, [PATCH_SCRIPT, '--check', '--root', dir], { env: envClean, encoding: 'utf8' });
  assert.equal(checkAfter.status, 0, checkAfter.stderr);

  // PATCH_PATHFINDER=1 also works on a fresh unpatched copy.
  const second = createSyntheticPathfinderRoot(t);
  const envRun = spawnSync(process.execPath, [PATCH_SCRIPT, '--root', second.dir], {
    env: { ...envClean, PATCH_PATHFINDER: '1' },
    encoding: 'utf8',
  });
  assert.equal(envRun.status, 0, envRun.stderr);
  assert.match(readFileSync(second.physicsPath, 'utf8'), /simulateStraight\s*\(/);
});

const installedPfPkg = join(BOT_RUNTIME_ROOT, 'node_modules', 'mineflayer-pathfinder', 'package.json');
const hasInstalledDeps = existsSync(installedPfPkg);

test('optional opt-in pathfinder patches pass physics/movements checks on a temp copy when node_modules is installed', { skip: !hasInstalledDeps }, t => {
  const pfDir = dirname(installedPfPkg);
  const tmpRoot = mkdtempSync(join(tmpdir(), 'mc-pf-live-'));
  t.after(() => rmSync(tmpRoot, { recursive: true, force: true }));
  // Expose sibling node_modules (prismarine-physics, vec3, etc.) via parent
  // directory lookup so requiring the temp copy works without NODE_PATH.
  symlinkSync(join(BOT_RUNTIME_ROOT, 'node_modules'), join(tmpRoot, 'node_modules'), 'dir');
  const tmpWorkRoot = join(tmpRoot, 'work');
  const tmpPf = join(tmpWorkRoot, 'node_modules', 'mineflayer-pathfinder');
  mkdirSync(dirname(tmpPf), { recursive: true });
  cpSync(pfDir, tmpPf, { recursive: true });
  const applied = spawnSync(process.execPath, [PATCH_SCRIPT, '--apply', '--root', tmpWorkRoot], { encoding: 'utf8' });
  assert.equal(applied.status, 0, applied.stderr);

  const Physics = require(`${tmpPf}/lib/physics.js`);
  const Movements = require(`${tmpPf}/lib/movements.js`);
  const mcData = require('minecraft-data')('1.20.4');
  const Block = require('prismarine-block')(mcData);
  const { Vec3 } = require('vec3');

  const FULL = [[0, 0, 0, 1, 1, 1]];
  const V = (x, y, z) => new Vec3(x, y, z);

  function fakeBot(pos, grid) {
    return {
      entity: { position: V(pos.x, pos.y, pos.z), width: 0.6, height: 1.8 },
      controlState: { forward: false, back: false, left: false, right: false, jump: false, sprint: false, sneak: false },
      blockAt: p => grid.get(`${Math.floor(p.x)},${Math.floor(p.y)},${Math.floor(p.z)}`) ?? null,
      physics: {
        simulatePlayer(state) {
          const dx = state._tx - state.pos.x;
          const dz = state._tz - state.pos.z;
          if (Math.abs(dx) > 1e-6) state.pos.x += Math.sign(dx) * Math.min(0.25, Math.abs(dx));
          if (Math.abs(dz) > 1e-6) state.pos.z += Math.sign(dz) * Math.min(0.25, Math.abs(dz));
          state.onGround = true;
          state.isInWater = false;
          state.isInLava = false;
        },
      },
    };
  }

  function makePhysics(bot) {
    const phys = new Physics(bot);
    phys.newPlayerState = () => ({
      pos: bot.entity.position.clone(),
      control: {},
      onGround: true,
      isInWater: false,
      isInLava: false,
    });
    const realGetController = phys.getController.bind(phys);
    phys.getController = (target, jump, sprint, jumpAfter = 0) => {
      const ctrl = realGetController(target, jump, sprint, jumpAfter);
      return (state, tick) => { ctrl(state, tick); state._tx = target.x; state._tz = target.z; };
    };
    return phys;
  }

  const grid = new Map();
  const put = (x, y, z, shapes, name = 'grass_block') => grid.set(`${x},${y},${z}`, { name, shapes, boundingBox: 'block' });
  for (let x = -6; x <= 3; x++) for (let z = 2; z <= 8; z++) put(x, 65, z, FULL);
  put(-2, 66, 5, FULL);
  put(2, 65, 5, [[0, 0, 0, 1, 0.5, 1]], 'stone_slab');
  put(-1, 66, 5, FULL);
  put(1, 66, 5, FULL);

  const bot = fakeBot({ x: -2.3, y: 66, z: 5.5 }, grid);
  const phys = makePhysics(bot);
  assert.equal(phys.collides(V(-2.06, 66, 5.5)), true);
  assert.equal(phys.collides(V(-2.30, 66, 5.5)), false);
  assert.equal(phys.canStraightLine([V(-1.5, 66, 4.5)], true), false);

  const mGrid = new Map();
  const key = (x, y, z) => `${x},${y},${z}`;
  const setBlock = (x, y, z, name) => {
    const b = Block.fromStateId(mcData.blocksByName[name].defaultState, 0);
    b.position = new Vec3(x, y, z);
    mGrid.set(key(x, y, z), b);
  };
  for (let x = -7; x <= 3; x++) for (let y = 64; y <= 68; y++) for (let z = 1; z <= 9; z++) setBlock(x, y, z, 'air');
  for (let x = -7; x <= 3; x++) for (let z = 1; z <= 9; z++) setBlock(x, 65, z, 'grass_block');
  const mv = new Movements({
    registry: mcData,
    username: 'test',
    entity: { position: V(-2.5, 66, 5.5), username: 'test', effects: [] },
    entities: {},
    pathfinder: { bestHarvestTool: () => null },
    blockAt: p => mGrid.get(key(Math.floor(p.x), Math.floor(p.y), Math.floor(p.z))) ?? null,
  });
  const node = { x: -3, y: 66, z: 5, remainingBlocks: 0 };
  setBlock(-2, 66, 5, 'grass_block');
  const blocked = [];
  mv.getMoveDiagonal(node, { x: 1, z: -1 }, blocked);
  assert.equal(blocked.length, 0);
  setBlock(-2, 66, 5, 'air');
  const open = [];
  mv.getMoveDiagonal(node, { x: 1, z: -1 }, open);
  assert.equal(open.length, 1);
});
