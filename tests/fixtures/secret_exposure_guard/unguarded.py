# secret_exposure guard: a credential header written by hand, so nothing has judged where it goes.
import urllib.request

import requests


def literal(url: str, token: str) -> None:
    requests.post(url, headers={"Authorization": f"Bearer {token}"}, timeout=10)  # expect: header


def added_later(url: str, token: str) -> None:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-API-Token"] = token  # expect: header
    requests.post(url, headers=headers, timeout=10)


def any_case(url: str, key: str) -> None:
    requests.get(url, headers={"x-api-key": key, "X-Goog-Api-Key": key}, timeout=10)  # expect: header header


def on_a_request(url: str, token: str) -> urllib.request.Request:
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {token}")  # expect: header
    req.add_unredirected_header("Cookie", f"session={token}")  # expect: header
    return req


def merged(url: str, token: str, extra: dict[str, str]) -> None:
    requests.post(url, headers={**extra, "PRIVATE-TOKEN": token}, timeout=10)  # expect: header


def set_default(headers: dict[str, str], token: str) -> None:
    headers.setdefault("Proxy-Authorization", f"Basic {token}")  # expect: header
    headers.update({"X-Auth-Code": token})  # expect: header


def indirect_and_client_auth(url: str, token: str) -> None:
    hdr = "Author" + "ization"
    urllib.request.Request(url, headers={hdr: f"Bearer {token}"})  # expect: header
    requests.get(url, auth=("x-access-token", token), timeout=10)  # expect: header
    session = requests.Session()
    session.headers.update(Authorization=f"Bearer {token}")  # expect: header
