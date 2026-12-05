#!/bin/bash
# Build the standalone macOS app and .dmg in one step.
#
#   ./packaging/desktop/build_dmg.sh              # venv + deps + app + dmg + self-check
#   ./packaging/desktop/build_dmg.sh --no-smoke   # skip the self-check (faster)
#   ./packaging/desktop/build_dmg.sh --fresh      # delete .venv and start over
#   ./packaging/desktop/build_dmg.sh --open       # open dist/ when done
#   PYTHON=/path/to/python3.12 ./packaging/desktop/build_dmg.sh
#
# Output:
#   dist/AI Dev Team.app
#   dist/AI-Dev-Team-<version>-macos-<arch>.dmg
#
# PyInstaller cannot cross-compile: run this on the Mac you are targeting.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
VENV="$ROOT/.venv"
SMOKE=1
FRESH=0
OPEN_DIST=0

for arg in "$@"; do
  case "$arg" in
    --no-smoke) SMOKE=0 ;;
    --fresh) FRESH=1 ;;
    --open) OPEN_DIST=1 ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

die() { echo "error: $*" >&2; exit 1; }

[ "$(uname)" = "Darwin" ] || die "run this on macOS (PyInstaller cannot cross-compile)."

# 1. Project venv (gitignored): reuse it, repair it, or create it.
if [ "$FRESH" = 1 ]; then
  echo "==> Removing $VENV"
  rm -rf "$VENV"
fi
if [ -x "$VENV/bin/python" ] && ! "$VENV/bin/python" -c 'import encodings' >/dev/null 2>&1; then
  echo "==> Existing .venv is broken; recreating it"
  rm -rf "$VENV"
fi
if [ ! -x "$VENV/bin/python" ]; then
  # 2. Find a working Python 3.12+ and resolve symlinks. A uv/pyenv shim such as
  #    ~/.local/bin/python3.12 makes "python -m venv" write a broken home= into
  #    pyvenv.cfg, so always create the venv from the real interpreter path.
  usable() {
    "$1" -c 'import sys, venv, ssl, sqlite3; sys.exit(0 if sys.version_info >= (3, 12) else 1)' \
      >/dev/null 2>&1
  }
  PYBIN=""
  CANDIDATES=(python3.12 python3.13 python3.14 python3
              /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.13 /usr/local/bin/python3.12)
  [ -n "${PYTHON:-}" ] && CANDIDATES=("$PYTHON" "${CANDIDATES[@]}")
  for c in "${CANDIDATES[@]}"; do
    command -v "$c" >/dev/null 2>&1 || continue
    usable "$c" || continue
    REAL="$("$c" -c 'import os, sys; print(os.path.realpath(sys.executable))')"
    case "$REAL" in "$VENV"/*) continue ;; esac
    PYBIN="$REAL"
    break
  done
  [ -n "$PYBIN" ] || die "Python 3.12+ not found. Install it: brew install python@3.12"
  echo "==> Creating $VENV with $PYBIN"
  "$PYBIN" -m venv "$VENV"
fi
VPY="$VENV/bin/python"
"$VPY" -c 'import encodings, ssl, sqlite3' >/dev/null 2>&1 \
  || die "the venv at $VENV is unusable; rerun with --fresh"
echo "==> Python: $VPY ($("$VPY" --version 2>&1))"

# 3. Dependencies. Cached after the first run; the project itself is always
#    reinstalled because the version number does not change between builds.
echo "==> Installing dependencies"
"$VPY" -m pip install -q -U pip || echo "==> warning: could not upgrade pip"
(cd "$ROOT" && "$VPY" -m pip install -q '.[package]')
(cd "$ROOT" && "$VPY" -m pip install -q --force-reinstall --no-deps .)

# 4. PyInstaller build, then the dmg (and the app's --smoke self-check).
echo "==> Building the app and dmg"
if [ "$SMOKE" = 1 ]; then
  "$VPY" "$HERE/build.py" --smoke
else
  "$VPY" "$HERE/build.py"
fi

VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' "$ROOT/pyproject.toml")"
ARCH="$(uname -m)"
[ "$ARCH" = "x86_64" ] && ARCH="x64"
APP="$ROOT/dist/AI Dev Team.app"
DMG="$ROOT/dist/AI-Dev-Team-$VERSION-macos-$ARCH.dmg"

# 5. The build reported success; make sure the two files are really there.
[ -d "$APP" ] || die "the app was not built: $APP"
[ -s "$DMG" ] || die "the dmg was not created: $DMG"

echo
echo "==> Done"
echo "    app: $APP"
echo "    dmg: $DMG ($(du -h "$DMG" | cut -f1))"
echo "    The dmg is self-contained: drag AI Dev Team to Applications and double-click."

if [ "$OPEN_DIST" = 1 ]; then
  open "$ROOT/dist"
fi
