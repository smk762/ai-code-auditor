"""Vendored code: skipped even though they retry."""
import time


def wait_until(check, attempts: int = 10) -> bool:
    for attempt in range(attempts):
        if check():
            return True
        time.sleep(0.01 * attempt)
    return False
