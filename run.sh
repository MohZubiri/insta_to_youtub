#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
umask 077

python=.venv/bin/python
stamp=.venv/.installed-requirements

if [[ ! -x "$python" ]]; then
    python3 -m venv .venv 2>/dev/null || python3 -m venv --without-pip .venv
fi
if ! "$python" -m pip --version >/dev/null 2>&1; then
    echo 'جارٍ إعداد أداة تثبيت الحزم في البيئة المحلية…'
    "$python" - <<'PY'
from urllib.request import urlretrieve
urlretrieve("https://bootstrap.pypa.io/get-pip.py", ".venv/get-pip.py")
PY
    "$python" .venv/get-pip.py
    rm -f .venv/get-pip.py
fi

# Recognize an already provisioned environment on its first offline start.
installed_pins_match() {
    "$python" - <<'PY'
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

for line in Path("requirements.txt").read_text().splitlines():
    line = line.split("#", 1)[0].strip()
    if line:
        name, sep, pin = line.partition("==")
        try:
            if not sep or version(name) != pin:
                raise SystemExit(1)
        except PackageNotFoundError:
            raise SystemExit(1)
PY
}

if ! cmp -s requirements.txt "$stamp"; then
    if [[ -f "$stamp" ]] || ! installed_pins_match; then
        "$python" -m pip install -r requirements.txt
    fi
    cp requirements.txt "$stamp"
fi
exec "$python" run.py
