import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest


ADAPTER = Path(__file__).resolve().parents[1] / 'skills/session-name/scripts/claude-code.py'


def session_id(index):
    return f"{index:08x}-1111-4111-8111-{index:012x}"


IDS = {name: session_id(index) for index, name in enumerate(
    ['root', 'fork1', 'fork2', 'fork3', 'fork1a', 'fork1b', 'fork1a1', 'sdkfork', 'side', 'other'], start=1)}


def plain(own, title=None):
    entries = [
        {"type": "user", "sessionId": own, "uuid": f"{own}-u", "timestamp": "2026-12-23T01:00:00.000Z"},
        {"type": "assistant", "sessionId": own, "uuid": f"{own}-a", "parentUuid": f"{own}-u",
         "timestamp": "2026-12-23T01:00:01.000Z"},
    ]
    if title:
        entries.append({"type": "custom-title", "sessionId": own, "customTitle": title})
    return entries


def cli_fork(own, origins):
    """A `--fork-session` transcript: copied assistant rows keep requestSessionId of the session
    that produced them; rows made in the fork itself carry no marker."""
    entries = []
    for number, origin in enumerate(origins):
        entries.append({"type": "user", "sessionId": own, "uuid": f"{own}-u{number}",
                        "timestamp": "2026-12-23T01:00:00.000Z"})
        entries.append({"type": "assistant", "sessionId": own, "uuid": f"{own}-a{number}",
                        "parentUuid": f"{own}-u{number}", "requestSessionId": origin,
                        "timestamp": "2026-12-23T01:00:01.000Z"})
    return entries


def sdk_fork(own, source):
    entries = []
    for number in range(2):
        entries.append({"type": "user", "sessionId": own, "uuid": f"{own}-u{number}",
                        "forkedFrom": {"sessionId": source, "messageUuid": f"{source}-u{number}"},
                        "timestamp": "2026-12-23T01:00:00.000Z"})
        entries.append({"type": "assistant", "sessionId": own, "uuid": f"{own}-a{number}",
                        "forkedFrom": {"sessionId": source, "messageUuid": f"{source}-a{number}"},
                        "timestamp": "2026-12-23T01:00:01.000Z"})
    return entries


class ClaudeForkInfoTest(unittest.TestCase):
    """Fork numbers: A's forks are 1, 2, 3; forks of fork 1 are 1.1, 1.2; then 1.1.1."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.config = Path(cls.scratch.name) / '.claude'
        project = cls.config / 'projects' / '-probe-project'
        project.mkdir(parents=True)
        files = [
            ('root', plain(IDS['root'], 'Root title')),
            ('fork1', cli_fork(IDS['fork1'], [IDS['root']])),
            ('fork2', cli_fork(IDS['fork2'], [IDS['root']])),
            ('fork3', cli_fork(IDS['fork3'], [IDS['root']])),
            ('fork1a', cli_fork(IDS['fork1a'], [IDS['root'], IDS['fork1']])),
            ('fork1b', cli_fork(IDS['fork1b'], [IDS['root'], IDS['fork1']])),
            ('fork1a1', cli_fork(IDS['fork1a1'], [IDS['root'], IDS['fork1'], IDS['fork1a']])),
            ('sdkfork', sdk_fork(IDS['sdkfork'], IDS['root'])),
            ('side', [{"type": "user", "sessionId": IDS['side'], "isSidechain": True}]),
            ('other', plain(IDS['other'])),
        ]
        # Creation order decides sibling order, so write the files one after another.
        for name, entries in files:
            (project / f"{IDS[name]}.jsonl").write_text(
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
            for name in ('root', 'other'):
                (project / f"{IDS[name]}.jsonl").write_text(
                    "".join(json.dumps(entry) + "\n" for entry in plain(IDS[name])), encoding='utf8')
            mixed = session_id(500)
            (project / f"{mixed}.jsonl").write_text("".join(
                json.dumps(entry) + "\n" for entry in cli_fork(mixed, [IDS['root'], IDS['other']])),
                encoding='utf8')
            env = {key: value for key, value in os.environ.items() if not key.startswith('CLAUDE_')}
            env['CLAUDE_CONFIG_DIR'] = str(config)
            env['CLAUDE_CODE_SESSION_ID'] = mixed
            result = subprocess.run([sys.executable, str(ADAPTER), '--fork-info'], env=env,
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 1)
            self.assertIn('ambiguous', result.stderr)
            self.assertEqual(result.stdout, '')


if __name__ == '__main__':
    unittest.main()
