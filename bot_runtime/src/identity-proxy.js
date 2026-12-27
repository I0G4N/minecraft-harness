// Fixed Vanilla 1.20.4 offline identity gate. It forwards original framed packets,
// validates login before any upstream connection, and filters chat at the wire.
import net from 'node:net';
import { inflateSync } from 'node:zlib';
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';

const require = createRequire(import.meta.url);
let cachedData = null;
function getMcData() {
  if (!cachedData) cachedData = require('minecraft-data')('1.20.4');
  return cachedData;
}
const MAX_PACKET = 2 * 1024 ** 2;
export function varint(value) {
  const bytes = []; value >>>= 0;
  do { let byte = value & 127; value >>>= 7; if (value) byte |= 128; bytes.push(byte); } while (value);
  return Buffer.from(bytes);
}
export function readVarint(buffer, offset = 0) {
  let value = 0;
  for (let i = 0; i < 5; i++) {
    if (offset + i >= buffer.length) return null;
    const byte = buffer[offset + i];
    value |= (byte & 127) << (7 * i);
    if (!(byte & 128)) return { value: value >>> 0, end: offset + i + 1 };
  }
  throw new Error('Oversized VarInt');
}
function stringAt(buffer, offset) {
  const length = readVarint(buffer, offset);
  if (!length || length.value > 1024 || length.end + length.value > buffer.length) throw new Error('Malformed login string');
  return { value: buffer.subarray(length.end, length.end + length.value).toString('utf8'), end: length.end + length.value };
}
export class PacketFrames {
  constructor(consume) { this.consume = consume; this.buffer = Buffer.alloc(0); }
  push(chunk) {
    if (this.buffer.length + chunk.length > MAX_PACKET * 2 + 10) throw new Error('Packet buffer limit');
    this.buffer = Buffer.concat([this.buffer, chunk]);
    while (this.buffer.length) {
      const size = readVarint(this.buffer);
      if (!size) return;
      if (size.value < 1 || size.value > MAX_PACKET) throw new Error('Packet length limit');
      if (this.buffer.length < size.end + size.value) return;
      const raw = this.buffer.subarray(0, size.end + size.value);
      const payload = raw.subarray(size.end);
      this.buffer = this.buffer.subarray(raw.length);
      this.consume(payload, raw);
    }
  }
}
const mappings = (state, direction) => getMcData().protocol[state]?.[direction]?.types.packet[1][0].type[1].mappings;
function packetName(state, direction, id) {
  return mappings(state, direction)?.['0x' + id.toString(16).padStart(2, '0')];
}

const MOVEMENT_PACKET_NAMES = new Set(['position', 'position_look', 'look', 'vehicle_move']);
const CHAT_PACKET_NAMES = new Set(['chat_message', 'chat_command', 'chat_command_signed']);
const MAX_CHAT_UTF16 = 256;
// A 256 UTF-16 code unit string encodes to at most 768 UTF-8 bytes; cap raw
// byte lengths conservatively before decoding.
const MAX_CHAT_UTF8_BYTES = 1024;
export function inspectChat(body, offset, name) {
  if (!CHAT_PACKET_NAMES.has(name)) return null;
  const length = readVarint(body, offset);
  if (!length) return { reason: 'truncated', length: null };
  if (length.value > MAX_CHAT_UTF8_BYTES) return { reason: 'string-too-long', length: length.value };
  if (length.end + length.value > body.length) return { reason: 'truncated', length: length.value };
  const text = body.subarray(length.end, length.end + length.value).toString('utf8');
  if (text.length > MAX_CHAT_UTF16) return { reason: 'string-too-long', length: text.length };
  // Vanilla/Paper 1.20.4 SharedConstants.isAllowedChatCharacter rejects
  // control chars (< 0x20, including \0, \n, \r), DEL (0x7f), and '§' (0xa7).
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (code < 0x20 || code === 0x7f || code === 0xa7) {
      return { reason: 'illegal-character', length: text.length };
    }
  }
  return null;
}
export function allowChatRate(chatTimes, now = Date.now(), { limit = 4, windowMs = 1000 } = {}) {
  while (chatTimes.length && now - chatTimes[0] >= windowMs) chatTimes.shift();
  if (chatTimes.length >= limit) return false;
  chatTimes.push(now);
  return true;
}
export function inspectMovement(body, offset, name) {
  const need = name === 'position' ? 25
    : name === 'position_look' ? 33
      : name === 'look' ? 9
        : name === 'vehicle_move' ? 32
          : 0;
  if (!need) return { reason: 'not-movement', values: [] };
  if (body.length < offset + need) return { reason: 'truncated', values: [] };
  if (name === 'look') {
    const values = [body.readFloatBE(offset), body.readFloatBE(offset + 4)];
    if (!values.every(Number.isFinite)) return { reason: 'nonfinite', values };
    return null;
  }
  const x = body.readDoubleBE(offset), y = body.readDoubleBE(offset + 8), z = body.readDoubleBE(offset + 16);
  const values = (name === 'position_look' || name === 'vehicle_move')
    ? [x, y, z, body.readFloatBE(offset + 24), body.readFloatBE(offset + 28)]
    : [x, y, z];
  if (!values.every(Number.isFinite)) return { reason: 'nonfinite', values };
  if (Math.abs(x) > 30_000_000 || Math.abs(z) > 30_000_000 || y < -4096 || y > 4096) return { reason: 'out-of-range', values };
  return null;
}

function unpack(payload, compression) {
  if (!compression) return payload;
  const length = readVarint(payload);
  if (!length) throw new Error('Malformed compressed frame');
  if (length.value === 0) return payload.subarray(length.end);
  if (length.value > MAX_PACKET) throw new Error('Inflated packet limit');
  const body = inflateSync(payload.subarray(length.end), { maxOutputLength: MAX_PACKET });
  if (body.length !== length.value) throw new Error('Inflated length mismatch');
  return body;
}

export async function startIdentityProxy({ host = '127.0.0.1', port = 0, targetHost,
  targetPort = 25565, username, gameChat = true, connectTimeoutMs = 5000, idleTimeoutMs = 90000 } = {}) {
  getMcData();
  if (!/^[A-Za-z0-9_]{1,16}$/.test(username ?? '') || !targetHost || !Number.isInteger(targetPort) || targetPort < 1 || targetPort > 65535) throw new Error('Fixed target and username required');
  const connections = new Set(); let active = null;
  const stats = { accepted: 0, rejected: 0, filtered: 0, invalid_movement: 0, invalid_chat: 0, rate_limited: 0 };
  const server = net.createServer(client => {
    client.setNoDelay(true);
    // Even pre-login sockets are bounded; an idle connection cannot allocate
    // unbounded parsers or upstream sockets.
    if (connections.size >= 8) { client.destroy(); stats.rejected++; return; }
    connections.add(client);
    let upstream = null, state = 'handshaking', compression = false, pending = [], queuedBytes = 0;
    let closed = false; let connectTimer;
    const chatTimes = [];
    const close = () => {
      if (closed) return; closed = true;
      clearTimeout(connectTimer); client.destroy(); upstream?.destroy();
      connections.delete(client); if (active === client) active = null;
    };
    const reject = () => { stats.rejected++; close(); };
    const draining = new WeakSet();
    const write = (destination, raw, source) => {
      if (destination.write(raw)) return;
      // Only one drain listener per destination.  Multiple frames can be
      // processed from a single transport chunk; adding one listener per frame
      // leaked drain listeners on long runs.
      if (draining.has(destination)) return;
      draining.add(destination);
      source.pause();
      destination.once('drain', () => {
        draining.delete(destination);
        if (!closed) source.resume();
      });
    };
    const sendUpstream = raw => {
      if (!upstream || upstream.connecting) {
        queuedBytes += raw.length;
        if (queuedBytes > MAX_PACKET) throw new Error('Pre-connect queue limit');
        pending.push(Buffer.from(raw));
      } else write(upstream, raw, client);
    };
    const incoming = new PacketFrames((payload, raw) => {
      const body = unpack(payload, compression), id = readVarint(body);
      if (!id) throw new Error('Missing packet ID');
      const name = packetName(state, 'toServer', id.value);
      if (!name) throw new Error('Unknown client packet');
      if (state === 'handshaking') {
        if (name !== 'set_protocol') throw new Error('Login handshake required');
        const version = readVarint(body, id.end);
        if (!version || version.value !== 765) throw new Error('Only 1.20.4 supported');
        const address = stringAt(body, version.end);
        const next = readVarint(body, address.end + 2);
        if (!next || next.value !== 2 || next.end !== body.length) throw new Error('Only login permitted');
        state = 'login'; pending.push(Buffer.from(raw)); queuedBytes += raw.length; return;
      }
      if (!upstream) {
        if (name !== 'login_start') throw new Error('Login start required');
        const loginName = stringAt(body, id.end);
        if (loginName.value !== username || active) throw new Error('Player identity or active connection rejected');
        active = client; stats.accepted++;
        upstream = net.createConnection({ host: targetHost, port: targetPort });
        upstream.setNoDelay(true);
        upstream.setTimeout(idleTimeoutMs, close);
        upstream.on('error', close); upstream.on('close', close);
        connectTimer = setTimeout(reject, connectTimeoutMs);
        upstream.once('connect', () => {
          clearTimeout(connectTimer);
          for (const frame of pending) write(upstream, frame, client);
          pending = []; queuedBytes = 0;
        });
        const outgoing = new PacketFrames((encoded, frame) => {
          const decoded = unpack(encoded, compression), packet = readVarint(decoded);
          if (!packet) throw new Error('Missing upstream packet');
          const kind = packetName(state, 'toClient', packet.value);
          if (!kind) throw new Error('Unknown upstream packet');
          if (state === 'login' && kind === 'encryption_begin') throw new Error('Offline research backend required');
          if (state === 'login' && kind === 'compress') {
            const threshold = readVarint(decoded, packet.end);
            compression = threshold ? (threshold.value | 0) >= 0 : true;
          }
          if (!gameChat && state === 'play' && ['player_chat', 'system_chat', 'profileless_chat', 'disguised_chat', 'chat', 'tab_complete', 'declare_commands'].includes(kind)) { stats.filtered++; return; }
          write(client, frame, upstream);
        });
        upstream.on('data', chunk => { try { outgoing.push(chunk); } catch { reject(); } });
      }
      if (!gameChat && state === 'play' && (CHAT_PACKET_NAMES.has(name) || name === 'tab_complete')) { stats.filtered++; return; }
      if (state === 'play' && CHAT_PACKET_NAMES.has(name)) {
        const invalid = inspectChat(body, id.end, name);
        if (invalid) {
          stats.invalid_chat++;
          if (stats.invalid_chat <= 20) console.error('INVALID_CHAT', name, invalid.reason, invalid.length);
          return;
        }
      }
      if (state === 'play' && CHAT_PACKET_NAMES.has(name)) {
        if (!allowChatRate(chatTimes)) { stats.rate_limited++; return; }
      }
      if (state === 'play' && MOVEMENT_PACKET_NAMES.has(name)) {
        const invalid = inspectMovement(body, id.end, name);
        if (invalid) {
          stats.invalid_movement++;
          if (stats.invalid_movement <= 20) console.error('INVALID_MOVEMENT', name, invalid.reason, invalid.values.join(','));
          return;
        }
      }
      sendUpstream(raw);
      if (state === 'login' && name === 'login_acknowledged') state = 'configuration';
      else if (state === 'configuration' && name === 'finish_configuration') state = 'play';
      else if (state === 'play' && name === 'configuration_acknowledged') state = 'configuration';
    });
    client.setTimeout(Math.min(idleTimeoutMs, 15000), close);
    client.on('data', chunk => { try { incoming.push(chunk); if (upstream) client.setTimeout(idleTimeoutMs); } catch { reject(); } });
    client.on('error', close); client.on('close', close);
  });
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(port, host, resolve); });
  return { server, address: server.address(), stats,
    async close() { for (const client of connections) client.destroy(); await new Promise(resolve => server.close(resolve)); } };
}

export async function startViewerProxy({
  host = '0.0.0.0',
  port,
  targetHost,
  targetPort = port,
  maxConnections = 16,
  connectTimeoutMs = 5000,
  idleTimeoutMs = 60000,
} = {}) {
  if (!Number.isInteger(port) || port < 0 || port >= 65536 || !targetHost || !Number.isInteger(targetPort) || targetPort < 1 || targetPort >= 65536) {
    throw new Error('Valid viewer proxy port and target required');
  }
  const activePairs = new Set();
  const stats = { accepted: 0, rejected: 0 };
  const viewerServer = net.createServer(client => {
    if (activePairs.size >= maxConnections) {
      stats.rejected++;
      client.destroy();
      return;
    }
    stats.accepted++;
    const upstream = net.connect({ host: targetHost, port: targetPort });
    let closed = false;
    const pair = { client, upstream, close: null };
    const close = () => {
      if (closed) return;
      closed = true;
      clearTimeout(connectTimer);
      activePairs.delete(pair);
      client.destroy();
      upstream.destroy();
    };
    pair.close = close;
    activePairs.add(pair);
    const connectTimer = setTimeout(close, connectTimeoutMs);
    connectTimer.unref?.();
    upstream.once('connect', () => clearTimeout(connectTimer));
    client.setNoDelay(true);
    upstream.setNoDelay(true);
    client.setTimeout(idleTimeoutMs, close);
    upstream.setTimeout(idleTimeoutMs, close);
    client.on('error', close);
    upstream.on('error', close);
    client.on('close', close);
    upstream.on('close', close);
    client.pipe(upstream).pipe(client);
  });
  await new Promise((resolve, reject) => {
    viewerServer.once('error', reject);
    viewerServer.listen(port, host, () => {
      viewerServer.removeListener('error', reject);
      resolve();
    });
  });
  viewerServer.on('error', error => {
    console.error('VIEWER_PROXY_ERROR', String(error?.message ?? error));
  });
  return {
    server: viewerServer,
    address: viewerServer.address(),
    stats,
    activeCount: () => activePairs.size,
    async close() {
      for (const pair of [...activePairs]) pair.close();
      await new Promise(resolve => viewerServer.close(() => resolve()));
    },
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const proxy = await startIdentityProxy({ host: process.env.BIND ?? '0.0.0.0', port: Number(process.env.PORT ?? 25565),
    targetHost: process.env.MC_HOST ?? 'server', targetPort: Number(process.env.MC_PORT ?? 25565),
    username: process.env.ALLOWED_USERNAME, gameChat: process.env.GAME_CHAT !== 'false' });
  // Optional loopback-facing bridge for the worker's prismarine-viewer.
  // Off by default unless BOTH VIEWER_PROXY_PORT and VIEWER_TARGET are
  // explicitly configured.
  let viewerProxy = null;
  const viewerPort = Number(process.env.VIEWER_PROXY_PORT ?? 0);
  const viewerTarget = process.env.VIEWER_TARGET;
  if (Number.isInteger(viewerPort) && viewerPort > 0 && viewerPort < 65536 && viewerTarget) {
    try {
      viewerProxy = await startViewerProxy({
        host: process.env.VIEWER_PROXY_BIND ?? '0.0.0.0',
        port: viewerPort,
        targetHost: viewerTarget,
        targetPort: Number(process.env.VIEWER_TARGET_PORT ?? viewerPort),
        maxConnections: Number(process.env.VIEWER_PROXY_MAX_CONNECTIONS ?? 16),
        connectTimeoutMs: Number(process.env.VIEWER_PROXY_CONNECT_TIMEOUT_MS ?? 5000),
        idleTimeoutMs: Number(process.env.VIEWER_PROXY_IDLE_TIMEOUT_MS ?? 60000),
      });
    } catch (error) {
      console.error('VIEWER_PROXY_START_FAILED', String(error?.message ?? error));
    }
  }
  let shuttingDown = false;
  for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => {
    if (shuttingDown) return;
    shuttingDown = true;
    Promise.allSettled([viewerProxy?.close(), proxy.close()]).then(() => process.exit(0));
  });
}
