#!/bin/sh
# Install this project from uv.lock: every dependency at its locked version, checked against its locked hash,
# then the project itself with no dependency resolution of its own. CI and the image both install this way, so a
# new release upstream can't change what runs unless a PR moves the lock (Dependabot proposes those, a week old).
#
#   scripts/install_locked.sh [--editable | --deps-only] [extra ...]     e.g. --editable dev   (CI)
#
# --deps-only image (Dockerfile): the dependencies without the project, before the code is copied, so that a code
# change doesn't reinstall them. The Dockerfile installs the project itself afterwards.
#
# The uv pin matches the Dockerfile's. After changing dependencies in pyproject.toml, run `uv lock`.
set -eu
deps_only=""
editable=""
# Leading flags in any order; the first word that isn't one starts the extras. An unknown --flag is an error, not an
# extra name.
while [ $# -gt 0 ]; do
  case "$1" in
    --deps-only) deps_only=1 ;;
    --editable) editable="-e" ;;
    --*) echo "install_locked.sh: unknown flag $1" >&2; exit 2 ;;
    *) break ;;
  esac
  shift
done
extras=""
for e in "$@"; do extras="$extras --extra $e"; done
req="$(mktemp)"
trap 'rm -f "$req"' EXIT
python -m pip install --no-cache-dir "uv==0.11.9"
# shellcheck disable=SC2086  # one word per --extra
uv export --frozen --no-emit-project --no-header --format requirements-txt $extras -o "$req"
# uv installs the same hashed set several times faster than pip. --compile-bytecode: pip compiles on install, uv
# doesn't unless told, and the image runs as a user who can't write the .pyc files later.
py="$(command -v python)"
uv pip install --python "$py" --no-cache --compile-bytecode --require-hashes -r "$req"
[ -z "$deps_only" ] || exit 0
uv pip install --python "$py" --no-cache --compile-bytecode --no-deps $editable .
