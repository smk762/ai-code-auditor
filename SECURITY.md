# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub: open the repository's **Security** tab and choose
**Report a vulnerability**. Don't open a public issue for a security problem.

Include what you found, how to reproduce it, and the commit you tested. You should get a reply within a week. Fixes go
into `dev` first and reach `main` with the next release.

Only the latest release and `dev` are supported. There are no backports.

## What counts

The parts that handle untrusted input are the most useful places to look:

- **Patch validation** (`auditor/validator.py`, `auditor/validate_node.py`, `auditor/netns.py`): it runs code
  from a submitted patch. A way out of its network or file isolation is in scope.
- **Scanned repository content**: code, file names, comments and commit text from a scanned repo reach model prompts
  and agent briefs. They should arrive marked as untrusted data, so a repo can't steer an agent or a reviewer.
- **The audit API** (`auditor/api_app.py`, its access checks in `auditor/api_core.py`): routes that change state need a token. A way to change state without
  one, or to read another profile's repos, is in scope.
- **Profiles** (`auditor/profile.py`): a profile must not see or publish another profile's repos.

## Known limits

These are documented and not treated as new reports. The [README](README.md) has the details.

- Tests a patch brings run with no network route out and with file access confined. Installing the patch's declared
  dependencies happens before that with network access, confined to its own environment and caches, so a package's
  build code can still reach the network. Go and Rust tests don't run unless isolation is switched off. Run
  validation only on code you would run yourself, or run it on an isolated host.
- Read-only API pages have no authentication. Don't expose the API port to an untrusted network.
- Model review misses bugs and reports false ones.

## How scanner suppressions are reviewed

Semgrep and bandit run beside every scan, and the nightly run adds gitleaks and osv-scanner. A nightly scanner finding
is hidden only by an entry in `security/dispositions.yaml` (or an audit profile's own copy), keyed by the finding's
fingerprint, with a decision of `rejected` or `risk-accepted`. That file is in version control, so every suppression
arrives as a reviewed change with its reason in the history. A scanner that fails to run is reported as a failure.
It is never read as a clean result.
