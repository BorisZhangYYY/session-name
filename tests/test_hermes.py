import importlib.util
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
