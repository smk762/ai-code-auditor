"""Goes through the gateway. Mentions https://api.anthropic.com only in this docstring.

Catching the SDK's error type, or a local class with an SDK name, builds nothing.
"""
import anthropic

from auditor.llm_client import LLMClient


class Anthropic:
    pass


def review(prompt):
    try:
        return LLMClient().complete(prompt), Anthropic()
    except anthropic.APIError:
        return None
