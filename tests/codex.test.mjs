import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { forkPath } from '../skills/session-name/scripts/codex.mjs';

const ADAPTER = new URL('../skills/session-name/scripts/codex.mjs', import.meta.url);

// Minimal stand-in for `codex app-server`: answers thread/read, thread/list and thread/name/set
// from a JSON store, so the adapter is exercised without touching the user's Codex threads.
const FAKE_SERVER = `#!/usr/bin/env node
import { readFileSync } from 'node:fs';
import { createInterface } from 'node:readline';
const store = JSON.parse(readFileSync(process.env.FAKE_STORE, 'utf8'));
const lines = createInterface({ input: process.stdin });
lines.on('line', (line) => {
  let message;
  try { message = JSON.parse(line); } catch { return; }
  if (!message || message.id === undefined || message.method === undefined) return;
  const reply = (result) => process.stdout.write(JSON.stringify({ id: message.id, result }) + '\\n');
  const fail = (text) => process.stdout.write(JSON.stringify({ id: message.id, error: { message: text } }) + '\\n');
  if (message.method === 'initialize') return reply({});
  if (message.method === 'thread/read') {
    const thread = store.threads[message.params.threadId];
    return thread ? reply({ thread }) : fail('thread not found');
  }
  if (message.method === 'thread/list') {
    const params = message.params ?? {};
    if (params.useStateDbOnly && store.rejectStateDbOnly) return fail('unknown field useStateDbOnly');
    const all = Object.values(store.threads).filter((thread) => !thread.hidden
      && Boolean(thread.archived) === Boolean(params.archived));
    const start = params.cursor ? Number(params.cursor) : 0;
    const page = all.slice(start, start + (store.pageSize ?? 100));
    const nextCursor = start + page.length < all.length ? String(start + page.length) : null;
    return reply({ data: page, nextCursor });
  }
  if (message.method === 'thread/name/set') {
    store.threads[message.params.threadId].name = message.params.name;
    return reply({});
  }
  fail('unknown method ' + message.method);
});
`;

function id(index) {
  return `${index.toString(16).padStart(8, '0')}-1111-4111-8111-${index.toString(16).padStart(12, '0')}`;
}

function run(t, args, store, threadId) {
  const dir = mkdtempSync(join(tmpdir(), 'session-name-codex-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const bin = join(dir, 'codex');
  writeFileSync(bin, FAKE_SERVER);
  chmodSync(bin, 0o755);
  const storePath = join(dir, 'store.json');
  writeFileSync(storePath, JSON.stringify(store));
  const env = { ...process.env, PATH: `${dir}:${process.env.PATH}`, FAKE_STORE: storePath };
  if (threadId === undefined) delete env.CODEX_THREAD_ID;
  else env.CODEX_THREAD_ID = threadId;
  return spawnSync(process.execPath, [ADAPTER.pathname, ...args], { env, encoding: 'utf8', timeout: 20_000 });
}

function threads(rows) {
  const table = {};
  for (const [key, forkedFromId, createdAt, archived = false] of rows) {
    table[id(key)] = { id: id(key), forkedFromId: forkedFromId === null ? null : id(forkedFromId),
      createdAt, archived, name: `Thread ${key}` };
  }
  return table;
}

test('forkPath numbers each level among the forks of the same parent', () => {
  const chain = [id(31), id(21), id(11), id(1)];
  const siblings = new Map([
    [id(1), [{ id: id(11), createdAt: 10 }, { id: id(12), createdAt: 20 }, { id: id(13), createdAt: 30 }]],
    [id(11), [{ id: id(21), createdAt: 40 }, { id: id(22), createdAt: 50 }]],
    [id(21), [{ id: id(31), createdAt: 60 }, { id: id(32), createdAt: 70 }]],
  ]);
  assert.equal(forkPath(chain, siblings), '1.1.1');
  assert.equal(forkPath([id(22), id(11), id(1)], siblings), '1.2');
  assert.equal(forkPath([id(13), id(1)], siblings), '3');
});

test('forkPath orders siblings by creation time, then id', () => {
  const siblings = new Map([[id(1), [
    { id: id(12), createdAt: 5 }, { id: id(11), createdAt: 5 }, { id: id(13), createdAt: 9 },
  ]]]);
  assert.equal(forkPath([id(11), id(1)], siblings), '1');
  assert.equal(forkPath([id(12), id(1)], siblings), '2');
  assert.equal(forkPath([id(13), id(1)], siblings), '3');
});

test('forkPath refuses a child that is not listed among its parent forks', () => {
  assert.throws(() => forkPath([id(21), id(1)], new Map()), /inconsistent/);
});

test('a root thread is not a fork', (t) => {
  const result = run(t, ['--fork-info'], { threads: threads([[1, null, 100]]) }, id(1));
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(JSON.parse(result.stdout), { fork: false, title: 'Thread 1' });
});

test('fork numbers follow the fork chain and page through the listing', (t) => {
  const store = {
    pageSize: 2,
    threads: threads([
      [1, null, 100], [11, 1, 110], [12, 1, 120], [13, 1, 130],
      [21, 11, 140], [22, 11, 150], [31, 21, 160], [32, 21, 170, true],
    ]),
  };
  const result = run(t, ['--fork-info'], store, id(31));
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(JSON.parse(result.stdout), {
    fork: true, path: '1.1.1', parentSessionId: id(21), rootSessionId: id(1), title: 'Thread 31',
  });
  const second = run(t, ['--fork-info'], store, id(12));
  assert.equal(JSON.parse(second.stdout).path, '2');
  const archived = run(t, ['--fork-info'], store, id(32));
  assert.equal(JSON.parse(archived.stdout).path, '1.1.2');
});

test('fork info still works when the app-server rejects useStateDbOnly', (t) => {
  const store = {
    rejectStateDbOnly: true,
    threads: threads([[1, null, 100], [11, 1, 110], [12, 1, 120]]),
  };
  const result = run(t, ['--fork-info'], store, id(12));
  assert.equal(result.status, 0, result.stderr);
  assert.equal(JSON.parse(result.stdout).path, '2');
});

test('a fork missing from the listing fails instead of guessing', (t) => {
  const table = threads([[1, null, 100], [11, 1, 110], [21, 11, 120]]);
  table[id(21)].hidden = true; // readable, but not listed (an ephemeral fork, or a partial listing)
  const result = run(t, ['--fork-info'], { threads: table }, id(21));
  assert.equal(result.status, 1);
  assert.match(result.stderr, /inconsistent/);
  assert.equal(result.stdout, '');
});

test('a fork cycle fails instead of looping', (t) => {
  const table = threads([[1, null, 100], [11, 1, 110], [21, 11, 120]]);
  table[id(11)].forkedFromId = id(21);
  const result = run(t, ['--fork-info'], { threads: table }, id(21));
  assert.equal(result.status, 1);
  assert.match(result.stderr, /cycle/);
});

test('rename still reads the exact thread back and reports unchanged titles', (t) => {
  const store = { threads: threads([[1, null, 100]]) };
  const renamed = run(t, ['--title', '[feat] Codex rename'], store, id(1));
  assert.equal(renamed.status, 0, renamed.stderr);
  assert.deepEqual(JSON.parse(renamed.stdout), { status: 'renamed', sessionId: id(1), title: '[feat] Codex rename' });
  const unchanged = run(t, ['--title', 'Thread 1'], store, id(1));
  assert.equal(JSON.parse(unchanged.stdout).status, 'unchanged');
});

test('the adapter refuses an untrusted thread id and conflicting flags', (t) => {
  const store = { threads: threads([[1, null, 100]]) };
  const untrusted = run(t, ['--fork-info'], store, undefined);
  assert.equal(untrusted.status, 1);
  assert.match(untrusted.stderr, /CODEX_THREAD_ID/);
  const both = run(t, ['--fork-info', '--title', 'x'], store, id(1));
  assert.equal(both.status, 1);
  assert.match(both.stderr, /either --title or --fork-info/);
});
