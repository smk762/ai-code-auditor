# The interpreter validate_patch runs patches under. The test-env check reads this line to make sure
# its report describes the same interpreter (auditor/test_env_readiness.py, #136). The API reviews code with
# it too, sharing index/llm_review_cache.db with the host's nightly scan: the review key tokenises Python, and
# 3.11 tokenises f-strings differently from 3.12+ (#557), so CI's pinned version, never below 3.12
# (tests/test_review_key_python.py).
ARG PYTHON_VERSION=3.13

# GDAL, PDAL and PROJ: without them validate_patch skips every argus-atlas and argus-survey test that
# runs a geo tool (docker/geo/geo.yml). Pinned by exact URL and md5; the datum grids by sha256.
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS geo
ARG MICROMAMBA_SHA256=e7274528ceb9c20d048a428d6c22d7e02e268f8ffb762c4c365422347c8b8ba2
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates bzip2 curl \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --retry 3 -o /tmp/mm.tar.bz2 https://micro.mamba.pm/api/micromamba/linux-64/2.3.3 \
    && echo "${MICROMAMBA_SHA256}  /tmp/mm.tar.bz2" | sha256sum -c - \
    && tar -xjf /tmp/mm.tar.bz2 -C /usr/local bin/micromamba
COPY docker/geo/geo-linux-64.lock docker/geo/proj-grids.sha256 docker/geo/wrap.sh /tmp/
RUN MAMBA_ROOT_PREFIX=/opt/mamba micromamba create -y -q -p /opt/geo -f /tmp/geo-linux-64.lock \
    && rm -rf /opt/geo/include /opt/geo/share/doc /opt/geo/share/man /opt/geo/man /opt/geo/pkgs \
    && find /opt/geo/lib -name '*.a' -delete \
    && for so in /opt/geo/lib/libpdal_plugin_*.so; do \
        if LD_LIBRARY_PATH=/opt/geo/lib ldd "$so" | grep -q 'not found'; then rm "$so"; fi; \
    done \
    && cd /opt/geo/share/proj \
    && cut -d' ' -f3 /tmp/proj-grids.sha256 | xargs -I{} curl -fsSL --retry 3 -o {} "https://cdn.proj.org/{}" \
    && sha256sum -c /tmp/proj-grids.sha256 \
    && cp /tmp/proj-grids.sha256 /opt/geo/share/proj/argus-survey-grids.sha256 \
    && bash /tmp/wrap.sh /opt/geo /opt/geo-bin

# The digest decides the image and Docker ignores the tag beside it, so the tag is written out, not
# ${PYTHON_VERSION}, and tests/test_test_env_interpreter.py holds it to ARG PYTHON_VERSION: change the ARG, this
# tag and the digest together (scripts/check_pinned_refs.py wants the digest).
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG PYTHON_VERSION
ENV AI_AUDIT_VALIDATOR_PYTHON=${PYTHON_VERSION}

# git: ecosystem_audit / extraction metrics (subprocess git). wget: compose healthcheck for audit-api.
# graphviz: `dot` binary, used by service_topology renderer. make: suite repos test their Makefile recipes, and
# validate_patch runs those tests here.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends git wget ca-certificates graphviz make \
    && rm -rf /var/lib/apt/lists/*

# node + npm: validate_patch runs TS/JS projects' typecheck, lint, *:check and tests (vitest 4 needs node 20+,
# Debian's nodejs is 18). Copied from the official image instead of apt.
COPY --from=node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node --version && npm --version

# Where GitHub's runners have it: a test that runs `python3` with PATH cut to /usr/bin:/bin (argus-lightbox's
# lens-backend stubs) otherwise fails only here, with exit 127.
RUN ln -s /usr/local/bin/python3 /usr/bin/python3

# Wrappers only, so nothing else in the conda env (its python, curl, openssl) is ever on PATH.
COPY --from=geo /opt/geo /opt/geo
COPY --from=geo /opt/geo-bin/ /usr/local/bin/
RUN gdalinfo --version && pdal --version >/dev/null && projinfo EPSG:4326 >/dev/null && gdal2tiles.py --version

WORKDIR /app

# The installs come before the code, so a code-only change rebuilds none of them and the images of successive deploys
# share their layers. Only what they read is copied first: a change to one of these three files reinstalls it all.
COPY pyproject.toml uv.lock /app/
COPY scripts/install_locked.sh /app/scripts/install_locked.sh
# ruff: fatal-only lint of patched files in validate_patch (per-project test venvs are built at runtime)
# uv: builds a test env on the interpreter a project's requires-python asks for when the image's
# doesn't satisfy it (validator.test_python, #141); its interpreters live in the venv cache.
RUN scripts/install_locked.sh --deps-only image

# semgrep: argus-ci's suite rules run it (suite_rules.scan, and argus-ci's own tests under validate_patch, which
# skip without it). Its own venv, so its pins stay out of the project lock; the version matches argus-ci's
# catalogue (test_image_tools keeps it in step with scripts/security/run-scanners.sh).
# Bytecode compiled here: uv compiles none unless told to, and the runtime uid can't write it, so every start of
# semgrep compiled its modules again.
# Pinned by hash, like the micromamba and PROJ downloads above: the build resolves and fetches these wheels from
# PyPI, so semgrep and every transitive dependency its release pulls in are held to the sha256 recorded in
# docker/semgrep-requirements.txt (test_image_tools checks the install reads only a hashed set; bump the
# SEMGREP_VERSION here and the file together).
ARG SEMGREP_VERSION=1.188.0
COPY docker/semgrep-requirements.txt /tmp/semgrep-requirements.txt
RUN uv venv --no-cache /opt/semgrep \
    && uv pip install --no-cache --compile-bytecode --require-hashes --python /opt/semgrep/bin/python \
        -r /tmp/semgrep-requirements.txt \
    && chmod -R a+rX /opt/semgrep
# semgrep writes ~/.semgrep (its log, settings) before doing anything, and the container's HOME is / (unwritable
# for its uid): it crashed with a traceback, exit 1, which argus-ci's check.py read as "no hits". The wrapper gives
# it a writable home when HOME isn't one, and keeps it off the network (no metrics, no version check).
COPY docker/semgrep.sh /usr/local/bin/semgrep
RUN chmod 755 /usr/local/bin/semgrep && su nobody -s /bin/sh -c 'HOME=/ semgrep --version'

# The structure scan parses with this one: a file using syntax newer than the parser is unreadable to it
# (auditor/structure.py). Never below TEST_PYTHONS' newest. It runs no packages, and no patch's tests.
# Pinned like the micromamba download above: `uv python install` fetched a release by name alone, so whatever the
# download source served at build time became the image. The tarball is fetched by exact release URL, checked against
# SCAN_PYTHON_SHA256 before anything is unpacked (test_structure_python fails without that check), and only then
# extracted: release, version and hash move together.
ARG SCAN_PYTHON_VERSION=3.14
ARG SCAN_PYTHON_PATCH=4
ARG SCAN_PYTHON_RELEASE=20260414
ARG SCAN_PYTHON_SHA256=fe9a9c32d13870af632cbac3dfc7528ae53597e94472aa4c7d6a42e8166136cd
RUN wget -q --tries=3 -O /tmp/scan-python.tar.gz \
        "https://github.com/astral-sh/python-build-standalone/releases/download/${SCAN_PYTHON_RELEASE}/cpython-${SCAN_PYTHON_VERSION}.${SCAN_PYTHON_PATCH}+${SCAN_PYTHON_RELEASE}-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz" \
    && echo "${SCAN_PYTHON_SHA256}  /tmp/scan-python.tar.gz" | sha256sum -c - \
    && mkdir -p /opt/scan-python \
    && tar -xzf /tmp/scan-python.tar.gz -C /opt/scan-python --strip-components=1 \
    && rm /tmp/scan-python.tar.gz \
    && ln -s /opt/scan-python/bin/python${SCAN_PYTHON_VERSION} /usr/local/bin/scan-python \
    && chmod -R a+rX /opt/scan-python && scan-python --version
ENV AI_AUDIT_SCAN_PYTHON=/usr/local/bin/scan-python

COPY README.md LICENSE /app/
COPY auditor /app/auditor
COPY conductor /app/conductor
COPY ecosystem /app/ecosystem
COPY patterns /app/patterns
COPY semantic /app/semantic
COPY copilot /app/copilot
COPY pipelines /app/pipelines
COPY qa /app/qa
COPY wiki /app/wiki
COPY alembic /app/alembic
COPY alembic.ini /app/alembic.ini
COPY config /app/config
COPY memory /app/memory
COPY scripts /app/scripts
# the /ui/mcp page renders this doc (auditor/ui_mcp.py)
COPY docs/mcp.md /app/docs/mcp.md
COPY cli.py /app/cli.py
# argus-iris tenant manifest, the default ARGUS_GPU_TENANT_MANIFEST (auditor/gpu_lease.py)
COPY gpu-tenant.yaml /app/gpu-tenant.yaml

# Editable: the installed `auditor` and `cli` are /app's. A copy in site-packages had no config/ beside it, so the
# `ai-audit` console script (sys.path[0] is /usr/local/bin: `docker exec audit-api ai-audit ...`, the watchdog's
# in-container checks, `ai-audit test-env` in the image) read limits from site-packages/config/limits.yaml, found
# none, and ran on the code defaults. The check after it imports from / and fails the build if that comes back.
RUN python -m pip install --no-cache-dir --no-deps -e . \
    && cd / && python -c "import importlib.util as u, auditor.limits as m; c = u.find_spec('cli').origin; \
        assert m.SHARED.is_file() and c == '/app/cli.py', (m.SHARED, c)"

# Not root by default. Compose runs it as the host's uid (HOST_UID, default 1000) so its bind mounts stay the
# host user's; a bare `docker run` gets the same uid rather than root.
USER 1000:1000

CMD ["python", "pipelines/nightly_repo_audit.py"]
