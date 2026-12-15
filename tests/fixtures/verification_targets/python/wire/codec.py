"""A length-prefixed frame format."""


def encode_frame(payload: bytes) -> bytes:
    if len(payload) > 0xFFFF:
        raise ValueError("frame too long")
    head = len(payload).to_bytes(2, "big")
    return head + payload


def decode_frame(data: bytes) -> bytes:
    if len(data) < 2:
        raise ValueError("short frame")
    n = int.from_bytes(data[:2], "big")
    return data[2:2 + n]
