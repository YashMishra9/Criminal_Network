"""Unit tests for Task A5: LLMClient Interface & Degradation Handling.

Tests (per A5 §13):
- Success: provider returns text → LLMResultOk.
- Timeout on first attempt only → single retry → LLMResultOk.
- Timeout on both attempts → LLMResultUnavailable(reason='timeout').
- Rate-limited → LLMResultUnavailable(reason='rate_limited').
- Generic provider error → LLMResultUnavailable(reason='provider_error').
- No exception propagates out of generate() under any simulated failure.
- LLMResultOk and LLMResultUnavailable match DOC3 §14 shapes exactly.
"""

import pytest
from unittest.mock import MagicMock

from app.llm.client import (
    LLMClient,
    LLMResultOk,
    LLMResultUnavailable,
    _MockProvider,
    _RateLimitError,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_client(provider_mock) -> LLMClient:
    """Construct an LLMClient with a controlled provider."""
    return LLMClient(provider=provider_mock)


# ---------------------------------------------------------------------------
# Success path
# ---------------------------------------------------------------------------

def test_generate_returns_ok_on_success():
    """Successful provider call → LLMResultOk with the returned text."""
    provider = MagicMock()
    provider.call.return_value = "SELECT n FROM graph"

    result = make_client(provider).generate(
        prompt="Translate to Cypher",
        context={"schema": "Person"},
    )

    assert isinstance(result, LLMResultOk)
    assert result.status == "ok"
    assert result.text == "SELECT n FROM graph"
    provider.call.assert_called_once()


def test_generate_passes_context_explicitly():
    """generate() must pass the supplied context to the provider (DOC3 §14)."""
    provider = MagicMock()
    provider.call.return_value = "text"
    ctx = {"key": "value", "schema": "..."}

    make_client(provider).generate(prompt="Q", context=ctx)

    _, kwargs_or_args = provider.call.call_args[0], provider.call.call_args
    # context is the second positional arg
    assert provider.call.call_args[0][1] == ctx


# ---------------------------------------------------------------------------
# Timeout — single retry
# ---------------------------------------------------------------------------

def test_generate_retries_once_on_timeout_then_succeeds():
    """Timeout on first attempt → single retry → returns ok if retry succeeds."""
    provider = MagicMock()
    provider.call.side_effect = [TimeoutError("first attempt"), "recovered text"]

    result = make_client(provider).generate(prompt="Q", context={})

    assert isinstance(result, LLMResultOk)
    assert result.text == "recovered text"
    assert provider.call.call_count == 2  # initial + 1 retry


def test_generate_returns_unavailable_after_two_timeouts():
    """Timeout on first AND retry attempt → unavailable/timeout."""
    provider = MagicMock()
    provider.call.side_effect = [TimeoutError("t1"), TimeoutError("t2")]

    result = make_client(provider).generate(prompt="Q", context={})

    assert isinstance(result, LLMResultUnavailable)
    assert result.status == "unavailable"
    assert result.reason == "timeout"
    assert provider.call.call_count == 2  # exactly one retry, no more


# ---------------------------------------------------------------------------
# Rate limited
# ---------------------------------------------------------------------------

def test_generate_returns_rate_limited():
    """Rate-limit response → unavailable/rate_limited (no retry)."""
    provider = MagicMock()
    provider.call.side_effect = _RateLimitError("429 Too Many Requests")

    result = make_client(provider).generate(prompt="Q", context={})

    assert isinstance(result, LLMResultUnavailable)
    assert result.reason == "rate_limited"
    provider.call.assert_called_once()  # no retry on rate limits


# ---------------------------------------------------------------------------
# Provider error
# ---------------------------------------------------------------------------

def test_generate_returns_provider_error_on_unexpected_exception():
    """Any non-timeout, non-rate-limit exception → unavailable/provider_error."""
    provider = MagicMock()
    provider.call.side_effect = ConnectionError("network failure")

    result = make_client(provider).generate(prompt="Q", context={})

    assert isinstance(result, LLMResultUnavailable)
    assert result.reason == "provider_error"


def test_generate_never_raises_on_any_failure():
    """generate() must never propagate an exception to the caller (DOC3 §14)."""
    provider = MagicMock()
    provider.call.side_effect = RuntimeError("catastrophic failure")

    # Must not raise — must return an LLMResult
    try:
        result = make_client(provider).generate(prompt="Q", context={})
    except Exception as exc:
        pytest.fail(f"generate() raised an exception when it must not: {exc}")

    assert isinstance(result, LLMResultUnavailable)


# ---------------------------------------------------------------------------
# Timeout option
# ---------------------------------------------------------------------------

def test_generate_passes_custom_timeout_to_provider():
    """options.timeout_ms is forwarded to the provider call."""
    provider = MagicMock()
    provider.call.return_value = "ok text"

    make_client(provider).generate(
        prompt="Q",
        context={},
        options={"timeout_ms": 5000},
    )

    # Third positional arg is timeout_ms
    assert provider.call.call_args[0][2] == 5000


def test_generate_uses_default_timeout_when_options_omitted():
    """When options is None, the default timeout is passed to the provider."""
    from app.llm.client import _DEFAULT_TIMEOUT_MS

    provider = MagicMock()
    provider.call.return_value = "ok"

    make_client(provider).generate(prompt="Q", context={})

    assert provider.call.call_args[0][2] == _DEFAULT_TIMEOUT_MS


# ---------------------------------------------------------------------------
# Mock provider (offline default)
# ---------------------------------------------------------------------------

def test_mock_provider_returns_ok():
    """_MockProvider always returns a non-empty string (offline/test default)."""
    mp = _MockProvider()
    text = mp.call("some prompt", {"ctx": 1}, 5000)
    assert isinstance(text, str)
    assert len(text) > 0


def test_mock_provider_generates_dataset_scoped_cypher_for_ask_context():
    """When given F1 ask context, _MockProvider emits read-only dataset-scoped Cypher."""
    mp = _MockProvider()
    cypher = mp.call(
        "Investigator's question:\n  Who is Rahul Sharma?",
        {"schema": "DOC3", "dataset": "synthetic_demo", "as_of": None},
        5000,
    )
    assert "MATCH" in cypher
    assert "RETURN" in cypher
    assert "$dataset" in cypher
    assert "rahul" in cypher.lower()


def test_mock_provider_narrates_only_from_query_result_context():
    """When given F3 narration context, _MockProvider grounds output in query_result."""
    mp = _MockProvider()
    text = mp.call(
        "Investigator's question: Who is Rahul Sharma?",
        {
            "query_result": {
                "entities": ["  - [Person] Rahul Sharma (id=ent-1)"],
                "relationships": ["  - ent-1 --[CALLED]--> ent-2"],
                "paths": [],
            }
        },
        5000,
    )
    assert "Rahul Sharma" in text
    assert "CALLED" in text


def test_llm_client_uses_mock_provider_by_default_in_dev(monkeypatch):
    """With LLM_PROVIDER='mock' in Config, LLMClient resolves to _MockProvider."""
    import os
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    # Clear cached config so monkeypatched env is picked up
    from app.config import get_config
    get_config.cache_clear()

    client = LLMClient()  # no explicit provider → uses config
    result = client.generate(prompt="test", context={})

    assert isinstance(result, LLMResultOk)
    assert result.status == "ok"

    # Restore
    get_config.cache_clear()


# ---------------------------------------------------------------------------
# DOC3 §14 result shapes
# ---------------------------------------------------------------------------

def test_llm_result_ok_shape():
    r = LLMResultOk(text="some answer")
    assert r.status == "ok"
    assert r.text == "some answer"


def test_llm_result_unavailable_shapes():
    for reason in ("timeout", "provider_error", "rate_limited"):
        r = LLMResultUnavailable(reason=reason)
        assert r.status == "unavailable"
        assert r.reason == reason


def test_load_provider_anthropic_requires_api_key(monkeypatch):
    """LLM_PROVIDER='anthropic' fails loudly without LLM_API_KEY."""
    from app.config import get_config
    from app.llm.client import _load_provider

    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    get_config.cache_clear()
    try:
        with pytest.raises(ValueError, match="LLM_API_KEY"):
            _load_provider()
    finally:
        get_config.cache_clear()


def test_anthropic_provider_success_timeout_retry_and_rate_limit(monkeypatch):
    """_AnthropicProvider resolves from config, forwards timeout, and maps errors."""
    import sys
    from types import SimpleNamespace
    from app.config import get_config

    class FakeTimeoutError(Exception):
        pass

    class FakeRateLimitError(Exception):
        pass

    calls = []

    class FakeAnthropicClient:
        def __init__(self, api_key, timeout):
            self.api_key = api_key
            self.timeout = timeout
            self.messages = self

        def create(self, **kwargs):
            calls.append((self.api_key, self.timeout, kwargs))
            mode = len(calls)
            if mode == 1:
                raise FakeTimeoutError("timed out once")
            if mode == 2:
                return SimpleNamespace(content=[SimpleNamespace(text="Claude grounded reply")])
            raise FakeRateLimitError("429")

    fake_mod = SimpleNamespace(
        Anthropic=FakeAnthropicClient,
        APITimeoutError=FakeTimeoutError,
        RateLimitError=FakeRateLimitError,
    )
    monkeypatch.setitem(sys.modules, "anthropic", fake_mod)
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("LLM_API_KEY", "sk-ant-test")
    get_config.cache_clear()
    try:
        client = LLMClient()
        res_ok = client.generate("Question", {"query_result": {}}, options={"timeout_ms": 4000})
        assert isinstance(res_ok, LLMResultOk)
        assert res_ok.text == "Claude grounded reply"
        assert calls[0][1] == 4.0
        assert len(calls) == 2

        res_rl = client.generate("Question", {"query_result": {}})
        assert isinstance(res_rl, LLMResultUnavailable)
        assert res_rl.reason == "rate_limited"
    finally:
        get_config.cache_clear()


def test_gemini_provider_timeout_forwarding_and_rate_limit(monkeypatch):
    """_GeminiProvider forwards timeout via request_options and maps rate limits."""
    import sys
    from types import SimpleNamespace
    from app.config import get_config

    class ResourceExhausted(Exception):
        pass

    captured = []

    class FakeGenerativeModel:
        def __init__(self, model_name):
            self.model_name = model_name

        def generate_content(self, prompt, request_options=None):
            captured.append((self.model_name, prompt, request_options))
            if len(captured) == 1:
                return SimpleNamespace(text="Gemini reply")
            raise ResourceExhausted("quota exceeded")

    fake_genai = SimpleNamespace(
        configure=lambda api_key: None,
        GenerativeModel=FakeGenerativeModel,
    )
    fake_google = SimpleNamespace(generativeai=fake_genai)
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.generativeai", fake_genai)
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_API_KEY", "gm-test-key")
    get_config.cache_clear()
    try:
        client = LLMClient()
        res_ok = client.generate("Prompt", {"schema": "DOC3"}, options={"timeout_ms": 6000})
        assert isinstance(res_ok, LLMResultOk)
        assert res_ok.text == "Gemini reply"
        assert captured[0][2] == {"timeout": 6.0}

        res_rl = client.generate("Prompt", {"schema": "DOC3"})
        assert isinstance(res_rl, LLMResultUnavailable)
        assert res_rl.reason == "rate_limited"
    finally:
        get_config.cache_clear()
