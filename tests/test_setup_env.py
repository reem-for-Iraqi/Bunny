from contextlib import chdir, closing, redirect_stdout
import io
import sqlite3
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from utils import setup_env as wizard
from utils import install_storage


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

    def test_partial_and_empty_env(self):
        wizard.ENV.touch()
        self.read.side_effect = ['2', '123', '456', 'support', 'yes']
        self.assertTrue(wizard.configure(automatic=True))
        wizard.ENV.write_text(wizard.ENV.read_text().replace('OWNER_ID=456', 'OWNER_ID=0') + 'CUSTOM=untouched\n')
        self.read.side_effect = ['2', '987']
        self.secret.reset_mock()
        self.assertFalse(wizard.configure(automatic=True))
        self.secret.assert_not_called()
        self.assertIn('CUSTOM=untouched', wizard.ENV.read_text())
        self.assertIn('OWNER_ID=987', wizard.ENV.read_text())

    def test_resume_and_never_replace_key(self):
        self.read.return_value = 'yes'
        self.assertTrue(install_storage.needs_key(False))
        Path('database').mkdir()
        db = Path('database/account_manager.db')
        db.write_bytes(b'old')
        with self.assertRaises(SystemExit):
            install_storage.needs_key(True)
        self.assertEqual(db.read_bytes(), b'old')
        Path('test.key').write_bytes(b'k' * 32)
        self.assertFalse(install_storage.needs_key(True))
        self.assertEqual(Path('test.key').read_bytes(), b'k' * 32)

    def legacy(self, extra=()):
        import sqlite3
        from database.schema import tables
        Path('database').mkdir(exist_ok=True)
        db = Path('database/account_manager.db')
        with closing(sqlite3.connect(db)) as conn:
            for name, body in tables.items():
                conn.execute(f'CREATE TABLE {name} ({body})')
            for query in extra:
                conn.execute(query)
            conn.commit()
        return db

    def test_legacy_database_needs_no_prompt(self):
        self.legacy(["INSERT INTO sessions (user_id, session_string) VALUES (5, 'demo')"])
        with patch('sys.stdin.isatty', return_value=False):
            self.assertTrue(install_storage.needs_key(True))
        self.read.assert_not_called()
        self.assertFalse(Path('test.key').exists())

    def test_legacy_upgrade_creates_snapshot_before_key(self):
        from database import vault
        self.legacy(["INSERT INTO sessions (user_id, session_string) VALUES (5, 'demo')"])
        os.environ['BACKUP_PASSWORD'] = os.urandom(16).hex()
        with patch('config.DB_PATH', 'database/account_manager.db'):
            install_storage.prepare_storage(True)
        self.assertTrue(vault.key_path().is_file())
        copies = list(Path('database').glob('account_manager.db-pre-upgrade-*.sqlite'))
        self.assertEqual(len(copies), 1)
        with closing(sqlite3.connect(f'file:{copies[0]}?mode=ro', uri=True)) as copy:
            self.assertEqual(copy.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(copy.execute('SELECT session_string FROM sessions').fetchone()[0], 'demo')
        with closing(sqlite3.connect('database/account_manager.db')) as conn:
            value = conn.execute('SELECT session_string FROM sessions').fetchone()[0]
        self.assertTrue(value.startswith(vault.prefix))

    def test_failed_copy_verification_removes_only_trial(self):
        db = self.legacy()
        with patch('database.migration.fingerprint', side_effect=['before','other']), self.assertRaises(SystemExit):
            install_storage.copy_legacy(db)
        self.assertTrue(db.exists())
        self.assertFalse(list(db.parent.glob('*pre-upgrade*')))
        self.assertFalse(Path('test.key').exists())

    def test_reject_unrecognized_legacy_column_or_missing_database(self):
        db = self.legacy(['ALTER TABLE users ADD COLUMN unexpected TEXT'])
        for path in (db, db.with_name('missing')):
            with self.assertRaises(SystemExit):
                install_storage.verify_legacy(path)
        self.assertFalse(Path('test.key').exists())

    def test_copy_includes_committed_wal(self):
        db = self.legacy()
        with closing(sqlite3.connect(db)) as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA wal_autocheckpoint=0')
            conn.execute("INSERT INTO sessions(user_id,session_string) VALUES (5,'demo')")
            conn.commit()
            with closing(sqlite3.connect(install_storage.copy_legacy(db))) as trial:
                self.assertEqual(trial.execute('SELECT user_id FROM sessions').fetchall(), [(5,)])

    def test_encrypted_legacy_sessions_stop(self):
        self.legacy(["INSERT INTO sessions (user_id, session_string) VALUES (5, 'bunny:v1:abc')"])
        with self.assertRaises(SystemExit):
            install_storage.needs_key(True)

    def test_unknown_legacy_table_stops(self):
        self.legacy(["CREATE TABLE extra_table (id INTEGER)"])
        with self.assertRaises(SystemExit):
            install_storage.needs_key(True)

    def test_unreadable_legacy_database_stops(self):
        Path('database').mkdir()
        Path('database/account_manager.db').write_bytes(b'not a database')
        with self.assertRaises(SystemExit):
            install_storage.needs_key(True)

    def test_contact(self):
        for value in (' @support ', 'support', '@support'):
            self.assertEqual(wizard.contact_username(value), 'support')
        for value in ('', 'bad user', 'your_admin_username', '@@support', 'user?x=1'):
            self.assertFalse(wizard.contact_username(value))

    def test_resume_after_key_creation_with_backup_password(self):
        from database import vault
        import config
        from database import db
        os.environ['BACKUP_PASSWORD'] = os.urandom(16).hex()
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with patch.object(config, 'DB_PATH', 'database/account_manager.db'), patch.object(db,'init_db',side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                install_storage.prepare_storage(True)
        key = vault.key_path().read_bytes()
        with patch.object(config, 'DB_PATH', 'database/account_manager.db'):
            install_storage.prepare_storage(False)
            self.assertGreater(Path(config.DB_PATH).stat().st_size, 0)
        self.assertEqual(vault.key_path().read_bytes(), key)
        self.assertFalse(install_storage.SETUP_PENDING.exists())

    def test_unattended_legacy_contact(self):
        wizard.ENV.write_text('API_ID=123\nAPI_HASH=' + 'b'*32 + '\nBOT_TOKEN=' + self.token + '\nOWNER_ID=456\nADMIN_USERNAME_TO_CONNECT=\n')
        Path('database').mkdir()
        Path('database/account_manager.db').write_bytes(b'old')
        with patch('sys.stdin.isatty',return_value=False):
            self.assertFalse(wizard.configure(automatic=True))
        self.read.assert_not_called()
