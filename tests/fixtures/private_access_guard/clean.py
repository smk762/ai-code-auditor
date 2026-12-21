"""Nothing here is private first-party access (tests/test_private_access_guard.py). Not collected."""
import json

from auditor import audit_api


def _helper():  # a test file's own private name
    return json.__name__


class _Local:
    _x = 1


def test_clean(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))  # the public seam
    assert audit_api.__name__ and _helper() and _Local._x
    monkeypatch.setattr("json._default_decoder", None)  # private, but not first-party
    getattr(audit_api, "app")
