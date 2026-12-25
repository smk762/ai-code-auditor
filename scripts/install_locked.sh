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
if [ "${1:-}" = "--deps-only" ]; then deps_only=1; shift; fi
editable=""
if [ "${1:-}" = "--editable" ]; then editable="-e"; shift; fi
extras=""
for e in "$@"; do extras="$extras --extra $e"; done
req="$(mktemp)"
trap 'rm -f "$req"' EXIT
python -m pip install --no-cache-dir "uv==0.11.9"
if [ -n "$deps_only" ]; then
    # shellcheck disable=SC2086
    uv export --frozen --no-emit-project --no-header --format requirements-txt $extras -o "$req"
    python -m pip install --no-cache-dir --require-hashes -r "$req"
    exit 0
fi
# shellcheck disable=SC2086  # one word per --extra
uv export --frozen --no-emit-project --no-header --format requirements-txt $extras -o "$req"
python -m pip install --no-cache-dir --require-hashes -r "$req"
python -m pip install --no-cache-dir --no-deps $editable .
