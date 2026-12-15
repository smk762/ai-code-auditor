# The agent box's only way out (auditor/agent_box.py): a forward proxy that lets through CONNECTs to the hosts in
# BOX_EGRESS (comma separated) on 443, from BOX_ALLOW (the box network's subnet), and nothing else.
FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
RUN apt-get update && apt-get install -y --no-install-recommends tinyproxy && rm -rf /var/lib/apt/lists/*
COPY proxy-entry.sh /usr/local/bin/proxy-entry.sh
USER nobody
ENTRYPOINT ["/bin/sh", "/usr/local/bin/proxy-entry.sh"]
