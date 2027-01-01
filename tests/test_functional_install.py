"""Exercise the host's interactive bootstrap up to the network boundary."""
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import chdir, closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import bootstrap
import config
import main
from utils import setup_env
from utils import install_storage


class Installation(unittest.TestCase):
	def setUp(self):
		root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
		self.enterContext(chdir(root))
		self.enterContext(patch.dict(os.environ, {'BUNNY_KEY_FILE': str(root / 'test.key')}, clear=True))
		self.enterContext(patch.object(config, 'DB_PATH', 'database/account_manager.db'))
		self.enterContext(patch.multiple(bootstrap, ROOT=root, ENV=Path(sys.prefix)))
		self.enterContext(patch.object(bootstrap, 'needs_install', return_value=False))
		self.enterContext(patch.object(bootstrap.subprocess, 'call', side_effect=AssertionError('unexpected subprocess')))
		self.pip_check = self.enterContext(patch.object(bootstrap.subprocess, 'run'))
		self.enterContext(patch('sys.stdin.isatty', return_value=True))
		self.enterContext(patch('sys.stderr.isatty', return_value=True))
		self.output = self.enterContext(redirect_stdout(io.StringIO()))
		self.read = self.enterContext(patch('builtins.input', side_effect=['1', '123', '456', '@support', 'yes']))
		self.token = '123:' + 'x' * 35
		self.enterContext(patch.object(setup_env.getpass, 'getpass', side_effect=['b' * 32, self.token, '']))
		self.service = self.enterContext(patch.object(main, 'main'))
		self.enterContext(patch.object(main.logger, 'close'))
		self.addCleanup(os.umask, os.umask(0o077))

	def test_f93_f94_interactive_restart(self):
		self.assertFalse(list(Path.cwd().iterdir()))
		self.assertEqual(bootstrap.launch(), 0)
		self.pip_check.assert_called_once_with([sys.executable, '-m', 'pip', 'check'], check=True)
		self.service.assert_awaited_once()
		self.assertNotIn(self.token, self.output.getvalue())
		self.assertFalse(install_storage.SETUP_PENDING.exists())
		env = Path('.env').read_bytes()
		self.assertIn(b'OWNER_ID=456', env)
		key = Path('test.key').read_bytes()
		self.assertEqual(len(key), 32)
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			conn.execute('CREATE TABLE install_marker (id INTEGER PRIMARY KEY)')
			conn.execute('INSERT INTO install_marker VALUES (1)')
			conn.commit()
		self.read.reset_mock()
		self.assertEqual(bootstrap.launch(), 0)
		self.read.assert_not_called()
		self.assertEqual(self.service.await_count, 2)
		self.assertEqual(Path('.env').read_bytes(), env)
		self.assertEqual(Path('test.key').read_bytes(), key)
		with closing(sqlite3.connect(config.DB_PATH)) as conn:
			self.assertEqual(conn.execute('SELECT id FROM install_marker').fetchall(), [(1,)])
			self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone(), ('ok',))

	def test_f93_f94_existing_data_blocks_setup(self):
		path = Path(config.DB_PATH)
		path.parent.mkdir()
		path.write_bytes(b'previous data')
		with self.assertRaises(SystemExit):
			bootstrap.launch()
		self.service.assert_not_awaited()
		self.assertEqual(path.read_bytes(), b'previous data')
		self.assertFalse(Path('.env').exists())
		self.assertFalse(Path('test.key').exists())
