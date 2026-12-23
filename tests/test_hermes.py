import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ADAPTER = Path(__file__).resolve().parents[1] / 'skills/session-name/scripts/hermes.py'


class HermesTitleTest(unittest.TestCase):
    def run_adapter(self, arg):
        env = {key: value for key, value in os.environ.items() if key not in {
            'HERMES_HOME', 'HERMES_SESSION_ID',
        }}
        return subprocess.run([sys.executable, str(ADAPTER), arg], env=env,
                              capture_output=True, text=True, timeout=5)

    def test_prepares_generated_spacing_without_a_session(self):
        result = self.run_adapter('--prepare-generated-title=[docs] 比较 A  B')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '[docs] 比较 A B\n')

    def test_rejects_invisible_characters_in_generated_title(self):
        result = self.run_adapter('--prepare-generated-title=Before\u200dafter')
        self.assertEqual(result.returncode, 1)
        self.assertIn('cannot preserve', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_rejects_multiline_generated_title(self):
        result = self.run_adapter('--prepare-generated-title=first\nsecond')
        self.assertEqual(result.returncode, 1)
        self.assertIn('cannot preserve', result.stderr)
        self.assertEqual(result.stdout, '')


class HermesRenameTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('hermes_adapter', ADAPTER)
        assert spec is not None and spec.loader is not None
        self.adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.adapter)
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        home = Path(scratch.name).resolve()
        with sqlite3.connect(home / 'state.db') as db:
            db.execute('CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT)')
            db.execute('INSERT INTO sessions VALUES (?, ?)', ('review_session', 'Existing title'))
        env = patch.dict(os.environ, HERMES_HOME=str(home), HERMES_SESSION_ID='review_session')
        env.start()
        self.addCleanup(env.stop)
        cli = patch.object(self.adapter.subprocess, 'run')
        self.cli = cli.start()
        self.addCleanup(cli.stop)

    def test_exact_title_with_repeated_spaces_is_not_rewritten(self):
        with self.assertRaisesRegex(ValueError, 'cannot preserve'):
            self.adapter.rename('Do  not rewrite')
        self.cli.assert_not_called()

    def test_refuses_a_partial_session_id_before_rename(self):
        with patch.dict(os.environ, HERMES_SESSION_ID='review'):
            with self.assertRaisesRegex(ValueError, 'No exact session'):
                self.adapter.rename('New title')
        self.cli.assert_not_called()

    def test_existing_title_does_not_invoke_rename(self):
        self.assertEqual(self.adapter.rename('Existing title'), ('unchanged', 'review_session'))
        self.cli.assert_not_called()

    def test_cli_success_is_not_confirmation_without_exact_readback(self):
        self.cli.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        with self.assertRaisesRegex(ValueError, 'did not read back with the exact title'):
            self.adapter.rename('New title')
        self.cli.assert_called_once()


class HermesForkInfoTest(unittest.TestCase):
    """Fork numbers: A's forks are 1, 2, 3; forks of fork 1 are 1.1, 1.2; then 1.1.1."""

    ROWS = (
        # id, parent_session_id, model_config, started_at, title
        ('root', None, None, 1.0, 'Root session'),
        ('fork1', 'root', '{"_branched_from": "root"}', 2.0, None),
        ('fork2', 'root', '{"_branched_from": "root"}', 3.0, None),
        ('fork3', 'root', '{"_branched_from": "root"}', 4.0, None),
        ('fork1a', 'fork1', '{"_branched_from": "fork1"}', 5.0, None),
        ('fork1b', 'fork1', '{"_branched_from": "fork1"}', 6.0, None),
        ('fork1a1', 'fork1a', '{"_branched_from": "fork1a"}', 7.0, None),
        # Compression continuation of fork2: model_config is copied verbatim, so the inherited
        # marker names root, not this row's parent. It must not count as a fork of root.
        ('fork2c', 'fork2', '{"_branched_from": "root"}', 8.0, None),
        ('fork2c1', 'fork2c', '{"_branched_from": "fork2c"}', 9.0, None),
        ('delegate', 'root', '{"_delegate_from": "root"}', 10.0, None),
        ('reset', 'root', '{"_reset_from": "root"}', 11.0, None),
    )

    def setUp(self):
        spec = importlib.util.spec_from_file_location('hermes_adapter', ADAPTER)
        assert spec is not None and spec.loader is not None
        self.adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.adapter)
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        with sqlite3.connect(self.home / 'state.db') as db:
            db.execute('CREATE TABLE sessions (id TEXT PRIMARY KEY, parent_session_id TEXT, '
                       'model_config TEXT, started_at REAL, title TEXT)')
            db.executemany('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', self.ROWS)
        env = patch.dict(os.environ, HERMES_HOME=str(self.home), HERMES_SESSION_ID='fork1a1')
        env.start()
        self.addCleanup(env.stop)

    def info(self, session_id):
        with patch.dict(os.environ, HERMES_SESSION_ID=session_id):
            with sqlite3.connect(self.home / 'state.db') as connection:
                connection.row_factory = sqlite3.Row
                return self.adapter.fork_info(connection, session_id)

    def test_normal_sessions_are_not_forks(self):
        expected = {'root': 'Root session', 'fork2c': None, 'delegate': None, 'reset': None}
        for session_id, title in expected.items():
            self.assertEqual(self.info(session_id), {'fork': False, 'title': title}, session_id)

    def test_forks_of_one_session_number_in_creation_order(self):
        self.assertEqual(self.info('fork1')['path'], '1')
        self.assertEqual(self.info('fork2')['path'], '2')
        self.assertEqual(self.info('fork3')['path'], '3')
        for session_id in ('fork1', 'fork2', 'fork3'):
            self.assertEqual(self.info(session_id)['parentSessionId'], 'root')
            self.assertEqual(self.info(session_id)['rootSessionId'], 'root')

    def test_nested_forks_extend_the_path(self):
        self.assertEqual(self.info('fork1a')['path'], '1.1')
        self.assertEqual(self.info('fork1b')['path'], '1.2')
        self.assertEqual(self.info('fork1a1')['path'], '1.1.1')
        self.assertEqual(self.info('fork1a1')['rootSessionId'], 'root')

    def test_a_fork_of_a_continuation_numbers_under_the_original_fork(self):
        self.assertEqual(self.info('fork2c1')['path'], '2.1')
        self.assertEqual(self.info('fork2c1')['rootSessionId'], 'root')

    def test_unknown_session_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'No exact session'):
            self.info('fork')

    def test_cli_reports_the_fork_number_without_writing(self):
        env = {key: value for key, value in os.environ.items() if key not in {'HERMES_HOME', 'HERMES_SESSION_ID'}}
        env.update(HERMES_HOME=str(self.home), HERMES_SESSION_ID='fork1b')
        result = subprocess.run([sys.executable, str(ADAPTER), '--fork-info'], env=env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            'fork': True, 'path': '1.2', 'parentSessionId': 'fork1', 'rootSessionId': 'root', 'title': None,
        })
        with sqlite3.connect(self.home / 'state.db') as db:
            rows = db.execute('SELECT id, parent_session_id, model_config, started_at, title '
                              'FROM sessions ORDER BY started_at').fetchall()
        self.assertEqual(rows, [tuple(row) for row in self.ROWS])

    def test_cli_refuses_a_session_missing_from_the_store(self):
        env = {key: value for key, value in os.environ.items() if key not in {'HERMES_HOME', 'HERMES_SESSION_ID'}}
        env.update(HERMES_HOME=str(self.home), HERMES_SESSION_ID='missing')
        result = subprocess.run([sys.executable, str(ADAPTER), '--fork-info'], env=env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn('No exact session', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_store_without_lineage_columns_fails_instead_of_guessing(self):
        with sqlite3.connect(self.home / 'legacy.db') as db:
            db.execute('CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT)')
        env = {key: value for key, value in os.environ.items() if key not in {'HERMES_HOME', 'HERMES_SESSION_ID'}}
        env.update(HERMES_HOME=str(self.home), HERMES_SESSION_ID='fork1')
        # The adapter reads <home>/state.db; point it at a store shaped like the legacy one.
        (self.home / 'state.db').rename(self.home / 'state.db.full')
        (self.home / 'legacy.db').rename(self.home / 'state.db')
        result = subprocess.run([sys.executable, str(ADAPTER), '--fork-info'], env=env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn('no such column', result.stderr)
        self.assertEqual(result.stdout, '')
