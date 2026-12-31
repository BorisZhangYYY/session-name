import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { forkPath, ownWork, restatesAncestor, topicOf } from '../skills/session-name/scripts/codex.mjs';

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
    if (!thread) return fail('thread not found');
    if (message.params.includeTurns) return reply({ thread });
    const { turns, ...rest } = thread;
    return reply({ thread: rest });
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

function run(t, args, store, threadId, prepare) {
  const dir = mkdtempSync(join(tmpdir(), 'session-name-codex-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const bin = join(dir, 'codex');
  writeFileSync(bin, FAKE_SERVER);
  chmodSync(bin, 0o755);
  const storePath = join(dir, 'store.json');
  writeFileSync(storePath, JSON.stringify(store));
  if (prepare) prepare(dir);
  const env = { ...process.env, PATH: `${dir}:${process.env.PATH}`, FAKE_STORE: storePath, CODEX_HOME: dir };
  if (threadId === undefined) delete env.CODEX_THREAD_ID;
  else env.CODEX_THREAD_ID = threadId;
  return spawnSync(process.execPath, [ADAPTER.pathname, ...args], { env, encoding: 'utf8', timeout: 20_000 });
}

function threads(rows) {
  const table = {};
  for (const [key, forkedFromId, createdAt, archived = false, turns] of rows) {
    table[id(key)] = { id: id(key), forkedFromId: forkedFromId === null ? null : id(forkedFromId),
      createdAt, archived, name: `Thread ${key}`, ...(turns ? { turns } : {}) };
  }
  return table;
}

function userItem(itemId, text) {
  return { type: 'userMessage', id: itemId, content: [{ type: 'text', text }] };
}

function agentItem(itemId, text) {
  return { type: 'agentMessage', id: itemId, text };
}

const EMPTY_OWN_WORK = { inheritedMessages: 0, ownMessages: 0, firstOwnMessage: null, lastOwnUserMessage: null };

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
    fork: true, path: '1.1.1', numbering: 'listed', parentSessionId: id(21), rootSessionId: id(1),
    title: 'Thread 31', parentTitle: 'Thread 21', rootTitle: 'Thread 1', ownWork: EMPTY_OWN_WORK,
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

test('an unlisted fork reports an unknown number instead of failing', (t) => {
  const table = threads([[1, null, 100], [21, 1, 140]]);
  table[id(21)].hidden = true; // readable, but not listed (an ephemeral fork, or a partial listing)
  const result = run(t, ['--fork-info'], { threads: table }, id(21));
  assert.equal(result.status, 0, result.stderr);
  const info = JSON.parse(result.stdout);
  assert.equal(info.fork, true);
  assert.equal(info.path, null);
  assert.equal(info.numbering, 'unlisted');
  assert.equal(info.parentTitle, 'Thread 1');
});

test('a fork cycle fails instead of looping', (t) => {
  const table = threads([[1, null, 100], [11, 1, 110], [21, 11, 120]]);
  table[id(11)].forkedFromId = id(21);
  const result = run(t, ['--fork-info'], { threads: table }, id(21));
  assert.equal(result.status, 1);
  assert.match(result.stderr, /cycle/);
  assert.equal(result.stdout, '');
});

test('own work excludes the turns copied from the ancestors', (t) => {
  const parentTurns = [{ id: 't1', items: [userItem('p1', 'parent question'), agentItem('p2', 'parent answer')] }];
  const childTurns = [
    { id: 't1', items: [userItem('p1', 'parent question'), agentItem('p2', 'parent answer')] },
    { id: 't2', items: [userItem('c1', 'fork question'), agentItem('c2', 'fork answer')] },
    { id: 't3', items: [userItem('c3', 'fork follow-up'), { type: 'reasoning', id: 'r1' }] },
  ];
  const store = { threads: threads([[1, null, 100, false, parentTurns], [11, 1, 110, false, childTurns]]) };
  const result = run(t, ['--fork-info'], store, id(11));
  assert.equal(result.status, 0, result.stderr);
  const info = JSON.parse(result.stdout);
  assert.deepEqual(info.ownWork, {
    inheritedMessages: 2,
    ownMessages: 3,
    firstOwnMessage: { id: 'c1', role: 'userMessage', preview: 'fork question' },
    lastOwnUserMessage: { id: 'c3', role: 'userMessage', preview: 'fork follow-up' },
  });
  assert.equal(info.parentTitle, 'Thread 1');
});

test('a fork of a fork inherits the whole chain', (t) => {
  const rootTurns = [{ id: 't1', items: [userItem('r1', 'root question')] }];
  const forkTurns = [
    { id: 't1', items: [userItem('r1', 'root question')] },
    { id: 't2', items: [userItem('f1', 'fork question')] },
  ];
  const deepTurns = [
    { id: 't1', items: [userItem('r1', 'root question')] },
    { id: 't2', items: [userItem('f1', 'fork question')] },
    { id: 't3', items: [userItem('d1', 'deep question')] },
  ];
  const store = { threads: threads([
    [1, null, 100, false, rootTurns], [11, 1, 110, false, forkTurns], [21, 11, 120, false, deepTurns],
  ]) };
  const result = run(t, ['--fork-info'], store, id(21));
  assert.equal(result.status, 0, result.stderr);
  const own = JSON.parse(result.stdout).ownWork;
  assert.equal(own.inheritedMessages, 2);
  assert.equal(own.ownMessages, 1);
  assert.equal(own.firstOwnMessage.preview, 'deep question');
});

test('own work is unknown when an ancestor cannot be read', async () => {
  const call = async (method, params) => {
    if (method !== 'thread/read') throw new Error('unexpected method');
    if (params.threadId === id(1)) throw new Error('thread not found');
    return { thread: { id: params.threadId, turns: [{ id: 't1', items: [userItem('c1', 'fork question')] }] } };
  };
  assert.equal(await ownWork(call, id(11), [id(11), id(1)]), null);
});

test('own work is unknown when a message item carries no id', async () => {
  const call = async (method, params) => {
    if (method !== 'thread/read') throw new Error('unexpected method');
    const turns = params.threadId === id(1)
      ? [{ id: 't1', items: [userItem('p1', 'parent question')] }]
      : [{ id: 't2', items: [{ type: 'userMessage', content: [{ type: 'text', text: 'no id' }] }] }];
    return { thread: { id: params.threadId, turns } };
  };
  assert.equal(await ownWork(call, id(11), [id(11), id(1)]), null);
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

function stateDb(dir, rows) {
  const db = new DatabaseSync(join(dir, 'state_5.sqlite'));
  db.exec('CREATE TABLE threads (id TEXT PRIMARY KEY, attached_thread_parent_id TEXT)');
  const insert = db.prepare('INSERT INTO threads VALUES (?, ?)');
  for (const [child, parent] of rows) insert.run(child, parent);
  db.close();
}

test('an unlisted fork is numbered from state-database candidates the app-server confirms', (t) => {
  const table = threads([[1, null, 100], [21, 1, 140], [22, 1, 150]]);
  table[id(21)].hidden = true;
  table[id(22)].hidden = true;
  const prepare = (dir) => stateDb(dir, [[id(21), id(1)], [id(22), id(1)]]);
  const first = run(t, ['--fork-info'], { threads: table }, id(21), prepare);
  assert.equal(first.status, 0, first.stderr);
  const info = JSON.parse(first.stdout);
  assert.equal(info.path, '1');
  assert.equal(info.numbering, 'state-db');
  const second = run(t, ['--fork-info'], { threads: table }, id(22), prepare);
  assert.equal(JSON.parse(second.stdout).path, '2');
});

test('a state-database candidate the app-server does not call a fork of that parent is ignored', (t) => {
  const table = threads([[1, null, 100], [11, 1, 110], [21, 11, 140]]);
  table[id(21)].hidden = true;
  // The database claims 21 hangs off 1, but thread/read says its parent is 11.
  const prepare = (dir) => stateDb(dir, [[id(21), id(1)]]);
  const result = run(t, ['--fork-info'], { threads: table }, id(21), prepare);
  assert.equal(result.status, 0, result.stderr);
  const info = JSON.parse(result.stdout);
  assert.equal(info.path, null);
  assert.equal(info.numbering, 'unlisted');
});

test('topicOf drops fork number, category and date decorations', () => {
  assert.equal(topicOf('#1.2 [docs] Add custom title prefixes'), 'add custom title prefixes');
  assert.equal(topicOf('[feat] 20261231-ship it'), 'ship it');
  assert.equal(topicOf('  Plain   topic '), 'plain topic');
  assert.equal(topicOf(null), '');
});

test('restatesAncestor flags a fork topic that only repeats an ancestor', () => {
  assert.equal(restatesAncestor('#1 [docs] 邮储投产环境准备', ['邮储投产环境准备']), '邮储投产环境准备');
  assert.equal(restatesAncestor('#1 [docs] 邮储投产环境准备 pymysql 修复', ['邮储投产环境准备']), '邮储投产环境准备');
  assert.equal(restatesAncestor('#1 [bugfix] offline_static pymysql 修复', ['邮储投产环境准备']), null);
  assert.equal(restatesAncestor('#1 [docs] anything', [null, '']), null);
});

test('a generated fork title that restates its ancestor is refused before any write', (t) => {
  const table = threads([[1, null, 100], [11, 1, 110]]);
  table[id(1)].name = '邮储投产环境准备';
  const refused = run(t, ['--title', '#1 [docs] 邮储投产环境准备', '--generated-title'], { threads: table }, id(11));
  assert.equal(refused.status, 1);
  assert.match(refused.stderr, /restates its ancestor title/);
  assert.equal(refused.stdout, '');
});

test('a generated fork title that names its own branch is applied', (t) => {
  const table = threads([[1, null, 100], [11, 1, 110]]);
  table[id(1)].name = '邮储投产环境准备';
  const applied = run(t, ['--title', '#1 [bugfix] offline_static pymysql 修复', '--generated-title'], { threads: table }, id(11));
  assert.equal(applied.status, 0, applied.stderr);
  assert.equal(JSON.parse(applied.stdout).status, 'renamed');
});

test('an explicit title is applied verbatim even when it matches an ancestor', (t) => {
  const table = threads([[1, null, 100], [11, 1, 110]]);
  table[id(1)].name = '邮储投产环境准备';
  const applied = run(t, ['--title', '邮储投产环境准备'], { threads: table }, id(11));
  assert.equal(applied.status, 0, applied.stderr);
  assert.equal(JSON.parse(applied.stdout).status, 'renamed');
  const guarded = run(t, ['--generated-title'], { threads: table }, id(11));
  assert.equal(guarded.status, 1);
  assert.match(guarded.stderr, /requires --title/);
});
