"""The Anthropic client's own surface, around a test's fake ``messages``."""
from __future__ import annotations

from typing import Any


class FakeSDK:
    def __init__(self, messages: Any) -> None:
        self.messages = messages
        self.options: list[dict[str, Any]] = []

    def with_options(self, **options: Any) -> FakeSDK:
        self.options.append(options)
        return self
