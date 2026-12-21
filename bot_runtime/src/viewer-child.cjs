'use strict';
// Isolated prismarine-viewer worker thread. It never owns the Minecraft bot or
// the execution channel; a viewer exception is handled by the parent worker,
// which recreates this thread and keeps the experiment running.
const { parentPort, workerData } = require('node:worker_threads');
const express = require('express');
const http = require('http');
const { Vec3 } = require('vec3');
const { WorldView } = require('prismarine-viewer/viewer');
const { setupRoutes } = require('prismarine-viewer/lib/common');

const config = workerData || {};
const port = Number(config.port);
const bind = config.bind || '127.0.0.1';
const viewDistance = Math.max(1, Math.min(8, Number(config.viewDistance) || 2));
const firstPerson = config.firstPerson !== false;
const version = config.version || '1.20.4';

const MAX_CACHED_CHUNKS = 1024;
const MAX_OVERRIDES_PER_CHUNK = 4096;
const MAX_CACHED_ENTITIES = 512;

const chunks = new Map();
const blockOverrides = new Map();
const entities = new Map();
const sockets = new Set();
const views = new Map();
let latest = { pos: new Vec3(0, 64, 0), yaw: 0, pitch: 0 };
let latestHud = null;
let stopping = false;

function send(message) {
  try { parentPort.postMessage(message); } catch { /* parent is gone */ }
}
function keyFor(x, z) { return `${Math.floor(x / 16)},${Math.floor(z / 16)}`; }

// WorldView only needs getColumnAt(). Returning an object with toJson() keeps
// the viewer protocol identical while avoiding a second world implementation.
const world = {
  async getColumnAt(pos) {
    const json = chunks.get(keyFor(pos.x, pos.z));
    return json ? { toJson: () => json } : null;
  },
  raycast() { return null; }
};

const app = express();
app.use((request, response, next) => {
  response.setHeader('Cross-Origin-Opener-Policy', 'same-origin');
  response.setHeader('Cross-Origin-Embedder-Policy', 'require-corp');
  response.setHeader('Cross-Origin-Resource-Policy', 'same-site');
  next();
});
const fs = require('node:fs');
const path = require('node:path');
let customIndex = null;
try { customIndex = fs.readFileSync(path.join(__dirname, 'viewer-index.html'), 'utf8'); } catch {}
if (customIndex) app.get(['/', '/index.html'], (request, response) => response.type('html').send(customIndex));
app.get('/health', (request, response) => response.json({ ok: true, uptime_s: Math.round(process.uptime()) }));
setupRoutes(app, '');
const server = http.createServer(app);
const io = require('socket.io')(server, {
  path: '/socket.io',
  perMessageDeflate: { threshold: 512 },
});

function positionPacket() {
  const packet = { pos: { x: latest.pos.x, y: latest.pos.y, z: latest.pos.z }, yaw: latest.yaw, addMesh: true };
  if (firstPerson) packet.pitch = latest.pitch;
  return packet;
}

function recordBlockOverride(block) {
  if (!block || !block.pos || !Number.isInteger(block.stateId)) return;
  const x = Number(block.pos.x);
  const y = Number(block.pos.y);
  const z = Number(block.pos.z);
  if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(z)) return;
  const cKey = keyFor(x, z);
  let perChunk = blockOverrides.get(cKey);
  if (!perChunk) {
    perChunk = new Map();
    blockOverrides.set(cKey, perChunk);
    if (blockOverrides.size > MAX_CACHED_CHUNKS) {
      blockOverrides.delete(blockOverrides.keys().next().value);
    }
  }
  const bKey = `${Math.floor(x)},${Math.floor(y)},${Math.floor(z)}`;
  perChunk.set(bKey, { pos: { x: Math.floor(x), y: Math.floor(y), z: Math.floor(z) }, stateId: block.stateId });
  if (perChunk.size > MAX_OVERRIDES_PER_CHUNK) {
    perChunk.delete(perChunk.keys().next().value);
  }
}

function replayChunkOverrides(socket, blockX, blockZ) {
  const perChunk = blockOverrides.get(keyFor(blockX, blockZ));
  if (!perChunk || !perChunk.size) return;
  for (const override of perChunk.values()) {
    try { socket.emit('blockUpdate', override); } catch { /* broken socket */ }
  }
}

function applyEntityUpdate(entity) {
  if (!entity || entity.id === undefined) return;
  if (entity.delete) {
    entities.delete(entity.id);
    return;
  }
  const prev = entities.get(entity.id);
  entities.set(entity.id, prev ? { ...prev, ...entity } : { ...entity });
  if (entities.size > MAX_CACHED_ENTITIES) {
    entities.delete(entities.keys().next().value);
  }
}

io.on('connection', (socket) => {
  sockets.add(socket);
  socket.emit('version', version);
  const viewEmitter = {
    emit(event, payload) {
      socket.emit(event, payload);
      if (event === 'loadChunk' && payload) {
        replayChunkOverrides(socket, payload.x, payload.z);
      }
    },
    on(...args) { return socket.on(...args); },
    off(...args) { return typeof socket.off === 'function' ? socket.off(...args) : socket.removeListener(...args); },
    removeListener(...args) { return socket.removeListener(...args); },
  };
  const view = new WorldView(world, viewDistance, latest.pos, viewEmitter);
  views.set(socket, view);
  view.init(latest.pos).catch((error) => send({ type: 'viewer_warning', error: String(error?.message || error).slice(0, 500) }));
  socket.emit('position', positionPacket());
  if (latestHud) socket.emit('hud', latestHud);
  for (const entity of entities.values()) {
    try { socket.emit('entity', entity); } catch { /* broken socket */ }
  }
  socket.on('disconnect', () => { sockets.delete(socket); views.delete(socket); });
});

function broadcast(message) {
  for (const socket of sockets) {
    try { socket.emit(message.type, message.payload); } catch { /* one broken socket must not kill the viewer */ }
  }
}

function applyChunk(x, z, json) {
  const cKey = `${x},${z}`;
  chunks.set(cKey, json);
  if (chunks.size > MAX_CACHED_CHUNKS) {
    const oldest = chunks.keys().next().value;
    chunks.delete(oldest);
    blockOverrides.delete(oldest);
  }
  blockOverrides.delete(cKey);
  for (const view of views.values()) {
    try { view.loadChunk(new Vec3(x * 16, 0, z * 16)); } catch { /* the viewer retries on its own snapshot */ }
  }
}

function handleMessage(message) {
  if (!message || typeof message !== 'object' || stopping) return;
  if (message.type === 'chunks') {
    for (const item of message.chunks || []) applyChunk(item.x, item.z, item.json);
  } else if (message.type === 'chunk') {
    applyChunk(message.x, message.z, message.json);
  } else if (message.type === 'position') {
    latest = { pos: new Vec3(message.pos.x, message.pos.y, message.pos.z), yaw: Number(message.yaw) || 0, pitch: Number(message.pitch) || 0 };
    for (const view of views.values()) view.updatePosition(latest.pos).catch(() => {});
    broadcast({ type: 'position', payload: positionPacket() });
  } else if (message.type === 'entity') {
    applyEntityUpdate(message.entity);
    broadcast({ type: 'entity', payload: message.entity });
  } else if (message.type === 'resetEntities') {
    entities.clear();
  } else if (message.type === 'blockUpdate') {
    recordBlockOverride(message.block);
    broadcast({ type: 'blockUpdate', payload: message.block });
  } else if (message.type === 'hud') {
    latestHud = message.hud || null;
    if (latestHud) broadcast({ type: 'hud', payload: latestHud });
  } else if (message.type === 'shutdown') {
    close();
  }
}

function close() {
  if (stopping) return;
  stopping = true;
  try { for (const socket of sockets) socket.disconnect(); } catch {}
  try { io.close(); } catch {}
  try { server.close(); } catch {}
  try { parentPort.close(); } catch {}
}

parentPort.on('message', handleMessage);
parentPort.on('close', close);
server.on('error', (error) => send({ type: 'viewer_fatal', error: String(error?.message || error).slice(0, 500) }));
server.listen(port, bind, () => {
  const addr = server.address();
  const boundPort = (addr && typeof addr === 'object' && typeof addr.port === 'number') ? addr.port : port;
  send({ type: 'viewer_ready', port: boundPort, bind });
});
const heartbeat = setInterval(() => send({ type: 'viewer_heartbeat' }), 3000);
heartbeat.unref();

process.on('uncaughtException', (error) => {
  send({ type: 'viewer_fatal', error: String(error?.stack || error).slice(0, 1500) });
  close();
});
process.on('unhandledRejection', (error) => {
  send({ type: 'viewer_fatal', error: String(error?.stack || error).slice(0, 1500) });
  close();
});
