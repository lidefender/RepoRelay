#!/bin/zsh
set -eu
cd -- "${0:A:h}"
env_dir="$HOME/.venvs/reporelay"
if [[ ! -x "$env_dir/bin/python" ]]; then
    python3 -m venv "$env_dir"
fi
if ! "$env_dir/bin/python" -c 'from PySide6 import QtWidgets' 2>/dev/null; then
    "$env_dir/bin/python" -m pip install -r requirements.txt
fi
exec "$env_dir/bin/python" app.py "$@"
