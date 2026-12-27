import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { start } from '../src/server.js';

const __dirname = dirname(fileURLToPath(import.meta.url));
const WORKER_STDIO = join(__dirname, '..', 'src', 'worker-stdio.js');

const TEST_TOKEN = 'test-token-0123456789abcdef';

async function fixture(t, options = {}) {
  const runtime = await start({
    mode: 'fake',
    port: 0,
    token: TEST_TOKEN,
    lifecycle: 'paper_aligned',
    paperSingleProgram: true,
    leftoverPolicy: 'allow',
    chatDelivery: 'program_output',
    ...options,
  });
  t.after(() => runtime.close());
  const port = runtime.address.port;
  const req = async (method, path, body = undefined, token = TEST_TOKEN) => {
    const payload = body === undefined ? undefined : JSON.stringify(body);
    return new Promise((resolve, reject) => {
      const r = http.request({
        hostname: '127.0.0.1',
        port,
        path,
        method,
        headers: {
          authorization: `Bearer ${token}`,
          ...(payload ? { 'content-type': 'application/json', 'content-length': Buffer.byteLength(payload) } : {}),
        },
      }, res => {
        const chunks = [];
        res.on('data', c => chunks.push(c));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8');
          resolve({ status: res.statusCode, body: text ? JSON.parse(text) : {} });
        });
      });
      r.on('error', reject);
      if (payload) r.write(payload);
      r.end();
    });
  };
  const createSession = async (agentId = 'alice') => {
    const res = await req('POST', '/v1/sessions', {
      agent_id: agentId,
      username: agentId,
      world_epoch: 0,
      run_id: 'run-test',
      lifecycle: 'paper_aligned',
    });
    assert.equal(res.status, 201, JSON.stringify(res.body));
    return { base: `/v1/sessions/${agentId}`, session: res.body };
  };
  const submit = async (base, source, extra = {}) => {
    const res = await req('POST', `${base}/programs`, {
      source,
      timeout_ms: extra.timeout_ms ?? 5000,
      request_id: extra.request_id ?? `req-${Math.random().toString(16).slice(2)}`,
      world_epoch: 0,
      run_id: 'run-test',
      ...extra,
    });
    assert.equal(res.status, 202, JSON.stringify(res.body));
    return res.body;
  };
  const wait = async (base, execId) => {
    for (let i = 0; i < 200; i += 1) {
      const res = await req('GET', `${base}/programs/${execId}`);
      if (['succeeded', 'failed', 'timed_out', 'cancelled', 'interrupted'].includes(res.body.status)) {
        return res.body;
      }
      await delay(25);
    }
    throw new Error(`Timed out waiting for ${execId}`);
  };
  return { req, createSession, submit, wait, runtime };
}

test('G-4.1: async background daemon survives await sleep() and chained awaits across turns', async t => {
  const f = await fixture(t);
  const { base } = await f.createSession('alice');

  const startRes = await f.wait(base, (await f.submit(base, `
    globalThis.daemonTicks = 0;
    globalThis.stopDaemon = false;
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    (async () => {
      while (!globalThis.stopDaemon) {
        await sleep(30);
        globalThis.daemonTicks += 1;
        await bot.fake.wait(10);
      }
    })();
    return 'started';
  `)).execution_id);
  assert.equal(startRes.status, 'succeeded', JSON.stringify(startRes.error));

  await delay(220);

  const check = await f.wait(base, (await f.submit(base, `
    const ticks = globalThis.daemonTicks;
    globalThis.stopDaemon = true;
    return { ticks, consoleType: typeof globalThis.console };
  `)).execution_id);
  assert.equal(check.status, 'succeeded', JSON.stringify(check.error));
  assert.ok(check.result.ticks >= 3, JSON.stringify(check.result));
  assert.equal(check.result.consoleType, 'object');
  const events = (await f.req('GET', `${base}/events?limit=1000`)).body.events;
  assert.equal(events.some(e => e.kind === 'runtime_soft_reset'), false);
});

test('G-4.2: foreground listener, timer, and unhandled user rejections are isolated without softReset', async t => {
  const f = await fixture(t);
  const { base } = await f.createSession('alice');

  const res = await f.wait(base, (await f.submit(base, `
    globalThis.alive = 'yes';
    setTimeout(() => { throw new TypeError('timer_boom'); }, 15);
    Promise.reject(new Error('detached_boom'));
    bot.on('custom_test_event', () => { throw new RangeError('listener_boom'); });
    bot.emit('custom_test_event');
    await bot.fake.wait(60);
    return globalThis.alive;
  `)).execution_id);
  assert.equal(res.status, 'succeeded', JSON.stringify(res.error));
  assert.equal(res.result, 'yes');
  const logs = (res.logs || []).map(l => l.message).join('\n');
  assert.match(logs, /timer_boom/);
  assert.match(logs, /detached_boom/);
  assert.match(logs, /listener_boom/);
  const events = (await f.req('GET', `${base}/events?limit=1000`)).body.events;
  assert.equal(events.some(e => e.kind === 'runtime_soft_reset'), false);
});

test('G-4.3: async background interval survives timeout across await boundaries', async t => {
  const f = await fixture(t);
  const { base } = await f.createSession('alice');

  const timedOut = await f.wait(base, (await f.submit(base, `
    globalThis.bgHits = 0;
    globalThis.bgId = setInterval(async () => {
      await bot.fake.wait(10);
      for (let i = 0; i < 3; i += 1) {}
      globalThis.bgHits += 1;
    }, 30);
    await bot.fake.wait(800);
    return 'never';
  `, { timeout_ms: 150 })).execution_id);
  assert.equal(timedOut.status, 'timed_out');
  assert.ok(timedOut.cleanup && timedOut.cleanup.leftover_retained === true, JSON.stringify(timedOut.cleanup));

  await delay(180);

  const probe = await f.wait(base, (await f.submit(base, `
    clearInterval(globalThis.bgId);
    return globalThis.bgHits;
  `)).execution_id);
  assert.equal(probe.status, 'succeeded', JSON.stringify(probe.error));
  assert.ok(probe.result >= 2, JSON.stringify(probe.result));
});

test('G-2.2: cancel preserves unread [chat] notices for the next execution', async t => {
  const f = await fixture(t);
  const { base } = await f.createSession('alice');
  const { base: bobBase } = await f.createSession('bob');

  const sub = await f.submit(base, `
    await bot.fake.wait(5000);
    return 'done';
  `, { timeout_ms: 5000 });
  await delay(80);
  // Broadcast a real teammate chat from bob while alice's execution is running.
  const bobChat = await f.wait(bobBase, (await f.submit(bobBase, `bot.chat('keep me safe'); return 'sent';`)).execution_id);
  assert.equal(bobChat.status, 'succeeded');
  await delay(50);
  const cancelled = await f.req('POST', `${base}/programs/${sub.execution_id}/cancel`, {});
  assert.equal(cancelled.status, 200);
  const fin = await f.wait(base, sub.execution_id);
  assert.equal(fin.status, 'cancelled');

  const next = await f.wait(base, (await f.submit(base, `return 'ok';`)).execution_id);
  assert.equal(next.status, 'succeeded');
  const msgs = (next.logs || []).map(l => l.message);
  assert.ok(msgs.some(m => m.includes('bob: keep me safe')), JSON.stringify(msgs));
});

test('G-2.4: bot.whisper rejects target usernames longer than 16 chars before infinite loop', async t => {
  const f = await fixture(t);
  const { base } = await f.createSession('alice');

  const res = await f.wait(base, (await f.submit(base, `
    bot.whisper('x'.repeat(260), 'bob');
    return 'bad';
  `)).execution_id);
  assert.equal(res.status, 'failed');
  assert.match(String(res.error?.message || ''), /exceeds 16 chars/);
});

test('G-2.5: worker-stdio redirects {-prefixed non-JSON stdout to stderr instead of corrupting IPC', async () => {
  const child = spawn(process.execPath, [WORKER_STDIO], {
    stdio: ['pipe', 'pipe', 'pipe'],
    env: {
      ...process.env,
      WORKER_CONFIG: JSON.stringify({ mode: 'fake', username: 'alice' }),
    },
  });
  let stdout = '';
  let stderr = '';
  child.stdout.on('data', d => { stdout += d.toString('utf8'); });
  child.stderr.on('data', d => { stderr += d.toString('utf8'); });
  const exited = new Promise(resolve => child.once('close', resolve));
  await delay(100);
  child.stdin.write(JSON.stringify({
    type: 'execute',
    execution_id: 'stdio-test-1',
    timeout_ms: 2000,
    source: "process.stdout && process.stdout.write('{ not json\\n'); return 'ok';",
  }) + '\n');
  await delay(100);
  child.stdin.end();
  await exited;
  // Every stdout line emitted by worker-stdio must be valid JSON.
  for (const line of stdout.split('\n').filter(Boolean)) {
    assert.doesNotThrow(() => JSON.parse(line), `non-JSON on stdout: ${line}`);
  }
  void stderr;
});
