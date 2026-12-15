"""Fetch with retries."""
import time


def fetch_with_retry(get, url: str, max_attempts: int = 5) -> bytes:
    delay = 0.1
    for attempt in range(max_attempts):
        try:
            return get(url)
        except OSError:
            if attempt == max_attempts - 1:
                raise
            time.sleep(delay)
            delay *= 2
    raise RuntimeError("unreachable")
