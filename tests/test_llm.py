"""Tests for the model clients. A fake `post` stands in for requests.post: no network."""

from decimal import Decimal

import pytest
import requests

from jukebox.llm import (
    EmbedClient,
    GenerateClient,
    ModelUnavailable,
    UnusableReply,
    parse_json_reply,
    validate_vector,
)


class FakeResponse:
    def __init__(self, payload=None, status_code=200, bad_json=False):
        self._payload = payload
        self.status_code = status_code
        self._bad_json = bad_json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._payload


class RecordingPost:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def __call__(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        if self.error:
            raise self.error
        return self.response


def test_parse_json_reply_handles_fenced_and_chatty_replies():
    assert parse_json_reply('{"a": 1}') == {"a": 1}
    assert parse_json_reply('```json\n{"a": [1, 2]}\n```') == {"a": [1, 2]}
    assert parse_json_reply('Sure! Here you go: {"a": {"b": "}"}} Hope that helps.') == {
        "a": {"b": "}"}
    }
    assert parse_json_reply('{oops} then {"a": 1}') == {"a": 1}


@pytest.mark.parametrize("text", ["", "no braces here", '{"a": 1', "[1, 2]"])
def test_parse_json_reply_raises_value_error_without_an_object(text):
    with pytest.raises(ValueError):
        parse_json_reply(text)


def test_generate_json_returns_parsed_object():
    post = RecordingPost(FakeResponse({"response": '```json\n{"imagery": ["sea"]}\n```'}))
    client = GenerateClient("http://model.test:1234/", "m1", post=post, timeout=(2, 7))
    assert client.generate_json("hi") == {"imagery": ["sea"]}
    assert post.calls[0]["url"] == "http://model.test:1234/api/generate"
    assert post.calls[0]["timeout"] == (2, 7)


def test_generate_json_raises_model_unavailable_on_connection_error():
    post = RecordingPost(error=requests.ConnectionError("refused"))
    client = GenerateClient("http://model.test", "m1", post=post)
    with pytest.raises(ModelUnavailable):
        client.generate_json("hi")


def test_generate_json_raises_model_unavailable_on_timeout():
    post = RecordingPost(error=requests.Timeout("slow"))
    with pytest.raises(ModelUnavailable):
        GenerateClient("http://model.test", "m1", post=post).generate_json("hi")


def test_generate_json_raises_model_unavailable_on_http_503():
    post = RecordingPost(FakeResponse(status_code=503))
    with pytest.raises(ModelUnavailable):
        GenerateClient("http://model.test", "m1", post=post).generate_json("hi")


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse({"response": "no json at all"}),
        FakeResponse({"unexpected": 1}),
        FakeResponse(bad_json=True),
    ],
)
def test_generate_json_raises_model_unavailable_on_unusable_reply(response):
    post = RecordingPost(response)
    with pytest.raises(ModelUnavailable):
        GenerateClient("http://model.test", "m1", post=post).generate_json("hi")


def test_generate_json_sends_think_false():
    post = RecordingPost(FakeResponse({"response": "{}"}))
    GenerateClient("http://model.test", "m1", post=post).generate_json("tag this")
    assert post.calls[0]["json"] == {
        "model": "m1",
        "prompt": "tag this",
        "stream": False,
        "think": False,
    }


def test_embed_sends_text_unchanged_and_returns_first_vector():
    post = RecordingPost(FakeResponse({"embeddings": [[0.5, 0.25], [9.0, 9.0]]}))
    client = EmbedClient("model.test:1234", "embedder", post=post, timeout=(1, 3))
    assert client.embed("a quiet harbour") == [0.5, 0.25]
    call = post.calls[0]
    assert call["url"] == "http://model.test:1234/api/embed"
    assert call["json"] == {"model": "embedder", "input": ["a quiet harbour"]}
    assert call["timeout"] == (1, 3)


@pytest.mark.parametrize(
    "response, error",
    [
        (FakeResponse(status_code=500), None),
        (FakeResponse({"embeddings": []}), None),
        (FakeResponse({"nope": 1}), None),
        (FakeResponse(bad_json=True), None),
        (None, requests.ConnectionError("refused")),
        (None, requests.Timeout("slow")),
    ],
)
def test_embed_raises_model_unavailable_on_every_failure(response, error):
    post = RecordingPost(response, error)
    with pytest.raises(ModelUnavailable):
        EmbedClient("http://model.test", "embedder", post=post).embed("x")


def test_unusable_reply_is_a_model_unavailable():
    assert issubclass(UnusableReply, ModelUnavailable)


@pytest.mark.parametrize(
    "payload",
    [{"response": "no json at all"}, {"response": 42}, {"unexpected": 1}],
)
def test_generate_json_raises_unusable_reply_for_a_bad_reply(payload):
    post = RecordingPost(FakeResponse(payload))
    with pytest.raises(UnusableReply) as excinfo:
        GenerateClient("http://model.test", "m1", post=post).generate_json("hi")
    assert "model.test" not in str(excinfo.value)


@pytest.mark.parametrize(
    "response, error",
    [
        (None, requests.ConnectionError("refused")),
        (None, requests.Timeout("slow")),
        (FakeResponse(status_code=503), None),
        (FakeResponse(status_code=404), None),
    ],
)
def test_real_outages_raise_plain_model_unavailable(response, error):
    post = RecordingPost(response, error)
    with pytest.raises(ModelUnavailable) as excinfo:
        GenerateClient("http://model.test", "m1", post=post).generate_json("hi")
    assert not isinstance(excinfo.value, UnusableReply)
    assert "model.test" not in str(excinfo.value)


# ---- validate_vector ---------------------------------------------------------

BAD_VECTORS = [
    pytest.param([0.5, float("nan")], id="nan"),
    pytest.param([0.5, float("inf")], id="inf"),
    pytest.param([0.5, float("-inf")], id="-inf"),
    pytest.param([0.5, "0.25"], id="string"),
    pytest.param([0.5, None], id="none"),
    pytest.param([0.5, True], id="bool"),
    pytest.param([0.5, [0.25]], id="nested-list"),
    pytest.param([], id="empty"),
    pytest.param("not a list", id="non-list"),
    pytest.param(None, id="none-vector"),
    pytest.param([0.5, 1e39], id="over-range"),
    pytest.param([0.5, -1e39], id="over-range-negative"),
    pytest.param([0.5, 10**400], id="huge-int"),
    pytest.param([0.5, -10**400], id="huge-negative-int"),
    pytest.param([0.5, 2**200], id="int-over-float32-range"),
]


@pytest.mark.parametrize("vector", BAD_VECTORS)
def test_validate_vector_rejects_bad_vectors_without_a_url(vector):
    with pytest.raises(UnusableReply) as info:
        validate_vector(vector)
    assert "http" not in str(info.value)


@pytest.mark.parametrize(
    "entry",
    [10**400, -10**400, 2**200, float("nan"), float("inf"), float("-inf"), 1e999,
     "x", None, True, [1.0], Decimal("1.5"), Decimal("NaN"), 1 + 2j, b"1"],
    ids=["huge-int", "huge-negative-int", "int-over-range", "nan", "inf", "-inf", "1e999",
         "str", "none", "bool", "nested-list", "decimal", "decimal-nan", "complex", "bytes"],
)
def test_validate_vector_raises_only_unusable_reply_for_odd_entries(entry):
    with pytest.raises(UnusableReply) as info:
        validate_vector([0.5, entry])
    assert type(info.value) is UnusableReply
    assert "http" not in str(info.value)


def test_validate_vector_accepts_a_small_int():
    assert validate_vector([7, -3]) == [7.0, -3.0]


def test_validate_vector_returns_floats_for_a_valid_list():
    out = validate_vector([1, 0.5, -2, 3.4028234663852886e38])
    assert out == [1.0, 0.5, -2.0, 3.4028234663852886e38]
    assert all(type(x) is float for x in out)


@pytest.mark.parametrize("vector", [[0.5, float("nan")], []])
def test_embed_raises_unusable_reply_for_a_bad_vector(vector):
    post = RecordingPost(FakeResponse({"embeddings": [vector]}))
    with pytest.raises(UnusableReply):
        EmbedClient("http://model.test", "embedder", post=post).embed("x")


def test_embed_returns_floats():
    post = RecordingPost(FakeResponse({"embeddings": [[1, 2]]}))
    out = EmbedClient("http://model.test", "embedder", post=post).embed("x")
    assert out == [1.0, 2.0] and all(type(x) is float for x in out)


def test_default_timeouts_are_short_to_connect_and_long_to_read():
    gen_post = RecordingPost(FakeResponse({"response": "{}"}))
    GenerateClient("model.test", "m", post=gen_post).generate_json("hi")
    assert gen_post.calls[0]["timeout"] == (5, 120)
    emb_post = RecordingPost(FakeResponse({"embeddings": [[0.5]]}))
    EmbedClient("model.test", "m", post=emb_post).embed("hi")
    assert emb_post.calls[0]["timeout"] == (5, 60)


def test_a_plain_number_is_still_accepted_as_a_timeout():
    post = RecordingPost(FakeResponse({"response": "{}"}))
    GenerateClient("model.test", "m", post=post, timeout=9.5).generate_json("hi")
    assert post.calls[0]["timeout"] == 9.5
