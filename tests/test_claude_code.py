import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch


ADAPTER = Path(__file__).resolve().parents[1] / 'skills/session-name/scripts/claude-code.py'


def session_id(index):
    return f"{index:08x}-1111-4111-8111-{index:012x}"


IDS = {name: session_id(index) for index, name in enumerate(
    ['root', 'fork1', 'fork2', 'fork3', 'fork1a', 'fork1b', 'fork1a1', 'sdkfork', 'side', 'other',
     'crossdir'], start=1)}


def user_row(own, uuid, text, **extra):
    entry = {"type": "user", "sessionId": own, "uuid": uuid, "parentUuid": None,
             "timestamp": "2026-12-23T01:00:00.000Z",
             "message": {"role": "user", "content": text}}
    entry.update(extra)
    return entry


def assistant_row(own, uuid, parent, text, **extra):
    entry = {"type": "assistant", "sessionId": own, "uuid": uuid, "parentUuid": parent,
             "timestamp": "2026-12-23T01:00:01.000Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
    entry.update(extra)
    return entry


def messages(entries):
    return [entry for entry in entries if entry.get("type") in {"user", "assistant"}]


def plain(own, title=None):
    entries = [user_row(own, f"{own}-u", "root question"),
               assistant_row(own, f"{own}-a", f"{own}-u", "root answer")]
    if title:
        entries.append({"type": "custom-title", "sessionId": own, "customTitle": title})
    return entries


def cli_fork(own, sources):
    """A `--fork-session` transcript: copied rows keep the source uuids, copied assistant rows keep
    `requestSessionId` of the session that produced them, and copied user rows carry no marker."""
    entries = []
    for origin, rows in sources:
        for row in messages(rows):
            copied = dict(row)
            copied["sessionId"] = own
            if copied["type"] == "assistant":
                copied["requestSessionId"] = origin
            entries.append(copied)
    return entries


def sdk_fork(own, source, rows):
    """An Agent SDK `fork_session()` transcript: every copied row carries `forkedFrom`."""
    entries = []
    for row in messages(rows):
        copied = dict(row)
        copied["sessionId"] = own
        copied["forkedFrom"] = {"sessionId": source, "messageUuid": row["uuid"]}
        entries.append(copied)
    return entries


class ClaudeForkInfoTest(unittest.TestCase):
    """Fork numbers: A's forks are 1, 2, 3; forks of fork 1 are 1.1, 1.2; then 1.1.1."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.config = Path(cls.scratch.name) / '.claude'
        project = cls.config / 'projects' / '-probe-project'
        other_project = cls.config / 'projects' / '-other-project'
        project.mkdir(parents=True)
        other_project.mkdir(parents=True)

        root = plain(IDS['root'], 'Root title')
        fork1 = cli_fork(IDS['fork1'], [(IDS['root'], root)]) + [
            user_row(IDS['fork1'], f"{IDS['fork1']}-u1", "fork1 question"),
            assistant_row(IDS['fork1'], f"{IDS['fork1']}-a1", f"{IDS['fork1']}-u1", "fork1 answer"),
        ]
        fork1a = cli_fork(IDS['fork1a'], [(IDS['root'], root), (IDS['fork1'], fork1)]) + [
            user_row(IDS['fork1a'], f"{IDS['fork1a']}-u1", "fork1a question"),
        ]
        files = [
            (project, 'root', root),
            (project, 'fork1', fork1),
            (project, 'fork2', cli_fork(IDS['fork2'], [(IDS['root'], root)])),
            (project, 'fork3', cli_fork(IDS['fork3'], [(IDS['root'], root)])),
            (project, 'fork1a', fork1a),
            (project, 'fork1b', cli_fork(IDS['fork1b'], [(IDS['root'], root), (IDS['fork1'], fork1)])),
            (project, 'fork1a1', cli_fork(IDS['fork1a1'], [(IDS['root'], root), (IDS['fork1'], fork1),
                                                          (IDS['fork1a'], fork1a)])),
            (project, 'sdkfork', sdk_fork(IDS['sdkfork'], IDS['root'], root)),
            (project, 'side', [{"type": "user", "sessionId": IDS['side'], "isSidechain": True}]),
            (project, 'other', plain(IDS['other'])),
            # A fork resumed from another working directory lands in another project folder.
            (other_project, 'crossdir', cli_fork(IDS['crossdir'], [(IDS['root'], root)]) + [
                user_row(IDS['crossdir'], f"{IDS['crossdir']}-u1", "crossdir question"),
            ]),
        ]
        # Creation order decides sibling order, so write the files one after another.
        for directory, name, entries in files:
            (directory / f"{IDS[name]}.jsonl").write_text(
                "".join(json.dumps(entry) + "\n" for entry in entries), encoding='utf8')
            time.sleep(0.02)

    def run_adapter(self, *args, session=None):
        env = {key: value for key, value in os.environ.items() if not key.startswith('CLAUDE_')}
        env['CLAUDE_CONFIG_DIR'] = str(self.config)
        env['CLAUDE_CODE_SESSION_ID'] = IDS[session] if session else 'not-a-uuid'
        return subprocess.run([sys.executable, str(ADAPTER), *args], env=env,
                              capture_output=True, text=True, timeout=20)

    def info(self, name):
        result = self.run_adapter('--fork-info', session=name)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_plain_and_sidechain_sessions_are_not_forks(self):
        self.assertEqual(self.info('root'), {"fork": False, "title": "Root title"})
        self.assertEqual(self.info('other'), {"fork": False, "title": None})
        self.assertEqual(self.info('side'), {"fork": False, "title": None})

    def test_forks_of_one_session_number_in_creation_order(self):
        for name, path in (('fork1', '1'), ('fork2', '2'), ('fork3', '3')):
            info = self.info(name)
            self.assertEqual(info['path'], path)
            self.assertEqual(info['parentSessionId'], IDS['root'])
            self.assertEqual(info['rootSessionId'], IDS['root'])
            self.assertEqual(info['signal'], 'requestSessionId')

    def test_nested_forks_extend_the_path(self):
        self.assertEqual(self.info('fork1a')['path'], '1.1')
        self.assertEqual(self.info('fork1b')['path'], '1.2')
        deepest = self.info('fork1a1')
        self.assertEqual(deepest['path'], '1.1.1')
        self.assertEqual(deepest['parentSessionId'], IDS['fork1a'])
        self.assertEqual(deepest['rootSessionId'], IDS['root'])

    def test_sdk_fork_uses_its_own_marker_and_joins_the_same_numbering(self):
        info = self.info('sdkfork')
        self.assertEqual(info['path'], '4')
        self.assertEqual(info['signal'], 'forkedFrom')
        self.assertEqual(info['parentSessionId'], IDS['root'])

    def test_a_fork_in_another_project_directory_is_still_numbered(self):
        info = self.info('crossdir')
        self.assertEqual(info['path'], '5')
        self.assertEqual(info['parentSessionId'], IDS['root'])

    def test_parent_and_root_titles_are_reported_for_forks(self):
        info = self.info('fork1a')
        self.assertEqual(info['parentTitle'], None)
        self.assertEqual(info['rootTitle'], 'Root title')

    def test_own_work_excludes_the_copied_prefix(self):
        own = self.info('fork1')['ownWork']
        self.assertEqual(own['inheritedMessages'], 2)
        self.assertEqual(own['ownMessages'], 2)
        self.assertEqual(own['firstOwnMessage'],
                         {"id": f"{IDS['fork1']}-u1", "role": "user", "preview": "fork1 question"})
        self.assertEqual(own['lastOwnUserMessage']['preview'], "fork1 question")

    def test_a_copied_user_row_without_a_marker_is_still_inherited(self):
        path = self.config / 'projects' / '-probe-project' / f"{IDS['fork2']}.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding='utf8').splitlines()]
        copied_user = next(row for row in rows if row['type'] == 'user')
        copied_assistant = next(row for row in rows if row['type'] == 'assistant')
        self.assertNotIn('requestSessionId', copied_user)
        self.assertEqual(copied_assistant['requestSessionId'], IDS['root'])
        own = self.info('fork2')['ownWork']
        self.assertEqual(own['inheritedMessages'], 2)
        self.assertEqual(own['ownMessages'], 0)
        self.assertIsNone(own['firstOwnMessage'])
        self.assertIsNone(own['lastOwnUserMessage'])

    def test_a_fork_of_a_fork_inherits_the_whole_chain(self):
        own = self.info('fork1a')['ownWork']
        self.assertEqual(own['inheritedMessages'], 6)
        self.assertEqual(own['ownMessages'], 1)
        self.assertEqual(own['firstOwnMessage']['preview'], "fork1a question")

    def test_unknown_session_is_refused(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith('CLAUDE_')}
        env['CLAUDE_CONFIG_DIR'] = str(self.config)
        env['CLAUDE_CODE_SESSION_ID'] = session_id(999)
        result = subprocess.run([sys.executable, str(ADAPTER), '--fork-info'], env=env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 1)
        self.assertIn('No exact local Claude Code session found', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_untrusted_session_id_is_rejected(self):
        result = self.run_adapter('--fork-info')
        self.assertEqual(result.returncode, 2)
        self.assertIn('CLAUDE_CODE_SESSION_ID', result.stderr)

    def test_title_and_fork_info_are_mutually_exclusive(self):
        result = self.run_adapter('--fork-info', '--title=Anything', session='root')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, '')

    def test_fork_info_does_not_write(self):
        path = self.config / 'projects' / '-probe-project' / f"{IDS['fork1']}.jsonl"
        before = path.read_bytes()
        self.info('fork1')
        self.assertEqual(path.read_bytes(), before)

    def test_ambiguous_lineage_fails_closed(self):
        with TemporaryDirectory() as scratch:
            config = Path(scratch) / '.claude'
            project = config / 'projects' / '-probe'
            project.mkdir(parents=True)
            rows = {name: plain(IDS[name]) for name in ('root', 'other')}
            for name in ('root', 'other'):
                (project / f"{IDS[name]}.jsonl").write_text(
                    "".join(json.dumps(entry) + "\n" for entry in rows[name]), encoding='utf8')
            mixed = session_id(500)
            (project / f"{mixed}.jsonl").write_text("".join(
                json.dumps(entry) + "\n" for entry in cli_fork(
                    mixed, [(IDS['root'], rows['root']), (IDS['other'], rows['other'])])), encoding='utf8')
            env = {key: value for key, value in os.environ.items() if not key.startswith('CLAUDE_')}
            env['CLAUDE_CONFIG_DIR'] = str(config)
            env['CLAUDE_CODE_SESSION_ID'] = mixed
            result = subprocess.run([sys.executable, str(ADAPTER), '--fork-info'], env=env,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 1)
            self.assertIn('ambiguous', result.stderr)
            self.assertEqual(result.stdout, '')

    def test_an_unclassifiable_row_reports_unknown_own_work(self):
        with TemporaryDirectory() as scratch:
            config = Path(scratch) / '.claude'
            project = config / 'projects' / '-probe'
            project.mkdir(parents=True)
            root = plain(IDS['root'])
            (project / f"{IDS['root']}.jsonl").write_text(
                "".join(json.dumps(entry) + "\n" for entry in root), encoding='utf8')
            fork = session_id(600)
            rows = cli_fork(fork, [(IDS['root'], root)]) + [
                {"type": "user", "sessionId": fork, "message": {"role": "user", "content": "no uuid"}},
            ]
            (project / f"{fork}.jsonl").write_text(
                "".join(json.dumps(entry) + "\n" for entry in rows), encoding='utf8')
            env = {key: value for key, value in os.environ.items() if not key.startswith('CLAUDE_')}
            env['CLAUDE_CONFIG_DIR'] = str(config)
            env['CLAUDE_CODE_SESSION_ID'] = fork
            result = subprocess.run([sys.executable, str(ADAPTER), '--fork-info'], env=env,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIsNone(json.loads(result.stdout)['ownWork'])

    def test_a_missing_ancestor_transcript_leaves_own_work_unknown(self):
        spec = importlib.util.spec_from_file_location('claude_adapter', ADAPTER)
        assert spec is not None and spec.loader is not None
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        with TemporaryDirectory() as scratch:
            config = Path(scratch) / '.claude'
            project = config / 'projects' / '-probe'
            project.mkdir(parents=True)
            fork = session_id(700)
            (project / f"{fork}.jsonl").write_text(
                json.dumps(user_row(fork, f"{fork}-u1", "orphan question")) + "\n", encoding='utf8')
            with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(config)):
                self.assertIsNone(adapter.own_work(fork, [fork, session_id(701)]))

    def test_topic_of_drops_decorations(self):
        spec = importlib.util.spec_from_file_location('claude_adapter', ADAPTER)
        assert spec is not None and spec.loader is not None
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        self.assertEqual(adapter.topic_of('#1.2 [docs] Add custom title prefixes'),
                         'add custom title prefixes')
        self.assertEqual(adapter.topic_of('[feat] 20261231-ship it'), 'ship it')
        self.assertEqual(adapter.restates_ancestor('#1 [docs] 邮储投产环境准备', ['邮储投产环境准备']),
                         '邮储投产环境准备')
        self.assertIsNone(adapter.restates_ancestor('#1 [bugfix] offline_static pymysql 修复',
                                                   ['邮储投产环境准备']))

    def test_a_generated_fork_title_that_restates_the_parent_is_refused(self):
        path = self.config / 'projects' / '-probe-project' / f"{IDS['fork1']}.jsonl"
        before = path.read_bytes()
        result = self.run_adapter('--title=#1 [docs] Root title', '--generated-title', session='fork1')
        self.assertEqual(result.returncode, 1)
        self.assertIn('restates its ancestor title', result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertEqual(path.read_bytes(), before)

    def test_a_generated_fork_title_that_names_its_own_branch_passes_the_guard(self):
        result = self.run_adapter('--title=#1 [bugfix] offline_static pymysql 修复',
                                  '--generated-title', session='fork1')
        # The guard passes; the run then stops at the SDK import, which this interpreter lacks.
        self.assertEqual(result.returncode, 1)
        self.assertIn('Claude Agent SDK', result.stderr)
        self.assertNotIn('restates', result.stderr)


if __name__ == '__main__':
    unittest.main()
