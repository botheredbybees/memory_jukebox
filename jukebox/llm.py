"""Clients for the generate and embed endpoints of the model server.

Every failure of a model call raises ModelUnavailable; nothing is swallowed.
"""

import json
import re

import requests


class ModelUnavailable(Exception):
    """The model server could not give a usable answer."""


class UnusableReply(ModelUnavailable):
    """The server answered, but the reply cannot be used (no JSON object, no tags).

    A kind of ModelUnavailable, so callers that only care about "no tags from
    the model" need not tell them apart; a batch can, because one bad reply is
    not an outage.
    """


_FENCE = re.compile(r"```[A-Za-z]*")


def parse_json_reply(text: str) -> dict:
    """Return the first JSON object in a model reply.

    The server ignores format=json, so replies may be wrapped in code fences
    or chatty prose. Raises ValueError if there is no object.
    """
    text = _FENCE.sub("", text)
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            value = None
        if isinstance(value, dict):
            return value
        start = text.find("{", start + 1)
    raise ValueError("no JSON object in model reply")


def _base_url(host: str) -> str:
    host = host.rstrip("/")
    return host if "://" in host else f"http://{host}"


def _post_json(post, url: str, body: dict, timeout: float) -> dict:
    """POST and return the JSON body, turning every failure into ModelUnavailable."""
    try:
        response = post(url, json=body, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise ModelUnavailable(f"request failed ({type(exc).__name__})") from exc
    if not isinstance(payload, dict):
        raise ModelUnavailable("reply is not a JSON object")
    return payload


class GenerateClient:
    def __init__(self, host: str, model: str, *, post=requests.post, timeout: float = 120):
        self.url = f"{_base_url(host)}/api/generate"
        self.model = model
        self._post = post
        self._timeout = timeout

    def generate_json(self, prompt: str) -> dict:
        body = {"model": self.model, "prompt": prompt, "stream": False, "think": False}
        payload = _post_json(self._post, self.url, body, self._timeout)
        text = payload.get("response")
        if not isinstance(text, str):
            raise UnusableReply("reply has no response text")
        try:
            return parse_json_reply(text)
        except ValueError as exc:
            raise UnusableReply(f"reply has no JSON object ({exc})") from exc


class EmbedClient:
    def __init__(self, host: str, model: str, *, post=requests.post, timeout: float = 60):
        self.url = f"{_base_url(host)}/api/embed"
        self.model = model
        self._post = post
        self._timeout = timeout

    def embed(self, text: str) -> list[float]:
        # The text goes unchanged, with no task prefix: the photo vectors were made that way.
        payload = _post_json(self._post, self.url, {"model": self.model, "input": [text]}, self._timeout)
        embeddings = payload.get("embeddings")
        if not isinstance(embeddings, list) or not embeddings or not isinstance(embeddings[0], list):
            raise ModelUnavailable("reply has no embedding")
        return embeddings[0]
