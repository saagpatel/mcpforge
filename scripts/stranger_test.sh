#!/usr/bin/env bash
# Stranger test: install mcpforge into an empty temp folder outside the repo,
# run the free offline demo (weather server, no key, no model call), then run
# the demo's own tests.
#
# Usage: scripts/stranger_test.sh VERSION_OR_WHEEL_PATH
#   scripts/stranger_test.sh 0.4.0
#   scripts/stranger_test.sh dist/fastmcp_builder-0.4.0-py3-none-any.whl
set -euo pipefail

if [ $# -ne 1 ]; then
  echo "usage: $0 VERSION_OR_WHEEL_PATH" >&2
  exit 2
fi
SPEC="$1"
PKG="fastmcp-builder"

if [ -e "$SPEC" ]; then
  SPEC="$(cd "$(dirname "$SPEC")" && pwd)/$(basename "$SPEC")"
  TARGET="$SPEC"
else
  TARGET="$PKG==$SPEC"
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/mcpforge-stranger.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"

# A stranger has no ruff, node or other tools from the author's machine. The folder
# that holds uv may hold ruff too, so uv gets a folder of its own. Nothing else but
# the system directories is on PATH.
mkdir only-uv
ln -s "$(command -v uv)" only-uv/uv
export PATH="$WORK/only-uv:/usr/bin:/bin:/usr/sbin:/sbin"

# No provider keys: the demo must not need one and must not make a paid call.
unset ANTHROPIC_API_KEY OPENAI_API_KEY OPENROUTER_API_KEY OPENWEATHER_API_KEY

# Keep uv's cache inside the temp folder unless the caller sets one (a shared
# cache makes repeat runs fast; some sandboxes cannot write the default one).
export UV_CACHE_DIR="${UV_CACHE_DIR:-$WORK/uv-cache}"

# Keep every uv project sync inside the temp folder, even when the caller has
# UV_PROJECT_ENVIRONMENT pointing at a shared environment.
export UV_PROJECT_ENVIRONMENT="$WORK/weather-server/.venv"

echo "== folder: $WORK"
echo "== installing: $TARGET"
uv venv --quiet --python 3.12 venv
uv pip install --quiet --python venv/bin/python "$TARGET"
echo "== mcpforge version"
venv/bin/mcpforge version

echo "== demo (offline, no key)"
venv/bin/mcpforge demo --output weather-server

# The demo exits 0 even when it prints INVALID; validate does not.
echo "== the demo server is valid"
venv/bin/mcpforge validate weather-server
echo "== and with uv's own default cache, as most people have it"
(unset UV_CACHE_DIR && venv/bin/mcpforge validate weather-server)

echo "== FastMCP the generated server declares"
grep -n "fastmcp" weather-server/pyproject.toml

echo "== installing the generated server and its dev tools"
(cd weather-server && uv sync --quiet)
echo "== FastMCP version really installed for the generated server"
(cd weather-server && uv run --no-sync python -c \
  "import importlib.metadata as m; print('fastmcp', m.version('fastmcp'), '| mcp', m.version('mcp'))")

echo "== the demo's own tests"
(cd weather-server && uv run --no-sync pytest -q)
echo "== STRANGER TEST PASSED ($SPEC)"
