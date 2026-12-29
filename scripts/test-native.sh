#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p dist
swiftc -swift-version 5 -module-cache-path dist/ModuleCache \
  app/AutoAstrill/{Models,AstrillAX,RuntimeProber,CoreEngine}.swift \
  tests/NativeTests.swift -o dist/native-tests
python3 -B - <<'PY'
import subprocess
import tempfile
with tempfile.TemporaryDirectory() as work:
    subprocess.run(['dist/native-tests', work], check=True)
PY
