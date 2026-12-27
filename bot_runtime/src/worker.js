import vm from 'node:vm';
import { createRequire } from 'node:module';
import { EventEmitter } from 'node:events';
import { createHash, randomUUID } from 'node:crypto';
import { AsyncLocalStorage } from 'node:async_hooks';
import { instrumentLoopDeadlines } from './loop-guard.mjs';
import { boundedValue, MAX_IPC_FRAME_BYTES, MAX_SERIALIZED_RESULT_BYTES } from './limits.js';
import { modulePolicy, GAME_MODULES, PAPER_GAME_PACKAGES } from './capabilities.js';
import { Worker } from 'node:worker_threads';
import { fileURLToPath } from 'node:url';
import { isPathfinderRejection } from './pathfinder-rejection.js';
import { quiesceNativeActions } from './native-action-guard.js';
import { installPhysicsGuard, installVelocityPacketNormalizer, clientState as physicsClientState, stateIsFinite as physicsStateIsFinite, nonfiniteFields as physicsNonfiniteFields, rateLimitDecision } from './physics-guard.js';
import { installAttackGuard, installChatAntiKickGuard, installDeathMovementSuppression, normalizeAttackGuardMode } from './client-movement-guard.js';
import { installFindBlocksFix } from './find-blocks-guard.js';

const nativeRequire = createRequire(import.meta.url);
const config = JSON.parse(process.env.BOT_WORKER_CONFIG);
const leftoverPolicy = config.leftoverPolicy === 'allow';
function resolveWorkerBool(configVal, envVal, defaultVal = true) {
  if (typeof configVal === 'boolean') return configVal;
  if (configVal !== undefined && configVal !== null && configVal !== '') {
    return !['0', 'false', 'off', 'no'].includes(String(configVal).trim().toLowerCase());
  }
  if (envVal !== undefined && envVal !== '') {
    return !['0', 'false', 'off', 'no'].includes(String(envVal).trim().toLowerCase());
  }
  return defaultVal;
}
const physicsGuardEnabled = resolveWorkerBool(config.physicsGuard, process.env.PHYSICS_GUARD, true);
const pathfinderRejectionGuardEnabled = resolveWorkerBool(config.pathfinderRejectionGuard, process.env.PATHFINDER_REJECTION_GUARD, true);
const softResetEnabled = resolveWorkerBool(config.softResetEnabled, process.env.SOFT_RESET_ENABLED, true);
const attackGuardMode = normalizeAttackGuardMode(
  config.attackGuardMode !== undefined ? config.attackGuardMode : process.env.ATTACK_GUARD_MODE,
  'anti_kick',
);
const activeStabilityGuards = Object.freeze({
  physics_guard: physicsGuardEnabled,
  pathfinder_rejection_guard: pathfinderRejectionGuardEnabled,
  soft_reset_enabled: softResetEnabled,
  attack_guard_mode: attackGuardMode,
});
const rawMaxSyncBlockMs = config.maxSyncBlockMs !== undefined ? config.maxSyncBlockMs : process.env.MAX_SYNC_BLOCK_MS;
const parsedMaxSyncBlockMs = rawMaxSyncBlockMs === undefined || rawMaxSyncBlockMs === null || rawMaxSyncBlockMs === ''
  ? 10000
  : Number(rawMaxSyncBlockMs);
const maxSyncBlockMs = Number.isFinite(parsedMaxSyncBlockMs) && parsedMaxSyncBlockMs >= 0
  ? Math.floor(parsedMaxSyncBlockMs)
  : 10000;
const effectiveResultLimit = Math.max(
  64,
  Math.min(Number(config.maxResultBytes ?? 262144) || 262144, MAX_SERIALIZED_RESULT_BYTES),
);
const MUTATING_FS = new Set(['appendFile','appendFileSync','chmod','chmodSync','chown','chownSync','copyFile','copyFileSync','cp','cpSync','createWriteStream','link','linkSync','mkdir','mkdirSync','mkdtemp','mkdtempSync','rename','renameSync','rm','rmSync','rmdir','rmdirSync','symlink','symlinkSync','truncate','truncateSync','unlink','unlinkSync','utimes','utimesSync','write','writeFile','writeFileSync','writeSync','writev','writevSync']);
function readOnlyFs(fs) {
  return new Proxy(fs, { get(target, prop) {
    if (prop === 'promises') return readOnlyFs(target.promises);
    const value = target[prop];
    if (typeof value === 'function') {
      if (MUTATING_FS.has(prop)) return () => { const error = new Error('Filesystem writes are disabled in paper mode'); error.code = 'EPERM'; throw error; };
      return value.bind(target);
    }
    return value;
  }});
}
const leftoverScopes = new Set();
const pendingChat = [];
const pendingGame = [];
const pendingBackgroundLogs = [];
let pendingBackgroundLogsDropped = 0;
const MAX_BACKGROUND_LOG_MESSAGES = 16;
const MAX_BACKGROUND_LOG_BYTES = 2048;
const pendingRuntimeNotices = [];
function recordBackgroundLog(message) {
  const text = String(message ?? '').replace(/\s+/g, ' ').trim().slice(0, 240);
  if (!text) return;
  const last = pendingBackgroundLogs[pendingBackgroundLogs.length - 1];
  if (last && last.message === text) {
    last.count += 1;
    return;
  }
  pendingBackgroundLogs.push({ message: text, count: 1 });
  while (pendingBackgroundLogs.length > MAX_BACKGROUND_LOG_MESSAGES) {
    const removed = pendingBackgroundLogs.shift();
    pendingBackgroundLogsDropped += removed.count || 1;
  }
}
const DEFAULT_MAX_CHAT_DELIVERY_MESSAGES = 20;
const DEFAULT_MAX_CHAT_DELIVERY_BYTES = 8192;
const MAX_CHAT_DELIVERY_MESSAGES = Math.max(
  1,
  Math.min(
    100,
    Number(config.maxChatDeliveryMessages ?? process.env.MAX_CHAT_DELIVERY_MESSAGES ?? DEFAULT_MAX_CHAT_DELIVERY_MESSAGES)
      || DEFAULT_MAX_CHAT_DELIVERY_MESSAGES,
  ),
);
const MAX_CHAT_DELIVERY_BYTES = Math.max(
  512,
  Math.min(
    65536,
    Number(config.maxChatDeliveryBytes ?? process.env.MAX_CHAT_DELIVERY_BYTES ?? DEFAULT_MAX_CHAT_DELIVERY_BYTES)
      || DEFAULT_MAX_CHAT_DELIVERY_BYTES,
  ),
);
const DEFAULT_MAX_GAME_DELIVERY_MESSAGES = 12;
const MAX_GAME_DELIVERY_MESSAGES = Math.max(
  1,
  Math.min(
    50,
    Number(config.maxGameDeliveryMessages ?? process.env.MAX_GAME_DELIVERY_MESSAGES ?? DEFAULT_MAX_GAME_DELIVERY_MESSAGES)
      || DEFAULT_MAX_GAME_DELIVERY_MESSAGES,
  ),
);
let pendingChatDropped = 0;
let pendingGameDropped = 0;
function enqueuePendingChat(entry) {
  const receivedAt = new Date().toISOString();
  const targetQueue = entry.system ? pendingGame : pendingChat;
  const last = targetQueue.length > 0 ? targetQueue[targetQueue.length - 1] : null;
  if (
    last &&
    Boolean(last.system) === Boolean(entry.system) &&
    last.username === entry.username &&
    last.message === entry.message
  ) {
    last.count = (last.count || 1) + 1;
    last.received_at = receivedAt;
    return;
  }
  targetQueue.push({ ...entry, count: 1, received_at: receivedAt });
  while (targetQueue.length > 100) {
    const removed = targetQueue.shift();
    if (entry.system) pendingGameDropped += removed?.count || 1;
    else pendingChatDropped += removed?.count || 1;
  }
}
function drainPendingRing(queue, initialDropped, maxCount, maxBytes, prefixTag, omittedLabel, logLine) {
  if (!queue.length && !initialDropped) return;
  const drained = queue.splice(0);
  let omitted = initialDropped;
  const kept = [];
  let usedBytes = 0;
  for (let i = drained.length - 1; i >= 0; i -= 1) {
    const item = drained[i];
    const suffix = item.count > 1 ? ' (x' + item.count + ')' : '';
    const line = item.system
      ? prefixTag + item.message + suffix
      : prefixTag + item.username + ': ' + item.message + suffix;
    const lineBytes = Buffer.byteLength(line, 'utf8') + 1;
    const fitsCount = kept.length < maxCount;
    const fitsBytes = kept.length === 0 || (usedBytes + lineBytes <= maxBytes);
    if (fitsCount && fitsBytes) {
      kept.push(line);
      usedBytes += lineBytes;
    } else {
      omitted += item.count || 1;
    }
  }
  if (omitted > 0) {
    logLine(prefixTag + '(... ' + omitted + ' earlier ' + omittedLabel + ' omitted)');
  }
  for (let i = kept.length - 1; i >= 0; i -= 1) {
    logLine(kept[i]);
  }
}
function drainPendingChat(logLine) {
  if (config.chatDelivery !== 'program_output') return;
  const chatDropped = pendingChatDropped;
  const gameDropped = pendingGameDropped;
  pendingChatDropped = 0;
  pendingGameDropped = 0;
  drainPendingRing(pendingChat, chatDropped, MAX_CHAT_DELIVERY_MESSAGES, MAX_CHAT_DELIVERY_BYTES, '[chat] ', 'teammate message(s)', logLine);
  drainPendingRing(pendingGame, gameDropped, MAX_GAME_DELIVERY_MESSAGES, MAX_CHAT_DELIVERY_BYTES, '[game] ', 'game notice(s)', logLine);
}
const scopes = new AsyncLocalStorage();
const bgCallbackFlag = new AsyncLocalStorage();
let pendingSends = 0;
const send = (message) => {
  if (!process.connected) return;
  // process.send returning false is backpressure, not a request to enqueue more.
  if (pendingSends >= 64) { process.exit(72); return; }
  pendingSends++;
  process.send(message, error => { pendingSends--; if (error) process.exit(73); });
};
let bot = null;
// ONE stable agent-facing proxy for every execution; it resolves the *current*
// Mineflayer client through a getter so a program that outlives a soft reset can
// never keep acting on (or reviving) the discarded client.
let agentBot = makeAgentFacingBot(() => bot);
let botGeneration = 0;
let botReady = false;
let resetState = null; // { promise, reason } while a soft reset is in flight
let pendingExecutions = []; // execute messages that arrived during reset/startup
const softResetTimes = [];
let softResetCount = 0;
let physicsGuard = null;
let findBlocksGuardDispose = null;
let attackGuardDispose = null;
let deathMovementGuard = null;
let chatGuard = null;
let botListenerDisposers = [];
let movementSuppressedLogs = 0;
let intentionalBotQuit = false;
let preventedLogs = 0;
let viewer = null;
let viewerSetupDone = false;
let fatalExitScheduled = false;
const PENDING_EXECUTION_LIMIT = 2;
const SOFT_RESET_RATE_LIMIT = 6;
const SOFT_RESET_RATE_WINDOW_MS = 600000;
const SOFT_RESET_RETRY_BACKOFF_MS = 2000;
const SOFT_RESET_ATTEMPTS = 3;
const SOFT_RESET_LOGIN_GRACE_MS = 500;
const SPAWN_TIMEOUT_MS = 25000;
// Replacement clients must fit inside the session's soft-reset gate budget
// (default server timeout 60 s): quit wait 3 s + grace 0.5 s + 3 attempts +
// 2 s backoff => 3 * 10 s spawn cap keeps the worst case below the gate.
const SOFT_RESET_SPAWN_TIMEOUT_MS = 10000;
const recentApi = [];
const recentLogs = [];
function recordApi(name, args) {
  try { recentApi.push({ name, args: args.slice(0, 4).map(summarizeArg), at: Date.now() }); if (recentApi.length > 40) recentApi.shift(); } catch {}
}
function summarizeArg(value) {
  if (value === null || value === undefined) return value;
  if (typeof value === 'number') return Number.isFinite(value) ? value : 'nonfinite';
  if (typeof value === 'boolean') return value;
  if (typeof value === 'string') return value.slice(0, 80);
  if (Array.isArray(value)) return value.slice(0, 4).map(summarizeArg);
  if (typeof value === 'object') {
    const out = { type: value.constructor?.name || 'object' };
    for (const key of ['x', 'y', 'z', 'name', 'id']) if (key in value) out[key] = summarizeArg(value[key]);
    return out;
  }
  return String(value).slice(0, 40);
}
function recordLog(level, message) {
  recentLogs.push({ level, message: String(message).slice(0, 200), at: Date.now() });
  if (recentLogs.length > 20) recentLogs.shift();
}
let currentScope;
const jobs = new Map();
const controlOwners = new Map();
const timerOwners = new Map();
let goalOwner = null;
let digOwner = null;
let digOwnerToken = null;
let inBackgroundCallback = 0;
const runDeadline = performance.now() + (config.runDeadlineAt ? Math.max(0, config.runDeadlineAt - Date.now()) : config.remainingRunMs ?? 129600000);
const makeScope = (id, jobId = null) => ({ id, jobId, actions: new Set(), timers: new Map(), abortControllers: new Set(), listeners: [], closed: false, cancelled: false, functionDone: false, logCount: 0, logBytes: 0, logsSuppressed: 0, logsTruncated: 0, lastLogLevel: null, lastLogMessage: null, consecutiveSameLog: 0, repeatedLogCount: 0 });
function stopScopeMotion(scope) {
  let controlsStopped = 0;
  let goalStopped = false;
  let diggingStopped = false;
  scopes.run(undefined, () => {
    for (const [name, owner] of controlOwners) if (owner === scope) {
      try { bot?.setControlState?.(name, false); controlsStopped++; } catch {}
      controlOwners.delete(name);
    }
    if (goalOwner === scope) { try { bot?.pathfinder?.setGoal(null); goalStopped = true; } catch {} goalOwner = null; }
    if (digOwner === scope) { try { bot?.stopDigging?.(); diggingStopped = true; } catch {} digOwner = null; digOwnerToken = null; }
  });
  return { controlsStopped, goalStopped, diggingStopped };
}
function cleanup(scope) {
  scope.closed = true;
  // Scope ownership prevents a foreground return from stopping an explicitly
  // registered task, or leaking its own controls merely because another task
  // exists. Run native cleanup outside the now-closed scope.
  const { controlsStopped, goalStopped } = stopScopeMotion(scope);
  const summary = { logs_suppressed: scope.logsSuppressed, logs_truncated: scope.logsTruncated, log_bytes: scope.logBytes, timers_cleared: scope.timers.size, listeners_removed: scope.listeners.length, unfinished_actions: scope.actions.size, movement_controls_stopped: controlsStopped, pathfinder_goal_stopped: goalStopped };
  for (const [handle, stop] of scope.timers) {
    timerOwners.delete(handle);
    stop(handle);
  }
  if (scope.abortControllers) {
    for (const controller of scope.abortControllers) {
      try { controller.abort(); } catch {}
    }
    scope.abortControllers.clear();
  }
  for (const [emitter, event, listener] of scope.listeners) emitter.removeListener(event, listener);
  scope.timers.clear(); scope.listeners.length = 0; scope.actions.clear();
  return summary;
}
function safeString(value, fallback = '') {
  try { return String(value); } catch { return fallback; }
}
const errorValue = error => {
  let name = 'Error', message = 'Error', stack = '';
  try { name = safeString(error?.name ?? 'Error', 'Error'); } catch {}
  try { message = safeString(error?.message ?? error, 'Error'); } catch {}
  try { stack = safeString(error?.stack ?? '', ''); } catch {}
  return { name: name.slice(0, 128), message: message.slice(0, 16384), stack: stack.slice(0, 32768) };
};
const CONSECUTIVE_LOG_COALESCE_AFTER = 3;
const REPEATED_LOG_FLUSH_BATCH = 1000;
function emitScopedLogLine(scope, level, message, argTruncated = false, { priority = false } = {}) {
  if (!scope || scope.closed) return;
  if (priority) {
    if (pendingSends >= 60) { scope.logsSuppressed++; return; }
  } else if (pendingSends >= 48 || scope.logCount >= (config.maxLogs ?? 128) || scope.logBytes >= (config.maxLogBytes ?? 262144)) {
    scope.logsSuppressed++;
    return;
  }
  const text = String(message ?? '');
  const remaining = priority
    ? 16384
    : Math.min(16384, Math.max(0, (config.maxLogBytes ?? 262144) - scope.logBytes));
  let bounded = Buffer.from(text).subarray(0, remaining).toString('utf8');
  while (Buffer.byteLength(bounded) > remaining) bounded = bounded.slice(0, -1);
  if (Buffer.byteLength(text) > remaining || argTruncated) scope.logsTruncated++;
  if (!priority) {
    scope.logBytes += Buffer.byteLength(bounded);
    scope.logCount++;
  }
  if (scope === currentScope) recordLog(level, bounded);
  send({ type: 'log', execution_id: scope.id, job_id: scope.jobId, level, message: bounded, ...(priority ? { priority: true } : {}) });
}
function flushRepeatedLog(scope) {
  if (!scope || scope.closed || scope.repeatedLogCount <= 0) return;
  const count = scope.repeatedLogCount;
  const level = scope.lastLogLevel || 'log';
  const base = scope.lastLogMessage ?? '';
  scope.repeatedLogCount = 0;
  const suffix = ` (repeated ${count} more time${count === 1 ? '' : 's'})`;
  let prefix = base;
  const maxPrefixBytes = Math.max(0, 16384 - Buffer.byteLength(suffix));
  if (Buffer.byteLength(prefix) > maxPrefixBytes) {
    prefix = Buffer.from(prefix).subarray(0, maxPrefixBytes).toString('utf8');
    while (Buffer.byteLength(prefix) > maxPrefixBytes) prefix = prefix.slice(0, -1);
  }
  emitScopedLogLine(scope, level, `${prefix}${suffix}`);
}
function scopedLogger() {
  return Object.fromEntries(['log', 'info', 'warn', 'error', 'debug'].map(level => [level, (...values) => {
    const scope = scopes.getStore();
    if (!scope || scope.closed) return;
    if (scope.completed && leftoverScopes.has(scope)) {
      const bgText = values.slice(0, 32).map(value => typeof value === 'string' ? value.slice(0, 240) : JSON.stringify(serialize(value, 240))).join(' ');
      recordBackgroundLog(bgText);
      return;
    }
    const text = values.slice(0, 32).map(value => typeof value === 'string' ? value.slice(0, 16384) : JSON.stringify(serialize(value, 4096))).join(' ');
    if (scope.lastLogLevel === level && scope.lastLogMessage === text) {
      scope.consecutiveSameLog += 1;
      if (scope.consecutiveSameLog > CONSECUTIVE_LOG_COALESCE_AFTER) {
        scope.repeatedLogCount += 1;
        if (scope.repeatedLogCount >= REPEATED_LOG_FLUSH_BATCH) {
          flushRepeatedLog(scope);
        }
        return;
      }
    } else {
      flushRepeatedLog(scope);
      scope.lastLogLevel = level;
      scope.lastLogMessage = text;
      scope.consecutiveSameLog = 1;
    }
    emitScopedLogLine(scope, level, text, values.length > 32);
  }]));
}
function finishJob(scope, status = 'succeeded', error = null) {
  if (scope.closed) return;
  flushRepeatedLog(scope);
  const summary = cleanup(scope);
  clearInterval(scope.monitor);
  scope.status = status;
  send(serializeWithinFrame(
    (result, outputTruncated) => ({
      type: 'job_finished', job_id: scope.jobId, execution_id: scope.id,
      status, error, cleanup: summary, result, output_truncated: outputTruncated,
    }),
    scope.result,
  ));
  // Native actions cannot be proved stopped without recreating the client.
  // Escalate to the in-process soft reset instead of a hard worker exit.
  if (summary.unfinished_actions && !resetState) {
    softReset('unfinished_actions', { job_id: scope.jobId, unfinished_actions: summary.unfinished_actions });
  }
}
function checkJob(scope) {
  if (scope.closed || !scope.functionDone) return;
  if (scope.cancelled) {
    if (!scope.actions.size) finishJob(scope, scope.cancelStatus ?? 'cancelled');
  } else if (!scope.actions.size && !scope.timers.size && !scope.listeners.length) finishJob(scope, 'succeeded');
}
const jobAPI = Object.freeze({
  start(fn, options = {}) {
    const parent = scopes.getStore();
    if (config.lifecycle !== 'paper_aligned') throw new Error('Background jobs require paper_aligned lifecycle / protocol v3');
    if (!parent || parent.closed || parent.cancelled) throw new Error('Background registration requires an active execution');
    if (typeof fn !== 'function') throw new TypeError('jobs.start requires a function');
    const ttl = options.ttl_ms;
    if (!Number.isSafeInteger(ttl) || ttl < 1 || ttl > Math.floor(runDeadline - performance.now())) throw new RangeError('ttl_ms must be a positive integer within remaining run budget');
    if ([...jobs.values()].filter(scope => !scope.closed).length >= (config.maxBackgroundJobs ?? 8)) throw new Error('Background job limit reached');
    // Keep the local lookup bounded, independent of the parent durable journal.
    for (const [id, scope] of jobs) { if (jobs.size < 128 + (config.maxBackgroundJobs ?? 8)) break; if (scope.closed) jobs.delete(id); }
    const id = randomUUID();
    const scope = makeScope(parent.id, id); scope.status = 'running'; scope.started_at = new Date().toISOString(); scope.ttl_ms = ttl;
    jobs.set(id, scope);
    send({ type: 'job_started', job_id: id, execution_id: parent.id, ttl_ms: ttl });
    scope.monitor = setInterval(() => checkJob(scope), 25); scope.monitor.unref();
    scopes.run(scope, () => Promise.resolve().then(() => fn({ isCancelled: () => scope.cancelled || scope.closed })).then(result => {
      scope.result = result; scope.functionDone = true; checkJob(scope);
    }, error => { scope.functionDone = true; finishJob(scope, scope.cancelled ? 'cancelled' : 'failed', errorValue(error)); }));
    return id;
  },
  status(id) {
    const scope = jobs.get(id); if (!scope) return null;
    return { job_id: id, execution_id: scope.id, status: scope.status, ttl_ms: scope.ttl_ms, started_at: scope.started_at };
  },
  cancel(id) {
    const scope = jobs.get(id); if (!scope) throw new Error('Background job not found');
    if (!scope.closed) { scope.cancelled = true; scope.status = 'cancelling'; send({ type: 'job_cancel_request', job_id: id }); checkJob(scope); }
    return jobAPI.status(id);
  },
  list() { return [...jobs.keys()].map(id => jobAPI.status(id)); },
});

function serialize(value, maxBytes = effectiveResultLimit) {
  return boundedValue(value, Math.min(maxBytes, MAX_SERIALIZED_RESULT_BYTES)).value;
}

function serializeWithinFrame(buildMessage, rawResult, resultLimit = effectiveResultLimit) {
  let serialized = boundedValue(rawResult, resultLimit);
  let message = buildMessage(serialized.value, serialized.truncated);
  try {
    const size = Buffer.byteLength(JSON.stringify(message));
    if (size <= MAX_IPC_FRAME_BYTES) return message;
    const resultBytes = Buffer.byteLength(JSON.stringify(serialized.value));
    const overhead = Math.max(0, size - resultBytes);
    const remainingBudget = Math.max(64, MAX_IPC_FRAME_BYTES - overhead - 4096);
    serialized = boundedValue(rawResult, Math.min(resultLimit, remainingBudget));
    message = buildMessage(serialized.value, true);
    if (Buffer.byteLength(JSON.stringify(message)) <= MAX_IPC_FRAME_BYTES) return message;
  } catch {}
  return buildMessage('[Truncated]', true);
}

function trackPromise(scope, value) {
  if (!scope || !value || typeof value.then !== 'function') return value;
  scope.actions.add(value);
  const onFulfilled = () => {
    scope.actions.delete(value);
    maybeReclaimLeftoverScope(scope);
  };
  const onRejected = (err) => {
    scope.actions.delete(value);
    if (scope.completed && leftoverScopes.has(scope)) {
      if (!(pathfinderRejectionGuardEnabled && isPathfinderRejection(err))) {
        recordBackgroundLog(`[async error] ${safeString(err?.message ?? err).slice(0, 200)}`);
      }
    }
    maybeReclaimLeftoverScope(scope);
  };
  Promise.resolve(value).then(onFulfilled, onRejected);
  return value;
}

const instrumented = new WeakMap();
const containerMethods = ['withdraw', 'deposit', 'close', 'putInput', 'putFuel', 'takeOutput', 'takeInput', 'takeFuel', 'enchant', 'combine', 'trade'];

function installStopDiggingGuard(client) {
  if (!client || typeof client.stopDigging !== 'function') return () => {};
  const desc = Object.getOwnPropertyDescriptor(client, 'stopDigging');
  if (desc && !desc.configurable) return () => {};
  let currentImpl = client.stopDigging;
  const wrapped = function stopDigging(...args) {
    const scope = scopes.getStore();
    if (scope?.closed) throw new Error('Execution has ended');
    if (scope) recordApi('stopDigging', args);
    digOwner = null;
    digOwnerToken = null;
    return currentImpl.apply(this, args);
  };
  Object.defineProperty(client, 'stopDigging', {
    configurable: true,
    enumerable: desc ? Boolean(desc.enumerable) : true,
    get() { return wrapped; },
    set(next) {
      if (typeof next === 'function' && next !== wrapped) {
        currentImpl = next;
      }
    },
  });
  const names = instrumented.get(client) ?? new Set();
  names.add('stopDigging');
  instrumented.set(client, names);
  return () => {
    const namesSet = instrumented.get(client);
    if (namesSet) namesSet.delete('stopDigging');
    try {
      Object.defineProperty(client, 'stopDigging', {
        configurable: true,
        enumerable: desc ? Boolean(desc.enumerable) : true,
        writable: true,
        value: currentImpl,
      });
    } catch {}
  };
}

function instrumentMethod(target, name) {
  const original = target?.[name];
  if (typeof original !== 'function') return;
  const names = instrumented.get(target) ?? new Set();
  if (names.has(name)) return;
  names.add(name); instrumented.set(target, names);
  target[name] = function (...args) {
    const scope = scopes.getStore();
    if (scope?.closed) throw new Error('Execution has ended');
    if (scope && (target === bot || (bot && target === bot.pathfinder))) recordApi(name, args);
    let currentDigToken = null;
    if (target === bot && name === 'setControlState') {
      if (args[1]) controlOwners.set(args[0], scope); else controlOwners.delete(args[0]);
    } else if (target === bot && name === 'clearControlStates') controlOwners.clear();
    else if (target === bot && name === 'dig') {
      currentDigToken = {};
      digOwner = scope;
      digOwnerToken = currentDigToken;
    } else if (target === bot && name === 'stopDigging') {
      digOwner = null;
      digOwnerToken = null;
    } else if (target === bot?.pathfinder && name === 'setGoal') goalOwner = args[0] ? scope : null;
    const result = original.apply(this, args);
    if (result && typeof result.then === 'function') {
      if (target === bot && name === 'dig') {
        const clearDigOwner = () => {
          if (digOwnerToken === currentDigToken) {
            digOwner = null;
            digOwnerToken = null;
          }
        };
        Promise.resolve(result).then(clearDigOwner, clearDigOwner);
      }
      Promise.resolve(result).then(value => {
        if (value && typeof value === 'object') for (const method of containerMethods) instrumentMethod(value, method);
      }, () => {});
    }
    return trackPromise(scope, result);
  };
}

function wrapEventArg(arg) {
  if (!arg || typeof arg !== 'object') return arg;
  if (arg === bot?.entity || (Number.isInteger(arg.id) && bot?.entities?.[arg.id] === arg)) {
    return entityView(arg);
  }
  if (typeof arg.username === 'string' && bot?.players?.[arg.username] === arg) {
    return playerView(arg);
  }
  return arg;
}

function instrumentEmitter(target) {
  const on = target.on;
  const prepend = target.prependListener;
  for (const method of ['on', 'addListener', 'once', 'prependListener', 'prependOnceListener']) {
    const original = target[method];
    target[method] = function (event, listener) {
      const scope = scopes.getStore();
      if (scope?.closed) throw new Error('Execution has ended');
      if (!scope) return original.call(this, event, listener);
      const wrapped = (...args) => scopes.run(scope, () => {
        if (scope.closed) return undefined;
        const isBackground = Boolean(scope.completed && (leftoverScopes.has(scope) || leftoverPolicy));
        if (scope.completed && leftoverPolicy && !leftoverScopes.has(scope)) retainLeftover(scope);
        if (!isBackground) {
          try {
            return trackPromise(scope, listener.apply(this, args.map(wrapEventArg)));
          } catch (err) {
            emitScopedLogLine(scope, 'error', `[listener:${String(event)} error] ${safeString(err?.message ?? err).slice(0, 240)}`);
            return undefined;
          }
        }
        return bgCallbackFlag.run(true, () => {
          try {
            return trackPromise(scope, listener.apply(this, args.map(wrapEventArg)));
          } catch (err) {
            recordBackgroundLog(`[listener:${String(event)} error] ${safeString(err?.message ?? err).slice(0, 200)}`);
            return undefined;
          }
        });
      });
      // Register once explicitly to avoid registering wrapper internals twice.
      if (method.includes('Once') || method === 'once') {
        const one = (...args) => { this.removeListener(event, one); scope.listeners = scope.listeners.filter(entry => entry[2] !== one); return wrapped(...args); };
        one.listener = listener;
        scope.listeners.push([this, event, one]);
        const registrar = method === 'prependOnceListener' ? prepend : on;
        return registrar.call(this, event, one);
      }
      wrapped.listener = listener;
      scope.listeners.push([this, event, wrapped]);
      return original.call(this, event, wrapped);
    };
  }
  const origRemoveListener = target.removeListener;
  const origOff = target.off;
  for (const [method, orig] of [['removeListener', origRemoveListener], ['off', origOff]]) {
    if (typeof orig !== 'function') continue;
    target[method] = function (event, listener) {
      const candidateScopes = new Set([...leftoverScopes, ...jobs.values()]);
      const activeScope = scopes.getStore();
      if (activeScope) candidateScopes.add(activeScope);
      if (currentScope) candidateScopes.add(currentScope);
      let removed = false;
      for (const s of candidateScopes) {
        for (let i = s.listeners.length - 1; i >= 0; i -= 1) {
          const [emitter, ev, registered] = s.listeners[i];
          if (emitter === this && ev === event && (registered === listener || registered.listener === listener)) {
            origRemoveListener.call(this, ev, registered);
            s.listeners.splice(i, 1);
            removed = true;
          }
        }
      }
      if (!removed) return orig.call(this, event, listener);
      return this;
    };
  }
}

const entityViewCache = new WeakMap();
const proxyToRealEntity = new WeakMap();
const entityVectorCaches = new WeakMap();
const arrayViewCache = new WeakMap();
const entityArrayViewCache = new WeakMap();
const entitiesViewCache = new WeakMap();
const playerViewCache = new WeakMap();
const playersViewCache = new WeakMap();
const physicsViewCache = new WeakMap();

const CLONE_MUTATING_VEC3_METHODS = new Set([
  'floor', 'round', 'add', 'subtract', 'translate', 'multiply', 'divide', 'scale', 'normalize',
]);

function makeReadOnlyVectorProxy(getVec) {
  const read = () => {
    try {
      const vector = getVec();
      return vector && typeof vector === 'object' ? vector : null;
    } catch {
      return null;
    }
  };
  return new Proxy({}, {
    get(_target, prop, receiver) {
      const vector = read();
      if (!vector) return undefined;
      const value = Reflect.get(vector, prop, receiver);
      if (typeof value === 'function' && prop !== 'constructor') {
        if (CLONE_MUTATING_VEC3_METHODS.has(prop) && typeof vector.clone === 'function') {
          return function (...args) {
            const cloned = vector.clone();
            return cloned[prop](...args);
          };
        }
        // Keep `this` bound to the read-only proxy so pure Vec3 methods
        // (.distanceTo, .offset, .clone, .floored) work on live coordinates while
        // in-place setters (.set, .update) hit the `set` trap and fail safely.
        return function (...args) { return value.apply(receiver, args); };
      }
      return value;
    },
    set() { return false; },
    defineProperty() { return false; },
    deleteProperty() { return false; },
    setPrototypeOf() { return false; },
    has(_target, prop) {
      const vector = read();
      return vector ? Reflect.has(vector, prop) : false;
    },
    ownKeys() {
      const vector = read();
      return vector ? Reflect.ownKeys(vector) : [];
    },
    getOwnPropertyDescriptor(_target, prop) {
      const vector = read();
      if (!vector) return undefined;
      const desc = Reflect.getOwnPropertyDescriptor(vector, prop);
      if (!desc) return undefined;
      return {
        configurable: true,
        enumerable: Boolean(desc.enumerable),
        writable: false,
        value: Reflect.get(vector, prop, vector),
      };
    },
    getPrototypeOf() {
      const vector = read();
      return vector ? Object.getPrototypeOf(vector) : Object.prototype;
    },
  });
}

function getEntityVectorView(entity, key) {
  const raw = entity?.[key];
  if (!raw || typeof raw !== 'object') return raw;
  let cache = entityVectorCaches.get(entity);
  if (!cache) {
    cache = Object.create(null);
    entityVectorCaches.set(entity, cache);
  }
  if (!cache[key]) {
    cache[key] = makeReadOnlyVectorProxy(() => entity[key]);
  }
  return cache[key];
}

function readOnlyArrayView(arr, mapItem = null) {
  if (!Array.isArray(arr)) return arr;
  const cache = mapItem ? entityArrayViewCache : arrayViewCache;
  let proxy = cache.get(arr);
  if (proxy) return proxy;
  proxy = new Proxy(arr, {
    get(target, prop, receiver) {
      const value = Reflect.get(target, prop, receiver);
      if (mapItem && typeof prop === 'string' && /^(?:0|[1-9]\d*)$/.test(prop)) {
        return mapItem(value);
      }
      if (typeof value === 'function' && prop !== 'constructor') {
        return function (...args) { return value.apply(receiver, args); };
      }
      return value;
    },
    set() { return false; },
    defineProperty() { return false; },
    deleteProperty() { return false; },
    setPrototypeOf() { return false; },
    getOwnPropertyDescriptor(target, prop) {
      const desc = Reflect.getOwnPropertyDescriptor(target, prop);
      if (!desc) return undefined;
      if (!desc.configurable) return desc;
      const value = (mapItem && typeof prop === 'string' && /^(?:0|[1-9]\d*)$/.test(prop))
        ? mapItem(Reflect.get(target, prop, target))
        : desc.value;
      return { ...desc, writable: false, ...(mapItem ? { value } : {}) };
    },
  });
  cache.set(arr, proxy);
  return proxy;
}

function readOnlyPhysicsView(physics) {
  if (!physics || typeof physics !== 'object') return physics;
  let proxy = physicsViewCache.get(physics);
  if (proxy) return proxy;
  proxy = new Proxy(physics, {
    get(target, prop, receiver) {
      const value = Reflect.get(target, prop, receiver);
      if (typeof value === 'function' && prop !== 'constructor') {
        return value.bind(target);
      }
      return value;
    },
    set() { return false; },
    defineProperty() { return false; },
    deleteProperty() { return false; },
    setPrototypeOf() { return false; },
    getOwnPropertyDescriptor(target, prop) {
      const desc = Reflect.getOwnPropertyDescriptor(target, prop);
      if (!desc) return undefined;
      if (!desc.configurable && !desc.writable) return desc;
      return { ...desc, configurable: true, writable: false };
    },
  });
  physicsViewCache.set(physics, proxy);
  return proxy;
}

function entityView(entity) {
  if (!entity || typeof entity !== 'object') return entity;
  if (proxyToRealEntity.has(entity)) return entity;
  let proxy = entityViewCache.get(entity);
  if (proxy) return proxy;
  proxy = new Proxy(entity, {
    get(target, prop, receiver) {
      if (prop === 'position' || prop === 'velocity') return getEntityVectorView(target, prop);
      if (prop === 'metadata' && Array.isArray(target.metadata)) return readOnlyArrayView(target.metadata);
      if (prop === 'passengers' && Array.isArray(target.passengers)) return readOnlyArrayView(target.passengers, entityView);
      if (prop === 'vehicle') return entityView(target.vehicle);
      const value = Reflect.get(target, prop, receiver);
      if (typeof value === 'function' && prop !== 'constructor') {
        return function (...args) { return value.apply(receiver, args); };
      }
      return value;
    },
    set() { return false; },
    defineProperty() { return false; },
    deleteProperty() { return false; },
    setPrototypeOf() { return false; },
    getOwnPropertyDescriptor(target, prop) {
      const desc = Reflect.getOwnPropertyDescriptor(target, prop);
      if (!desc) return undefined;
      if (!desc.configurable && !desc.writable) return desc;
      let value;
      if (prop === 'position' || prop === 'velocity') value = getEntityVectorView(target, prop);
      else if (prop === 'metadata' && Array.isArray(target.metadata)) value = readOnlyArrayView(target.metadata);
      else if (prop === 'passengers' && Array.isArray(target.passengers)) value = readOnlyArrayView(target.passengers, entityView);
      else if (prop === 'vehicle') value = entityView(target.vehicle);
      else value = Reflect.get(target, prop, target);
      return desc.configurable
        ? { configurable: true, enumerable: Boolean(desc.enumerable), writable: false, value }
        : { ...desc, value };
    },
  });
  entityViewCache.set(entity, proxy);
  proxyToRealEntity.set(proxy, entity);
  return proxy;
}

function entitiesView(entities) {
  if (!entities || typeof entities !== 'object') return entities;
  let proxy = entitiesViewCache.get(entities);
  if (proxy) return proxy;
  proxy = new Proxy(entities, {
    get(target, prop, receiver) {
      const value = Reflect.get(target, prop, receiver);
      if (Object.hasOwn(target, prop)) return entityView(value);
      return value;
    },
    set() { return false; },
    defineProperty() { return false; },
    deleteProperty() { return false; },
    setPrototypeOf() { return false; },
    getOwnPropertyDescriptor(target, prop) {
      const desc = Reflect.getOwnPropertyDescriptor(target, prop);
      if (!desc) return undefined;
      if (!desc.configurable && !desc.writable) return desc;
      const value = entityView(Reflect.get(target, prop, target));
      return desc.configurable
        ? { configurable: true, enumerable: Boolean(desc.enumerable), writable: false, value }
        : { ...desc, value };
    },
  });
  entitiesViewCache.set(entities, proxy);
  return proxy;
}

function playerView(player) {
  if (!player || typeof player !== 'object') return player;
  let proxy = playerViewCache.get(player);
  if (proxy) return proxy;
  proxy = new Proxy(player, {
    get(target, prop, receiver) {
      const value = Reflect.get(target, prop, receiver);
      if (prop === 'entity') return entityView(value);
      return value;
    },
    set() { return false; },
    defineProperty() { return false; },
    deleteProperty() { return false; },
    setPrototypeOf() { return false; },
    getOwnPropertyDescriptor(target, prop) {
      const desc = Reflect.getOwnPropertyDescriptor(target, prop);
      if (!desc) return undefined;
      if (!desc.configurable && !desc.writable) return desc;
      const raw = Reflect.get(target, prop, target);
      const value = prop === 'entity' ? entityView(raw) : raw;
      return desc.configurable
        ? { configurable: true, enumerable: Boolean(desc.enumerable), writable: false, value }
        : { ...desc, value };
    },
  });
  playerViewCache.set(player, proxy);
  return proxy;
}

function playersView(players) {
  if (!players || typeof players !== 'object') return players;
  let proxy = playersViewCache.get(players);
  if (proxy) return proxy;
  proxy = new Proxy(players, {
    get(target, prop, receiver) {
      const value = Reflect.get(target, prop, receiver);
      if (Object.hasOwn(target, prop)) return playerView(value);
      return value;
    },
    set() { return false; },
    defineProperty() { return false; },
    deleteProperty() { return false; },
    setPrototypeOf() { return false; },
    getOwnPropertyDescriptor(target, prop) {
      const desc = Reflect.getOwnPropertyDescriptor(target, prop);
      if (!desc) return undefined;
      if (!desc.configurable && !desc.writable) return desc;
      const value = playerView(Reflect.get(target, prop, target));
      return desc.configurable
        ? { configurable: true, enumerable: Boolean(desc.enumerable), writable: false, value }
        : { ...desc, value };
    },
  });
  playersViewCache.set(players, proxy);
  return proxy;
}

function finitePoint(point) {
  return Boolean(point) && typeof point === 'object'
    && Number.isFinite(point.x) && Number.isFinite(point.y) && Number.isFinite(point.z);
}

function assertFiniteGoalCoordinates(goal) {
  if (typeof goal !== 'object' || goal === null) return;
  for (const axis of ['x', 'y', 'z']) {
    if (axis in goal && !Number.isFinite(goal[axis])) {
      throw new TypeError('pathfinder goal requires finite coordinates');
    }
  }
}

function toHostRegExp(val) {
  if (val && typeof val === 'object' && !(val instanceof RegExp) && Object.prototype.toString.call(val) === '[object RegExp]') {
    return new RegExp(val.source, val.flags);
  }
  return val;
}

function formatReason(reason) {
  if (reason === null || reason === undefined) return '';
  if (typeof reason === 'string') return reason;
  if (typeof reason === 'object') {
    try { return JSON.stringify(reason); } catch {}
  }
  return String(reason);
}

function makeAgentFacingBot(getReal) {
  const CORE_PROTECTED_METHODS = new Set([
    'on', 'once', 'addListener', 'prependListener', 'prependOnceListener',
    'off', 'removeListener', 'removeAllListeners', 'emit',
    'chat', 'attack', 'look', 'lookAt', 'quit', 'end',
    'findBlocks', 'findBlock', 'blockAt', 'nearestEntity', 'entityAtCursor', 'pathfinder',
  ]);
  // `bot._client` exposes the raw protocol object.  Model-generated programs
  // have used it to monkey-patch sock.write/splitter.push and to change the
  // compression threshold, which corrupts the Minecraft stream for the whole
  // server (DecoderException/kicks).  Keep the real bot for the worker and hand
  // the program a proxied view without raw protocol internals.
  //
  // The target is resolved through `getReal()` on every access so the proxy is
  // stable across in-process soft resets: an execution gets the same `bot`
  // object while the underlying Mineflayer client is replaced underneath.
  let pathfinderTarget = null;
  let pathfinderProxy = null;
  const chatWarnLogger = scopedLogger();
  const MAX_OUTGOING_CHAT_CHARS = 256;
  const hidden = new Set(['_client', 'client', 'creative', '_events', '_socket']);
  const readonly = new Set(['physicsEnabled', 'physics']);
  const snapshotProps = new Set(['entity', 'entities', 'players']);
  const protectedProps = new Set([...hidden, ...readonly, ...snapshotProps, ...CORE_PROTECTED_METHODS]);
  const current = () => {
    try { return typeof getReal === 'function' ? getReal() : getReal; } catch { return null; }
  };
  const bound = (target, value) => typeof value === 'function' ? value.bind(target) : value;
  const getPathfinderProxy = (real) => {
    if (!real?.pathfinder) return undefined;
    if (pathfinderTarget !== real.pathfinder) {
      pathfinderTarget = real.pathfinder;
      pathfinderProxy = new Proxy(real.pathfinder, {
        get(pt, p) {
          if (p === 'bot') return proxy;
          if (p === 'setGoal' || p === 'goto') return (...args) => {
            assertFiniteGoalCoordinates(args[0]);
            return pt[p](...args);
          };
          return bound(pt, Reflect.get(pt, p, pt));
        },
        set(pt, p, value) { if (p === 'bot') return false; pt[p] = value; return true; },
      });
    }
    return pathfinderProxy;
  };
  const proxy = new Proxy({}, {
    get(_target, prop) {
      const real = current();
      if (!real) return undefined;
      if (hidden.has(prop)) return undefined;
      if (prop === 'entity') return entityView(real.entity);
      if (prop === 'entities') return entitiesView(real.entities);
      if (prop === 'players') return playersView(real.players);
      if (prop === 'player') return playerView(real.player);
      if (prop === 'vehicle') return entityView(real.vehicle);
      if (prop === 'physics') return readOnlyPhysicsView(real.physics);
      if (prop === 'removeAllListeners') return (event) => {
        const allScopes = new Set([...leftoverScopes, ...jobs.values()]);
        if (currentScope) allScopes.add(currentScope);
        for (const s of allScopes) {
          for (let i = s.listeners.length - 1; i >= 0; i -= 1) {
            const [emitter, ev, fn] = s.listeners[i];
            if (emitter === real && (event === undefined || ev === event)) {
              try { real.removeListener(ev, fn); } catch {}
              s.listeners.splice(i, 1);
            }
          }
        }
        return proxy;
      };
      if (prop === 'addChatPattern' && typeof real.addChatPattern === 'function') return (name, pattern, options) => (
        real.addChatPattern(name, toHostRegExp(pattern), options)
      );
      if (prop === 'addChatPatternSet' && typeof real.addChatPatternSet === 'function') return (name, patterns, options) => (
        real.addChatPatternSet(name, Array.isArray(patterns) ? patterns.map(toHostRegExp) : toHostRegExp(patterns), options)
      );
      if (prop === 'awaitMessage' && typeof real.awaitMessage === 'function') return (...args) => (
        real.awaitMessage(...args.map(toHostRegExp))
      );
      if (prop === 'findPlayer' && typeof real.findPlayer === 'function') return (filter) => {
        const normalized = typeof filter === 'function' ? e => filter(entityView(e)) : toHostRegExp(filter);
        const found = real.findPlayer(normalized);
        return Array.isArray(found) ? found.map(entityView) : entityView(found);
      };
      if (prop === 'findPlayers' && typeof real.findPlayers === 'function') return (filter) => {
        const normalized = typeof filter === 'function' ? e => filter(entityView(e)) : toHostRegExp(filter);
        const found = real.findPlayers(normalized);
        return Array.isArray(found) ? found.map(entityView) : found;
      };
      if (prop === 'nearestEntity') return (match) => {
        if (typeof real.nearestEntity !== 'function') return undefined;
        if (typeof match === 'function') {
          return entityView(real.nearestEntity(entity => match(entityView(entity))));
        }
        return entityView(real.nearestEntity(match));
      };
      if (prop === 'entityAtCursor') return (...args) => {
        if (typeof real.entityAtCursor !== 'function') return undefined;
        return entityView(real.entityAtCursor(...args));
      };
      if (prop === 'look') return (yaw, pitch, force) => {
        if (!Number.isFinite(yaw) || !Number.isFinite(pitch)) throw new TypeError('look requires finite yaw/pitch');
        return real.look(yaw, pitch, force);
      };
      if (prop === 'lookAt') return (point, force) => {
        if (!finitePoint(point)) throw new TypeError('lookAt requires a finite point');
        return real.lookAt(point, force);
      };
      if (prop === 'chat' && typeof real.chat === 'function') return (message) => {
        const text = String(message ?? '').replace(/[\r\n\t\x00-\x1f\x7f\u00a7]+/g, ' ').trim();
        if (!text) return;
        if (text.length > MAX_OUTGOING_CHAT_CHARS) {
          const clipped = text.slice(0, MAX_OUTGOING_CHAT_CHARS - 3) + '...';
          chatWarnLogger.warn(`[chat] message clipped from ${text.length} to ${MAX_OUTGOING_CHAT_CHARS} chars; keep chat brief and store detailed state in shared memory files`);
          return real.chat(clipped);
        }
        return real.chat(text);
      };
      if (prop === 'whisper' && typeof real.whisper === 'function') return (username, message) => {
        const target = String(username ?? '').replace(/[\r\n\t\x00-\x1f\x7f\u00a7]+/g, '').trim();
        const text = String(message ?? '').replace(/[\r\n\t\x00-\x1f\x7f\u00a7]+/g, ' ').trim();
        if (!target || !text) return;
        if (target.length > 16) {
          throw new TypeError(`whisper target username exceeds 16 chars (got ${target.length}); signature is bot.whisper(username, message)`);
        }
        const maxMsg = Math.max(16, MAX_OUTGOING_CHAT_CHARS - target.length - 8);
        if (text.length > maxMsg) {
          const clipped = text.slice(0, maxMsg - 3) + '...';
          chatWarnLogger.warn(`[chat] whisper clipped from ${text.length} to ${maxMsg} chars`);
          return real.whisper(target, clipped);
        }
        return real.whisper(target, text);
      };
      if (prop === 'pathfinder' && real.pathfinder) {
        return getPathfinderProxy(real);
      }
      return bound(real, Reflect.get(real, prop, real));
    },
    set(_target, prop, value) {
      const real = current();
      if (!real) return true;
      if (protectedProps.has(prop)) return false;
      real[prop] = value;
      return true;
    },
    has(_target, prop) {
      const real = current();
      if (!real) return false;
      return hidden.has(prop) ? false : Reflect.has(real, prop);
    },
    // Keep the agent-visible object shape identical to the previous
    // Proxy(real, ...) implementation while hiding protected internals.
    ownKeys(_target) {
      const real = current();
      if (!real) return [];
      try { return Reflect.ownKeys(real).filter(key => !hidden.has(key)); } catch { return []; }
    },
    getOwnPropertyDescriptor(_target, prop) {
      const real = current();
      if (!real || hidden.has(prop)) return undefined;
      try {
        const descriptor = Reflect.getOwnPropertyDescriptor(real, prop);
        if (!descriptor) return undefined;
        if (prop === 'entity') {
          return { configurable: true, enumerable: Boolean(descriptor.enumerable), writable: false, value: entityView(real.entity) };
        }
        if (prop === 'entities') {
          return { configurable: true, enumerable: Boolean(descriptor.enumerable), writable: false, value: entitiesView(real.entities) };
        }
        if (prop === 'players') {
          return { configurable: true, enumerable: Boolean(descriptor.enumerable), writable: false, value: playersView(real.players) };
        }
        if (prop === 'physics') {
          return { configurable: true, enumerable: Boolean(descriptor.enumerable), writable: false, value: readOnlyPhysicsView(real.physics) };
        }
        if (prop === 'pathfinder' && real.pathfinder) {
          return { configurable: true, enumerable: Boolean(descriptor.enumerable), writable: false, value: getPathfinderProxy(real) };
        }
        if (readonly.has(prop)) {
          return { configurable: true, enumerable: Boolean(descriptor.enumerable), writable: false, value: Reflect.get(real, prop, real) };
        }
        return { ...descriptor, configurable: true };
      } catch { return undefined; }
    },
    getPrototypeOf(_target) {
      const real = current();
      try { return real ? Object.getPrototypeOf(real) : Object.prototype; } catch { return Object.prototype; }
    },
    deleteProperty(_target, prop) {
      const real = current();
      if (!real) return true;
      if (protectedProps.has(prop)) return false;
      try { return Reflect.deleteProperty(real, prop); } catch { return false; }
    },
    defineProperty(_target, prop, descriptor) {
      const real = current();
      if (!real) return false;
      if (protectedProps.has(prop)) return false;
      try { return Reflect.defineProperty(real, prop, descriptor); } catch { return false; }
    },
  });
  return proxy;
}

function restoreEntityPhysicsState(entity, state) {
  if (!entity || !state) return false;
  try {
    const position = entity.position;
    if (position && typeof position.set === 'function') position.set(state.pos.x, state.pos.y, state.pos.z);
    else if (position) { position.x = state.pos.x; position.y = state.pos.y; position.z = state.pos.z; }
    const velocity = entity.velocity;
    if (velocity && typeof velocity.set === 'function') velocity.set(0, 0, 0);
    else if (velocity) { velocity.x = 0; velocity.y = 0; velocity.z = 0; }
    entity.yaw = state.yaw;
    entity.pitch = state.pitch;
    return true;
  } catch {
    return false;
  }
}

function safeSnapshot() {
  try { return snapshot(); } catch { return null; }
}

function boundedDetail(detail) {
  try { return detail === null || detail === undefined ? null : serialize(detail); } catch { return null; }
}

function stderrEvidence(kind, payload) {
  // Bounded single-line JSON-ish forensics; never throws and never blocks.
  try {
    const text = kind + ' ' + JSON.stringify(payload ?? null);
    process.stderr.write(String(text).slice(0, 1800) + '\n');
  } catch { /* evidence is best effort */ }
}

function sleep(ms) {
  return new Promise(resolve => { setTimeout(resolve, Math.max(0, Number(ms) || 0)); });
}

function fatalExit(message, extra = {}) {
  if (fatalExitScheduled) return;
  fatalExitScheduled = true;
  try { stderrEvidence('WORKER_FATAL', { error: String(message ?? 'worker fatal').slice(0, 2000), ...extra }); } catch {}
  try { send({ type: 'fatal', error: String(message ?? 'worker fatal').slice(0, 32768), ...extra }); } catch {}
  // Give process.send a tick to flush before the hard restart.
  setTimeout(() => process.exit(1), 100);
}

function softSnapshot() {
  try {
    return serialize({
      mode: config.mode,
      username: bot?.username ?? config.username ?? null,
      position: bot?.entity?.position ?? null,
      health: bot?.health ?? null,
      food: bot?.food ?? null,
      globals_preserved: true,
    });
  } catch {
    return { mode: config.mode, globals_preserved: true };
  }
}

function waitForBotEnd(client, timeoutMs) {
  return new Promise(resolve => {
    let settled = false;
    const done = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try { client?.removeListener?.('end', done); } catch {}
      try { client?._client?.socket?.removeListener?.('close', done); } catch {}
      resolve();
    };
    const timer = setTimeout(done, Math.max(0, Number(timeoutMs) || 0));
    timer.unref?.();
    try { client?.once?.('end', done); } catch {}
    try {
      if (client?._client?.ended) { done(); return; }
      client?._client?.socket?.once?.('close', done);
    } catch { /* socket may be gone already */ }
  });
}

let mineflayerModules = null;
function loadMineflayer() {
  if (!mineflayerModules) {
    mineflayerModules = {
      mineflayer: nativeRequire('mineflayer'),
      pathfinder: nativeRequire('mineflayer-pathfinder').pathfinder,
    };
  }
  return mineflayerModules;
}

function waitForSpawn(client, timeoutMs = SPAWN_TIMEOUT_MS) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const cleanup = () => {
      clearTimeout(timer);
      try {
        client.removeListener('spawn', onSpawn);
        client.removeListener('error', onError);
        client.removeListener('kicked', onKicked);
        client.removeListener('end', onEnd);
      } catch {}
    };
    const finish = (callback, value) => {
      if (settled) return;
      settled = true;
      cleanup();
      callback(value);
    };
    const onSpawn = () => finish(resolve);
    const onError = error => finish(reject, error);
    const onKicked = reason => finish(reject, new Error('Kicked: ' + formatReason(reason)));
    const onEnd = reason => finish(reject, new Error('Connection ended before spawn: ' + String(reason)));
    const timer = setTimeout(
      () => finish(reject, new Error('Bot spawn timed out after ' + timeoutMs + ' ms')),
      timeoutMs);
    client.once('spawn', onSpawn);
    client.once('error', onError);
    client.once('kicked', onKicked);
    client.once('end', onEnd);
  });
}

async function createBotClient({ timeoutMs = SPAWN_TIMEOUT_MS } = {}) {
  if (config.mode === 'fake') return makeFakeBot();
  const { mineflayer, pathfinder } = loadMineflayer();
  let client = null;
  try {
    client = mineflayer.createBot({
      host: config.host, port: config.port, username: config.username,
      version: config.version, auth: 'offline', hideErrors: true,
    });
    try { installVelocityPacketNormalizer(client); } catch {}
    client.loadPlugin(pathfinder);
    await waitForSpawn(client, timeoutMs);
    return client;
  } catch (error) {
    // The identity proxy admits one live connection per username. A client that
    // failed to spawn still holds that login, so destroy it here (startBot's
    // catch never sees it because createBotClient never returned it).
    try { client?.quit?.(); } catch {}
    try { client?._client?.socket?.destroy?.(); } catch {}
    throw error;
  }
}

function detachBotListeners() {
  for (const dispose of botListenerDisposers.splice(0)) {
    try { dispose(); } catch {}
  }
  if (physicsGuard) { try { physicsGuard.uninstall(); } catch {} physicsGuard = null; }
  if (findBlocksGuardDispose) { try { findBlocksGuardDispose(); } catch {} findBlocksGuardDispose = null; }
  if (attackGuardDispose) { try { attackGuardDispose(); } catch {} attackGuardDispose = null; }
  if (deathMovementGuard) { try { deathMovementGuard.uninstall(); } catch {} deathMovementGuard = null; }
  if (chatGuard) { try { chatGuard.uninstall(); } catch {} chatGuard = null; }
  if (viewer?.detach) { try { viewer.detach(); } catch {} }
}

function addBotListener(client, event, handler) {
  const guarded = (...args) => {
    if (client !== bot) return;
    return handler(...args);
  };
  client.on(event, guarded);
  botListenerDisposers.push(() => {
    try { client.removeListener(event, guarded); } catch {}
  });
}

function installBot(client) {
  detachBotListeners();
  botGeneration += 1;
  bot = client;
  try { client.setMaxListeners?.(128); } catch {}
  if (physicsGuardEnabled) {
    try {
      const stallConfig = Number(config.physicsStallMs);
      physicsGuard = installPhysicsGuard(client, {
        stallMs: Number.isFinite(stallConfig) && stallConfig > 0 ? stallConfig : undefined,
        isReady: () => botReady,
        recentApi: () => recentApi,
        onPrevented: payload => {
          if (preventedLogs >= 5) return;
          preventedLogs += 1;
          stderrEvidence('PHYSICS_NONFINITE_PREVENTED', {
            reason: 'nonfinite_bot_state',
            execution_id: currentScope?.id ?? null,
            bad_fields: payload.badFields,
            restored: payload.restored,
            recent_api: (payload.recentApi ?? []).slice(-5),
          });
        },
        onRepeated: stats => {
          stderrEvidence('PHYSICS_NONFINITE_REPEATED', {
            reason: 'nonfinite_bot_state',
            execution_id: currentScope?.id ?? null,
            bad_fields: stats.badFields,
            consecutive: stats.consecutive,
            in_window: stats.inWindow,
            recent_api: (stats.recentApi ?? []).slice(-5),
          });
          if (!resetState) softReset('nonfinite_bot_state', {
            source: 'physics_guard',
            bad_fields: stats.badFields,
            recent_api: (stats.recentApi ?? []).slice(-10),
          });
        },
        onStalled: payload => {
          stderrEvidence('PHYSICS_STALLED', {
            reason: 'physics_stalled',
            execution_id: currentScope?.id ?? null,
            ms_since_tick: payload.msSinceTick,
            ms_since_spawn: payload.msSinceSpawn,
            last_physics_tick_at: payload.lastPhysicsTickAt,
          });
          if (!resetState) softReset('physics_stalled', {
            ms_since_tick: payload.msSinceTick,
            ms_since_spawn: payload.msSinceSpawn,
            last_physics_tick_at: payload.lastPhysicsTickAt,
          });
        },
      });
    } catch (error) {
      stderrEvidence('PHYSICS_GUARD_FAILED', { error: String(error?.message ?? error).slice(0, 500) });
    }
  }
  try {
    findBlocksGuardDispose = installFindBlocksFix(client);
  } catch (error) {
    stderrEvidence('FIND_BLOCKS_GUARD_FAILED', { error: String(error?.message ?? error).slice(0, 300) });
  }
  const emitterMethods = new Set(['on', 'once', 'addListener', 'prependListener', 'prependOnceListener', 'off', 'removeListener', 'removeAllListeners', 'emit']);
  try {
    botListenerDisposers.push(installStopDiggingGuard(client));
    for (const name of Object.keys(client)) if (!emitterMethods.has(name)) instrumentMethod(client, name);
    if (client.pathfinder) {
      instrumentMethod(client.pathfinder, 'goto');
      instrumentMethod(client.pathfinder, 'setGoal');
    }
  } catch (error) {
    stderrEvidence('BOT_INSTRUMENT_FAILED', { error: String(error?.message ?? error).slice(0, 500) });
  }
  for (const event of ['chat', 'whisper', 'death', 'respawn', 'kicked', 'end', 'error']) {
    addBotListener(client, event, (...args) => {
      const wireArgs = (event === 'chat' || event === 'whisper')
        ? [String(args[0] ?? ''), String(args[1] ?? '')]
        : args;
      const encoded = boundedValue(wireArgs, 32768);
      send({ type: 'event', kind: event, payload: encoded.value, payload_truncated: encoded.truncated });
    });
  }
  addBotListener(client, 'end', () => {
    if (intentionalBotQuit || resetState) return;
    softReset('bot_disconnected', { reason: 'bot_end' });
  });
  addBotListener(client, 'kicked', reason => {
    if (intentionalBotQuit || resetState) return;
    softReset('bot_disconnected', { reason: 'kicked', detail: formatReason(reason).slice(0, 500) });
  });
  if (config.chatDelivery === 'program_output') {
    const selfName = String(client.username || config.username || '');
    addBotListener(client, 'chat', (username, message) => {
      const sender = String(username ?? '').slice(0, 64);
      const text = String(message ?? '').slice(0, 4096);
      if (selfName && sender === selfName) return;
      enqueuePendingChat({ system: false, username: sender, message: text });
    });
    addBotListener(client, 'whisper', (username, message) => {
      const sender = String(username ?? '').slice(0, 64);
      const text = String(message ?? '').slice(0, 4096);
      if (selfName && sender === selfName) return;
      enqueuePendingChat({ system: false, username: sender, message: `[whisper] ${text}` });
    });
    addBotListener(client, 'messagestr', (message, messagePosition) => {
      if (messagePosition !== 'system' && messagePosition !== 'game_info') return;
      const text = String(message ?? '').replace(/\s+/g, ' ').trim().slice(0, 512);
      if (!text) return;
      if (/^<[A-Za-z0-9_]{1,16}>\s/.test(text)) return;
      enqueuePendingChat({ system: true, username: '', message: text });
    });
  }
  try { instrumentEmitter(client); } catch {}
  // Pre-existing Mineflayer/Paper failure modes: suppress outgoing movement
  // packets while dead (Paper correction-echo loops) and validate attack
  // targets (invalid_entity_attacked kicks). Both are client-side only.
  try {
    deathMovementGuard = installDeathMovementSuppression(client, {
      onSuppressed: ({ total, name }) => {
        if (movementSuppressedLogs >= 12) return;
        if (total !== 1 && total % 25 !== 0) return;
        movementSuppressedLogs += 1;
        stderrEvidence('DEAD_MOVEMENT_SUPPRESSED', { count: total, packet: name, execution_id: currentScope?.id ?? null });
      },
    });
  } catch (error) {
    stderrEvidence('DEAD_MOVEMENT_GUARD_FAILED', { error: String(error?.message ?? error).slice(0, 300) });
  }
  try {
    attackGuardDispose = installAttackGuard(client, { mode: attackGuardMode });
  } catch (error) {
    stderrEvidence('ATTACK_GUARD_FAILED', { error: String(error?.message ?? error).slice(0, 300) });
  }
  if (config.mode === 'minecraft') {
    try {
      chatGuard = installChatAntiKickGuard(client, {
        mode: attackGuardMode,
        // Match identity-proxy.js allowChatRate (4 msgs / 1000ms) so paced
        // bursts are queued instead of silently dropped on the wire, and run
        // delayed flushes outside any closed execution AsyncLocalStorage scope.
        maxCounter: 80,
        runRaw: fn => scopes.run(undefined, fn),
        onDelayed: ({ total, delayMs, queued }) => {
          if (total !== 1 && total % 10 !== 0) return;
          stderrEvidence('CHAT_ANTI_KICK_PACED', { count: total, delay_ms: delayMs, queued, execution_id: currentScope?.id ?? null });
        },
      });
    } catch (error) {
      stderrEvidence('CHAT_GUARD_FAILED', { error: String(error?.message ?? error).slice(0, 300) });
    }
  }
  if (viewer) { try { viewer.attach(client); } catch (error) { stderrEvidence('VIEWER_ATTACH_FAILED', { error: String(error?.message ?? error).slice(0, 300) }); } }
  return client;
}

async function startBot({ initial = false, reason = null } = {}) {
  const startedAt = Date.now();
  let client = null;
  try {
    client = await createBotClient({ timeoutMs: initial ? SPAWN_TIMEOUT_MS : SOFT_RESET_SPAWN_TIMEOUT_MS });
    installBot(client);
    botReady = true;
  if (initial) {
    try { setupViewer(); } catch (error) {
      stderrEvidence('VIEWER_SETUP_FAILED', { error: String(error?.stack ?? error).slice(0, 800) });
    }
    send({
      type: 'ready',
      snapshot: snapshot(),
      mode: config.mode,
      generation: botGeneration,
      module_policy: modulePolicy(config.lifecycle),
      stability_guards: activeStabilityGuards,
      sandbox: {
        native_filter: process.env.HARNESS_NATIVE_SANDBOX === 'seccomp-v1',
        version: process.env.HARNESS_NATIVE_SANDBOX === 'seccomp-v1' ? 1 : null,
      },
    });
    drainPendingExecutions();
    return client;
  }
  softResetCount += 1;
  const durationMs = Date.now() - startedAt;
  stderrEvidence('SOFT_RESET_READY', {
    reason,
    generation: botGeneration,
    duration_ms: durationMs,
    soft_resets: softResetCount,
    snapshot_position: bot?.entity?.position ?? null,
  });
  send({
    type: 'soft_ready',
    reason,
    generation: botGeneration,
    snapshot: softSnapshot(),
    duration_ms: durationMs,
    soft_resets: softResetCount,
  });
  drainPendingExecutions();
  return client;
  } catch (error) {
    // A replacement client that failed after createBot() must be destroyed:
    // the identity proxy admits one live connection per username, so a leaked
    // login would make every subsequent retry fail with socketClosed.
    try { client?.quit?.(); } catch {}
    try { client?._client?.socket?.destroy?.(); } catch {}
    botReady = false;
    throw error;
  }
}

function softReset(reason, detail = null) {
  if (fatalExitScheduled) return Promise.resolve(null);
  if (!softResetEnabled) {
    fatalExit('Soft reset disabled: ' + String(reason), {
      reason,
      soft_reset_disabled: true,
      detail: boundedDetail(detail),
    });
    return Promise.resolve(null);
  }
  if (resetState) return resetState.promise;
  const decision = rateLimitDecision(softResetTimes, {
    limit: SOFT_RESET_RATE_LIMIT,
    windowMs: SOFT_RESET_RATE_WINDOW_MS,
  });
  if (!decision.allowed) {
    // Keep resetState latched until fatalExit terminates the process so no
    // microtask spam can emit duplicate fatal frames during the 100 ms flush.
    const rejected = Promise.resolve(null);
    resetState = { promise: rejected, reason };
    fatalExit('Soft reset rate limit exceeded (' + SOFT_RESET_RATE_LIMIT + ' in '
      + Math.round(SOFT_RESET_RATE_WINDOW_MS / 1000) + 's): ' + String(reason), { reason });
    return rejected;
  }
  softResetTimes.length = 0;
  softResetTimes.push(...decision.times);
  // Assign resetState sentinel BEFORE calling performSoftReset so any
  // synchronous re-entrant softReset() triggered during completeScope,
  // cleanup, quiesceNativeActions, or oldBot.quit() joins this single-flight
  // promise instead of starting a second concurrent reset.
  let resolveDeferred;
  const deferred = new Promise(resolve => { resolveDeferred = resolve; });
  const state = { promise: deferred, reason };
  resetState = state;
  // The reset may be triggered from a program/AsyncLocalStorage context whose
  // scope is already closed. Run the recovery outside that store: internal
  // Mineflayer timers created from a closed scope would otherwise get an
  // "Execution has ended" fence on every instrumented bot call, and a partially
  // created replacement client would leak its login and block the retries.
  const promise = scopes.run(undefined, () => performSoftReset(reason, detail)).catch(error => {
    stderrEvidence('SOFT_RESET_UNEXPECTED_ERROR', { reason, error: String(error?.stack ?? error).slice(0, 2000) });
    try { send({ type: 'soft_reset_failed', reason, error: String(error?.stack ?? error).slice(0, 4096) }); } catch {}
    fatalExit('Soft reset failed: ' + String(error?.message ?? error), { soft_reset_failed: true, reason });
    return null;
  });
  state.promise = promise;
  const settle = value => {
    if (resetState === state) resetState = null;
    resolveDeferred(value);
    // `performSoftReset`/`startBot` send soft_ready and try to drain while
    // resetState is still held, so that drain is a no-op. Drain again now that
    // the single-flight gate is actually clear; otherwise the next execute
    // (especially the server's post-soft_ready dispatch) would stay queued
    // forever. Fatal paths exit and must not start new work.
    if (!fatalExitScheduled) drainPendingExecutions();
  };
  promise.then(settle, settle);
  return promise;
}

async function performSoftReset(reason, detail) {
  const generation = botGeneration + 1;
  const scope = currentScope;
  const executionId = scope?.id ?? null;
  botReady = false;
  stderrEvidence('SOFT_RESET_START', {
    reason,
    generation,
    execution_id: executionId,
    detail: boundedDetail(detail),
  });
  // 4. Complete the in-flight foreground execution exactly once, before the
  //    soft_reset message, so the server can release or fail it deterministically.
  if (scope && !scope.completed) {
    const error = {
      name: 'SoftResetError',
      message: 'Bot client reset: ' + reason,
      stack: new Error('Bot client reset: ' + reason).stack,
    };
    completeScope(scope, null, error, false, { resetReason: 'soft_reset', forceNeedsReset: false });
  }
  // 5. Close every retained leftover scope (paper leftover_policy allow) and
  //    background job so no program callback can touch the old generation after
  //    the bump. Cleanup keeps the exact "Execution has ended" fencing: closed
  //    scopes make instrumented methods throw.
  let clearedTimers = 0;
  let clearedListeners = 0;
  digOwner = null;
  digOwnerToken = null;
  for (const leftover of [...leftoverScopes]) {
    clearedTimers += leftover.timers.size;
    clearedListeners += leftover.listeners.length;
    try { cleanup(leftover); } catch {}
    leftoverScopes.delete(leftover);
  }
  pendingBackgroundLogs.length = 0;
  pendingBackgroundLogsDropped = 0;
  const detailText = detail && typeof detail === 'object'
    ? String(detail.detail || detail.message || detail.reason || '').replace(/\s+/g, ' ').trim().slice(0, 180)
    : '';
  const resetLabel = detailText && detailText !== String(reason ?? '')
    ? `${String(reason ?? 'reset')}: ${detailText}`
    : String(reason ?? 'reset');
  if (clearedTimers > 0 || clearedListeners > 0) {
    pendingRuntimeNotices.push(
      `[runtime] Bot reconnected (${resetLabel}); ${clearedTimers} background timer(s) and ${clearedListeners} listener(s) were cleared while globalThis values persisted.`
    );
  } else {
    pendingRuntimeNotices.push(
      `[runtime] Bot reconnected (${resetLabel}); prior connection listeners were cleared while globalThis values persisted.`
    );
  }
  while (pendingRuntimeNotices.length > 4) pendingRuntimeNotices.shift();
  for (const job of jobs.values()) {
    if (job.closed) continue;
    try {
      const summary = cleanup(job);
      clearInterval(job.monitor);
      job.closed = true;
      job.status = 'failed';
      send({
        type: 'job_finished',
        job_id: job.jobId,
        execution_id: job.id,
        status: 'failed',
        error: { name: 'SoftResetError', message: 'Bot client reset: ' + reason, stack: '' },
        cleanup: summary,
        result: null,
      });
    } catch {}
  }
  controlOwners.clear();
  goalOwner = null;
  // 6. Quiesce native actions on the old client. Run outside the (now closed)
  //    AsyncLocalStorage scope so the instrumented pathfinder/bot methods do not
  //    reject with "Execution has ended" just because a program scope was active;
  //    native shutdown must still reach the real client.
  try {
    const quiesce = scopes.run(undefined, () => quiesceNativeActions(bot));
    stderrEvidence('SOFT_RESET_QUIESCE', { reason, quiesce });
  } catch {}
  // 7. Announce the reset (server gates its queue on this message).
  send({
    type: 'soft_reset',
    reason,
    generation,
    execution_id: executionId,
    detail: boundedDetail(detail),
  });
  // 8. Disconnect the old client; the identity proxy needs it active=false
  //    before a new login can be admitted. Detach all listeners and null `bot`
  //    before destroying the old socket / clearing intentionalBotQuit so late
  //    events from oldBot can never emit spurious bot_end or trigger a second
  //    softReset against the replacement client.
  const oldBot = bot;
  intentionalBotQuit = true;
  detachBotListeners();
  bot = null;
  botReady = false;
  if (oldBot) {
    try { oldBot.quit?.(); } catch {}
    await waitForBotEnd(oldBot, 3000);
    try { oldBot._client?.socket?.destroy?.(); } catch {}
  }
  intentionalBotQuit = false;
  // Give the identity proxy's single-active-connection slot time to observe the
  // old socket close before the login is retried; otherwise the replacement
  // login is rejected as a duplicate and looks like an immediate socket close.
  await sleep(SOFT_RESET_LOGIN_GRACE_MS);
  // 9. Create the replacement client with bounded retries/backoff.
  let lastError = null;
  for (let attempt = 1; attempt <= SOFT_RESET_ATTEMPTS; attempt += 1) {
    try {
      await startBot({ initial: false, reason });
      return;
    } catch (error) {
      lastError = error;
      stderrEvidence('SOFT_RESET_ATTEMPT_FAILED', {
        reason,
        attempt,
        error: String(error?.message ?? error).slice(0, 400),
      });
      if (attempt < SOFT_RESET_ATTEMPTS) await sleep(SOFT_RESET_RETRY_BACKOFF_MS);
    }
  }
  // 10. Failure is a hard restart: tell the server, then exit.
  stderrEvidence('SOFT_RESET_FAILED', { reason, error: String(lastError?.stack ?? lastError).slice(0, 2000) });
  try { send({ type: 'soft_reset_failed', reason, error: String(lastError?.stack ?? lastError).slice(0, 4096) }); } catch {}
  fatalExit('Soft reset failed: ' + String(lastError?.message ?? lastError), {
    soft_reset_failed: true,
    reason,
  });
}

function failQueuedExecution(message, reason, name = 'WorkerBusyError') {
  if (!message || !message.execution_id) return;
  try {
    send({
      type: 'completed',
      execution_id: message.execution_id,
      result: null,
      error: { name, message: String(reason).slice(0, 500), stack: '' },
      output_truncated: false,
      before: null,
      after: null,
      timed_out: false,
      needs_reset: false,
      reset_reason: 'worker_reset',
      cleanup: null,
    });
  } catch {}
}

function queueExecution(message) {
  pendingExecutions.push(message);
  while (pendingExecutions.length > PENDING_EXECUTION_LIMIT) {
    failQueuedExecution(pendingExecutions.shift(), 'Worker busy during bot reset');
  }
}

function drainPendingExecutions() {
  if (resetState || !botReady || currentScope) return;
  const next = pendingExecutions.shift();
  if (!next) return;
  execute(next).catch(error => fatalExit('Queued execution failed: ' + String(error?.stack ?? error)));
}

function handleAsyncFatal(error, source) {
  const name = String(error?.name ?? error?.constructor?.name ?? 'Error');
  stderrEvidence(source, {
    name,
    message: String(error?.message ?? error).slice(0, 500),
    execution_id: currentScope?.id ?? null,
  });
  // A reset already owns recovery; swallowing avoids a reset->exception->reset
  // recursion (the in-flight reset will either recover or hard-fail).
  if (resetState) return;
  softReset('uncaught:' + name, {
    source,
    message: String(error?.message ?? error).slice(0, 2000),
    stack: String(error?.stack ?? '').slice(0, 4000),
  });
}

function setupViewer() {
  if (viewerSetupDone || config.mode !== 'minecraft') return;
  const viewerPort = Number(process.env.VIEWER_PORT ?? '');
  if (!(Number.isInteger(viewerPort) && viewerPort > 0 && viewerPort < 65536)) return;
  viewerSetupDone = true;
  const bind = process.env.VIEWER_BIND || '127.0.0.1';
  const viewDistance = Math.max(1, Math.min(8, Number(process.env.VIEWER_VIEW_DISTANCE ?? '4') || 4));
  const firstPerson = (process.env.VIEWER_FIRST_PERSON ?? 'true') !== 'false';
  const viewerScript = fileURLToPath(new URL('./viewer-child.cjs', import.meta.url));
  const viewerChunks = new Map();
  let viewerThread = null;
  let viewerStopping = false;
  let viewerRestarts = 0;
  let viewerLastHeartbeat = Date.now();
  let viewerRestartTimer = null;
  let viewerPositionAt = 0;
  let viewerHudAt = 0;
  let viewerSwingCount = 0;
  let viewerVersion = null;
  let repaintTimer = null;
  let dirtyChunkFlushTimer = null;
  let chunkDrainTimer = null;
  const pendingViewerChunkKeys = new Set();
  const dirtyViewerChunks = new Set();
  const viewerEntityAt = new Map();
  const knownItemEntities = new Set();

  function clearChunkDrainTimer() {
    if (chunkDrainTimer) { clearTimeout(chunkDrainTimer); chunkDrainTimer = null; }
  }
  function drainViewerChunks() {
    chunkDrainTimer = null;
    if (viewerStopping || !pendingViewerChunkKeys.size) return;
    let keys = [...pendingViewerChunkKeys];
    if (keys.length > 16 && bot?.entity?.position) {
      const pcx = Math.floor(bot.entity.position.x / 16);
      const pcz = Math.floor(bot.entity.position.z / 16);
      const maxDistSq = (viewDistance + 3) * (viewDistance + 3);
      const scored = [];
      for (const key of keys) {
        const [cx, cz] = key.split(',').map(Number);
        if (!Number.isInteger(cx) || !Number.isInteger(cz)) {
          pendingViewerChunkKeys.delete(key);
          continue;
        }
        const dx = cx - pcx;
        const dz = cz - pcz;
        const dSq = dx * dx + dz * dz;
        if (dSq > maxDistSq) {
          pendingViewerChunkKeys.delete(key);
          continue;
        }
        scored.push([dSq, key]);
      }
      scored.sort((a, b) => a[0] - b[0]);
      keys = scored.map(item => item[1]);
    }
    const batch = keys.slice(0, 2);
    for (const key of batch) {
      pendingViewerChunkKeys.delete(key);
      const [cx, cz] = key.split(',').map(Number);
      if (!Number.isInteger(cx) || !Number.isInteger(cz)) continue;
      try {
        const column = bot?.world?.getColumn?.(cx, cz)
          ?? bot?.world?.getColumnAt?.({ x: cx * 16, y: 0, z: cz * 16 });
        if (!column || typeof column.toJson !== 'function') continue;
        const json = column.toJson();
        viewerChunks.set(key, json);
        if (viewerChunks.size > 1024) viewerChunks.delete(viewerChunks.keys().next().value);
        viewerSend({ type: 'chunk', x: cx, z: cz, json });
      } catch (error) {
        process.stderr.write(`viewer chunk capture failed: ${String(error?.message ?? error).slice(0, 300)}\n`);
      }
    }
    if (pendingViewerChunkKeys.size > 0 && !viewerStopping) {
      chunkDrainTimer = setTimeout(drainViewerChunks, 15);
      chunkDrainTimer.unref?.();
    }
  }
  function enqueueViewerChunkKey(cx, cz) {
    if (!Number.isInteger(cx) || !Number.isInteger(cz)) return;
    const key = `${cx},${cz}`;
    pendingViewerChunkKeys.add(key);
    while (pendingViewerChunkKeys.size > 512) {
      pendingViewerChunkKeys.delete(pendingViewerChunkKeys.values().next().value);
    }
    if (!chunkDrainTimer && !viewerStopping) {
      chunkDrainTimer = setTimeout(drainViewerChunks, 15);
      chunkDrainTimer.unref?.();
    }
  }

  function resolveDroppedItemName(entity) {
    if (!entity || (entity.name !== 'item' && entity.name !== 'Item' && entity.name !== 'item_stack')) return null;
    try {
      if (typeof entity.getDroppedItem !== 'function') return null;
      const item = entity.getDroppedItem();
      return (item && item.name) ? String(item.name) : null;
    } catch {
      return null;
    }
  }

  function viewerSend(message) {
    if (!viewerThread) return;
    try { viewerThread.postMessage(message); } catch { /* restart owns recovery */ }
  }
  function viewerAllEntities() {
    try {
      for (const entity of Object.values(bot?.entities || {})) {
        if (!entity || entity === bot?.entity || !entity.position) continue;
        viewerEntity(entity, true);
      }
    } catch { /* best-effort telemetry */ }
  }
  function viewerSnapshot() {
    const chunks = [];
    for (const [key, json] of viewerChunks) {
      const [x, z] = key.split(',').map(Number);
      chunks.push({ x, z, json });
    }
    viewerSend({ type: 'chunks', chunks });
    viewerPosition(true);
    viewerAllEntities();
  }
  function viewerChunk(pos) {
    if (!pos) return;
    enqueueViewerChunkKey(Math.floor(pos.x / 16), Math.floor(pos.z / 16));
  }
  function viewerAllChunks() {
    try {
      if (typeof bot?.world?.getColumns === 'function') {
        const entries = bot.world.getColumns();
        if (Array.isArray(entries)) {
          for (const entry of entries) {
            if (!entry?.column || typeof entry.column.toJson !== 'function') continue;
            const rawX = entry.chunkX;
            const rawZ = entry.chunkZ;
            if (rawX === null || rawX === undefined || rawX === '' || rawZ === null || rawZ === undefined || rawZ === '') continue;
            const x = Number(rawX);
            const z = Number(rawZ);
            if (!Number.isInteger(x) || !Number.isInteger(z)) continue;
            enqueueViewerChunkKey(x, z);
          }
          return;
        }
      }
      const columns = bot?.world?.async?.columns || bot?.world?.columns || {};
      for (const [key, column] of Object.entries(columns)) {
        if (!column || typeof column.toJson !== 'function') continue;
        const [x, z] = String(key).split(',').map(Number);
        if (!Number.isInteger(x) || !Number.isInteger(z)) continue;
        enqueueViewerChunkKey(x, z);
      }
    } catch (error) { process.stderr.write(`viewer snapshot failed: ${String(error?.message ?? error).slice(0, 300)}\n`); }
  }
  function viewerPosition(force = false) {
    const now = Date.now();
    if (!force && now - viewerPositionAt < 100) return;
    const position = bot?.entity?.position;
    if (!position) return;
    viewerPositionAt = now;
    viewerSend({ type: 'position', pos: { x: position.x, y: position.y, z: position.z }, yaw: bot.entity.yaw, pitch: bot.entity.pitch });
  }
  function viewerEntity(entity, force = false) {
    if (!entity || entity === bot?.entity || !entity.position) return;
    const now = Date.now();
    if (!force && now - (viewerEntityAt.get(entity.id) || 0) < 150) return;
    viewerEntityAt.set(entity.id, now);
    if (viewerEntityAt.size > 256) viewerEntityAt.delete(viewerEntityAt.keys().next().value);
    const droppedItem = resolveDroppedItemName(entity);
    if (droppedItem) {
      knownItemEntities.add(entity.id);
      if (knownItemEntities.size > 256) knownItemEntities.delete(knownItemEntities.values().next().value);
    }
    const payload = {
      id: entity.id,
      name: entity.name,
      pos: { x: entity.position.x, y: entity.position.y, z: entity.position.z },
      yaw: Number.isFinite(entity.yaw) ? entity.yaw : 0,
      pitch: Number.isFinite(entity.pitch) ? entity.pitch : 0,
      width: entity.width,
      height: entity.height,
      username: entity.username,
    };
    if (droppedItem) payload.droppedItem = droppedItem;
    viewerSend({
      type: 'entity',
      entity: payload,
    });
  }
  function viewerHud(force = false) {
    if (!bot || !viewerThread) return;
    const now = Date.now();
    if (!force && now - viewerHudAt < 250) return;
    viewerHudAt = now;
    try {
      const items = bot.inventory?.items?.().map((it) => ({ name: it.name, count: it.count, slot: it.slot })) ?? [];
      const held = bot.heldItem ? { name: bot.heldItem.name, count: bot.heldItem.count, slot: bot.heldItem.slot } : null;
      let openWindow = null;
      if (bot.currentWindow && bot.currentWindow !== bot.inventory) {
        const win = bot.currentWindow;
        const cap = Math.min(54, Number(win.inventoryStart ?? win.slots?.length ?? 0) || 0);
        const winSlots = [];
        for (let idx = 0; idx < cap; idx++) {
          const s = win.slots?.[idx];
          winSlots.push({ slot: idx, item: s ? { name: s.name, count: s.count } : null });
        }
        openWindow = {
          type: String(win.type ?? 'container'),
          title: typeof win.title === 'string' ? win.title.slice(0, 80) : String(win.type ?? 'container'),
          slots: winSlots,
        };
      }
      viewerSend({
        type: 'hud',
        hud: {
          health: typeof bot.health === 'number' ? Math.round(bot.health * 10) / 10 : null,
          food: typeof bot.food === 'number' ? Math.round(bot.food) : null,
          dimension: bot.game?.dimension ?? 'overworld',
          xpLevel: typeof bot.experience?.level === 'number' ? bot.experience.level : 0,
          xpProgress: typeof bot.experience?.progress === 'number' ? bot.experience.progress : 0,
          quickBarSlot: typeof bot.quickBarSlot === 'number' ? bot.quickBarSlot : 0,
          heldItem: held,
          swingCount: viewerSwingCount,
          timeOfDay: typeof bot.time?.timeOfDay === 'number' ? Math.round(bot.time.timeOfDay) : null,
          isRaining: Boolean(bot.isRaining),
          isSneaking: Boolean(bot.entity?.crouching || bot.controlState?.sneak),
          viewDistance,
          inventory: items,
          openWindow,
        },
      });
    } catch { /* read-only HUD telemetry must never impact bot */ }
  }
  function flushDirtyViewerChunks() {
    dirtyChunkFlushTimer = null;
    if (!dirtyViewerChunks.size) return;
    const pending = [...dirtyViewerChunks];
    dirtyViewerChunks.clear();
    for (const key of pending) {
      const [cx, cz] = key.split(',').map(Number);
      if (!Number.isInteger(cx) || !Number.isInteger(cz)) continue;
      enqueueViewerChunkKey(cx, cz);
    }
  }
  function viewerBlockUpdate(oldBlock, newBlock) {
    if (!newBlock || !newBlock.position) return;
    const stateId = Number.isInteger(newBlock.stateId) ? newBlock.stateId : ((newBlock.type << 4) | (newBlock.metadata || 0));
    viewerSend({ type: 'blockUpdate', block: { pos: { x: newBlock.position.x, y: newBlock.position.y, z: newBlock.position.z }, stateId } });
    const cx = Math.floor(newBlock.position.x / 16);
    const cz = Math.floor(newBlock.position.z / 16);
    if (Number.isInteger(cx) && Number.isInteger(cz)) {
      dirtyViewerChunks.add(`${cx},${cz}`);
      if (!dirtyChunkFlushTimer) {
        dirtyChunkFlushTimer = setTimeout(flushDirtyViewerChunks, 5000);
        dirtyChunkFlushTimer.unref?.();
      }
    }
  }
  function viewerStart() {
    if (viewerStopping) return;
    if (viewerRestartTimer) { clearTimeout(viewerRestartTimer); viewerRestartTimer = null; }
    viewerVersion = bot?.version ?? viewerVersion;
    const config = { port: viewerPort, bind, viewDistance, firstPerson, version: viewerVersion };
    let thread;
    try {
      thread = new Worker(viewerScript, {
        workerData: config,
        resourceLimits: { maxOldGenerationSizeMb: 512, maxYoungGenerationSizeMb: 64 },
      });
    } catch (error) {
      process.stderr.write(`viewer thread spawn failed: ${String(error?.message ?? error).slice(0, 500)}\n`);
      viewerScheduleRestart();
      return;
    }
    viewerThread = thread;
    viewerLastHeartbeat = Date.now();
    thread.on('message', (message) => {
      if (!message || typeof message !== 'object') return;
      if (message.type === 'viewer_heartbeat') { viewerLastHeartbeat = Date.now(); return; }
      if (message.type === 'viewer_ready') {
        viewerAllChunks();
        viewerSnapshot();
        send({ type: 'viewer_started', port: viewerPort, bind, first_person: firstPerson, isolated: true, restarts: viewerRestarts });
        return;
      }
      if (message.type === 'viewer_fatal' || message.type === 'viewer_warning') {
        process.stderr.write(`viewer ${message.type}: ${String(message.error).slice(0, 800)}\n`);
      }
    });
    thread.on('error', (error) => {
      process.stderr.write(`viewer thread error: ${String(error?.stack ?? error).slice(0, 1000)}\n`);
    });
    thread.on('exit', (code) => {
      if (viewerThread === thread) viewerThread = null;
      if (viewerStopping) return;
      process.stderr.write(`viewer thread exited code=${code}; restarting\n`);
      viewerScheduleRestart();
    });
  }
  function viewerScheduleRestart() {
    if (viewerStopping || viewerRestartTimer) return;
    viewerRestarts++;
    const delay = Math.min(5000, 500 + viewerRestarts * 250);
    viewerRestartTimer = setTimeout(() => { viewerRestartTimer = null; viewerStart(); }, delay);
  }
  let viewerClientDisposers = [];
  function detachViewerClient() {
    for (const dispose of viewerClientDisposers.splice(0)) {
      try { dispose(); } catch {}
    }
    pendingViewerChunkKeys.clear();
    clearChunkDrainTimer();
  }
  function viewerStop() {
    viewerStopping = true;
    detachViewerClient();
    if (viewerRestartTimer) { clearTimeout(viewerRestartTimer); viewerRestartTimer = null; }
    if (repaintTimer) { clearTimeout(repaintTimer); repaintTimer = null; }
    if (dirtyChunkFlushTimer) { clearTimeout(dirtyChunkFlushTimer); dirtyChunkFlushTimer = null; }
    dirtyViewerChunks.clear();
    const thread = viewerThread; viewerThread = null;
    if (thread) {
      try { thread.postMessage({ type: 'shutdown' }); } catch {}
      const killTimer = setTimeout(() => { thread.terminate().catch(() => {}); }, 500);
      killTimer.unref?.();
      thread.once('exit', () => clearTimeout(killTimer));
    }
  }
  function scheduleRepaint(delayMs = 50) {
    if (repaintTimer) return;
    repaintTimer = setTimeout(() => {
      repaintTimer = null;
      try { viewerAllChunks(); viewerSnapshot(); } catch {}
    }, delayMs);
    repaintTimer.unref?.();
  }
  function attach(client) {
    // A new bot generation replaces the connection under the same viewer
    // thread: drop the stale chunk cache and re-register all hooks so the
    // existing viewer repaints from the new client. The thread itself is only
    // restarted on exit/heartbeat-timeout, not on a soft reset.
    detachViewerClient();
    viewerChunks.clear();
    viewerEntityAt.clear();
    knownItemEntities.clear();
    dirtyViewerChunks.clear();
    if (dirtyChunkFlushTimer) { clearTimeout(dirtyChunkFlushTimer); dirtyChunkFlushTimer = null; }
    viewerSend({ type: 'resetEntities' });
    const previousVersion = viewerVersion;
    viewerVersion = client?.version ?? viewerVersion;
    // The pinned MC version never changes across generations, but a version
    // change would need a fresh viewer thread (its workerData is immutable).
    if (previousVersion && viewerVersion && previousVersion !== viewerVersion && viewerThread) {
      try { viewerThread.terminate().catch(() => {}); } catch {}
    }
    const addViewerListener = (event, handler, once = false) => {
      const guarded = (...args) => {
        if (client !== bot) return;
        return handler(...args);
      };
      if (once) client.once(event, guarded);
      else client.on(event, guarded);
      viewerClientDisposers.push(() => { try { client.removeListener(event, guarded); } catch {} });
    };
    addViewerListener('chunkColumnLoad', viewerChunk);
    addViewerListener('move', () => viewerPosition());
    addViewerListener('entitySpawn', (entity) => viewerEntity(entity, true));
    addViewerListener('entityMoved', viewerEntity);
    addViewerListener('entityUpdate', (entity) => {
      if (!entity || entity.id === undefined) return;
      if ((entity.name === 'item' || entity.name === 'Item' || entity.name === 'item_stack') && !knownItemEntities.has(entity.id)) {
        viewerEntity(entity, true);
      }
    });
    addViewerListener('entityGone', (entity) => {
      if (!entity || entity.id === undefined) return;
      knownItemEntities.delete(entity.id);
      viewerSend({ type: 'entity', entity: { id: entity.id, delete: true } });
    });
    addViewerListener('blockUpdate', viewerBlockUpdate);
    addViewerListener('health', () => viewerHud());
    addViewerListener('heldItemChanged', () => viewerHud(true));
    addViewerListener('windowOpen', () => viewerHud(true));
    addViewerListener('windowClose', () => viewerHud(true));
    addViewerListener('entitySwingArm', (entity) => {
      if (entity && bot?.entity && entity.id === bot.entity.id) { viewerSwingCount += 1; viewerHud(); }
    });
    if (client?.inventory?.on) {
      const onSlot = () => { if (client === bot) viewerHud(); };
      client.inventory.on('updateSlot', onSlot);
      viewerClientDisposers.push(() => { try { client.inventory.removeListener('updateSlot', onSlot); } catch {} });
    }
    viewerHud(true);
    // The new client is already spawned when the worker installs it; request a
    // fresh repaint shortly after chunks start decoding.
    scheduleRepaint(50);
    addViewerListener('chunkColumnLoad', () => scheduleRepaint(25), true);
  }
  viewer = { attach, detach: detachViewerClient, stop: viewerStop };
  // The initial bot was installed before the viewer existed, so attach it here;
  // later generations are attached from installBot(). A generation's listeners
  // live on its own client object, so a soft reset never double-registers them.
  try { attach(bot); } catch (error) {
    stderrEvidence('VIEWER_ATTACH_FAILED', { error: String(error?.message ?? error).slice(0, 300) });
  }
  process.on('exit', viewerStop);
  process.on('SIGTERM', () => { viewerStop(); process.exit(0); });
  let viewerPosTicks = 0;
  const viewerPositionTimer = setInterval(() => {
    viewerPosition();
    viewerPosTicks += 1;
    if (viewerPosTicks % 4 === 0) viewerHud();
  }, 250);
  viewerPositionTimer.unref?.();
  const viewerHealthTimer = setInterval(() => {
    if (!viewerThread || viewerStopping) return;
    if (Date.now() - viewerLastHeartbeat > 15000) {
      process.stderr.write('viewer heartbeat timeout; restarting thread\n');
      viewerThread.terminate().catch(() => {});
    }
  }, 5000);
  viewerHealthTimer.unref?.();
  viewerStart();
}

function startBotStateGuard() {
  // One 500 ms guard interval for the whole process (never per generation).
  // It reads the current global bot and resets per-generation recovery state
  // whenever the client generation changes. It tries restoring the last finite
  // state first and only escalates to an in-process soft reset when the state
  // stays nonfinite for 3 checks (~1.5 s).
  if (config.mode !== 'minecraft' || !physicsGuardEnabled) return;
  let hadFinite = false;
  let lastGoodState = null;
  let nonfiniteChecks = 0;
  let guardGeneration = botGeneration;
  let evidenceLogged = 0;
  const timer = setInterval(() => {
    try {
      if (guardGeneration !== botGeneration) {
        guardGeneration = botGeneration;
        hadFinite = false;
        lastGoodState = null;
        nonfiniteChecks = 0;
      }
      const entity = bot && bot.entity;
      const position = entity && entity.position;
      if (!position) return;
      const state = physicsClientState(entity);
      if (physicsStateIsFinite(state)) {
        hadFinite = true;
        lastGoodState = state;
        nonfiniteChecks = 0;
        return;
      }
      if (!hadFinite) return;
      nonfiniteChecks += 1;
      if (evidenceLogged < 5) {
        evidenceLogged += 1;
        stderrEvidence('NONFINITE_BOT_STATE', {
          event: 'NONFINITE_BOT_STATE',
          agent: config.username,
          execution_id: currentScope?.id ?? null,
          bad_fields: physicsNonfiniteFields(state),
          position: { x: summarizeArg(position.x), y: summarizeArg(position.y), z: summarizeArg(position.z) },
          yaw_pitch: [summarizeArg(entity.yaw), summarizeArg(entity.pitch)],
          velocity: { x: summarizeArg(entity.velocity?.x), y: summarizeArg(entity.velocity?.y), z: summarizeArg(entity.velocity?.z) },
          last_good: lastGoodState ? { pos: lastGoodState.pos, yaw: lastGoodState.yaw, pitch: lastGoodState.pitch } : null,
          source_guard: 'state_guard',
          check: nonfiniteChecks,
          physics_present: Boolean(bot.physics),
          physics_enabled: bot.physicsEnabled,
          uptime_s: Math.round(process.uptime()),
          rss_bytes: process.memoryUsage().rss,
        });
      }
      if (lastGoodState) restoreEntityPhysicsState(entity, lastGoodState);
      if (nonfiniteChecks >= 3) {
        nonfiniteChecks = 0;
        if (!resetState) {
          softReset('nonfinite_bot_state', {
            source: 'state_guard',
            bad_fields: physicsNonfiniteFields(state),
            recent_api: recentApi.slice(-10),
          });
        }
      }
    } catch { /* the final backstop must never throw */ }
  }, 500);
  timer.unref?.();
}

class FakeVec3 {
  constructor(x = 0, y = 0, z = 0) { this.x = x; this.y = y; this.z = z; }
  clone() { return new FakeVec3(this.x, this.y, this.z); }
  offset(dx, dy, dz) { return new FakeVec3(this.x + dx, this.y + dy, this.z + dz); }
  floored() { return new FakeVec3(Math.floor(this.x), Math.floor(this.y), Math.floor(this.z)); }
  distanceTo(other) {
    const dx = this.x - other.x;
    const dy = this.y - other.y;
    const dz = this.z - other.z;
    return Math.sqrt(dx * dx + dy * dy + dz * dz);
  }
  set(x, y, z) { this.x = x; this.y = y; this.z = z; return this; }
}

function makeFakeBot() {
  const fake = new EventEmitter();
  fake.username = config.username;
  fake.isAlive = true;
  fake.physicsEnabled = true;
  fake._client = { _fakeProtocol: true };
  fake.physics = { _fakePhysics: true };
  fake.entity = { id: 1, name: 'player', type: 'player', position: new FakeVec3(0, 64, 0), velocity: new FakeVec3(0, 0, 0) };
  fake.entities = {
    1: fake.entity,
    2: { id: 2, name: 'zombie', type: 'mob', position: new FakeVec3(2, 64, 0), velocity: new FakeVec3(0, 0, 0), metadata: [] },
    3: { id: 3, name: 'ender_dragon', type: 'mob', position: new FakeVec3(10, 70, 0), velocity: new FakeVec3(0, 0, 0), metadata: Object.assign([], { 9: 200, 16: 3 }) },
  };
  fake.players = { [config.username]: { username: config.username, entity: fake.entity } };
  fake.nearestEntity = (filter) => Object.values(fake.entities).find(e => e !== fake.entity && (!filter || filter(e))) ?? null;
  fake.attack = (entity) => entity;
  fake.health = 20;
  fake.food = 20;
  fake.inventory = { items: () => [] };
  fake.controlState = {};
  fake.clearControlStates = () => { fake.controlState = {}; };
  fake.setControlState = (name, value) => { fake.controlState[name] = value; };
  fake.pathfinder = { setGoal: () => {}, goto: async () => {}, isMoving: () => false };
  fake.chat = (message) => send({ type: 'fake_chat_broadcast', username: fake.username, message: String(message).slice(0, 4096) });
  fake.whisper = () => {};
  fake.targetDigBlock = null;
  let fakeDigReject = null;
  const fakeNoop = () => {};
  fake.stopDigging = fakeNoop;
  fake.dig = (block) => new Promise((resolve, reject) => {
    if (block?.obstructed) {
      reject(new Error('Block not in view'));
      return;
    }
    if (fake.targetDigBlock) fake.stopDigging();
    fake.targetDigBlock = block ?? { name: 'stone' };
    fakeDigReject = reject;
    fake.stopDigging = () => {
      if (!fake.targetDigBlock) return;
      fake.targetDigBlock = null;
      const cancel = fakeDigReject;
      fakeDigReject = null;
      fake.stopDigging = fakeNoop;
      cancel?.(new Error('Digging aborted'));
    };
    const timer = setTimeout(() => {
      if (fakeDigReject !== reject) return;
      fake.targetDigBlock = null;
      fakeDigReject = null;
      fake.stopDigging = fakeNoop;
      resolve();
    }, Number(block?.digMs) || 5000);
    timer.unref?.();
  });
  fake.fake = {
    mode: 'fake',
    wait: (ms) => new Promise(resolve => setTimeout(() => resolve('fake_wait_done'), ms)),
    never: () => new Promise(() => {}),
    moveEntity: (id, x, y, z, replace = false) => {
      const target = fake.entities[id];
      if (!target) return false;
      if (replace) target.position = new FakeVec3(x, y, z);
      else target.position.set(x, y, z);
      return true;
    },
    setEntityMetadata: (id, index, value) => {
      const target = fake.entities[id];
      if (!target || !Array.isArray(target.metadata)) return false;
      target.metadata[index] = value;
      return true;
    },
    despawnEntity: (id) => {
      if (!(id in fake.entities)) return false;
      delete fake.entities[id];
      return true;
    },
    spawnEntity: (entity) => {
      if (!entity || !Number.isInteger(entity.id)) return false;
      const spawned = { ...entity };
      if (spawned.position && !(spawned.position instanceof FakeVec3)) {
        spawned.position = new FakeVec3(spawned.position.x, spawned.position.y, spawned.position.z);
      }
      if (spawned.velocity && !(spawned.velocity instanceof FakeVec3)) {
        spawned.velocity = new FakeVec3(spawned.velocity.x, spawned.velocity.y, spawned.velocity.z);
      }
      fake.entities[spawned.id] = spawned;
      return true;
    },
  };
  instrumentMethod(fake.fake, 'wait');
  instrumentMethod(fake.fake, 'never');
  return fake;
}

function snapshot() {
  return serialize({ mode: config.mode, username: bot?.username, position: bot?.entity?.position,
    health: bot?.health, food: bot?.food, dimension: bot?.game?.dimension,
    inventory: bot?.inventory?.items().map(item => ({ name: item.name, count: item.count, slot: item.slot })) ?? [] },
  Math.min(effectiveResultLimit, 262144));
}

const timerAPI = {};
function maybeReclaimLeftoverScope(scope) {
  if (!scope || scope === currentScope || scope.closed) return;
  if (!leftoverScopes.has(scope)) return;
  const isEmpty = (s) => (
    !s.actions.size
    && !s.timers.size
    && !s.listeners.length
    && (!s.abortControllers || !s.abortControllers.size)
  );
  if (!isEmpty(scope)) return;
  if (leftoverPolicy) {
    // Never mark scope.closed = true on transient emptiness under Paper §4:
    // async daemons waiting on microtasks after `await sleep(...)` or
    // `await bot.*` resume with the same AsyncLocalStorage scope.
    if (scope._reclaimPending) return;
    scope._reclaimPending = true;
    const imm = setImmediate(() => {
      scope._reclaimPending = false;
      if (scope !== currentScope && !scope.closed && isEmpty(scope)) {
        leftoverScopes.delete(scope);
      }
    });
    imm.unref?.();
    return;
  }
  scope.closed = true;
  leftoverScopes.delete(scope);
}
for (const [name, start, stop] of [
  ['setTimeout', setTimeout, clearTimeout], ['setInterval', setInterval, clearInterval],
  ['setImmediate', setImmediate, clearImmediate],
]) {
  timerAPI[name] = (callback, ...args) => {
    const scope = scopes.getStore();
    if (!scope || scope.closed) throw new Error('Timers require an active execution');
    if (scope.completed && leftoverPolicy && !leftoverScopes.has(scope)) retainLeftover(scope);
    let handle;
    handle = start((...values) => scopes.run(scope, () => {
      if (name !== 'setInterval') {
        scope.timers.delete(handle);
        timerOwners.delete(handle);
      }
      if (scope.closed) return;
      const isBackground = Boolean(scope.completed && (leftoverScopes.has(scope) || leftoverPolicy));
      if (!isBackground) {
        try {
          trackPromise(scope, callback(...values));
        } catch (err) {
          emitScopedLogLine(scope, 'error', `[timer error] ${safeString(err?.message ?? err).slice(0, 240)}`);
        }
        return;
      }
      bgCallbackFlag.run(true, () => {
        try {
          trackPromise(scope, callback(...values));
        } catch (err) {
          recordBackgroundLog(`[timer error] ${safeString(err?.message ?? err).slice(0, 200)}`);
        } finally {
          maybeReclaimLeftoverScope(scope);
        }
      });
    }), ...args);
    scope.timers.set(handle, stop);
    timerOwners.set(handle, scope);
    return handle;
  };
}
for (const [name, stop] of [['clearTimeout', clearTimeout], ['clearInterval', clearInterval], ['clearImmediate', clearImmediate]]) {
  timerAPI[name] = (handle) => {
    const owner = timerOwners.get(handle) ?? scopes.getStore();
    timerOwners.delete(handle);
    if (owner) {
      owner.timers.delete(handle);
      maybeReclaimLeftoverScope(owner);
    }
    stop(handle);
  };
}

const nodeGlobals = {
  Buffer,
  URL,
  URLSearchParams,
  TextEncoder,
  TextDecoder,
  AbortController,
  AbortSignal,
  Event,
  EventTarget,
  performance,
  queueMicrotask,
  structuredClone,
  atob,
  btoa,
  crypto: globalThis.crypto,
};
const context = vm.createContext({ ...nodeGlobals, ...timerAPI, console: scopedLogger(), globals: Object.create(null) });
context.global = context;
if (config.paperSingleProgram !== true) {
  // Legacy non-paperSingleProgram mode exposes `jobs` and `isCancelled` on the
  // VM global object (not as formal wrapper parameters) so agent code defining
  // `const isCancelled = () => ...` or `let jobs = ...` never hits SyntaxError.
  Object.defineProperty(context, 'jobs', {
    value: jobAPI,
    writable: true,
    configurable: true,
    enumerable: false,
  });
  Object.defineProperty(context, 'isCancelled', {
    value: () => Boolean(scopes.getStore()?.cancelled || scopes.getStore()?.closed),
    writable: true,
    configurable: true,
    enumerable: false,
  });
}
let syncSpinStartMs = 0;
let syncSpinResetQueued = false;
function resetSyncSpinGuard() {
  syncSpinStartMs = 0;
  syncSpinResetQueued = false;
}
const mcWindowCheck = () => {
  const active = scopes.getStore();
  if (!active) return;
  const isBgCallback = Boolean(bgCallbackFlag.getStore());
  if (active.cancelled && config.paperSingleProgram === true && !isBgCallback) {
    const error = new Error('Cancelled by caller');
    error.name = 'CancelledError';
    error.code = 'ERR_EXECUTION_CANCELLED';
    throw error;
  }
  if (active.aborted && config.paperSingleProgram === true && !isBgCallback) {
    const error = new Error('Program exceeded its deadline inside a loop');
    error.name = 'TimeoutError';
    error.code = 'ERR_EXECUTION_DEADLINE';
    throw error;
  }
  const now = performance.now();
  if (maxSyncBlockMs > 0) {
    if (!syncSpinResetQueued) {
      syncSpinStartMs = now;
      syncSpinResetQueued = true;
      const imm = setImmediate(resetSyncSpinGuard);
      imm.unref?.();
    } else if (syncSpinStartMs > 0 && now - syncSpinStartMs > maxSyncBlockMs) {
      resetSyncSpinGuard();
      const error = new Error(
        `Program blocked the event loop synchronously for over ${maxSyncBlockMs} ms without yielding; await a timer or async call inside loops`,
      );
      error.name = 'EventLoopBlockedError';
      error.code = 'ERR_SYNC_EVENT_LOOP_BLOCK';
      throw error;
    }
  }
  if (!currentScope || active !== currentScope || active.aborted) return;
  if (active.checkDeadline && now > active.checkDeadline) {
    const error = new Error('Program exceeded its deadline inside a loop');
    error.name = 'TimeoutError';
    error.code = 'ERR_EXECUTION_DEADLINE';
    throw error;
  }
};
let pendingInvoke = null;
const invokePending = () => {
  const call = pendingInvoke;
  pendingInvoke = null;
  if (typeof call !== 'function') return undefined;
  return call();
};
const INVOKE_KEY = '__mcInternalInvoke_' + randomUUID().replace(/-/g, '');
// Lock internal loop-guard and invocation hooks non-writable/non-configurable
// at context creation time so agent code tampering with globalThis (including
// Object.freeze(globalThis) or defining non-writable __paperInvoke) cannot
// disable loop checks or brick subsequent executions.
Object.defineProperty(context, '__mcWindowCheck', {
  value: mcWindowCheck,
  writable: false,
  configurable: false,
  enumerable: false,
});
Object.defineProperty(context, INVOKE_KEY, {
  value: invokePending,
  writable: false,
  configurable: false,
  enumerable: false,
});
function hooksIntact() {
  try {
    const checkDesc = Object.getOwnPropertyDescriptor(context, '__mcWindowCheck');
    const invokeDesc = Object.getOwnPropertyDescriptor(context, INVOKE_KEY);
    return checkDesc?.value === mcWindowCheck && invokeDesc?.value === invokePending;
  } catch {
    return false;
  }
}
// vm is used for persistent JavaScript globals, never as a security boundary.
const allowedModules = new Set(modulePolicy(config.lifecycle).allowed);
const subpathAllowedPackages = new Set([
  ...GAME_MODULES,
  ...(config.lifecycle === 'paper_aligned' ? ['mineflayer', ...PAPER_GAME_PACKAGES] : []),
]);
const SUBPATH_MODULE_RE = /^[a-z0-9._-]+\/[a-zA-Z0-9._\/-]+$/;
const requireAllowed = (name) => {
  if (!allowedModules.has(name)) {
    const isSafeSubpath = typeof name === 'string'
      && SUBPATH_MODULE_RE.test(name)
      && !name.includes('\\')
      && !name.includes('\0')
      && !name.split('/').includes('..')
      && subpathAllowedPackages.has(name.split('/')[0]);
    if (!isSafeSubpath) throw new Error(`Module is not enabled: ${name}`);
  }
  const loaded = nativeRequire(name);
  if (name === 'fs' || name === 'node:fs') return readOnlyFs(loaded);
  if (name === 'fs/promises' || name === 'node:fs/promises') return readOnlyFs(loaded);
  if (name === 'timers' || name === 'node:timers') {
    return { ...loaded, ...timerAPI, promises: wrapTimersPromises(loaded.promises) };
  }
  if (name === 'timers/promises' || name === 'node:timers/promises') {
    return wrapTimersPromises(loaded);
  }
  return loaded;
};

function wrapTimersPromises(mod) {
  if (!mod || typeof mod !== 'object') return mod;
  const bindSignal = (scope, options) => {
    const controller = new AbortController();
    scope.abortControllers.add(controller);
    const external = options?.signal;
    const onExternalAbort = () => controller.abort(external.reason);
    if (external) {
      if (external.aborted) controller.abort(external.reason);
      else external.addEventListener('abort', onExternalAbort, { once: true });
    }
    const release = () => {
      scope.abortControllers.delete(controller);
      if (external) try { external.removeEventListener('abort', onExternalAbort); } catch {}
      maybeReclaimLeftoverScope(scope);
    };
    return { opts: { ...(options || {}), signal: controller.signal }, release };
  };
  return {
    ...mod,
    setTimeout(delay, value, options) {
      const scope = scopes.getStore();
      if (!scope || scope.closed) return Promise.reject(new Error('Timers require an active execution'));
      const { opts, release } = bindSignal(scope, options);
      const p = mod.setTimeout(delay, value, opts);
      p.then(release, release);
      return trackPromise(scope, p);
    },
    setImmediate(value, options) {
      const scope = scopes.getStore();
      if (!scope || scope.closed) return Promise.reject(new Error('Timers require an active execution'));
      const { opts, release } = bindSignal(scope, options);
      const p = mod.setImmediate(value, opts);
      p.then(release, release);
      return trackPromise(scope, p);
    },
    setInterval(delay, value, options) {
      const scope = scopes.getStore();
      if (!scope || scope.closed) throw new Error('Timers require an active execution');
      const { opts, release } = bindSignal(scope, options);
      const iter = mod.setInterval(delay, value, opts);
      const origReturn = typeof iter?.return === 'function' ? iter.return.bind(iter) : null;
      const origThrow = typeof iter?.throw === 'function' ? iter.throw.bind(iter) : null;
      const origNext = typeof iter?.next === 'function' ? iter.next.bind(iter) : null;
      return {
        [Symbol.asyncIterator]() { return this; },
        async next(...a) {
          try {
            const res = await origNext(...a);
            if (res?.done) release();
            return res;
          } catch (err) {
            release();
            throw err;
          }
        },
        async return(...a) { release(); return origReturn ? origReturn(...a) : { value: undefined, done: true }; },
        async throw(...a) { release(); return origThrow ? origThrow(...a) : Promise.reject(a[0]); },
      };
    },
  };
}

function retainLeftover(scope) {
  if (!scope || scope.closed) return;
  if (!scope.actions.size && !scope.timers.size && !scope.listeners.length && (!scope.abortControllers || !scope.abortControllers.size)) {
    if (!leftoverPolicy) {
      scope.closed = true;
    }
    leftoverScopes.delete(scope);
    return;
  }
  leftoverScopes.add(scope);
  if (leftoverScopes.size > (config.maxLeftoverScopes ?? 256)) {
    const oldest = leftoverScopes.values().next().value;
    leftoverScopes.delete(oldest);
    if (oldest) cleanup(oldest);
  }
}

async function execute(message) {
  // The server can race the next execute against soft_reset/soft_ready; queue
  // it instead of throwing "Worker already executing" so no execution is lost
  // to a reset boundary. Queue draining happens after ready/completion.
  if (resetState || !botReady || currentScope) { queueExecution(message); return; }
  const scope = makeScope(message.execution_id);
  currentScope = scope;
  try {
    scope.sourceHash = createHash('sha256').update(String(message.source ?? '')).digest('hex').slice(0, 16);
    scope.sourceHead = String(message.source ?? '').replace(/\s+/g, ' ').slice(0, 300);
  } catch {}
  try { scope.before = safeSnapshot(); } catch { scope.before = null; }
  scope.deadline = performance.now() + (Number(message.timeout_ms) || 60000);
  scope.checkDeadline = scope.deadline - Math.min(150, (Number(message.timeout_ms) || 60000) / 10);
  const logger = scopedLogger();
  let result;
  let error;
  let timedOut = false;
  let stoppedMotion = null;
  try {
    const guardedSource = instrumentLoopDeadlines(message.source, {
      // The injector fails safe (returns the original source) rather than
      // rejecting a valid program. Surface the fallback for observability.
      onFallback: reason => stderrEvidence('LOOP_GUARD_FALLBACK', { reason, execution_id: scope.id }),
    });
    if (!hooksIntact()) {
      fatalExit('VM internal execution hooks tampered or corrupted');
      return;
    }
    const fn = vm.runInContext(`(async function(bot, require, console, globalThis) {\n${guardedSource}\n})`, context,
      { filename: `execution-${scope.id}.js` });
    // Enforce the synchronous portion of the program inside V8's interruptible
    // vm watchdog. This interrupts pure `while(true){}` loops before the HTTP
    // timeout without killing the worker/globals. A CPU loop after an `await`
    // still falls back to the supervisor's abort grace.
    const syncBudget = Math.max(10, Math.min(Number(message.timeout_ms) || 60000,
      (Number(message.timeout_ms) || 60000) - 100));
    resetSyncSpinGuard();
    pendingInvoke = () => fn(agentBot ?? bot, requireAllowed, logger, context);
    try {
      result = await scopes.run(scope, () => vm.runInContext(`${INVOKE_KEY}()`, context, { timeout: syncBudget }));
    } catch (caught) {
      if (caught && (caught.code === 'ERR_SCRIPT_EXECUTION_TIMEOUT' || caught.code === 'ERR_EXECUTION_DEADLINE')) {
        timedOut = true;
        error = { name: 'TimeoutError', message: caught.message || 'Program exceeded its deadline' };
        if (!scope.aborted && config.paperSingleProgram === true && leftoverPolicy) {
          stoppedMotion = stopScopeMotion(scope);
          if (scope.actions.size > 0 || scope.timers.size > 0) {
            pendingRuntimeNotices.push(
              `[runtime] Previous execution timed out with ${scope.actions.size} pending action(s) and ${scope.timers.size} timer(s) still active; its movement controls were stopped, while unguarded async callbacks may continue.`
            );
            while (pendingRuntimeNotices.length > 4) pendingRuntimeNotices.shift();
          }
        }
      } else {
        error = errorValue(caught);
      }
    } finally {
      resetSyncSpinGuard();
      pendingInvoke = null;
    }
  } catch (caught) {
    error = errorValue(caught);
  }
  // A timed-out execution was detached by the supervisor. Its leftover work
  // keeps running, but this invocation must not emit a second completion.
  const externallyAborted = Boolean(scope.aborted);
  if (timedOut && config.paperSingleProgram === true && leftoverPolicy) {
    scope.aborted = true;
  }
  if (externallyAborted) {
    retainLeftover(scope);
    drainPendingExecutions();
    return;
  }
  completeScope(scope, result, error, timedOut, { motion: stoppedMotion });
  drainPendingExecutions();
}

function drainTailNotices(scope, { skipRuntimeNotices = false } = {}) {
  // Emit [chat]/[game]/[runtime]/[bg] at the TAIL of program output with
  // priority=true so Pi's bash truncateTail (last 50 KB / 2,000 lines) and
  // verbose script stdout never silently clip teammate messages or deaths.
  drainPendingChat(line => emitScopedLogLine(scope, 'log', line, false, { priority: true }));
  if (!skipRuntimeNotices && pendingRuntimeNotices.length) {
    for (const notice of pendingRuntimeNotices.splice(0)) {
      emitScopedLogLine(scope, 'log', notice, false, { priority: true });
    }
  }
  if (pendingBackgroundLogs.length || pendingBackgroundLogsDropped) {
    const drained = pendingBackgroundLogs.splice(0);
    let omitted = pendingBackgroundLogsDropped;
    pendingBackgroundLogsDropped = 0;
    const kept = [];
    let usedBytes = 0;
    for (let i = drained.length - 1; i >= 0; i -= 1) {
      const item = drained[i];
      const suffix = item.count > 1 ? ' (x' + item.count + ')' : '';
      const line = '[bg] ' + item.message + suffix;
      const lineBytes = Buffer.byteLength(line, 'utf8') + 1;
      const fitsBytes = kept.length === 0 || (usedBytes + lineBytes <= MAX_BACKGROUND_LOG_BYTES);
      if (fitsBytes) {
        kept.push(line);
        usedBytes += lineBytes;
      } else {
        omitted += item.count || 1;
      }
    }
    if (omitted > 0) {
      emitScopedLogLine(scope, 'log', '[bg] (... ' + omitted + ' earlier background log(s) omitted)', false, { priority: true });
    }
    for (let i = kept.length - 1; i >= 0; i -= 1) {
      emitScopedLogLine(scope, 'log', kept[i], false, { priority: true });
    }
  }
}

function completeScope(scope, result, error, timedOut, options = {}) {
  if (scope.completed) return;
  flushRepeatedLog(scope);
  if (!options.skipTailNotices) {
    drainTailNotices(scope, { skipRuntimeNotices: timedOut });
  }
  scope.completed = true;
  if (currentScope === scope) currentScope = null;
  const unfinishedActions = scope.actions.size;
  const moving = Object.values(bot?.controlState ?? {}).some(Boolean) || Boolean(bot?.targetDigBlock) || Boolean(bot?.pathfinder?.isMoving?.());
  let summary;
  let needsReset = false;
  let resetReason = timedOut ? 'timeout' : null;
  if (leftoverPolicy) {
    // Paper §4 semantics: return/timeout does not cancel the program's timers,
    // listeners, native actions, movement or globals. Retain the scope and do
    // not clear controls; a later program can observe and continue them.
    summary = { logs_suppressed: scope.logsSuppressed, logs_truncated: scope.logsTruncated, log_bytes: scope.logBytes,
      timers_cleared: 0, listeners_removed: 0, unfinished_actions: unfinishedActions,
      movement_controls_stopped: options.motion?.controlsStopped ?? 0,
      pathfinder_goal_stopped: Boolean(options.motion?.goalStopped),
      digging_stopped: Boolean(options.motion?.diggingStopped),
      leftover_retained: true };
    retainLeftover(scope);
  } else {
    summary = cleanup(scope);
    // A registered background task may own movement. Foreground cleanup must not
    // stop it; explicit task cancellation / session fencing owns that lifecycle.
    const backgroundActive = [...jobs.values()].some(job => !job.closed);
    if (!backgroundActive) try { bot?.clearControlStates?.(); bot?.pathfinder?.setGoal(null); bot?.stopDigging?.(); } catch {}
    needsReset = timedOut || unfinishedActions > 0 || (moving && !backgroundActive);
    if (!resetReason) resetReason = unfinishedActions > 0 ? 'unfinished_async_action' : moving && !backgroundActive ? 'unfinished_movement' : null;
  }
  if (options.forceNeedsReset === false) needsReset = false;
  if (options.resetReason) resetReason = options.resetReason;
  const afterSnapshot = safeSnapshot();
  send(serializeWithinFrame(
    (serializedResult, outputTruncated) => ({
      type: 'completed', execution_id: scope.id, result: serializedResult, error,
      output_truncated: outputTruncated, before: scope.before ?? null, after: afterSnapshot,
      timed_out: timedOut, needs_reset: needsReset, reset_reason: resetReason, cleanup: summary,
    }),
    result,
  ));
}

function abortExecution(executionId) {
  if (!currentScope || currentScope.id !== executionId) {
    // Always acknowledge even if the execution already completed right before
    // abort_execution arrived, so the server's abortGraceMs watchdog knows the
    // worker event loop is responsive and does not spuriously hard-kill it.
    send({ type: 'abort_ack', execution_id: executionId });
    return false;
  }
  const scope = currentScope;
  flushRepeatedLog(scope);
  drainTailNotices(scope, { skipRuntimeNotices: true });
  let motion = null;
  if (config.paperSingleProgram === true && leftoverPolicy) {
    motion = stopScopeMotion(scope);
    if (scope.actions.size > 0 || scope.timers.size > 0) {
      pendingRuntimeNotices.push(
        `[runtime] Previous execution timed out with ${scope.actions.size} pending action(s) and ${scope.timers.size} timer(s) still active; its movement controls were stopped, while unguarded async callbacks may continue.`
      );
      while (pendingRuntimeNotices.length > 4) pendingRuntimeNotices.shift();
    }
  }
  scope.aborted = true;
  scope.completed = true;
  currentScope = null;
  const afterSnapshot = safeSnapshot();
  const summary = {
    logs_suppressed: scope.logsSuppressed,
    logs_truncated: scope.logsTruncated,
    log_bytes: scope.logBytes,
    timers_cleared: 0,
    listeners_removed: 0,
    unfinished_actions: scope.actions.size,
    movement_controls_stopped: motion?.controlsStopped ?? 0,
    pathfinder_goal_stopped: Boolean(motion?.goalStopped),
    digging_stopped: Boolean(motion?.diggingStopped),
    leftover_retained: Boolean(leftoverPolicy),
  };
  retainLeftover(scope);
  send({
    type: 'abort_ack',
    execution_id: executionId,
    before: scope.before ?? null,
    after: afterSnapshot,
    cleanup: summary,
  });
  drainPendingExecutions();
  return true;
}

process.on('message', (message) => {
  if (message.type === 'execute') {
    // Queue during startup/reset: the server may dispatch the next execution
    // immediately after seeing `completed` but before it processes soft_reset.
    if (resetState || !botReady || currentScope) { queueExecution(message); return; }
    execute(message).catch(error => fatalExit('Execution failed: ' + String(error?.stack ?? error)));
    return;
  }
  if (message.type === 'abort_execution') {
    const queuedIndex = pendingExecutions.findIndex(item => item.execution_id === message.execution_id);
    if (queuedIndex >= 0) {
      pendingExecutions.splice(queuedIndex, 1);
      send({ type: 'abort_ack', execution_id: message.execution_id });
      return;
    }
    abortExecution(message.execution_id);
    return;
  }
  if (message.type === 'cancel_execution') {
    const queuedIndex = pendingExecutions.findIndex(item => item.execution_id === message.execution_id);
    if (queuedIndex >= 0) {
      const [queued] = pendingExecutions.splice(queuedIndex, 1);
      failQueuedExecution(queued, 'Program cancelled before it started', 'CancelledError');
      return;
    }
    if (currentScope?.id === message.execution_id) {
      const scope = currentScope;
      scope.cancelled = true;
      if (config.paperSingleProgram === true && leftoverPolicy) {
        const motion = stopScopeMotion(scope);
        scope.aborted = true;
        completeScope(scope, null, { name: 'CancelledError', message: 'Cancelled by caller' }, false, { forceNeedsReset: false, resetReason: 'cancelled', motion, skipTailNotices: true });
        drainPendingExecutions();
      }
    }
    return;
  }
  if (message.type === 'cancel_job') {
    const scope = jobs.get(message.job_id);
    if (scope && !scope.closed) {
      scope.cancelled = true; scope.status = 'cancelling'; scope.cancelStatus = message.status;
      // Remove passive registrations now; active function/native actions must
      // acknowledge cancellation before parent confirms it (or fences at 1s).
      for (const [handle, stop] of scope.timers) stop(handle);
      for (const [emitter, event, listener] of scope.listeners) emitter.removeListener(event, listener);
      scope.timers.clear(); scope.listeners.length = 0;
      checkJob(scope);
    }
    return;
  }
  if (message.type === 'fake_chat_deliver' && config.mode === 'fake') {
    try { bot?.emit('chat', message.username, message.message); } catch {}
  }
});
// IPC loss remains a hard exit: the worker must not outlive its session.
process.on('disconnect', () => process.exit(0));

process.on('uncaughtException', error => {
  const activeScope = scopes.getStore();
  if (activeScope && softResetEnabled) {
    const msg = `[uncaught error] ${safeString(error?.message ?? error).slice(0, 240)}`;
    if (activeScope.completed || activeScope.closed) {
      recordBackgroundLog(msg);
    } else {
      emitScopedLogLine(activeScope, 'error', msg);
    }
    return;
  }
  handleAsyncFatal(error, 'UNCAUGHT_EXCEPTION');
});
let ignoredPathfinderRejections = 0;
process.on('unhandledRejection', error => {
  // Detached async loops stopped by mcWindowCheck() after timeout/cancel reject
  // outside the main execution's await chain; never let that trigger softReset
  // and wipe unrelated live daemons.
  if (error && (error.code === 'ERR_EXECUTION_DEADLINE' || error.code === 'ERR_EXECUTION_CANCELLED')) {
    recordBackgroundLog(`[aborted loop stopped] ${safeString(error.message ?? error.code).slice(0, 160)}`);
    return;
  }
  // Pathfinder's normal route outcomes can reject derived/background promises
  // after their caller has moved on. That is not a worker-fatal condition.
  if (pathfinderRejectionGuardEnabled && isPathfinderRejection(error)) {
    ignoredPathfinderRejections++;
    if (ignoredPathfinderRejections <= 20) {
      process.stderr.write('PATHFINDER_REJECTION_IGNORED ' + JSON.stringify({
        name: String(error?.name ?? error?.constructor?.name ?? ''),
        message: String(error?.message ?? error).slice(0, 240),
        count: ignoredPathfinderRejections,
      }) + '\n');
    }
    return;
  }
  const activeScope = scopes.getStore();
  if (activeScope && softResetEnabled) {
    const msg = `[unhandled async error] ${safeString(error?.message ?? error).slice(0, 240)}`;
    if (activeScope.completed || activeScope.closed) {
      recordBackgroundLog(msg);
    } else {
      emitScopedLogLine(activeScope, 'error', msg);
    }
    return;
  }
  handleAsyncFatal(error, 'UNHANDLED_REJECTION');
});

// One guard interval for the whole process; it follows the current bot across
// in-process soft resets.
startBotStateGuard();
try {
  await startBot({ initial: true });
} catch (error) {
  // Initial startup failure keeps the existing hard-fail behaviour: the server
  // fails the session startup/startup timeout and restarts the worker.
  try { send({ type: 'fatal', error: String(error?.stack ?? error).slice(0, 32768) }); } catch {}
  process.exit(1);
}
