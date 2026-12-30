#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SRC_DIR="$ROOT_DIR/app/AutoAstrill"
DIST_APP="$ROOT_DIR/dist/AutoAstrill.app"
BIN_DIR="$ROOT_DIR/bin"
CONTENTS_DIR="$DIST_APP/Contents"
MACOS_DIR="$CONTENTS_DIR/MacOS"

mkdir -p "$MACOS_DIR" "$BIN_DIR" "$CONTENTS_DIR/Resources"
export MACOSX_DEPLOYMENT_TARGET=13.0
cp "$ROOT_DIR/LICENSE" "$CONTENTS_DIR/Resources/LICENSE"

swiftc -module-cache-path "$ROOT_DIR/dist/ModuleCache" -O -swift-version 5 \
  -framework Cocoa \
  -framework ApplicationServices \
  "$SRC_DIR/Models.swift" \
  "$SRC_DIR/AstrillAX.swift" \
  "$SRC_DIR/RuntimeProber.swift" \
  "$SRC_DIR/ToastNotifier.swift" \
  "$SRC_DIR/CoreEngine.swift" \
  "$SRC_DIR/ControlServer.swift" \
  "$SRC_DIR/main.swift" \
  -o "$MACOS_DIR/AutoAstrill"

cp "$SRC_DIR/Info.plist" "$CONTENTS_DIR/Info.plist"
chmod +x "$MACOS_DIR/AutoAstrill"

# Ad-hoc sign so macOS TCC can attach Accessibility permissions to AutoAstrill.app cleanly
codesign --force --sign - "$DIST_APP"
codesign --verify --strict "$DIST_APP"

# Install convenient zero-permission CLI launcher into bin/auto-astrill
cat > "$BIN_DIR/auto-astrill" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
if ! python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo 'AutoAstrill CLI requires Python 3.11+. The menu bar app runs without Python.' >&2
  exit 1
fi
export PYTHONPATH="$ROOT_DIR"
exec python3 -P -B -m auto_astrill "$@"
EOF
chmod +x "$BIN_DIR/auto-astrill"

echo "Built macOS Menu Bar App: $DIST_APP"
echo "Built CLI launcher:       $BIN_DIR/auto-astrill"
