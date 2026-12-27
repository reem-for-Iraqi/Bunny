from contextlib import chdir, redirect_stdout
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from utils import setup_env as wizard


class SetupTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(folder))
        self.enterContext(patch.dict(os.environ, {'BUNNY_KEY_FILE': 'test.key'}, clear=True))
        self.enterContext(patch('sys.stdin.isatty', return_value=True))
        self.enterContext(patch('sys.stderr.isatty', return_value=True))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.read = self.enterContext(patch('builtins.input'))
        self.secret = self.enterContext(patch.object(wizard.getpass, 'getpass'))
        self.token = '123:' + 'x' * 35
        self.secret.side_effect = ['b' * 32, self.token, '']

    def test_arabic_first_run(self):
        self.read.side_effect = ['', '123', '456', '@support', 'نعم']
        self.assertTrue(wizard.configure(automatic=True))
        data = dict(line.split('=', 1) for line in wizard.ENV.read_text().splitlines())
        self.assertEqual(data['ADMIN_USERNAME_TO_CONNECT'], 'support')
        self.assertEqual(data['BOT_TOKEN'], self.token)
        self.assertEqual(data['BACKUP_PASSWORD'], '')
        if os.name != 'nt':
            self.assertEqual(wizard.ENV.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.token, self.out.getvalue())
        self.assertFalse(wizard.configure(automatic=True))

    def test_english_host_retries(self):
        self.read.side_effect = ['2', '0', '1', 'oops', '2', 'bad user', 'support']
        self.secret.side_effect = ['bad', 'a' * 32, 'bad', self.token, '$BAD', 'one', 'two', 'ok', 'ok']
        self.assertTrue(wizard.configure())
        self.assertIn('BACKUP_PASSWORD=ok\n', wizard.ENV.read_text())
        self.assertIn('Invalid format', self.out.getvalue())

    def test_existing(self):
        wizard.ENV.write_text('custom')
        self.assertFalse(wizard.configure())
        with self.assertRaises(FileExistsError):
            wizard.save({'OWNER_ID': '5'})
        self.assertEqual(wizard.ENV.read_text(), 'custom')
        self.read.assert_not_called()

    def test_no_terminal(self):
        with patch('sys.stdin.isatty', return_value=False), self.assertRaises(SystemExit):
            wizard.configure(automatic=True)
        self.read.assert_not_called()

    def test_injected(self):
        os.environ['OWNER_ID'] = '7'
        with self.assertRaises(SystemExit):
            wizard.configure(automatic=True)
        os.environ.update(dict.fromkeys(wizard.REQUIRED, 'provided'))
        self.assertFalse(wizard.configure(automatic=True))
        self.read.assert_not_called()
        self.assertFalse(wizard.ENV.exists())

    def test_cancel(self):
        self.read.side_effect = ['2', '1', '2', 'support', 'n']
        with self.assertRaises(SystemExit):
            wizard.configure(automatic=True)
        self.assertFalse(wizard.ENV.exists())

    def test_interrupt(self):
        self.read.side_effect = KeyboardInterrupt
        with self.assertRaises(SystemExit):
            wizard.configure()
        self.assertFalse(wizard.ENV.exists())

    def test_existing_key_or_database(self):
        self.read.return_value = '1'
        Path('database').mkdir()
        for path in (Path('test.key'), Path('database/account_manager.db')):
            path.write_text('original')
            with self.assertRaises(SystemExit):
                wizard.configure(automatic=True)
            self.assertEqual(path.read_text(), 'original')
            path.unlink()
        self.secret.assert_not_called()
        self.assertFalse(wizard.ENV.exists())
