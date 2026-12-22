#!/bin/bash
# Builds dist/SimpleTrainer.app and dist/SimpleTrainer-mac-<arch>.zip on a Mac.
#   ./packaging/build-mac.sh        (needs Python 3.12; makes .venv-mac on first run)
set -euo pipefail
cd "$(dirname "$0")/.."

PY=${PYTHON:-python3.12}
if [ ! -x .venv-mac/bin/python ]; then
  "$PY" -m venv .venv-mac
fi
.venv-mac/bin/python -m pip install --upgrade pip >/dev/null
.venv-mac/bin/python -m pip install -r requirements.txt pyinstaller

rm -rf build/pyi-mac dist/SimpleTrainer dist/SimpleTrainer.app
.venv-mac/bin/pyinstaller --noconfirm --clean --distpath dist --workpath build/pyi-mac \
  packaging/SimpleTrainer-mac.spec

# Not signed by Apple: give it an ad-hoc signature so it runs on Apple Silicon.
codesign --force --deep --sign - dist/SimpleTrainer.app

ARCH=$(uname -m)
rm -f "dist/SimpleTrainer-mac-$ARCH.zip"
ditto -c -k --sequesterRsrc --keepParent dist/SimpleTrainer.app "dist/SimpleTrainer-mac-$ARCH.zip"
echo "Built dist/SimpleTrainer.app and dist/SimpleTrainer-mac-$ARCH.zip"
