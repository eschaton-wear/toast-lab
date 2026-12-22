#!/usr/bin/env bash
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd -- "$root"
if [[ ! -f server.py || ! -f engine.py || ! -f static/index.html || ! -f requirements.txt ]]; then
    echo "Распакуйте архив целиком и запустите start.sh из получившейся папки." >&2
    exit 1
fi

valid_python() {
    "$1" -E -s -B -c 'import sys,struct; raise SystemExit(not ((3,11) <= sys.version_info[:2] <= (3,14) and struct.calcsize("P") == 8))' >/dev/null 2>&1
}
echo "[1/3] Проверяем Python..."
venv=.venv-posix
if ! valid_python "$venv/bin/python"; then
    if [[ -e "$venv" ]]; then venv=.venv-posix-local; fi
    if ! valid_python "$venv/bin/python"; then
        base="${PYTHON:-python3}"
        if ! valid_python "$base"; then
            echo "Нужен 64-битный Python 3.11–3.14 с модулем venv." >&2
            exit 1
        fi
        if ! "$base" -E -m venv "$venv"; then
            echo "Не удалось создать окружение. Проверьте модуль venv и права на запись." >&2
            exit 1
        fi
    fi
fi
python="$root/$venv/bin/python"

pip_install() (
    unset TOAST_LAB_DSN TOAST_DSN PGPASSWORD PGPASSFILE PGSSLPASSWORD
    if ! "$python" -E -s -B -X utf8 -m pip --version >/dev/null 2>&1; then
        "$python" -E -s -B -X utf8 -m ensurepip --upgrade || return
    fi
    "$python" -E -s -B -X utf8 -m pip --disable-pip-version-check --no-input \
        install --only-binary=:all: --retries 1 --timeout 15 "$@" -r requirements.txt
)

echo "[2/3] Проверяем зависимости..."
if ! "$python" -E -s -B -X utf8 server.py --check-deps; then
    echo "Подготавливаем библиотеки. Для первого запуска может понадобиться Интернет."
    if ! pip_install; then
        echo "Не удалось установить библиотеки. Проверьте Интернет и версию Python." >&2
        exit 1
    fi
    if ! "$python" -E -s -B -X utf8 server.py --check-deps; then
        if ! pip_install --force-reinstall || ! "$python" -E -s -B -X utf8 server.py --check-deps; then
            echo "Библиотеки не загрузились после переустановки." >&2
            exit 1
        fi
    fi
fi

echo "[3/3] Открываем лабораторию..."
exec "$python" -E -s -B -X utf8 server.py "$@"
