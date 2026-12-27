import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { Worker } from 'node:worker_threads';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const VIEWER_CHILD_PATH = path.resolve(__dirname, '../src/viewer-child.cjs');
const WORKER_PATH = path.resolve(__dirname, '../src/worker.js');

function startViewerWorker() {
  return new Promise((resolve, reject) => {
    const worker = new Worker(VIEWER_CHILD_PATH, {
      workerData: { port: 0, bind: '127.0.0.1', viewDistance: 2, firstPerson: true, version: '1.20.4' },
    });
    const timer = setTimeout(() => {
      worker.terminate().catch(() => {});
      reject(new Error('viewer-child did not become ready in time'));
    }, 10000);
    worker.on('message', (msg) => {
      if (msg && msg.type === 'viewer_ready') {
        clearTimeout(timer);
        resolve({ worker, port: msg.port });
      } else if (msg && msg.type === 'viewer_fatal') {
        clearTimeout(timer);
        reject(new Error(`viewer_fatal: ${msg.error}`));
      }
    });
    worker.on('error', (err) => {
      clearTimeout(timer);
      reject(err);
    });
  });
}

function parseEioPackets(body) {
  return body.split('\x1e').filter(Boolean).map((pkt) => {
    if (pkt.startsWith('42')) {
      try {
        const parsed = JSON.parse(pkt.slice(2));
        if (Array.isArray(parsed) && typeof parsed[0] === 'string') {
          return { event: parsed[0], payload: parsed[1] };
        }
      } catch {}
    }
    return { raw: pkt };
  });
}

async function pollSocketIoEvents(port, maxPolls = 4) {
  const base = `http://127.0.0.1:${port}/socket.io/?EIO=4&transport=polling`;
  const openResp = await fetch(base);
  assert.equal(openResp.status, 200);
  const openBody = await openResp.text();
  assert.ok(openBody.startsWith('0'), `unexpected EIO open packet: ${openBody.slice(0, 80)}`);
  const sid = JSON.parse(openBody.slice(1)).sid;
  assert.ok(sid);

  const postResp = await fetch(`${base}&sid=${encodeURIComponent(sid)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'text/plain;charset=UTF-8' },
    body: '40',
  });
  assert.equal(postResp.status, 200);

  const events = [];
  for (let i = 0; i < maxPolls; i++) {
    const controller = new AbortController();
    const t = setTimeout(() => controller.abort(), 800);
    try {
      const resp = await fetch(`${base}&sid=${encodeURIComponent(sid)}`, { signal: controller.signal });
      if (resp.status !== 200) break;
      const text = await resp.text();
      for (const item of parseEioPackets(text)) {
        if (item.event) events.push(item);
      }
    } catch (err) {
      if (err?.name === 'AbortError') break;
      throw err;
    } finally {
      clearTimeout(t);
    }
    if (events.some((e) => e.event === 'blockUpdate') && events.some((e) => e.event === 'entity')) {
      // Allow a brief extra check on the next loop or exit early if settled
      if (i >= 1) break;
    }
  }
  return events;
}

const wait = (ms) => new Promise((r) => setTimeout(r, ms));

test('viewer-child replays blockUpdate overrides and cached entities on reconnect and clears on fresh chunk/reset', async () => {
  const { worker, port } = await startViewerWorker();
  try {
    // Seed chunk (0,0), a blockUpdate inside it, and an entity with yaw/pitch/username
    worker.postMessage({ type: 'chunk', x: 0, z: 0, json: '{"seed":"v1"}' });
    worker.postMessage({ type: 'blockUpdate', block: { pos: { x: 2, y: 65, z: 3 }, stateId: 99 } });
    worker.postMessage({
      type: 'entity',
      entity: { id: 42, name: 'player', pos: { x: 2.5, y: 64, z: 3.5 }, yaw: 1.25, pitch: -0.35, width: 0.6, height: 1.8, username: 'player2' },
    });
    await wait(80);

    const events1 = await pollSocketIoEvents(port);
    const loadIdx = events1.findIndex((e) => e.event === 'loadChunk' && e.payload.x === 0 && e.payload.z === 0);
    const buIdx = events1.findIndex((e) => e.event === 'blockUpdate' && e.payload.pos.x === 2 && e.payload.pos.y === 65 && e.payload.pos.z === 3 && e.payload.stateId === 99);
    assert.ok(loadIdx >= 0, 'expected loadChunk event on reconnect');
    assert.ok(buIdx > loadIdx, 'expected cached blockUpdate override immediately after loadChunk');

    const ent1 = events1.find((e) => e.event === 'entity' && e.payload.id === 42);
    assert.ok(ent1, 'expected cached entity on reconnect');
    assert.equal(ent1.payload.username, 'player2');
    assert.equal(ent1.payload.yaw, 1.25);
    assert.equal(ent1.payload.pitch, -0.35);

    // Fresh chunk snapshot clears stale overrides for that chunk; entity delete & resetEntities clear entities
    worker.postMessage({ type: 'chunk', x: 0, z: 0, json: '{"seed":"v2"}' });
    worker.postMessage({ type: 'entity', entity: { id: 42, delete: true } });
    worker.postMessage({ type: 'entity', entity: { id: 77, name: 'zombie', pos: { x: 4, y: 64, z: 4 }, yaw: 0.5, pitch: 0.1 } });
    await wait(80);

    const events2 = await pollSocketIoEvents(port);
    const chunk2 = events2.find((e) => e.event === 'loadChunk' && e.payload.x === 0 && e.payload.z === 0);
    assert.equal(chunk2?.payload?.chunk, '{"seed":"v2"}');
    assert.equal(events2.some((e) => e.event === 'blockUpdate'), false, 'fresh chunk must clear prior blockOverrides');
    assert.equal(events2.some((e) => e.event === 'entity' && e.payload.id === 42), false, 'deleted entity must not replay');
    assert.equal(events2.some((e) => e.event === 'entity' && e.payload.id === 77), true, 'active entity should replay');

    worker.postMessage({ type: 'resetEntities' });
    await wait(50);
    const events3 = await pollSocketIoEvents(port);
    assert.equal(events3.some((e) => e.event === 'entity'), false, 'resetEntities must clear cached entities');
  } finally {
    worker.postMessage({ type: 'shutdown' });
    await worker.terminate().catch(() => {});
  }
});

test('worker.js forwards entity yaw/pitch, replays entities on snapshot, and resets entities on attach', () => {
  const src = fs.readFileSync(WORKER_PATH, 'utf8');
  assert.match(src, /yaw:\s*Number\.isFinite\(entity\.yaw\)\s*\?\s*entity\.yaw\s*:\s*0/);
  assert.match(src, /pitch:\s*Number\.isFinite\(entity\.pitch\)\s*\?\s*entity\.pitch\s*:\s*0/);
  assert.match(src, /function viewerAllEntities\(\)/);
  assert.match(src, /viewerPosition\(true\);\s*viewerAllEntities\(\);/);
  assert.match(src, /viewerSend\(\{\s*type:\s*'resetEntities'\s*\}\);/);
});

test('viewer-child replays droppedItem across spawn/update/move and enriched hud telemetry', async () => {
  const { worker, port } = await startViewerWorker();
  try {
    worker.postMessage({
      type: 'entity',
      entity: { id: 91, name: 'item', pos: { x: 1, y: 64, z: 1 }, yaw: 0, pitch: 0, width: 0.25, height: 0.25 },
    });
    worker.postMessage({
      type: 'entity',
      entity: { id: 91, name: 'item', pos: { x: 1, y: 64, z: 1 }, droppedItem: 'diamond' },
    });
    worker.postMessage({
      type: 'entity',
      entity: { id: 91, name: 'item', pos: { x: 1.5, y: 64, z: 1.2 }, yaw: 0.2 },
    });
    worker.postMessage({
      type: 'hud',
      hud: { health: 18, food: 20, dimension: 'overworld', timeOfDay: 14500, isRaining: true, isSneaking: true, viewDistance: 4, inventory: [] },
    });
    await wait(80);

    const events = await pollSocketIoEvents(port);
    const ent = events.find((e) => e.event === 'entity' && e.payload.id === 91);
    assert.ok(ent, 'expected dropped item entity replay');
    assert.equal(ent.payload.droppedItem, 'diamond');
    assert.equal(ent.payload.pos.x, 1.5);

    const hud = events.find((e) => e.event === 'hud');
    assert.ok(hud, 'expected hud event replay');
    assert.equal(hud.payload.timeOfDay, 14500);
    assert.equal(hud.payload.isRaining, true);
    assert.equal(hud.payload.isSneaking, true);
    assert.equal(hud.payload.viewDistance, 4);
  } finally {
    worker.postMessage({ type: 'shutdown' });
    await worker.terminate().catch(() => {});
  }
});

test('VIEWER_VIEW_DISTANCE defaults to 4 and worker.js exposes droppedItem and sky telemetry', () => {
  const workerSrc = fs.readFileSync(WORKER_PATH, 'utf8');
  const serverSrc = fs.readFileSync(path.resolve(__dirname, '../src/server.js'), 'utf8');
  const hostSrc = fs.readFileSync(path.resolve(__dirname, '../src/worker-host.js'), 'utf8');
  const childSrc = fs.readFileSync(VIEWER_CHILD_PATH, 'utf8');

  assert.match(workerSrc, /VIEWER_VIEW_DISTANCE\s*\?\?\s*'4'/);
  assert.match(workerSrc, /const rawX = entry\.chunkX;/);
  assert.match(workerSrc, /const x = Number\(rawX\);/);
  assert.match(workerSrc, /timeOfDay:/);
  assert.match(workerSrc, /isRaining:/);
  assert.match(workerSrc, /isSneaking:/);
  assert.match(workerSrc, /resolveDroppedItemName/);
  assert.match(workerSrc, /addViewerListener\('entityUpdate'/);
  assert.match(workerSrc, /maxOldGenerationSizeMb:\s*512/);
  assert.match(serverSrc, /VIEWER_VIEW_DISTANCE\s*\?\?\s*'4'/);
  assert.match(hostSrc, /VIEWER_VIEW_DISTANCE=4/);
  assert.match(childSrc, /Number\(config\.viewDistance\)\s*\|\|\s*4/);
});
