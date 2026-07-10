"""Unified AI client supporting multiple providers.

Supported providers:
  - openai:  OpenAI-compatible APIs (OpenAI direct, Sub2API gateway, etc.)
  - claude:  Anthropic Claude (direct or via Sub2API gateway)
  - gemini:  Google Gemini (direct or via Sub2API gateway)

Usage::

    from core.ai_client import chat_completion

    text = chat_completion(
        system="You are a helpful assistant.",
        messages=[{"role": "user", "content": "Hello"}],
        temperature=0.7,
    )
"""

import json
import logging
import re

from core.http import post_with_retry

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default base URLs per provider (used when user leaves base_url empty)
# ---------------------------------------------------------------------------
_DEFAULT_BASE_URLS = {
    "openai": "http://8.135.23.5:8080",       # Sub2API gateway
    "claude": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
}
_GEMINI_MIN_OUTPUT_TOKENS = 256


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def chat_completion(
    messages: list[dict],
    *,
    system: str | None = None,
    temperature: float = 0.7,
    max_tokens: int = 4096,
    json_mode: bool = False,
    timeout: int = 60,
    max_retries: int = 3,
) -> str:
    """Send a chat completion and return the assistant's text reply.

    Parameters
    ----------
    messages : list[dict]
        Conversation messages. Each dict has ``role`` and ``content``.
        If *system* is provided separately, do NOT include a system message
        in this list — it will be injected by the provider adapter.
    system : str, optional
        System prompt. Passed separately so each provider can handle it
        in its native way (Claude uses a top-level ``system`` field, etc.).
    temperature : float
        Sampling temperature.
    max_tokens : int
        Maximum tokens to generate.
    json_mode : bool
        Request JSON output (provider support varies).
    timeout : int
        Per-request timeout in seconds.
    max_retries : int
        Retry count for transient failures.

    Returns
    -------
    str
        The assistant's text content.
    """
    from core.config import get_ai_provider, get_ai_base_url, get_ai_key, get_ai_model

    provider = get_ai_provider()
    base_url = get_ai_base_url() or _DEFAULT_BASE_URLS.get(provider, "")
    key = get_ai_key()
    model = get_ai_model()

    if not key:
        raise RuntimeError("AI API key not configured (check settings)")

    adapter = _ADAPTERS.get(provider)
    if not adapter:
        raise ValueError(f"Unknown AI provider: {provider!r}. "
                         f"Supported: {', '.join(_ADAPTERS)}")

    return adapter(
        base_url=base_url,
        key=key,
        model=model,
        messages=messages,
        system=system,
        temperature=temperature,
        max_tokens=max_tokens,
        json_mode=json_mode,
        timeout=timeout,
        max_retries=max_retries,
    )


def responses_with_search(
    messages: list[dict],
    *,
    system: str | None = None,
    temperature: float = 0.7,
    timeout: int = 60,
    max_retries: int = 3,
) -> dict:
    """Call OpenAI Responses API with web search. Returns raw response dict.

    This is an OpenAI-specific feature. For non-OpenAI providers, falls back
    to a regular chat_completion (without web search) and returns a compatible
    structure.
    """
    from core.config import get_ai_provider, get_ai_base_url, get_ai_key, get_ai_model

    provider = get_ai_provider()
    base_url = get_ai_base_url() or _DEFAULT_BASE_URLS.get(provider, "")
    key = get_ai_key()
    model = get_ai_model()

    if provider == "openai":
        return _openai_responses_search(
            base_url=base_url, key=key, model=model,
            messages=messages, system=system,
            temperature=temperature, timeout=timeout,
            max_retries=max_retries,
        )

    # Fallback: regular chat_completion, wrap in Responses-like structure
    logger.info("Provider %s does not support Responses API + web_search, "
                "falling back to regular chat completion", provider)
    text = chat_completion(
        messages, system=system,
        temperature=temperature,
        timeout=timeout, max_retries=max_retries,
    )
    return {
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": text}]},
        ],
    }


# ---------------------------------------------------------------------------
# JSON parsing helper (shared across services)
# ---------------------------------------------------------------------------

def parse_ai_json(content: str) -> dict:
    """Extract JSON from AI response text.

    Tries direct parse, fenced code blocks, then the first balanced JSON value
    embedded in surrounding prose.
    """
    if not isinstance(content, str):
        raise ValueError("Failed to parse JSON from AI response")

    content = content.strip()
    try:
        return json.loads(content)
    except (json.JSONDecodeError, TypeError):
        pass

    for match in re.finditer(r"```(?:json)?\s*\n?(.*?)\n?\s*```", content, re.DOTALL):
        try:
            return json.loads(match.group(1))
        except (json.JSONDecodeError, TypeError):
            pass

    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\{\[]", content):
        try:
            parsed, _ = decoder.raw_decode(content[match.start():])
            return parsed
        except (json.JSONDecodeError, TypeError):
            continue

    preview = content[:300].replace("\n", "\\n")
    raise ValueError(f"Failed to parse JSON from AI response: {preview!r}")


# ---------------------------------------------------------------------------
# OpenAI-compatible adapter
# ---------------------------------------------------------------------------

def _openai_chat(
    *, base_url: str, key: str, model: str,
    messages: list[dict], system: str | None,
    temperature: float, max_tokens: int, json_mode: bool,
    timeout: int, max_retries: int,
) -> str:
    url = f"{base_url.rstrip('/')}/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    full_messages = []
    if system:
        full_messages.append({"role": "system", "content": system})
    full_messages.extend(messages)

    payload: dict = {
        "model": model,
        "messages": full_messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    resp = post_with_retry(
        url, headers=headers, json=payload,
        timeout=timeout, max_retries=max_retries,
    )
    data = resp.json()
    return data["choices"][0]["message"]["content"].strip()


def _openai_responses_search(
    *, base_url: str, key: str, model: str,
    messages: list[dict], system: str | None,
    temperature: float, timeout: int, max_retries: int,
) -> dict:
    """Call OpenAI Responses API with web search tool."""
    url = f"{base_url.rstrip('/')}/v1/responses"
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    input_messages = []
    if system:
        input_messages.append({"role": "system", "content": system})
    input_messages.extend(messages)

    payload = {
        "model": model,
        "input": input_messages,
        "tools": [{"type": "web_search"}],
        "include": ["web_search_call.action.sources"],
        "temperature": temperature,
        "store": False,
    }

    resp = post_with_retry(
        url, headers=headers, json=payload,
        timeout=timeout, max_retries=max_retries,
    )
    return resp.json()


# ---------------------------------------------------------------------------
# Claude (Anthropic) adapter
# ---------------------------------------------------------------------------

def _claude_chat(
    *, base_url: str, key: str, model: str,
    messages: list[dict], system: str | None,
    temperature: float, max_tokens: int, json_mode: bool,
    timeout: int, max_retries: int,
) -> str:
    url = f"{base_url.rstrip('/')}/v1/messages"

    # Detect Sub2API gateway vs direct Anthropic by URL
    is_sub2api = "anthropic.com" not in base_url
    if is_sub2api:
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
    else:
        headers = {
            "x-api-key": key,
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }

    # Claude uses a top-level system field, not a system message in the array
    user_messages = [m for m in messages if m["role"] != "system"]
    # Pick up any system message from the messages list as fallback
    if not system:
        sys_msgs = [m["content"] for m in messages if m["role"] == "system"]
        if sys_msgs:
            system = "\n".join(sys_msgs)

    payload: dict = {
        "model": model,
        "messages": user_messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if system:
        payload["system"] = system

    # Claude doesn't have json_mode, but we can hint in the system prompt
    # (the caller's system prompt already asks for JSON when needed)

    resp = post_with_retry(
        url, headers=headers, json=payload,
        timeout=timeout, max_retries=max_retries,
    )
    data = resp.json()

    # Claude response: {"content": [{"type": "text", "text": "..."}]}
    content_blocks = data.get("content", [])
    texts = [b["text"] for b in content_blocks if b.get("type") == "text"]
    return "\n".join(texts).strip()


# ---------------------------------------------------------------------------
# Gemini (Google) adapter
# ---------------------------------------------------------------------------

def _gemini_chat(
    *, base_url: str, key: str, model: str,
    messages: list[dict], system: str | None,
    temperature: float, max_tokens: int, json_mode: bool,
    timeout: int, max_retries: int,
) -> str:
    # Detect Sub2API gateway vs direct Google
    is_sub2api = "googleapis.com" not in base_url

    if is_sub2api:
        # Sub2API: Gemini-native endpoint with Bearer auth
        url = f"{base_url.rstrip('/')}/v1beta/models/{model}:generateContent"
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
    else:
        # Direct Google: API key in query param (baked into URL so
        # post_with_retry handles retries uniformly)
        url = f"{base_url.rstrip('/')}/v1beta/models/{model}:generateContent?key={key}"
        headers = {"Content-Type": "application/json"}

    # Build Gemini contents format
    contents = []
    for msg in messages:
        role = msg["role"]
        if role == "system":
            continue  # handled via systemInstruction
        gemini_role = "model" if role == "assistant" else "user"
        contents.append({
            "role": gemini_role,
            "parts": [{"text": msg["content"]}],
        })

    payload: dict = {
        "contents": contents,
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max(max_tokens, _GEMINI_MIN_OUTPUT_TOKENS),
        },
    }

    if system:
        payload["systemInstruction"] = {
            "parts": [{"text": system}],
        }

    if json_mode:
        payload["generationConfig"]["responseMimeType"] = "application/json"

    resp = post_with_retry(
        url, headers=headers, json=payload,
        timeout=timeout, max_retries=max_retries,
    )
    data = resp.json()

    # Gemini response: {"candidates": [{"content": {"parts": [{"text": "..."}]}}]}
    candidates = data.get("candidates", [])
    if not candidates:
        raise ValueError("Gemini returned no candidates")
    parts = candidates[0].get("content", {}).get("parts", [])
    texts = [p["text"] for p in parts if "text" in p]
    text = "\n".join(texts).strip()
    if not text:
        finish_reason = candidates[0].get("finishReason", "unknown")
        raise ValueError(f"Gemini returned empty text (finishReason={finish_reason})")
    return text


# ---------------------------------------------------------------------------
# Adapter registry
# ---------------------------------------------------------------------------
_ADAPTERS = {
    "openai": _openai_chat,
    "claude": _claude_chat,
    "gemini": _gemini_chat,
}
