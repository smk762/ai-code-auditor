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
# uv checks every other hash, so its own wheel is checked first. The hashes are PyPI's for this version, for Linux
# (glibc x86_64, musl x86_64, two for aarch64) and macOS (x86_64, arm64): a new pin needs new ones.
cat > "$req" <<'EOF'
uv==0.11.9 \
  --hash=sha256:a712094efd1304d6b3657b1b6211ba1bfd11563a7a44b3ec3965bcb48b0f182b \
  --hash=sha256:64eb69a88fe1c6c21b2bebf69a7cfd25b1fd02346f0c1213cef49a61375761cf \
  --hash=sha256:76fece22e397eae133397a5dd322418d007253ff6a01e070cb4ab660a21b4f84 \
  --hash=sha256:9b3bf17f6e33fd74078437e01dbfbd3c08623ff4b9f16f34be2c5b5f2682ce16 \
  --hash=sha256:cdc6970be26c02f4f4e4d126f8938f118f1068d6e20533af8b360e4aaa07eca7 \
  --hash=sha256:9fb549e1de544596e840e076a7f09a40e50303ba5d70d4ead12f866638d9a1b0
EOF
python -m pip install --no-cache-dir --only-binary uv --require-hashes -r "$req"
# shellcheck disable=SC2086  # one word per --extra
uv export --frozen --no-emit-project --no-header --format requirements-txt $extras -o "$req"
# uv installs the same hashed set several times faster than pip. --compile-bytecode: pip compiles on install, uv
# doesn't unless told, and the image runs as a user who can't write the .pyc files later.
py="$(command -v python)"
uv pip install --python "$py" --no-cache --compile-bytecode --require-hashes -r "$req"
[ -z "$deps_only" ] || exit 0
uv pip install --python "$py" --no-cache --compile-bytecode --no-deps $editable .
