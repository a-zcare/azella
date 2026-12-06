#!/usr/bin/env bash
# Azella installer for Linux, macOS and WSL2.
#   ./install.sh                                # interactive
#   ./install.sh --profile home-server          # non-interactive profile
#   ./install.sh --profile custom --modules telegram,automation,knowledge
#   ./install.sh --profile full --mode docker
# Every option of "azella setup" is accepted (see ./install.sh --help).
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AZELLA_HOME="${AZELLA_HOME:-$HOME/.azella}"
BIN_DIR="${AZELLA_BIN_DIR:-$HOME/.local/bin}"

say() { printf '\033[1m%s\033[0m\n' "$*"; }
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

[ -f "$SRC/installer/azella_cli/__main__.py" ] || die "run install.sh from an Azella checkout (git clone https://github.com/a-zcare/azella)"
case "$(uname -s)" in
  Linux|Darwin) ;;
  *) die "unsupported system $(uname -s); on Windows use install.ps1 or WSL2" ;;
esac

find_python() {
  for c in python3.12 python3.13 python3.14 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
      command -v "$c"; return 0
    fi
  done
  if command -v uv >/dev/null 2>&1; then
    uv python find '>=3.12' 2>/dev/null && return 0
  fi
  return 1
}

PY="$(find_python || true)"
if [ -z "$PY" ]; then
  cat >&2 <<'MSG'
Python 3.12 or newer is required.
  Ubuntu 24.04 / Linux Mint 22: sudo apt install python3 python3-venv
  Older Ubuntu / Mint 21:       install uv (https://docs.astral.sh/uv/) then: uv python install 3.12
  macOS:                        brew install python@3.12
Then run ./install.sh again.
MSG
  exit 1
fi
if ! "$PY" -c 'import venv, ensurepip' >/dev/null 2>&1; then
  die "Python venv support is missing; on Debian/Ubuntu/Mint run: sudo apt install python3-venv"
fi
say "Using $PY ($("$PY" -c 'import platform; print(platform.python_version())'))"

for a in "$@"; do
  if [ "$a" = "--help" ] || [ "$a" = "-h" ]; then
    PYTHONPATH="$SRC/installer" "$PY" -m azella_cli setup --help; exit 0
  fi
done

PYTHONPATH="$SRC/installer" "$PY" -m azella_cli --home "$AZELLA_HOME" setup --source "$SRC" "$@"

if [ -x "$AZELLA_HOME/venv/bin/azella" ]; then
  mkdir -p "$BIN_DIR"
  ln -sf "$AZELLA_HOME/venv/bin/azella" "$BIN_DIR/azella"
  case ":$PATH:" in
    *":$BIN_DIR:"*) say "The azella command is ready: azella status" ;;
    *) say "Add $BIN_DIR to PATH (e.g. echo 'export PATH=\"$BIN_DIR:\$PATH\"' >> ~/.bashrc), then run: azella status" ;;
  esac
fi
