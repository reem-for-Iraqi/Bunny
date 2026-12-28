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


def contact_username(value):
    name = (value or '').strip().removeprefix('@').strip()
    if name.lower() != 'your_admin_username' and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,31}', name):
        return name
    return ''


def numeric_id(value, *, signed=False):
    number = int(value)
    if not number or not (-(1 << 63) if signed else 1) <= number < 1 << 63:
        raise ValueError('Invalid ID / الآيدي اللي أدخلته غير صحيح، تأكد منه وحاول مرة ثانية.')
    return number


def valid(key, value, pattern):
    if key == 'OWNER_ID':
        try:
            numeric_id(value)
        except ValueError:
            return False
    if key == 'ADMIN_USERNAME_TO_CONNECT':
        return bool(contact_username(value))
    return bool(re.fullmatch(pattern, value)) and (key != 'API_ID' or int(value) <= 2147483647)


def collect(ar, missing):
    values = {}
    for key, arabic, english, pattern, secret in FIELDS:
        if key not in missing:
            continue
        while True:
            prompt = f'{arabic if ar else english} ({key}): '
            value = hidden(prompt) if secret else input(prompt).strip()
            if key == 'ADMIN_USERNAME_TO_CONNECT':
                value = contact_username(value)
            if valid(key, value, pattern):
                values[key] = value
                break
            print('صيغة غير صحيحة، حاول مجددًا.' if ar else 'Invalid format. Try again.')
    if 'BACKUP_PASSWORD' not in missing:
        return values
    values['BACKUP_PASSWORD'] = backup_password(ar)
    return values


def backup_password(ar):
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
        return password


def save(values, original=None):
    # Publish a complete owner-only file without replacing a concurrent writer.
    fd, name = tempfile.mkstemp(dir='.', prefix='.env.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as tmp:
            if original:
                for line in original.decode('utf-8').splitlines():
                    key, sep, _ = line.partition('=')
                    if sep and key.strip() in values:
                        continue
                    tmp.write(line + '\n')
            for key, value in values.items():
                tmp.write(f'{key}={value}\n')
            tmp.flush()
            os.fsync(tmp.fileno())
        if original is not None:
            if ENV.is_symlink() or ENV.read_bytes() != original:
                raise SystemExit('Configuration changed during setup')
            os.replace(name, ENV)
        elif os.name == 'nt':
            os.rename(name, ENV)  # On Windows rename never replaces an existing file.
        else:
            os.link(name, ENV)
    finally:
        Path(name).unlink(missing_ok=True)


def missing_fields(original):
    fields = dict(os.environ)
    if original is not None:
        for line in original.decode('utf-8').splitlines():
            key, sep, value = line.partition('=')
            if sep:
                fields[key.strip()] = value.strip()
    missing = {key for key, _, _, pattern, _ in FIELDS if not valid(key, fields.get(key, ''), pattern)}
    if original and 'ADMIN_USERNAME_TO_CONNECT' in missing and Path('database/account_manager.db').is_file():
        # Previously valid unattended installations did not require a contact.
        missing.discard('ADMIN_USERNAME_TO_CONNECT')
    if missing and not original and 'BACKUP_PASSWORD' not in fields:
        missing.add('BACKUP_PASSWORD')
    return missing


def configure(*, automatic=False):
    if os.path.lexists(ENV) and (not ENV.is_file() or ENV.is_symlink()):
        raise SystemExit('Invalid .env path / مسار الإعدادات غير صالح')
    original = ENV.read_bytes() if ENV.exists() else None
    if not automatic and original is not None:
        print('.env already exists / الملف موجود ولم يتغير')
        return False
    if automatic and original is None and any(os.getenv(k) for k in REQUIRED):
        if not all(os.getenv(k) for k in REQUIRED):
            raise SystemExit('Incomplete environment / أكمل متغيرات البيئة')
        return False
    missing = missing_fields(original)
    if not missing:
        return False
    return interactive(automatic, original, missing)


def interactive(automatic, original, missing):
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise SystemExit('Run python utils/setup_env.py in a terminal / شغّل معالج الإعداد من الطرفية')
    try:
        lang = ''
        while lang not in ('1', '2'):
            lang = input('Bunny | 1 العربية | 2 English [1]: ').strip() or '1'
        ar = lang == '1'
        fresh = automatic and not original
        if fresh:
            check_fresh_install()
        values = collect(ar, missing)
        if fresh:
            confirm_install(ar)
        save(values, original)
        print('تم حفظ .env محليًا.' if ar else 'Saved .env locally.')
        return fresh or not automatic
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
                or Path('data/media').exists() or Path('database/backups').exists() or Path('database/recovery').exists())
    if existing:
        raise SystemExit('Restore your existing .env and key / استعد ملف الإعدادات والمفتاح الأصليين')


SETUP_PENDING = Path('database/.setup-pending')


def prepare_storage(fresh):
    import asyncio
    from prepare import prepare
    from database import vault
    create = needs_key(fresh)
    db = Path('database/account_manager.db')
    if create:
        check_fresh_install()
        SETUP_PENDING.parent.mkdir(parents=True, exist_ok=True)
        if SETUP_PENDING.is_symlink():
            raise SystemExit('Invalid pending setup path')
        SETUP_PENDING.write_text(str(vault.key_path().resolve()), encoding='utf-8')
    if not SETUP_PENDING.is_file() or SETUP_PENDING.is_symlink():
        return
    if SETUP_PENDING.read_text(encoding='utf-8') != str(vault.key_path().resolve()):
        raise SystemExit('Setup key path changed. Restore the original key.')
    if not os.path.lexists(db):
        asyncio.run(prepare(create))
    if db.is_file() and db.stat().st_size:
        SETUP_PENDING.unlink(missing_ok=True)


def needs_key(fresh):
    from database import vault
    if os.path.lexists(vault.key_path()):
        vault.cipher()
        return False
    check_fresh_install()
    if not fresh:
        if not sys.stdin.isatty() or not sys.stderr.isatty():
            raise SystemExit('Missing key. Restore the original key or confirm a new installation locally.')
        confirm_install(True)
    return True


def confirm_install(ar):
    prompt = ('تثبيت جديد وإنشاء مفتاح وقاعدة بيانات؟ [y/N] ' if ar else
              'New installation? Create a key and database? [y/N] ')
    if input(prompt).strip().lower() not in ('y', 'yes', 'نعم'):
        raise SystemExit('Setup cancelled / أُلغي الإعداد')


if __name__ == '__main__':
    configure()
