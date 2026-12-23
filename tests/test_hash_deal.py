"""``hash_int`` is injective in (salt, key). A key with no ':' still hashes as sha256("<salt>:<key>")."""
from __future__ import annotations

import hashlib

from auditor.hash_deal import hash_int


def _old(salt: str, key: str) -> int:
    return int(hashlib.sha256(f"{salt}:{key}".encode()).hexdigest(), 16)


def test_a_colon_in_the_key_does_not_share_another_salts_hash() -> None:
    """salt "s:a" / key "b" and salt "s" / key "a:b" used to both hash the bytes of "s:a:b"."""
    assert hash_int("s:a", "b") != hash_int("s", "a:b")
    # the redeal and the sample draw pass a derived salt; a key that embeds that suffix must not land on it
    assert hash_int("finders-2026-12", "may-see:abc") != hash_int("finders-2026-12:may-see", "abc")
    assert hash_int("outside-1", "draw:pack-r-1") != hash_int("outside-1:draw", "pack-r-1")
    # a key with no colon, derived salts included, is still the deal already running
    for salt, key in (
        ("s:a", "b"),
        ("finders-2026-12", "unit-0"),
        ("finders-2026-12:may-see", "abc"),
        ("finders-2026-12:delegate", "abc"),
        ("outside-1:draw", "pack-r-1"),
        ("", ""),
        ("salt", ""),
        ("", "key"),
    ):
        assert hash_int(salt, key) == _old(salt, key), (salt, key)
    pairs = [
        ("s:a", "b"),
        ("s", "a:b"),
        ("s", "a:b:c"),
        ("s:a:b", "c"),
        ("", ":"),
        (":", ""),
        (":", ":"),
        ("s", "may-see:abc"),
        ("finders-2026-12:may-see", "abc"),
        ("outside-1", "draw:pack-r-1"),
        ("outside-1:draw", "pack-r-1"),
    ]
    assert len({hash_int(s, k) for s, k in pairs}) == len(pairs)
