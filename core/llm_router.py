"""Lightweight unified LLM client for ChronoAgent.

One small ``httpx`` client, three free-tier providers, zero heavy SDKs:

- Google Gemini   -> ``GEMINI_API_KEY``     (default; free tier)
- OpenRouter      -> ``OPENROUTER_API_KEY`` (free models available)
- Groq            -> ``GROQ_API_KEY``       (free tier)

Pick a provider by prefixing the model in ``agent.yaml``::

    model: gemini-3.5-flash-lite                  # Gemini (default)
    model: openrouter:meta-llama/llama-3.3-70b-instruct:free
    model: groq:llama-3.3-70b-versatile

If the chosen provider has no key configured, the router falls back to
any other provider whose key *is* configured, so a fork with a single
key still runs. HTTP 429 responses raise :class:`RateLimitError` with a
clear message: the engine records the failed step in the ledger and the
run can be resumed later with ``--resume <run_id>`` instead of starting
over (and re-spending quota) from step one.
"""

from __future__ import annotations

import os
from typing import Optional

import httpx

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
GROQ_BASE = "https://api.groq.com/openai/v1"

DEFAULT_MODEL = "gemini-3.5-flash-lite"
# If Google retires a model (HTTP 404) or a model is overloaded
# (HTTP 500/502/503/504, "high demand"), walk this chain instead of failing.
GEMINI_FALLBACK_MODELS = ("gemini-3.5-flash", "gemini-3.1-flash-lite")
GEMINI_FALLBACK_STATUSES = (404, 500, 502, 503, 504)
TIMEOUT_SECONDS = 120.0


class LLMError(RuntimeError):
    """Raised when an LLM call fails."""


class RateLimitError(LLMError):
    """Raised on HTTP 429. The run pauses safely and can be resumed."""


class MissingKeyError(LLMError):
    """Raised when no provider API key is configured at all."""


_PROVIDERS = {
    "gemini": ("GEMINI_API_KEY", GEMINI_BASE),
    "openrouter": ("OPENROUTER_API_KEY", OPENROUTER_BASE),
    "groq": ("GROQ_API_KEY", GROQ_BASE),
}


def _split_model(model: str) -> tuple[str, str]:
    """Return (provider, bare_model_name) for a model string."""
    model = (model or DEFAULT_MODEL).strip()
    for provider in _PROVIDERS:
        prefix = f"{provider}:"
        if model.lower().startswith(prefix):
            return provider, model[len(prefix):]
    if model.lower().startswith("gemini"):
        return "gemini", model
    return "gemini", model


def _resolve(model: str) -> tuple[str, str, str]:
    """Return (provider, bare_model, api_key), falling back if needed."""
    provider, bare = _split_model(model)
    env_name, _ = _PROVIDERS[provider]
    key = os.environ.get(env_name, "").strip()
    if key:
        return provider, bare, key
    # Fall back to any configured provider so single-key forks still run.
    for fallback, (fallback_env, _) in _PROVIDERS.items():
        fallback_key = os.environ.get(fallback_env, "").strip()
        if fallback_key:
            if fallback == "gemini":
                return fallback, DEFAULT_MODEL, fallback_key
            return fallback, bare, fallback_key
    raise MissingKeyError(
        "No LLM API key configured. Add GEMINI_API_KEY (free from Google AI Studio) "
        "to your GitHub Actions secrets, or set OPENROUTER_API_KEY / GROQ_API_KEY. "
        "See the Quickstart in README.md."
    )


def _raise_for_status(response: httpx.Response, provider: str) -> None:
    if response.status_code == 429:
        raise RateLimitError(
            f"{provider} rate limit hit (HTTP 429). The run has been paused and "
            "every completed step is saved in the state-ledger branch. "
            "Resume it later with: python -m core.engine --resume <run_id> "
            "(or re-run the GitHub Actions workflow with resume_run_id set)."
        )
    if response.status_code >= 400:
        detail = response.text[:500].strip()
        raise LLMError(f"{provider} request failed (HTTP {response.status_code}): {detail}")


def _call_gemini(model: str, prompt: str, api_key: str,
                 client: httpx.Client) -> str:
    candidates = [model] + [m for m in GEMINI_FALLBACK_MODELS if m != model]
    response = None
    for candidate in candidates:
        response = client.post(
            f"{GEMINI_BASE}/models/{candidate}:generateContent",
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={"contents": [{"parts": [{"text": prompt}]}]},
        )
        if response.status_code not in GEMINI_FALLBACK_STATUSES:
            break
    _raise_for_status(response, "Gemini")
    data = response.json()
    try:
        parts = data["candidates"][0]["content"]["parts"]
        return "".join(part.get("text", "") for part in parts).strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"Unexpected Gemini response shape: {str(data)[:500]}") from exc


def _call_openai_compatible(provider: str, model: str, prompt: str,
                            api_key: str, client: httpx.Client) -> str:
    base = _PROVIDERS[provider][1]
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    if provider == "openrouter":
        headers["HTTP-Referer"] = "https://chronoagent.moinulstudio.xyz"
        headers["X-Title"] = "ChronoAgent"
    response = client.post(
        f"{base}/chat/completions",
        headers=headers,
        json={"model": model,
              "messages": [{"role": "user", "content": prompt}]},
    )
    _raise_for_status(response, provider)
    data = response.json()
    try:
        return str(data["choices"][0]["message"]["content"]).strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"Unexpected {provider} response shape: {str(data)[:500]}") from exc


def complete(prompt: str, model: Optional[str] = None,
             client: Optional[httpx.Client] = None) -> str:
    """Send one prompt to the routed provider and return the text reply."""
    provider, bare_model, api_key = _resolve(model or DEFAULT_MODEL)
    owns_client = client is None
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS)
    try:
        if provider == "gemini":
            return _call_gemini(bare_model, prompt, api_key, http)
        return _call_openai_compatible(provider, bare_model, prompt, api_key, http)
    except httpx.HTTPError as exc:
        raise LLMError(f"Network error calling {provider}: {exc}") from exc
    finally:
        if owns_client:
            http.close()
