"""Committed credentials in a scanned repo's text never reach a model: each is replaced in the request, and only there.

Every place that sends scanned-repo text to a provider calls :func:`screen_request` (or :func:`screen_text`) on what
it is about to send, at the last step before the send (#759 task 1). A caller that sends part of a file screens the
whole file before it cuts (``conductor.hunter_tools``):

- ``LLMClient.request_params`` and the non-Anthropic branch of ``LLMClient._generate`` (the scan, the diff audit and
  merge refresh, the audit-lane batch queue, the nightly batch prefetch, ``wiki/ask`` for other providers,
  ``equivalence``);
- ``wiki.ask._anthropic`` (the ask box on Anthropic) and ``scripts/repo_readiness.py --llm``;
- ``conductor.llm.completion`` (conductor and workers, code review) and ``conductor.llm.tool_turn`` (the hunter loop);
- ``wiki.batch.BatchRunner`` (wiki notes, drafts and verification, batch and sync);
- ``outside_models.OutsideClient.complete``, ``GeminiBatches.request`` and ``xai_review``, ``prose_rules`` and the
  fix loop's ``Chat.turn``;
- the evals' own clients: ``scripts/model_eval.py`` ``request_params`` and ``call_with_mirror`` (the prompt gate, and
  ``model_eval_round2``, ``judge_eval``, ``hunter_eval``'s judge and ``overflow_eval``, which call them),
  ``scripts/wiki_eval.py`` ``call``, and ``auditor/fixer_proxy.py`` (the fixer eval's requests, on the way out).

Not covered: Claude Code sessions (the agent reads files itself; no request is built here); local embeddings
(Ollama on loopback); the watchdog's probe (no repo text).

A hit is replaced by a typed placeholder, ``<secret:aws-key>``, followed by as many newlines as the value held, so
every line keeps its number (findings cite lines). Files, mirrors and caches are never changed. The screen is
deterministic: the same text always comes out the same, so a prompt-cache prefix stays a prefix.

**Detector.** The token patterns of detect-secrets (pinned in ``pyproject.toml`` and ``uv.lock``, which the image
installs from), run in-process on the text: no subprocess per chunk. Only its pattern plugins for issued tokens and
keyed values are used (:data:`PLUGINS`): the entropy and keyword plugins flag ordinary code (hashes, test passwords),
and the private-key plugin matches only the header line, so a private key is found here by its whole PEM block
(:func:`_key_end`), header to footer, also inside a numbered excerpt (``   12| ``), ``grep`` output (``path:``, ``path-12-``) or a string escaped more than once.
Built in beside them (:data:`BUILTIN`): this project's own providers' key formats that detect-secrets 1.5.0 lacks
(GitHub fine-grained PATs, Anthropic, Google/Gemini, xAI, and OpenAI project, service-account and admin keys), and a
URL password after an empty user name (``redis://:<value>@host``) or holding a sub-delimiter (``&``, ``+``, ``=``,
``!``...), and an AWS secret access key after its name or its key ID, unquoted too. The list is the providers this
project calls, not every vendor. NpmDetector's pattern is swapped for a linear one (:data:`_LINEAR`). A match is
replaced by its position, never by searching for its value again.

**Fail closed.** If detect-secrets can't be imported, :class:`ScreenUnavailable` is raised and the request is not
sent. There is no weaker built-in fallback: a broken install would otherwise go unnoticed while sending less-screened
text. ``LLMClient`` turns that into a failed review (heuristics only, logged), the other callers raise.

**Never the value.** A :class:`Hit` holds the kind and the line, never the text. Logs say how many of which kind.

**Findings (task 2).** :func:`scan` turns each hit in the files the scan sends into a ``secret_exposure`` finding (source
``secrets``, run with the static scanners): its kind, file and line, never the value or the line holding it. A pack on
one quotes its snippet screened (``agent_pack.build_pack_from_finding``). Test files are left out.

**Stored and outgoing text (task 3).** What the auditor writes is screened before it is written, by one rule kept
here (:data:`PROSE_KEYS`, :data:`CODE_KEYS`):

- *Prose* (a finding's or pack's title, description, recommendation; a wiki page or note) and text that *leaves the
  host* (PR titles and bodies, the pack-summary section agents paste, issue and PR comments, the public wiki export)
  go through :func:`redact`: a hit becomes its placeholder, as in a request.
- *Code* (a pack's ``code_snippet`` and ``evidence``: excerpts agents copy and run) goes through :func:`report`: the
  hit is logged and flagged on the pack (``governance.secret_report``: field, kind, line), and the text is left byte
  for byte. Replacing a value there would break the code that quotes it, and most such hits are test data or false
  matches (a base64 image, a URL running into the next line).

The writers: ``llm_client._parse_findings_json`` (model findings), ``persistence.store_findings`` (the DB's titles),
``agent_pack.write_pack`` (a pack's narrative and status note redacted, its location reported; its brief built after),
``conductor.draft_pr._draft_pr_in`` (title, body, intent note), ``fix_loop`` (``gh pr create``), ``pack_loop``'s
``needs-human`` comment, ``trailers.summary_markdown``, ``awaiting_evidence`` and ``suspension_issues`` (issue
comments and issues), ``wiki.build`` (pages and raw drafts), ``wiki.notes.save_note`` and ``wiki.public`` (the export).
Like a request, a write fails closed: :class:`ScreenUnavailable` when the detector can't load.
"""
from __future__ import annotations

import dataclasses
import functools
import logging
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

PLACEHOLDER = "<secret:{kind}>"
PLACEHOLDER_RE = re.compile(r"<secret:[a-z0-9-]+>")

# detect-secrets plugin class → placeholder kind. Only these run: a new plugin in a later release is not added by an
# upgrade, it is a choice made here.
PLUGINS: dict[str, str] = {
    "AWSKeyDetector": "aws-key",
    "AzureStorageKeyDetector": "azure-storage-key",
    "BasicAuthDetector": "url-password",
    "CloudantDetector": "cloudant-key",
    "DiscordBotTokenDetector": "discord-token",
    "GitHubTokenDetector": "github-token",
    "GitLabTokenDetector": "gitlab-token",
    "IbmCloudIamDetector": "ibm-cloud-key",
    "IbmCosHmacDetector": "ibm-cos-key",
    "JwtTokenDetector": "jwt",
    "MailchimpDetector": "mailchimp-key",
    "NpmDetector": "npm-token",
    "OpenAIDetector": "openai-key",
    "PypiTokenDetector": "pypi-token",
    "SendGridDetector": "sendgrid-key",
    "SlackDetector": "slack-token",
    "SoftlayerDetector": "softlayer-key",
    "SquareOAuthDetector": "square-key",
    "StripeDetector": "stripe-key",
    "TelegramBotTokenDetector": "telegram-token",
    "TwilioKeyDetector": "twilio-key",
}
# Left out, with why: entropy (Base64/HexHighEntropyString) and KeywordDetector flag ordinary code; IPPublicDetector
# is no credential; ArtifactoryDetector's ``AP[0-9A-F]…`` matches all-caps identifiers and eats the space around them;
# PrivateKeyDetector matches the header line only (the PEM block rule below replaces the whole key).

# A private key: its PEM (or PGP / SSH2) block from header to footer, or, when the text stops inside it, the base64
# lines after the header. The body may be a string literal with escaped newlines. A header with no key body after it
# (a parser's constant) is not a hit.
_KEY_NAME = r"(?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?"
_KEY_HEAD = re.compile(rf"-{{4,5}} ?BEGIN {_KEY_NAME}(?: ?-{{4,5}})?")
_KEY_FOOT = re.compile(rf"-{{4,5}} ?END {_KEY_NAME}(?: ?-{{4,5}})?")
# a line-number gutter: a numbered excerpt's (``   12| ``) or a ``grep -n`` hit's (``path/to/key.pem:12:``)
_KEY_GUTTER = re.compile(r"(?m)^(?:[^\n:]{1,1024}:)?[ \t]*\d+[ \t]*[|:]")
# what precedes a key's header on a grep line: a path, a line number or both, each closed by ``:`` or ``-``
_GREP_PREFIX = re.compile(r"(?P<path>.*?)(?:(?:^|[:-])[ \t]*\d+)?[:-]")
_GUTTER_MAX = 1100  # characters read back from a header for it
_KEY_ESCAPED_NEWLINE = re.compile(r"\\+[nr]")  # ``\n`` in a string, escaped once or more: a line start too
# a line's diff marker (``-`` removed, ``+`` added) or comment prefix (``#``, ``//``, `` * ``, ``;``, ``>``)
_KEY_LINE_PREFIX = re.compile(r"(?m)^[ \t]*(?:[-+#;>*]|//)[ \t]*")
_KEY_FIELD = re.compile(r"(?m)^[ \t\"']*[A-Za-z-]+: [^\n\\]*")  # Proc-Type:, DEK-Info:, Comment: ...
# newlines (real, or escaped once or more: a JSON string inside a JSON string), escaped slashes, quotes, concatenation
_KEY_SEPARATORS = re.compile(r"\\+[nr\"'/]|[\s\"'+,]")
_KEY_MAX = 16_384  # a footer further than this from its header belongs to something else
_PEM_MIN_BODY = 40  # base64 characters: a key body, not a mention of the header
_BASE64 = re.compile(r"[A-Za-z0-9+/=]+")
_JWT_TAIL = re.compile(r"[A-Za-z0-9_\-.+/=]*")
# Template slots in a URL password, not a value: whole ones only, since a literal password may hold a lone ``$``, ``{``,
# ``}`` or ``%``. A closed slot is one anywhere (``${PW}``, ``{pw}``, ``$(cmd)``, ``%(pw)s``, ``%PW%``, ``<pw>``); an open
# one (``$PW``, ``$$PW``, ``$cfg.pw``, ``%s``) only where nothing but slots stands with it. ``%40`` is percent-encoding, a
# value, but ``%DB_PW%`` is a slot: its closing ``%`` starts no encoded character. The open slots match possessively:
# ``_`` is both a name's character and a separator, so backtracking over ``$a_$a_…`` would take exponential time.
_SLOT = re.compile(r"\$?\{[^{}]*\}|\$\((?:[^()]++|\([^()]*\))*+\)|%\([^()]*\)[a-z]"
                   r"|%(?![0-9A-Fa-f]{2})\w+%|%[A-Za-z_][\w.:()-]*%(?![0-9A-Fa-f]{2})")
_OPEN_SLOTS = re.compile(r"(?:\$++\w++(?:[.:]\w++)*+|%[a-z]|[-_.:+])*+")
_URL_END = re.compile(r"[\"'`\\]")  # what closes a URL's string in code; BasicAuthDetector's match runs past it
_SLOT_DEPTH = 8  # slots nested deeper are no template's: a pass per level over a long run of ``{`` is quadratic
# A URL "password" that is a word standing for one (docs: ``user:password@host``), a digit run (``alpine:3@sha256``)
# or too short to be a credential is left as it is.
_URL_PLACEHOLDERS = frozenset({"password", "passwd", "pass", "token", "secret", "pat", "apikey", "api_key", "key"})
_URL_MIN = 4

# Built in beside the private-key rule: this project's own providers' key formats, which detect-secrets 1.5.0 doesn't
# know (its GitHubTokenDetector has the classic ghp_/gho_/ghu_/ghs_/ghr_ tokens, its OpenAIDetector the keys holding
# ``T3BlbkFJ``), and a URL password after an empty user name, which BasicAuthDetector needs a user for, or holding a
# sub-delimiter, which its class leaves out. Each is the vendor's prefix plus a minimum body, never inside a longer
# token, so ``xai_client`` or ``AIzaTest`` stay as they are. Not exhaustive: the providers this project calls. The
# URL scheme's length is bounded: unbounded, a long run of letters (a hex blob) makes the scan quadratic, and it
# runs on every request.
# A key may follow an escape (``\n``, ``\t`` in a string, escaped once or more) or a percent-encoded character
# (``%3D``): those end in a letter or digit but are not part of the token.
_TOKEN_EDGE = r"(?:(?<![A-Za-z0-9_-])|(?<=\\[nrt])|(?<=%[0-9A-Fa-f]{2}))"
_TOKEN_END = r"(?![A-Za-z0-9_-])"
_AWS_SECRET = (r"(?<![A-Za-z0-9/+])(?=[A-Za-z0-9/+]{0,39}[a-z])(?=[A-Za-z0-9/+]{0,39}[A-Z])"
               r"([A-Za-z0-9/+]{40})(?![A-Za-z0-9/+=])")
BUILTIN: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github-pat", re.compile(rf"{_TOKEN_EDGE}github_pat_[A-Za-z0-9_]{{70,255}}{_TOKEN_END}")),
    ("anthropic-key", re.compile(rf"{_TOKEN_EDGE}sk-ant-[A-Za-z0-9_-]{{40,}}")),
    ("google-api-key", re.compile(rf"{_TOKEN_EDGE}AIza[0-9A-Za-z_-]{{35}}{_TOKEN_END}")),
    ("xai-key", re.compile(rf"{_TOKEN_EDGE}xai-[A-Za-z0-9]{{48,}}{_TOKEN_END}")),
    ("openai-key", re.compile(rf"{_TOKEN_EDGE}sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{{40,}}")),
    # A URL password, after an empty user name or any other: RFC 3986 lets it hold ``!$&()*+,;=`` and ``:``, which
    # BasicAuthDetector's class leaves out, so a password holding one passed both unscreened. It runs to the ``@``,
    # but never past a quote, a backslash (``\n`` in a string), ``<``, ``>`` or a backtick: those end the URL in code,
    # so ``fetch('http://h:3000');x='a@b'`` keeps its code. A password holding ``'`` is left, as before.
    ("url-password", re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}://[^\s:/?#\[\]@\"'\\<>`]*:([^\s/?#\[\]@\"'\\<>`]+)@")),
    # An AWS secret access key: detect-secrets finds one only inside quotes within 20 characters of ``aws``. Here also
    # after a name for it (``AWS_SECRET_ACCESS_KEY=``, ``secretAccessKey:``, unquoted too) or a little after an access
    # key ID (``NewStaticCredentials("AKIA…", "<secret>")``). Mixed case, so a 40-character hex digest is no hit.
    ("aws-key", re.compile(rf"(?i:secret[_-]?access[_-]?key|aws[_-]?secret(?:[_-]?access)?[_-]?key)[\"']?\s*"
                           rf"(?::=|=>|[:=])\s*[\"']?{_AWS_SECRET}")),
    ("aws-key", re.compile(rf"(?:AKIA|ASIA)[0-9A-Z]{{16}}[^\n]{{0,160}}?{_AWS_SECRET}")),
)


class ScreenUnavailable(RuntimeError):
    """The detector can't run, so the request is refused rather than sent unscreened."""


@dataclass(frozen=True, slots=True)
class Hit:
    """One credential the screen replaced: its kind and 1-based line in the screened text. Never its value."""

    kind: str
    line: int


@dataclass(frozen=True, slots=True)
class Screened:
    text: str
    hits: tuple[Hit, ...]


# detect-secrets patterns that scan a long line in quadratic time, swapped for a linear one with the same value group.
# NpmDetector's ``//.+/:_authToken=`` retries ``.+`` from every ``//`` (100 KB of ``//`` took 15 s); the ``//`` before
# the registry adds nothing, since ``/:_authToken=`` is the .npmrc key itself.
_LINEAR: dict[str, re.Pattern[str]] = {
    r"\/\/.+\/:_authToken=\s*((npm_.+)|([A-Fa-f0-9-]{36})).*":
        re.compile(r"/:_authToken=\s*((npm_.+)|([A-Fa-f0-9-]{36}))"),
}


@functools.cache
def _patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    """(kind, compiled pattern) for every chosen plugin, in a fixed order. ScreenUnavailable without detect-secrets."""
    try:
        from detect_secrets.core.plugins.util import get_mapping_from_secret_type_to_class
    except ImportError as exc:
        raise ScreenUnavailable(
            "detect-secrets is not installed, so no model request is sent (install the project from uv.lock)") from exc
    plugins: list[Any] = list(get_mapping_from_secret_type_to_class().values())
    by_name: dict[str, Any] = {cls.__name__: cls for cls in plugins}
    missing = sorted(set(PLUGINS) - set(by_name))
    if missing:
        raise ScreenUnavailable(f"detect-secrets lacks the plugins {missing}: the installed version is not the pin")
    return tuple((PLUGINS[name], _LINEAR.get(rx.pattern, rx))
                 for name in sorted(PLUGINS) for rx in by_name[name].denylist)


def available() -> bool:
    try:
        _patterns()
    except ScreenUnavailable:
        return False
    return True


def _jwt_valid(token: str) -> bool:
    from detect_secrets.plugins.jwt import JwtTokenDetector

    try:
        return bool(JwtTokenDetector.is_formally_valid(token))
    except RecursionError:  # JSON nested too deep to read: hidden, rather than one file stopping whatever screens it
        return True


_JWT_TRIES = 64  # cuts tried inside one part of a token: a real one needs a few


def _jwt_end(text: str, start: int, end: int, tail: int) -> tuple[int | None, int]:
    """Where the JWT the detector matched at *start*..*end* ends: its *tail* taken in, then cut back at each
    separator in that tail (a path segment or a sentence's full stop after it) until it is a valid token.

    The parts between full stops are checked one by one, each once: a token is valid when every part is, so the end is
    in the first part that isn't, or just before it. Checking the whole token at every cut was quadratic. Past
    :data:`_JWT_TRIES` cuts in that part, all of it is taken: more is hidden, never less. Also returned: where that
    part starts. A token that starts before it, inside this one, ends no later than this one."""
    first, a = "", start  # stand-ins for the parts before this one, and where this one starts
    while True:
        dot = text.find(".", a, tail)
        b = tail if dot < 0 else dot
        if not _jwt_valid(first + text[a:b]):
            break
        if dot < 0:
            return tail, tail
        first, a = ("e30." if not first else "e30.e30."), dot + 1  # e30: {}
    if not first:
        return None, a  # its header is no JSON
    tried = 0
    for i in range(b - 1, max(a, end) - 1, -1):
        if text[i] not in "/+=" and i != end:
            continue
        if tried == _JWT_TRIES:
            return b, a
        tried += 1
        if _jwt_valid(first + text[a:i]):
            return i, a
    return (a - 1 if a - 1 >= end else None), a


def _grep_gutter(text: str, head: int) -> re.Pattern[str] | None:
    """What ``grep`` puts before each line of the key whose header starts at *head*, read off the header's own line:
    ``path:`` and ``path-`` (a match, a context line), ``path:12:`` and ``path-12-``, or ``12:`` and ``12-``. None
    when the header starts its line. The path is matched as it stands there, so ordinary text is never taken for one."""
    before = text[max(0, head - _GUTTER_MAX):head]
    # the header's line, from its last newline (real or escaped) or the quote that opens the string it is in
    before = re.split(r"[\n\"']", _KEY_ESCAPED_NEWLINE.sub("\n", before))[-1].strip(" \t")
    m = _GREP_PREFIX.fullmatch(before)
    if m is None:
        return None
    number = r"[ \t]*\d+[:-]"
    path = m["path"]
    return re.compile(rf"(?m)^[ \t]*{re.escape(path)}[:-](?:{number})?" if path else rf"(?m)^{number}")


def _key_body(between: str, gutter: re.Pattern[str] | None = None) -> int:
    """How many base64 characters *between* holds when it is nothing but a key body; 0 when it is anything else.
    *gutter*: what precedes each line (:func:`_grep_gutter`)."""
    lines = _KEY_ESCAPED_NEWLINE.sub("\n", between)
    if gutter is not None:
        lines = gutter.sub("", lines)
    bare = _KEY_SEPARATORS.sub("", _KEY_FIELD.sub("", _KEY_LINE_PREFIX.sub("", _KEY_GUTTER.sub("", lines))))
    return len(bare) if _BASE64.fullmatch(bare) else 0


def _key_end(text: str, head: int, head_end: int) -> int | None:
    """Where the private key whose header is ``text[head:head_end]`` ends, or None when no key body follows it."""
    gutter = _grep_gutter(text, head)
    foot = _KEY_FOOT.search(text, head_end, head_end + _KEY_MAX)
    if foot and _key_body(text[head_end:foot.start()], gutter) >= _PEM_MIN_BODY:
        return foot.end()
    # No footer in the text (it was cut inside the key): the header line's rest and the base64 lines after it.
    end, body, pos = head_end, 0, head_end
    first = True
    while pos <= len(text):
        nl = text.find("\n", pos)
        stop = len(text) if nl < 0 else nl
        seg = text[pos:stop]
        if gutter is not None and not first:
            seg = gutter.sub("", seg)
        n = _key_body(seg)
        if n >= 16 or (n == 0 and _KEY_FIELD.fullmatch(seg.strip(" \t\"'"))) or (first and not seg.strip()):
            body += n
            end = stop
        else:
            break
        first = False
        if nl < 0:
            break
        pos = nl + 1
    return end if body >= _PEM_MIN_BODY else None


def _beside_slots(value: str) -> str:
    """*value* without its closed slots and the separators at its ends: ``dev-${PW}`` leaves ``dev``."""
    for _ in range(_SLOT_DEPTH):  # a nested slot (``{{pw}}``) from the inside out
        if (rest := _SLOT.sub("", value)) == value:
            break
        value = rest.strip("-_.")
    return value


def _url_slot(value: str) -> bool:
    """A URL password that names or marks a slot rather than holding a value: what stands beside its slots is no value."""
    if "<" in value or ">" in value:
        return True  # ``<pw>``, or markup after a port (``http://h:8080<br>a@b``): no URL holds either unencoded
    # a slot, then the end of the URL's string: what follows is code (``f\\"http://h:{port}\\"\\n\\n@app.get`` in JSON)
    head = _URL_END.split(value, maxsplit=1)[0]
    if head != value and any(c in head for c in "{$%") and _OPEN_SLOTS.fullmatch(_beside_slots(head)):
        return True
    value = _beside_slots(value)
    return (len(value) < _URL_MIN or not value.strip(".*x") or value.isdigit() or value.lower() in _URL_PLACEHOLDERS
            or bool(_OPEN_SLOTS.fullmatch(value)))


def _keys(text: str) -> list[tuple[int, int]]:
    """(start, end) of every private key."""
    ends = ((m.start(), _key_end(text, m.start(), m.end())) for m in _KEY_HEAD.finditer(text))
    return [(start, end) for start, end in ends if end is not None]


def _spans(text: str) -> list[tuple[int, int, str]]:
    """(start, end, kind) of every hit, overlaps merged (the earlier start wins), in text order."""
    found = [(start, end, "private-key") for start, end in _keys(text)]
    run = done = 0  # the end of the characters a JWT may hold around the last one matched; where a new one may start
    for kind, rx in (*_patterns(), *BUILTIN):
        for m in rx.finditer(text):
            start, end = m.span()
            # A pattern's first group is the value when it sits inside the match (``aws…key = "<value>"``); one at
            # the match's start (``(ghp|gho)_…``) or a short one inside a token is part of the token, not the value.
            if rx.groups and m.group(1) is not None and m.start(1) > start \
                    and (m.end(1) - m.start(1) >= 8 or kind == "url-password"):
                start, end = m.span(1)
            if end <= start:
                continue
            if kind == "jwt":
                if start < done:
                    continue  # inside the last one, and ends no later
                if end > run:
                    run = _JWT_TAIL.match(text, end).end()  # type: ignore[union-attr]  # always matches
                token_end, done = _jwt_end(text, start, end, run)
                if token_end is None:
                    continue
                end = token_end
            elif kind == "url-password" and _url_slot(text[start:end]):
                continue
            found.append((start, end, kind))
    found.sort(key=lambda s: (s[0], -s[1]))
    merged: list[tuple[int, int, str]] = []
    for start, end, kind in found:
        if merged and start < merged[-1][1]:
            s0, e0, k0 = merged[-1]
            merged[-1] = (s0, max(e0, end), k0)
        else:
            merged.append((start, end, kind))
    return merged


@functools.lru_cache(maxsize=64)
def _screen(text: str) -> Screened:
    spans = _spans(text)
    if not spans:
        return Screened(text, ())
    out: list[str] = []
    hits: list[Hit] = []
    pos, line = 0, 1
    for start, end, kind in spans:
        line += text.count("\n", pos, start)
        hits.append(Hit(kind, line))
        out.append(text[pos:start])
        newlines = text.count("\n", start, end)
        out.append(PLACEHOLDER.format(kind=kind) + "\n" * newlines)
        line += newlines
        pos = end
    out.append(text[pos:])
    return Screened("".join(out), tuple(hits))


def screen_text(text: str, *, cache: bool = True) -> Screened:
    """*text* with every credential replaced by its placeholder, and the hits. Same line count; text with no hit
    comes back as it was. ScreenUnavailable when the detector can't run. ``cache=False`` for a whole file read once
    (the static scan, a pack's snippet): kept out of the cache, it neither stays in memory nor evicts the briefing."""
    if not text:
        return Screened(text, ())
    # The repo briefing and ecosystem overview repeat in every unit's request: screened once, not per unit.
    return _screen(text) if cache else _screen.__wrapped__(text)


def find(text: str, *, cache: bool = True) -> tuple[Hit, ...]:
    """The credentials in *text* (kind and line, no value)."""
    return screen_text(text, cache=cache).hits


# Keys whose values are protocol fields, not text from a repo: never rewritten. A model's thinking block (its text,
# signature or redacted data) is its own output and is signed: changing it would make the API refuse the request.
_FIELDS = frozenset({"type", "id", "tool_use_id", "role", "model", "name", "cache_control", "custom_id",
                     "thinking", "signature", "data"})


def _walk(value: Any, hits: list[Hit]) -> Any:
    if isinstance(value, str):
        s = screen_text(value)
        hits.extend(s.hits)
        return s.text
    if isinstance(value, list):
        return [_walk(v, hits) for v in value]
    if isinstance(value, tuple):
        return tuple(_walk(v, hits) for v in value)
    if isinstance(value, dict):
        # a key is text too (a tool input or params dict can be keyed by a path or a token): screened like a value
        return {(k if k in _FIELDS or not isinstance(k, str) else _walk(k, hits)):
                (v if k in _FIELDS else _walk(v, hits)) for k, v in value.items()}
    # An SDK object (a pydantic model, as a model's earlier reply comes back) or a dataclass carried into a later
    # turn can hold text the model echoed from the repo: sent as the dict of its fields, screened like any dict.
    # Dumped with the field names the API knows (``from``, not ``from_``) and without the fields the SDK itself leaves
    # out of a request (``__api_exclude__``, e.g. ``parsed_output``). A class, or a stand-in whose ``model_dump``
    # gives no dict (a mock), goes as it is.
    if not isinstance(value, type) and callable(getattr(value, "model_dump", None)):
        dumped = value.model_dump(exclude_none=True, by_alias=True, exclude=getattr(value, "__api_exclude__", None))
        return _walk(dumped, hits) if isinstance(dumped, dict) else value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _walk({f.name: getattr(value, f.name) for f in dataclasses.fields(value)}, hits)
    return value  # a number, a bool, None


def screen_request(value: Any, *, where: str = "") -> Any:
    """A copy of a request payload (a prompt string, text blocks, messages, a params dict) with every string screened.
    The caller's object is not changed. Logs how many credentials of which kind were replaced, never a value."""
    hits: list[Hit] = []
    out = _walk(value, hits)
    if hits:
        kinds = ", ".join(f"{k} x{n}" for k, n in sorted(Counter(h.kind for h in hits).items()))
        logger.info("screen: replaced %d match(es) in a model request%s: %s",
                    len(hits), f" ({where})" if where else "", kinds)
    return out


def placeholder_tokens(text: str) -> Counter[str]:
    """Each screen placeholder *text* holds, and how often: the fix loop refuses a write that holds one more of any
    of them than the file does."""
    return Counter(PLACEHOLDER_RE.findall(text))


# ── committed credentials as findings (#759 task 2) ──────────────────────────

SOURCE = "secrets"  # a finding's source; its id is ``secrets:<kind>:<path>:<line>``, its class secret_exposure
TITLE = "Committed credential: "


def from_scan(source: str) -> bool:
    """Whether a finding's *source* is this scan's (its pack's snippet is quoted screened)."""
    return source == SOURCE


def kinds() -> tuple[str, ...]:
    """Every kind a hit can have (config/finding_classes.yaml maps each to ``secret_exposure``)."""
    return tuple(sorted({"private-key", *PLUGINS.values(), *(k for k, _ in BUILTIN)}))


def _finding(repo_name: str, path: str, rel: str, kind: str, line: int) -> Any:
    from auditor.contracts import Finding

    return Finding(
        id=f"{SOURCE}:{kind}:{rel}:{line}",
        type="security",
        severity="HIGH",
        repo=repo_name,
        file_path=path,
        line=line,
        title=f"{TITLE}{kind} in {rel}",
        description=(f"Line {line} of {rel} holds a value shaped like a {kind}. Anyone who can read the repo or its "
                     "history can use it. The value is never quoted here, and model requests carry "
                     f"<secret:{kind}> in its place."),
        evidence="",  # never the line: it holds the value
        recommendation=("A person rotates the credential at its issuer first: deleting it from the file leaves it in "
                        "the git history. Then read it from the environment or a secret store, and keep a test "
                        "value in a test file only if it is plainly fake."),
        source=SOURCE,
    )


def scan(repo_name: str, repo_path: str, rel_paths: list[str] | None = None) -> list[Any]:
    """One finding per committed credential (kind, file and line; never the value) in the files the scan sends to
    a model: the source files :mod:`auditor.repo_scanner` reads, or just *rel_paths*. Test files in any language the
    scan sends are left out (``callers.is_test_path``, and Go's ``_test.go``): their credentials are decoys.
    ScreenUnavailable when the detector can't run. Reads only."""
    import os
    from pathlib import Path

    from argus_cortex import fs

    from auditor.callers import is_test_path
    from auditor.repo_scanner import IGNORE_DIRS, SOURCE_EXTENSIONS
    from auditor.safe_paths import tree_file

    root = Path(repo_path)
    _patterns()  # fail before walking the tree

    def wanted(rel: Path) -> bool:
        return (rel.suffix in SOURCE_EXTENSIONS and not any(p in IGNORE_DIRS for p in rel.parts[:-1])
                and not is_test_path(rel.as_posix()) and not rel.name.endswith("_test.go"))

    if rel_paths is not None:
        # spelled under *root* as the walk spells them (tree_file's path is resolved: under a symlinked root, such
        # as the argus-core alias, it would give another id and file_path for the same credential)
        files = [root / p for p in rel_paths if wanted(Path(p)) and tree_file(root, p) is not None]
    else:
        files = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
            for name in sorted(filenames):
                p = Path(dirpath) / name
                if wanted(p.relative_to(root)) and fs.is_within(root, p) and p.is_file():
                    files.append(p)
    out: list[Any] = []
    for path in files:
        try:
            # no size cap: the scan sends a file of any size (screened), so any size gets its findings
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()
        seen: set[tuple[str, int]] = set()
        for h in find(text, cache=False):
            if (h.kind, h.line) not in seen:  # two values of one kind on a line are one finding
                seen.add((h.kind, h.line))
                out.append(_finding(repo_name, str(path), rel, h.kind, h.line))
    if out:
        logger.info("secrets: %d committed credential(s) in %s: %s", len(out), repo_name,
                    ", ".join(f"{k} x{n}" for k, n in sorted(Counter(f.id.split(":")[1] for f in out).items())))
    return out


# ── stored and outgoing text (#759 task 3) ───────────────────────────────────

# The one place that says which stored fields are prose and which are code. Prose is redacted; code is reported and
# left as it is (an agent copies and runs it). A field in neither is not screened by :func:`screen_stored`.
PROSE_KEYS = frozenset({"title", "description", "recommendation", "acceptance_criteria", "missing_evidence",
                        "suggested_fix", "summary", "status_note", "note"})
CODE_KEYS = frozenset({"code_snippet", "evidence", "snippet", "patch", "diff", "test_source", "repro_sources"})


def _log(hits: tuple[Hit, ...] | list[Hit], what: str, where: str) -> None:
    if hits:
        kinds = ", ".join(f"{k} x{n}" for k, n in sorted(Counter(h.kind for h in hits).items()))
        logger.warning("screen: %d match(es) %s%s: %s", len(hits), what, f" ({where})" if where else "", kinds)


def redact(text: str, *, where: str = "") -> str:
    """*text* (prose, or text leaving the host) with every credential replaced by its placeholder. Logs kinds and
    counts, never a value. ScreenUnavailable when the detector can't run or *text* is not a str."""
    if not isinstance(text, str):
        raise ScreenUnavailable(f"cannot screen non-str {type(text).__name__}")
    if not text:
        return text
    s = screen_text(text, cache=False)
    _log(s.hits, "replaced in stored or outgoing text", where)
    return s.text


def report(text: str, *, where: str = "") -> tuple[Hit, ...]:
    """The credentials in *text* (code an agent copies), logged by kind and count; the text itself is not changed."""
    if not isinstance(text, str) or not text:
        return ()
    hits = find(text, cache=False)
    _log(hits, "left in code (reported, not replaced)", where)
    return hits


def screen_stored(record: dict[str, Any], *, where: str = "",
                  prose: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A copy of *record* with every string under a :data:`PROSE_KEYS` key redacted, and the hits in strings under a
    :data:`CODE_KEYS` key (``{"field", "kind", "line"}``; the field is the dotted path), those strings unchanged. The
    nearest key decides: a list or dict under a prose key is prose throughout. *prose*: the whole record is model
    prose (a wiki note), so a string under any other key is redacted too."""
    reported: list[dict[str, Any]] = []

    def walk(value: Any, path: str, mode: str) -> Any:
        if isinstance(value, str):
            if mode == "prose":
                return redact(value, where=f"{where} {path}".strip())
            if mode == "code":
                reported.extend({"field": path, "kind": h.kind, "line": h.line}
                                for h in report(value, where=f"{where} {path}".strip()))
            return value
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                m = "prose" if (mode == "prose" or k in PROSE_KEYS) else "code" if k in CODE_KEYS else mode
                key = redact(k, where=f"{where} {path}".strip()) if (mode == "prose" and isinstance(k, str)) else k
                # under a code key the dict's keys are names (paths, test ids), so the path names the key
                out[key] = walk(v, f"{path}.{key}" if path else str(key), m)
            return out
        if isinstance(value, list):
            return [walk(v, f"{path}[{i}]", mode) for i, v in enumerate(value)]
        return value

    return walk(dict(record), "", "prose" if prose else ""), reported
