# The agent box (auditor/agent_box.py): one throwaway container per pack-loop session. Tools only, no secrets and no
# Claude Code: the host's claude binary is mounted read-only, so the box runs the version the host runs.
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git gh python3 python3-venv python3-pip nodejs npm \
      ripgrep curl jq \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /work
