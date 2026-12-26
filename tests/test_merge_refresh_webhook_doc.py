"""The webhook doc must describe the order the handler really uses: the body is read under a size cap,
then the HMAC is checked over those raw bytes, and only then is anything parsed or enqueued."""
from pathlib import Path

DOC = Path(__file__).resolve().parents[1] / "contrib" / "github" / "merge-refresh-webhook.md"


def _text() -> str:
    return " ".join(DOC.read_text(encoding="utf-8").split())


def test_the_doc_does_not_promise_an_hmac_check_before_the_payload_is_read():
    assert "checks the `X-Hub-Signature-256` HMAC before it reads the payload" not in _text()


def test_the_doc_states_the_real_order_size_cap_then_hmac_then_parse():
    text = _text()
    cap = text.index("reads the body under a size limit")
    hmac_check = text.index("checks the `X-Hub-Signature-256` HMAC over those raw bytes")
    parse = text.index("only then parses the JSON")
    assert cap < hmac_check < parse
    assert "constant-time" in text
