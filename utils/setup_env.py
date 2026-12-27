"""Local, interactive configuration for Bunny. Uses only the standard library."""
import getpass
import os
from pathlib import Path
import re
import sys
import tempfile
import warnings

ENV = Path('.env')
REQUIRED = ('API_ID', 'API_HASH', 'BOT_TOKEN', 'OWNER_ID')
FIELDS = (
    ('API_ID', 'معرّف التطبيق', 'App ID', r'[1-9][0-9]{0,9}', False),
    ('API_HASH', 'هاش التطبيق', 'App hash', r'[a-fA-F0-9]{32}', True),
    ('BOT_TOKEN', 'توكن البوت', 'Bot token', r'[1-9][0-9]*:[a-zA-Z0-9_-]{20,}', True),
    ('OWNER_ID', 'معرّف المالك', 'Owner ID', r'[1-9][0-9]{0,18}', False),
    ('ADMIN_USERNAME_TO_CONNECT', 'يوزر الدعم', 'Support username', r'[a-zA-Z][a-zA-Z0-9_]{0,31}', False),
)


def hidden(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        return getpass.getpass(prompt)


def collect(ar):
    values = {}
    for key, arabic, english, pattern, secret in FIELDS:
        while True:
            prompt = f'{arabic if ar else english} ({key}): '
            value = hidden(prompt) if secret else input(prompt).strip()
            if key == 'ADMIN_USERNAME_TO_CONNECT':
                value = value.removeprefix('@')
            if re.fullmatch(pattern, value) and (key != 'API_ID' or int(value) <= 2147483647):
                values[key] = value
                break
            print('صيغة غير صحيحة، حاول مجددًا.' if ar else 'Invalid format. Try again.')
    while True:
        password = hidden('كلمة مرور النسخ الاحتياطي (اختيارية): ' if ar else 'Backup password (optional): ')
        # Keep the exact same value with both Compose interpolation and config.load_env.
        if password.strip() != password or any(c in password for c in "$#'\"\\\r\n\0"):
            print('تجنب المسافات الطرفية وهذه الرموز' if ar else 'Avoid outer spaces and these characters',
                  "$#'\"\\")
            continue
        if password and password != hidden('أعد كتابة كلمة المرور: ' if ar else 'Confirm password: '):
            print('الكلمتان غير متطابقتين.' if ar else 'Passwords do not match.')
            continue
        values['BACKUP_PASSWORD'] = password
        return values


def save(values):
    # Publish a complete owner-only file without replacing a concurrent writer.
    fd, name = tempfile.mkstemp(dir='.', prefix='.env.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as tmp:
            for key, value in values.items():
                tmp.write(f'{key}={value}\n')
            tmp.flush()
            os.fsync(tmp.fileno())
        if os.name == 'nt':
            os.rename(name, ENV)  # On Windows rename never replaces an existing file.
        else:
            os.link(name, ENV)
    finally:
        Path(name).unlink(missing_ok=True)


def configure(*, automatic=False):
    if os.path.lexists(ENV):
        if not ENV.is_file():
            raise SystemExit('Invalid .env path / مسار الإعدادات غير صالح')
        if not automatic:
            print('.env already exists / الملف موجود ولم يتغير')
        return False
    if automatic and all(os.getenv(key) for key in REQUIRED):
        return False
    if automatic and any(os.getenv(key) for key in (*REQUIRED, 'BACKUP_PASSWORD', 'ADMIN_USERNAME_TO_CONNECT')):
        raise SystemExit('Incomplete environment / أكمل متغيرات البيئة أو أنشئ ملف .env')
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise SystemExit('Run python utils/setup_env.py in a terminal / شغّل معالج الإعداد من الطرفية')
    try:
        lang = ''
        while lang not in ('1', '2'):
            lang = input('Bunny | 1 العربية | 2 English [1]: ').strip() or '1'
        ar = lang == '1'
        if automatic:
            check_fresh_install()
        values = collect(ar)
        if automatic:
            confirm_install(ar)
        save(values)
        print('تم حفظ .env محليًا.' if ar else 'Saved .env locally.')
        return True
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        raise SystemExit('Setup cancelled / أُلغي الإعداد') from None
    except OSError as exc:
        raise SystemExit(f'Cannot save .env / تعذّر حفظ الإعدادات ({exc.errno})') from None


def check_fresh_install():
    # A missing configuration is not proof of a new installation.
    from database import vault
    db = Path('database/account_manager.db')
    existing = (os.path.lexists(vault.key_path()) or os.path.lexists(db)
                or any(db.parent.glob(db.name + '-*')) or Path('bot_session.session').exists()
                or Path('database/backups').exists() or Path('database/recovery').exists())
    if existing:
        raise SystemExit('Restore your existing .env and key / استعد ملف الإعدادات والمفتاح الأصليين')


def confirm_install(ar):
    prompt = ('تثبيت جديد وإنشاء مفتاح وقاعدة بيانات؟ [y/N] ' if ar else
              'New installation? Create a key and database? [y/N] ')
    if input(prompt).strip().lower() not in ('y', 'yes', 'نعم'):
        raise SystemExit('Setup cancelled / أُلغي الإعداد')


if __name__ == '__main__':
    configure()
