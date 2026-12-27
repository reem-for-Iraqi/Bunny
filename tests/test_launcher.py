from contextlib import chdir
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import bootstrap


class Launcher(unittest.TestCase):
    def test_pins(self):
        def version(name):
            return versions[name]
        versions = dict(line.split('==') for line in (bootstrap.ROOT / 'requirements.lock').read_text().splitlines() if line)
        with patch.object(bootstrap.metadata, 'version', side_effect=version):
            self.assertFalse(bootstrap.needs_install())
            versions['telethon'] = '0'
            self.assertTrue(bootstrap.needs_install())
        with patch.object(bootstrap.metadata, 'version', side_effect=bootstrap.metadata.PackageNotFoundError):
            self.assertTrue(bootstrap.needs_install())

    def test_launcher_registers_no_message_input(self):
        from handlers.user import auth
        from telethon import events
        bot = Mock()
        auth.register_auth_handlers(bot, local_only=True)
        calls = bot.add_event_handler.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertIs(calls[0].args[0], auth.local_notice)
        self.assertTrue(all(isinstance(call.args[1], events.CallbackQuery) for call in calls))

    def test_local_files(self):
        from database import snapshots
        with tempfile.TemporaryDirectory() as folder, chdir(folder):
            snapshots.atomic(Path('state'), b'one')
            snapshots.atomic(Path('state'), b'two')
            self.assertEqual(Path('state').read_bytes(), b'two')

    def test_prepare_without_network(self):
        import asyncio
        import config
        from prepare import prepare
        with tempfile.TemporaryDirectory() as folder, chdir(folder):
            with patch.dict(os.environ, BUNNY_KEY_FILE='key'), patch.object(config, 'DB_PATH', 'fresh.db'):
                old = os.umask(0o077)
                try:
                    asyncio.run(prepare(True))
                    key = Path('key').read_bytes()
                    asyncio.run(prepare(False))
                    self.assertEqual(Path('key').read_bytes(), key)
                    self.assertGreater(Path('fresh.db').stat().st_size, 0)
                finally:
                    os.umask(old)
