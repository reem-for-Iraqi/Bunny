#!/usr/bin/env bash
set -eu
cd -- "$(dirname -- "$0")"
umask 077
export PYTHONUTF8=1
unset PYTHONHOME PYTHONPATH
find_python() {
    for candidate in .venv/bin/python python3.12 python3.13 python3.14 python3.15 python3.11 python3; do
        if "$candidate" -c 'import ensurepip,sqlite3,sys,venv; sys.exit(not ((3,11)<=sys.version_info[:2]<=(3,15) and hasattr(sqlite3.Connection,"serialize")))' 2>/dev/null; then
            python_bin="$candidate"
            return 0
        fi
    done
    return 1
}
if ! find_python; then
    echo 'Bunny | Python 3.11–3.15 + venv required / يلزم تثبيت بايثون وبيئته'
    command -v apt-get >/dev/null || { echo 'Ubuntu/Debian required for automatic installation.'; exit 1; }
    read -r -p 'Install python3 and python3-venv with apt? تثبيت؟ [y/N] ' choice
    case "$choice" in y|Y|yes|نعم) ;; *) exit 1 ;; esac
    admin=()
    if [ "$(id -u)" != 0 ]; then admin=(sudo); fi
    "${admin[@]}" apt-get update
    "${admin[@]}" apt-get install -y python3 python3-venv
    find_python || { echo 'Use Python 3.11–3.15 with venv (Ubuntu 24.04 or Debian 12/13).'; exit 1; }
fi
exec "$python_bin" bootstrap.py "$@"
