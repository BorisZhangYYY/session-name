/** Rename exactly the current Codex thread, or report its fork number, through the local app-server. */
import { spawn } from 'node:child_process';
import { readdirSync } from 'node:fs';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { parseArgs } from 'node:util';
import { pathToFileURL } from 'node:url';

const THREAD_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
// Every source kind the app-server knows, so subagent and exec threads are counted too.
const SOURCE_KINDS = ['cli', 'vscode', 'exec', 'appServer', 'subAgent', 'subAgentReview',
  'subAgentCompact', 'subAgentThreadSpawn', 'subAgentOther', 'unknown'];
const PAGE_SIZE = 100;
const MAX_PAGES = 50;
const MAX_LINEAGE = 64;
const MAX_STATE_SIBLINGS = 25;
const PREVIEW_CHARS = 200;
const MESSAGE_TYPES = new Set(['userMessage', 'agentMessage']);
// Fork number, category and date decorations in front of a topic.
const TOPIC_PREFIX = /^(?:#\d+(?:\.\d+)*\s+|\[[^\]]+\]\s+|\d{8}[-\s]+)/u;
const CLIENT = { name: 'session-name', version: '0.0.4' };

function connect() {
  const child = spawn('codex', ['app-server', '--listen', 'stdio://'], { stdio: ['pipe', 'pipe', 'ignore'] });
  const lines = createInterface({ input: child.stdout });
  let sequence = 0;
  let stopped;
  const pending = new Map();
  function fail(error) {
    stopped = error;
    for (const { reject } of pending.values()) reject(error);
    pending.clear();
  }
  child.on('error', fail);
  child.on('exit', (code, signal) => fail(new Error(`Codex app-server exited (${code ?? signal})`)));
  child.stdin.on('error', fail);
  lines.on('line', (line) => {
    let message;
    try { message = JSON.parse(line); } catch { return; }
    if (!message || message.method || !pending.has(message.id)) return;
    const { resolve, reject, method } = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) reject(new Error(`${method}: ${message.error.message}`));
    else resolve(message.result);
  });
  function send(message) {
    if (stopped) throw stopped;
    child.stdin.write(`${JSON.stringify(message)}\n`);
  }
  function call(method, params) {
    return new Promise((resolve, reject) => {
      if (stopped) { reject(stopped); return; }
      const id = ++sequence;
      pending.set(id, { resolve, reject, method });
      send({ id, method, params });
    });
  }
  function close() {
    lines.close();
    child.stdin.end();
    child.kill();
  }
  return { call, send, fail, close };
}

/**
 * Dotted fork number for a chain that starts at the current thread and ends at its root.
 * Each segment is the thread's position among the forks of the same parent, oldest first:
 * forks of a thread are 1, 2, 3; forks of the first fork are 1.1, 1.2; then 1.1.1.
 */
export function forkPath(chain, siblingsByParent) {
  const segments = [];
  for (let level = 0; level < chain.length - 1; level += 1) {
    const child = chain[level];
    const parent = chain[level + 1];
    const siblings = [...(siblingsByParent.get(parent) ?? [])]
      .sort((a, b) => (a.createdAt ?? 0) - (b.createdAt ?? 0) || a.id.localeCompare(b.id));
    const index = siblings.findIndex((thread) => thread.id === child);
    if (index < 0) {
      throw new Error(`Fork lineage is inconsistent in this Codex store: ${child} is not listed among the forks of ${parent}`);
    }
    segments.push(index + 1);
  }
  return segments.reverse().join('.');
}

async function readThread(call, threadId, includeTurns = false) {
  const { thread } = await call('thread/read', { threadId, includeTurns });
  if (thread?.id !== threadId) throw new Error('No exact Codex thread was returned');
  return thread;
}

async function listThreads(call) {
  const threads = new Map();
  for (const archived of [false, true]) {
    let useStateDb = true;
    let cursor = null;
    for (let page = 0; page < MAX_PAGES; page += 1) {
      const base = { sourceKinds: SOURCE_KINDS, limit: PAGE_SIZE, sortKey: 'created_at', archived };
      const params = { ...base, ...(useStateDb ? { useStateDbOnly: true } : {}), ...(cursor ? { cursor } : {}) };
      let result;
      try {
        result = await call('thread/list', params);
      } catch (error) {
        // Older app-servers do not know useStateDbOnly; retry the whole pass without it.
        if (!useStateDb || cursor) throw error;
        useStateDb = false;
        result = await call('thread/list', { ...base, ...(cursor ? { cursor } : {}) });
      }
      for (const thread of result?.data ?? []) threads.set(thread.id, thread);
      cursor = result?.nextCursor ?? null;
      if (!cursor) break;
      if (page === MAX_PAGES - 1) throw new Error('Codex thread listing is too large to resolve a fork number safely');
    }
  }
  return threads;
}

function preview(text) {
  return String(text ?? '').split(/\s+/).filter(Boolean).join(' ').slice(0, PREVIEW_CHARS);
}

function itemText(item) {
  if (typeof item.text === 'string') return item.text;
  const parts = Array.isArray(item.content) ? item.content : [];
  return parts.map((part) => (typeof part?.text === 'string' ? part.text : '')).join(' ');
}

/**
 * What this fork added after the copied prefix; null when the store cannot tell.
 * A turn or item counts as inherited when its id also exists in an ancestor thread.
 */
export async function ownWork(call, threadId, chain) {
  const ancestors = chain.slice(1);
  if (!ancestors.length) return null;
  const inherited = new Set();
  for (const ancestor of ancestors) {
    let thread;
    try {
      thread = await readThread(call, ancestor, true);
    } catch {
      return null;
    }
    for (const turn of thread.turns ?? []) {
      if (typeof turn?.id === 'string') inherited.add(turn.id);
      for (const item of turn?.items ?? []) if (typeof item?.id === 'string') inherited.add(item.id);
    }
  }
  const own = await readThread(call, threadId, true);
  let inheritedMessages = 0;
  let ownMessages = 0;
  let firstOwnMessage = null;
  let lastOwnUserMessage = null;
  for (const turn of own.turns ?? []) {
    for (const item of turn?.items ?? []) {
      if (!MESSAGE_TYPES.has(item?.type)) continue;
      if (typeof item.id !== 'string') return null;
      if (inherited.has(item.id)) {
        inheritedMessages += 1;
        continue;
      }
      ownMessages += 1;
      const row = { id: item.id, role: item.type, preview: preview(itemText(item)) };
      if (!firstOwnMessage) firstOwnMessage = row;
      if (item.type === 'userMessage') lastOwnUserMessage = row;
    }
  }
  return { inheritedMessages, ownMessages, firstOwnMessage, lastOwnUserMessage };
}

function stateDbPath(home) {
  let best = null;
  for (const name of readdirSync(home)) {
    const match = /^state_(\d+)\.sqlite$/.exec(name);
    if (match && (!best || Number(match[1]) > best.version)) best = { version: Number(match[1]), path: join(home, name) };
  }
  return best?.path ?? null;
}

/**
 * Sibling forks of `parentId` from the local state database, each confirmed by the app-server.
 * `thread/list` does not return fork threads, so the database only supplies candidates; a
 * candidate counts only when `thread/read` reports the same `forkedFromId`. Null when unusable.
 */
export async function stateDbSiblings(call, parentId, home = process.env.CODEX_HOME) {
  if (!home) return null;
  let DatabaseSync;
  try {
    ({ DatabaseSync } = await import('node:sqlite'));
  } catch {
    return null;
  }
  let path;
  try {
    path = stateDbPath(home);
  } catch {
    return null;
  }
  if (!path) return null;
  let candidates;
  let db;
  try {
    db = new DatabaseSync(path, { readOnly: true });
    candidates = db.prepare('SELECT id FROM threads WHERE attached_thread_parent_id = ?').all(parentId);
  } catch {
    return null;
  } finally {
    try { db?.close(); } catch { /* already closed */ }
  }
  if (!Array.isArray(candidates) || candidates.length > MAX_STATE_SIBLINGS) return null;
  const siblings = [];
  for (const candidate of candidates) {
    if (typeof candidate?.id !== 'string') return null;
    let thread;
    try {
      thread = await readThread(call, candidate.id);
    } catch {
      continue;
    }
    if (thread.forkedFromId !== parentId) continue;
    siblings.push({ id: thread.id, createdAt: thread.createdAt ?? 0 });
  }
  return siblings;
}

/** The topic of a title: fork number, category and date decorations removed, casefolded. */
export function topicOf(title) {
  let text = String(title ?? '').split(/\s+/).filter(Boolean).join(' ').toLowerCase();
  for (;;) {
    const next = text.replace(TOPIC_PREFIX, '').trim();
    if (next === text) return text;
    text = next;
  }
}

/** The ancestor title a generated fork title merely restates, or null when it names its own branch. */
export function restatesAncestor(title, ancestors) {
  const topic = topicOf(title);
  if (!topic) return null;
  for (const ancestor of ancestors) {
    const other = topicOf(ancestor);
    if (!other) continue;
    if (topic === other || topic.includes(other) || other.includes(topic)) return ancestor;
  }
  return null;
}

export async function forkInfo(call, threadId) {
  const thread = await readThread(call, threadId);
  if (!thread.forkedFromId) return { fork: false, title: thread.name ?? null };
  const chain = [threadId];
  const names = new Map([[threadId, thread.name ?? null]]);
  const seen = new Set(chain);
  let current = thread;
  while (current.forkedFromId) {
    if (chain.length > MAX_LINEAGE) throw new Error('Codex fork lineage is too deep to resolve safely');
    const parentId = current.forkedFromId;
    if (seen.has(parentId)) throw new Error('Codex fork lineage contains a cycle; refusing to guess a fork number');
    seen.add(parentId);
    chain.push(parentId);
    current = await readThread(call, parentId);
    names.set(parentId, current.name ?? null);
  }
  const listed = await listThreads(call);
  const siblingsByParent = new Map();
  for (const row of listed.values()) {
    if (!row.forkedFromId) continue;
    const siblings = siblingsByParent.get(row.forkedFromId) ?? [];
    siblings.push({ id: row.id, createdAt: row.createdAt });
    siblingsByParent.set(row.forkedFromId, siblings);
  }
  // `thread/list` does not return fork threads, so fall back to state-database candidates that the
  // app-server confirms; report an unknown number rather than failing when neither can number it.
  let numbering = 'listed';
  for (let level = 0; level < chain.length - 1; level += 1) {
    const child = chain[level];
    const parent = chain[level + 1];
    if (!siblingsByParent.has(parent)) siblingsByParent.set(parent, []);
    if (siblingsByParent.get(parent).some((row) => row.id === child)) continue;
    const fromState = await stateDbSiblings(call, parent);
    if (fromState && fromState.some((row) => row.id === child)) {
      siblingsByParent.set(parent, fromState);
      if (numbering === 'listed') numbering = 'state-db';
      continue;
    }
    numbering = 'unlisted';
  }
  return {
    fork: true,
    path: numbering === 'unlisted' ? null : forkPath(chain, siblingsByParent),
    numbering,
    parentSessionId: thread.forkedFromId,
    rootSessionId: chain[chain.length - 1],
    title: thread.name ?? null,
    // What the fork is a branch of, so its own topic can be told apart from it.
    parentTitle: names.get(chain[1]) ?? null,
    rootTitle: names.get(chain[chain.length - 1]) ?? null,
    // Where the copied prefix ends and the fork's own work begins; null when undecidable.
    ownWork: await ownWork(call, threadId, chain),
  };
}

async function rename(call, threadId, name) {
  if ((await readThread(call, threadId)).name === name) return 'unchanged';
  await call('thread/name/set', { threadId, name });
  if ((await readThread(call, threadId)).name !== name) {
    throw new Error('Rename requested, but the same thread did not read back with the exact title');
  }
  return 'renamed';
}

async function main() {
  const { values } = parseArgs({ options: { title: { type: 'string' }, 'fork-info': { type: 'boolean' }, 'generated-title': { type: 'boolean' }, help: { type: 'boolean' } } });
  if (values.help) {
    console.log('Usage: node scripts/codex.mjs --title TITLE [--generated-title] | --fork-info (requires trusted CODEX_THREAD_ID)');
    return;
  }
  if (values.title !== undefined && values['fork-info']) throw new Error('Pass either --title or --fork-info, not both');
  if (values['generated-title'] && values.title === undefined) throw new Error('--generated-title requires --title');
  if (values.title === undefined && !values['fork-info']) throw new Error('Expected --title or --fork-info (see --help)');
  const threadId = process.env.CODEX_THREAD_ID ?? '';
  if (!THREAD_ID.test(threadId)) throw new Error('Trusted current CODEX_THREAD_ID (UUID) is required');
  const { title } = values;
  if (title !== undefined && (!title || title !== title.trim() || /[\p{Cc}\u2028\u2029]/u.test(title))) {
    throw new Error('Title must be a nonempty single line without leading/trailing whitespace or control characters');
  }
  const server = connect();
  const slow = values['fork-info'] || values['generated-title'];
  const timer = setTimeout(() => server.fail(new Error('Codex app-server timed out')), slow ? 60_000 : 20_000);
  try {
    await server.call('initialize', { clientInfo: CLIENT });
    server.send({ method: 'initialized' });
    if (values['fork-info']) {
      console.log(JSON.stringify(await forkInfo(server.call, threadId)));
    } else {
      if (values['generated-title']) {
        const info = await forkInfo(server.call, threadId);
        const restated = info.fork
          ? restatesAncestor(title, [info.parentTitle, info.rootTitle].filter(Boolean))
          : null;
        if (restated) {
          throw new Error(`Generated fork title restates its ancestor title "${restated}"; write a topic that names this fork's own branch, or apply an explicit title without --generated-title`);
        }
      }
      const status = await rename(server.call, threadId, title);
      console.log(JSON.stringify({ status, sessionId: threadId, title }));
    }
  } finally {
    clearTimeout(timer);
    server.close();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((error) => {
    console.error(`session-name: ${error.message}`);
    process.exitCode = 1;
  });
}
