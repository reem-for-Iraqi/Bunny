"""Desktop/server launcher. No third-party imports before the environment is ready."""
from importlib import metadata
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
ENV = ROOT / '.venv'
PYTHON = ENV / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def supported():
    import sqlite3
    return (3, 11) <= sys.version_info[:2] <= (3, 13) and hasattr(sqlite3.Connection, 'serialize')


def needs_install():
    for line in (ROOT / 'requirements.lock').read_text(encoding='utf-8').splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        name, version = line.strip().split('==')
        try:
            if metadata.version(name) != version:
                return True
        except metadata.PackageNotFoundError:
            return True
    return False


def launch(check=False):
    os.chdir(ROOT)
    os.umask(0o077)
    if not supported():
        raise SystemExit('Python 3.11–3.13 with SQLite required.')
    if Path(sys.prefix).resolve() != ENV.resolve():
        if not PYTHON.is_file():
            if ENV.exists() and any(ENV.iterdir()):
                raise SystemExit('Incomplete .venv / انقل مجلد .venv القديم ثم أعد المحاولة')
            print('Creating .venv / إنشاء بيئة المشروع', flush=True)
            subprocess.run([sys.executable, '-m', 'venv', str(ENV)], check=True)
        if not (ENV / 'pyvenv.cfg').is_file():
            raise SystemExit('Invalid .venv / بيئة المشروع غير صالحة')
        return subprocess.call([str(PYTHON), __file__, *(['--check'] if check else [])])
    if needs_install():
        print('Installing dependencies / تثبيت المكتبات', flush=True)
        subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                        '-r', 'requirements.lock'], check=True)
    subprocess.run([sys.executable, '-m', 'pip', 'check'], check=True)
    if check:
        import main
        if not callable(main.run):
            raise SystemExit('Invalid entry point')
        print('Bunny ready / اكتمل فحص البيئة')
        return 0
    from utils.setup_env import configure
    fresh = configure(automatic=True)
    import main
    print('Bunny | Local account linking only / ربط الحسابات محلي فقط', flush=True)
    main.run(fresh, local_only=True)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(launch('--check' in sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, subprocess.CalledProcessError) as error:
        sys.exit(f'Bunny setup failed / تعذّر الإعداد: {error}')
