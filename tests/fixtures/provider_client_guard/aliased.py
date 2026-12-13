"""Planted clients behind aliased imports."""
import anthropic as a
from openai import OpenAI as X
from google import genai as g
import litellm as ll


def clients():
    return a.Anthropic(), X(), g.Client(), ll.completion(model="m", messages=[])
