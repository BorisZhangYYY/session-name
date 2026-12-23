import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { copyFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

function run(t, args, config, envOverrides = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'session-name-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const skill = join(dir, 'session-name');
  const cwd = join(dir, 'unrelated-project');
  mkdirSync(cwd);
  mkdirSync(join(skill, 'scripts'), { recursive: true });
  mkdirSync(join(skill, 'references'));
  for (const file of ['scripts/title.mjs', 'references/prefixes.json']) {
    copyFileSync(new URL(`../skills/session-name/${file}`, import.meta.url), join(skill, file));
  }
  if (config !== undefined) writeFileSync(join(skill, 'references', 'config.json'), JSON.stringify(config));
  const env = { ...process.env, HOME: dir, XDG_CONFIG_HOME: dir, ...envOverrides };
  delete env.SESSION_NAME_CONFIG;
  return spawnSync(process.execPath, [join(skill, 'scripts', 'title.mjs'), ...args], {
    cwd, env, encoding: 'utf8',
  });
}

test('built-in bugfix category renders a searchable title without a date', (t) => {
  const result = run(t, ['format', '--type', 'bugfix', '--topic', '修复登录超时']);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout.trim(), '[bugfix] 修复登录超时');
});

test('help documents the equals form for a topic starting with a dash', (t) => {
  const help = run(t, ['--help']);
  assert.equal(help.status, 0, help.stderr);
  assert.match(help.stdout, /--topic=TOPIC/);
  const result = run(t, ['format', '--type=docs', '--topic=--help 参数说明']);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout.trim(), '[docs] --help 参数说明');
});

test('user categories extend defaults and date supports the legacy format', (t) => {
  const result = run(t, ['format', '--type', 'research', '--topic', 'Agent 压测', '--date', '20261125'], {
    prefixes: { research: 'A research investigation' }, template: '{date}-{topic}',
  });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout.trim(), '20261125-Agent 压测');
});

test('effective categories honor removed, added, and redefined defaults', (t) => {
  const config = {
    prefixes: { feat: null, build: 'Add a new capability.', discuss: 'Weigh deployment options.' },
  };
  const result = run(t, ['config'], config);
  assert.equal(result.status, 0, result.stderr);
  const resolved = JSON.parse(result.stdout);
  assert.equal('feat' in resolved.prefixes, false);
  assert.ok(resolved.prefixes.learn);
  assert.equal(resolved.prefixes.discuss, config.prefixes.discuss);
  assert.equal(resolved.prefixes.build, config.prefixes.build);
  const disabled = run(t, ['format', '--type=feat', '--topic=Add preview'], config);
  assert.equal(disabled.status, 1);
  assert.match(disabled.stderr, /Unknown category: feat/);
  assert.equal(disabled.stdout, '');
  const custom = run(t, ['format', '--type=build', '--topic=Add preview'], config);
  assert.equal(custom.status, 0, custom.stderr);
  assert.equal(custom.stdout.trim(), '[build] Add preview');
});

test('unknown category fails closed and prints no title', (t) => {
  const result = run(t, ['format', '--type', 'unknown', '--topic', 'Something']);
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /unknown category/i);
  assert.equal(result.stdout, '');
});

test('local calendar date comes from the tool runtime timezone', (t) => {
  const timeZone = 'Asia/Shanghai';
  const date = () => new Intl.DateTimeFormat('fr-CA', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date()).replace(/-/g, '');
  const before = date();
  const result = run(t, ['format', '--topic', '主题'], { template: '{date}-{topic}' }, { TZ: timeZone });
  assert.equal(result.status, 0, result.stderr);
  assert.ok([`${before}-主题`, `${date()}-主题`].includes(result.stdout.trim()));
});

test('a malformed template is rejected before printing a title', (t) => {
  const result = run(t, ['format', '--topic', 'Theme'], { template: '[{typo}] {topic}' });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /unknown template placeholder/i);
  assert.equal(result.stdout, '');
});

test('multiline topic is rejected before printing a title', (t) => {
  const result = run(t, ['format', '--topic', 'Line\nBreak']);
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /single line/i);
  assert.equal(result.stdout, '');
});

test('default config is used when the implicit config file is absent', (t) => {
  const result = run(t, ['format', '--topic', 'Schema choices']);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout.trim(), '[discuss] Schema choices');
});

test('explicit day must be a valid calendar date', (t) => {
  const result = run(t, ['format', '--topic', 'Release', '--date', '20260230']);
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /valid YYYYMMDD calendar date/);
});

test('a fork session renders its fork number before the category', (t) => {
  const first = run(t, ['format', '--type=feat', '--topic=支持自定义会话前缀', '--fork=1']);
  assert.equal(first.status, 0, first.stderr);
  assert.equal(first.stdout.trim(), '#1 [feat] 支持自定义会话前缀');
  const nested = run(t, ['format', '--type=bugfix', '--topic=修复登录超时', '--fork=1.2.1']);
  assert.equal(nested.status, 0, nested.stderr);
  assert.equal(nested.stdout.trim(), '#1.2.1 [bugfix] 修复登录超时');
});

test('a fork number must be a dotted path of positive integers', (t) => {
  for (const fork of ['0', '01', '1.', '.1', '1..2', '1.0', 'a', '', '-1', '1 2', '#1']) {
    const result = run(t, ['format', '--topic=主题', `--fork=${fork}`]);
    assert.notEqual(result.status, 0, fork);
    assert.match(result.stderr, /fork must be/i);
    assert.equal(result.stdout, '', fork);
  }
});

test('forkTemplate is configurable and must keep the fork number and topic', (t) => {
  const suffix = run(t, ['format', '--type=docs', '--topic=参数说明', '--fork=2'], {
    forkTemplate: '[{type}] {topic} #{fork}',
  });
  assert.equal(suffix.status, 0, suffix.stderr);
  assert.equal(suffix.stdout.trim(), '[docs] 参数说明 #2');
  const dated = run(t, ['format', '--topic=主题', '--fork=1.1', '--date=20261223'], {
    forkTemplate: '#{fork} [{type}] {date} {topic}',
  });
  assert.equal(dated.status, 0, dated.stderr);
  assert.equal(dated.stdout.trim(), '#1.1 [discuss] 20261223 主题');
  const missing = run(t, ['format', '--topic=主题', '--fork=1'], { forkTemplate: '[{type}] {topic}' });
  assert.equal(missing.status, 1);
  assert.match(missing.stderr, /forkTemplate must include \{fork\} and \{topic\}/);
  assert.equal(missing.stdout, '');
  const unknown = run(t, ['format', '--topic=主题', '--fork=1'], { forkTemplate: '#{fork} [{typo}] {topic}' });
  assert.equal(unknown.status, 1);
  assert.match(unknown.stderr, /unknown forkTemplate placeholder/i);
  assert.equal(unknown.stdout, '');
});

test('a normal template cannot carry a fork number', (t) => {
  const result = run(t, ['format', '--topic=主题'], { template: '#{fork} {topic}' });
  assert.equal(result.status, 1);
  assert.match(result.stderr, /unknown template placeholder/i);
  assert.equal(result.stdout, '');
});

test('effective config exposes the fork template', (t) => {
  const result = run(t, ['config']);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(JSON.parse(result.stdout).forkTemplate, '#{fork} [{type}] {topic}');
});
