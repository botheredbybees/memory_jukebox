"""Clients for the generate and embed endpoints of the model server.

Every failure of a model call raises ModelUnavailable; nothing is swallowed.
"""

import json
import math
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


FLOAT32_MAX = 3.4028234663852886e38


def validate_vector(vector) -> list[float]:
    """Return the embedding as a list of floats, or raise UnusableReply.

    Rejects anything that would corrupt similarity scores or fail on storage:
    not a list, empty, a non-number or bool entry, NaN or infinite entries,
    and entries too large for float32 (which would become inf when stored).
    """
    if not isinstance(vector, list) or not vector:
        raise UnusableReply("embedding is not a non-empty list")
    out: list[float] = []
    for x in vector:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            raise UnusableReply("embedding has a non-numeric entry")
        try:
            # Magnitude first: comparing a huge int to a float cannot overflow,
            # whereas math.isfinite(10**400) does.
            if abs(x) > FLOAT32_MAX or not math.isfinite(x):
                raise UnusableReply("embedding has a non-finite or out-of-range entry")
            out.append(float(x))
        except (OverflowError, ValueError) as exc:
            raise UnusableReply("embedding has an entry that cannot be used as a number") from exc
    return out


def _base_url(host: str) -> str:
    host = host.rstrip("/")
    return host if "://" in host else f"http://{host}"


def _post_json(post, url: str, body: dict, timeout: float | tuple[float, float]) -> dict:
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


# (connect, read) seconds: an unreachable server fails within seconds, while a busy
# one still has the time to answer. A plain number is also accepted, as in `requests`.
GENERATE_TIMEOUT = (5, 120)
EMBED_TIMEOUT = (5, 60)


class GenerateClient:
    def __init__(self, host: str, model: str, *, post=requests.post,
                 timeout: float | tuple[float, float] = GENERATE_TIMEOUT):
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
    def __init__(self, host: str, model: str, *, post=requests.post,
                 timeout: float | tuple[float, float] = EMBED_TIMEOUT):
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
        return validate_vector(embeddings[0])
