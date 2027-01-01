# secret_exposure guard: credentials given through the helper, and header names that are only read or named.
import urllib.request

import requests

from auditor import http_credential, http_open

SKIPPED_WHEN_FORWARDING = {"host", "authorization", "x-api-key"}
HOW_TO_CALL = 'curl -H "X-API-Token: $AI_AUDIT_AGENT_TOKEN" https://audit.example/audit/packs'


def through_the_helper(url: str, token: str) -> None:
    requests.post(url, headers=http_credential.with_bearer(url, token, {"Accept": "application/json"}), timeout=10)
    requests.post(url, headers=http_credential.with_header(url, "X-API-Token", token), timeout=10)


def a_request_through_the_helper(url: str, token: str) -> bytes:
    req = http_credential.request(url, bearer=token, headers={"Accept": "application/json"})
    with http_open.urlopen(req, timeout=10) as resp:
        return resp.read()


def reading_one(headers: dict[str, str]) -> str:
    given = headers.get("Authorization") or headers["X-API-Token"]
    return given if "x-api-key" not in headers else ""


def no_credential(url: str) -> urllib.request.Request:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "demo"})
    req.add_header("Content-Type", "application/json")
    return req


def a_dict_that_is_no_headers() -> dict[str, str]:
    return {"token": "name of a field", "authorization_url": "https://example.test/authorize"}


def non_credential_update_and_none_auth(url: str) -> None:
    hdr = "Accept"
    session = requests.Session()
    session.auth = None
    session.headers.update(Accept="application/json")
    requests.get(url, headers={hdr: "application/json"}, auth=None, timeout=10)
    hdr = "Authorization"
    _ = hdr


class ShadowedClassAttr:
    Authorization = "Authorization"

    def run(self, Authorization: str) -> dict[str, str]:
        return {Authorization: "parameter-shadowed"}
