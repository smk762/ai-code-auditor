"""A planted direct client: the SDK imported plainly."""
import anthropic


def client():
    return anthropic.Anthropic()
