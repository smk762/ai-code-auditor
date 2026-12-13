"""A planted raw POST to a provider's API host."""
import requests


def post(body):
    return requests.post("https://api.x.ai/v1/chat/completions", json=body)
