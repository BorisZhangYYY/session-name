/** Rename exactly the current Codex thread, or report its fork number, through the local app-server. */
import { spawn } from 'node:child_process';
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
const CLIENT = { name: 'session-name', version: '0.0.3' };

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

async function readThread(call, threadId) {
  const { thread } = await call('thread/read', { threadId, includeTurns: false });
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

export async function forkInfo(call, threadId) {
  const thread = await readThread(call, threadId);
  if (!thread.forkedFromId) return { fork: false, title: thread.name ?? null };
  const chain = [threadId];
  const seen = new Set(chain);
  let current = thread;
  while (current.forkedFromId) {
    if (chain.length > MAX_LINEAGE) throw new Error('Codex fork lineage is too deep to resolve safely');
    const parentId = current.forkedFromId;
    if (seen.has(parentId)) throw new Error('Codex fork lineage contains a cycle; refusing to guess a fork number');
    seen.add(parentId);
    chain.push(parentId);
    current = await readThread(call, parentId);
  }
  const siblingsByParent = new Map();
  for (const listed of (await listThreads(call)).values()) {
    if (!listed.forkedFromId) continue;
    const siblings = siblingsByParent.get(listed.forkedFromId) ?? [];
    siblings.push({ id: listed.id, createdAt: listed.createdAt });
    siblingsByParent.set(listed.forkedFromId, siblings);
  }
  return {
    fork: true,
    path: forkPath(chain, siblingsByParent),
    parentSessionId: thread.forkedFromId,
    rootSessionId: chain[chain.length - 1],
    title: thread.name ?? null,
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
  const { values } = parseArgs({ options: { title: { type: 'string' }, 'fork-info': { type: 'boolean' }, help: { type: 'boolean' } } });
  if (values.help) {
    console.log('Usage: node scripts/codex.mjs --title TITLE | --fork-info (requires trusted CODEX_THREAD_ID)');
    return;
  }
  if (values.title !== undefined && values['fork-info']) throw new Error('Pass either --title or --fork-info, not both');
  if (values.title === undefined && !values['fork-info']) throw new Error('Expected --title or --fork-info (see --help)');
  const threadId = process.env.CODEX_THREAD_ID ?? '';
  if (!THREAD_ID.test(threadId)) throw new Error('Trusted current CODEX_THREAD_ID (UUID) is required');
  const { title } = values;
  if (title !== undefined && (!title || title !== title.trim() || /[\p{Cc}\u2028\u2029]/u.test(title))) {
    throw new Error('Title must be a nonempty single line without leading/trailing whitespace or control characters');
  }
  const server = connect();
  const timer = setTimeout(() => server.fail(new Error('Codex app-server timed out')), values['fork-info'] ? 60_000 : 20_000);
  try {
    await server.call('initialize', { clientInfo: CLIENT });
    server.send({ method: 'initialized' });
    if (values['fork-info']) {
      console.log(JSON.stringify(await forkInfo(server.call, threadId)));
    } else {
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
