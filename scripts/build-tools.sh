#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BIN_DIR="$ROOT_DIR/bin"
mkdir -p "$BIN_DIR"

swiftc -module-cache-path "$ROOT_DIR/dist/ModuleCache" -O -framework Cocoa -framework ApplicationServices \
  "$ROOT_DIR/scripts/astrill-menu.swift" \
  -o "$BIN_DIR/astrill-menu"

swiftc -module-cache-path "$ROOT_DIR/dist/ModuleCache" -O -framework Cocoa -framework ApplicationServices \
  "$ROOT_DIR/scripts/press-favorite.swift" \
  -o "$BIN_DIR/press-favorite"

chmod +x "$BIN_DIR/astrill-menu" "$BIN_DIR/press-favorite"
echo "Built native helpers:"
echo "  $BIN_DIR/astrill-menu"
echo "  $BIN_DIR/press-favorite"
