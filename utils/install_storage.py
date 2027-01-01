"""تجهيز التخزين والمفتاح عند أول تثبيت والتحقق من القاعدة القديمة."""
import os
import sys
import tempfile
from contextlib import closing
from pathlib import Path


def check_fresh_install() -> None:
    # A missing configuration is not proof of a new installation.
    from database import vault
    db = Path('database/account_manager.db')
    existing = (os.path.lexists(vault.key_path()) or os.path.lexists(db)
                or any(db.parent.glob(db.name + '-*')) or Path('bot_session.session').exists()
                or Path('data/media').exists() or Path('database/backups').exists() or Path('database/recovery').exists())
    if existing:
        raise SystemExit('Restore your existing .env and key / استعد ملف الإعدادات والمفتاح الأصليين')


SETUP_PENDING = Path('database/.setup-pending')


def prepare_storage(fresh: bool) -> None:
    import asyncio

    from database import vault
    from prepare import prepare
    create = needs_key(fresh)
    db = Path('database/account_manager.db')
    if create:
        if not db.is_file():
            check_fresh_install()
        SETUP_PENDING.parent.mkdir(parents=True, exist_ok=True)
        if SETUP_PENDING.is_symlink():
            raise SystemExit('Invalid pending setup path')
        SETUP_PENDING.write_text(str(vault.key_path().resolve()), encoding='utf-8')
    if not SETUP_PENDING.is_file() or SETUP_PENDING.is_symlink():
        return
    if SETUP_PENDING.read_text(encoding='utf-8') != str(vault.key_path().resolve()):
        raise SystemExit('Setup key path changed. Restore the original key.')
    if create and db.is_file() and db.stat().st_size:
        # البندان 2 و4: نسخة أصلية منفصلة ومتحققة قبل إنشاء المفتاح الجديد، ثم الترقية بلا أمر يدوي.
        copy_legacy(db)
        asyncio.run(prepare(True))
    elif not os.path.lexists(db):
        asyncio.run(prepare(create))
    if db.is_file() and db.stat().st_size:
        SETUP_PENDING.unlink(missing_ok=True)


def copy_legacy(db: Path) -> Path:
    import sqlite3

    from database.migration import columns, fingerprint
    from database.schema import tables
    # Keep the read snapshot pinned through backup and comparison, including WAL.
    with tempfile.NamedTemporaryFile(dir=db.parent, prefix=db.name + '-pre-upgrade-',
                                     suffix='.sqlite', delete=False) as file:
        target = Path(file.name)
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as source, \
                closing(sqlite3.connect(target)) as trial:
            source.execute('BEGIN')
            fields = {name: columns(source, name) for name in tables}
            source.backup(trial)
            if (trial.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                    or fingerprint(source, fields) != fingerprint(trial, fields)):
                raise SystemExit('Rollback copy failed verification / فشل التحقق من نسخة الرجوع')
            trial.execute('PRAGMA journal_mode=DELETE')
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def verify_legacy(db: Path) -> None:
    """البندان 2 و3: تحقّق تلقائي من قاعدة قديمة قبل إنشاء المفتاح الجديد. لا يعدّل شيئاً."""
    import sqlite3

    from database.schema import definitions, tables
    try:
        conn = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
    except sqlite3.Error:
        raise SystemExit('Legacy database cannot be opened / تعذّر فتح القاعدة القديمة') from None
    with closing(conn):
        try:
            conn.execute('PRAGMA integrity_check').fetchone()
        except sqlite3.Error:
            raise SystemExit('Legacy database is not readable / القاعدة القديمة غير قابلة للقراءة') from None
        if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise SystemExit('Legacy database failed the integrity check / فشل فحص سلامة القاعدة القديمة')
        existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")} - {'sqlite_sequence'}
        if not existing or existing - set(tables):
            raise SystemExit('Unknown tables in the legacy database / جداول غير معروفة في القاعدة القديمة')
        for name in existing:
            known = {key for key, _ in definitions(tables[name])}
            current = {row[1] for row in conn.execute(f'PRAGMA table_info({name})')}
            if current - known:
                raise SystemExit('Unknown columns in the legacy database / أعمدة غير معروفة في القاعدة القديمة')
        if 'sessions' in existing:
            for value, in conn.execute('SELECT session_string FROM sessions'):
                if value and ':v1:' in value:
                    raise SystemExit('Legacy sessions are encrypted; restore the original key / الجلسات مشفرة، استعد المفتاح الأصلي')


def needs_key(fresh: bool) -> bool:
    from database import vault
    if os.path.lexists(vault.key_path()):
        vault.cipher()
        return False
    db = Path('database/account_manager.db')
    if db.is_file() and db.stat().st_size:
        verify_legacy(db)
        return True
    check_fresh_install()
    if not fresh:
        if not sys.stdin.isatty() or not sys.stderr.isatty():
            raise SystemExit('Missing key. Restore the original key or confirm a new installation locally.')
        confirm_install(True)
    return True


def confirm_install(ar: bool) -> None:
    prompt = ('تثبيت جديد وإنشاء مفتاح وقاعدة بيانات؟ [y/N] ' if ar else
              'New installation? Create a key and database? [y/N] ')
    if input(prompt).strip().lower() not in ('y', 'yes', 'نعم'):
        raise SystemExit('Setup cancelled / أُلغي الإعداد')
