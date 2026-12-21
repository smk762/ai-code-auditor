"""Posts to a provider through another module's endpoint table: no URL or SDK in this file."""
import requests

from endpoints import URLS


def post(body):
    return requests.post(URLS["gemini"], json=body)
