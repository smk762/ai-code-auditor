"""Every form of private access the guard must find (tests/test_private_access_guard.py). Not collected."""
from unittest import mock

import auditor.netns as ns
from auditor import audit_api, evidence, validator
from auditor.config import EcosystemConfig
from auditor.validator import _is_boilerplate  # import


def test_forms(monkeypatch, tmp_path):
    audit_api._output_dir()  # read: call
    getattr(evidence, "_owner_has")  # read: getattr by constant name
    audit_api._cancel_event.set()  # read: attribute of a private
    EcosystemConfig._hidden  # read: private attribute of a first-party class
    ns._SELF = 1  # read: assignment through an alias
    monkeypatch.setattr(audit_api, "_output_dir", lambda: str(tmp_path))  # patch: object form
    monkeypatch.setattr("auditor.limits._cache", {})  # patch: string form
    with mock.patch.object(__import__("auditor.work").work, "_handoff"):  # not followed: computed target
        pass
    with mock.patch("auditor.work._handoff"):  # patch: mock string form
        pass
    monkeypatch.setattr(validator, "_run_project_tests", lambda *a: None)  # patch of a seam: found, not counted
    assert _is_boilerplate


def test_more_forms(monkeypatch):
    from auditor import limits, work
    monkeypatch.setattr("auditor.audit_api._cancel_event.set", lambda: None)  # patch: private in the middle
    mock.patch(target="auditor.work._handoff")  # patch: keyword target
    mock.patch.object(work, attribute="_rate")  # patch: keyword attribute
    mock.patch.dict("auditor.limits._defaults", {})  # patch: dict
    mock.patch.multiple(limits, _warned=True, public=1)  # patch: multiple, private keywords only
    mock.patch.multiple("auditor.limits", _ttl=1)  # patch: multiple by string
