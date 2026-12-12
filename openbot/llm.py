"""OpenAI-compatible LLM client with provider fail-over and rate limiting.

Providers (all free of charge):

* ``pollinations`` - keyless, works out of the box, anonymous tier is limited
  to one request every ~45 seconds.
* ``openrouter``  - free ``:free`` models, needs a free API key, ~20 req/min.
* ``groq``        - free tier, needs an API key, very fast.
* ``ollama``      - fully local, no account and no geo-restrictions at all.

Every provider speaks the same ``/chat/completions`` protocol, so the agent
code does not care which one is active.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from .config import Env

log = logging.getLogger(__name__)

TextCallback = Callable[[str], Awaitable[None]]
StatusCallback = Callable[[str], Awaitable[None]]

_RETRY_HINT = re.compile(r"retry after (\d+)", re.IGNORECASE)


class LLMError(RuntimeError):
    """Raised when a provider cannot produce an answer."""


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    label: str
    base_url: str
    default_model: str
    needs_key: bool = False
    supports_vision: bool = False


PROVIDERS: dict[str, ProviderSpec] = {
    "pollinations": ProviderSpec(
        name="pollinations",
        label="Pollinations (keyless, free)",
        base_url="https://text.pollinations.ai/openai",
        default_model="openai-fast",
    ),
    "openrouter": ProviderSpec(
        name="openrouter",
        label="OpenRouter (free models, API key)",
        base_url="https://openrouter.ai/api/v1",
        default_model="nvidia/nemotron-3.5-lightning:free",
        needs_key=True,
        supports_vision=True,
    ),
    "groq": ProviderSpec(
        name="groq",
        label="Groq (free tier, API key)",
        base_url="https://api.groq.com/openai/v1",
        default_model="openai/gpt-oss-120b",
        needs_key=True,
    ),
    "ollama": ProviderSpec(
        name="ollama",
        label="Ollama (local, no internet needed)",
        base_url="http://127.0.0.1:11434/v1",
        default_model="qwen3:8b",
    ),
}


@dataclass
class ChatResult:
    content: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    reasoning: str = ""
    provider: str = ""
    model: str = ""
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Resolved:
    provider: str
    base_url: str
    model: str
    api_key: str | None = field(repr=False)
    interval: float


class LLMClient:
    def __init__(self, env: Env) -> None:
        self.env = env
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=20.0, read=300.0, write=30.0, pool=30.0),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
            headers={"User-Agent": "OpenBot/1.0 (+telegram)"},
        )
        self._next_allowed: dict[str, float] = {}
        self._gate = asyncio.Lock()

    async def close(self) -> None:
        await self._client.aclose()

    async def probe(self) -> list[str]:
        """Return the model ids exposed by a local Ollama server."""
        url = f"{self.env.ollama_url.rstrip('/')}/models"
        response = await self._client.get(url, timeout=5.0)
        response.raise_for_status()
        payload = response.json()
        return [
            item.get("id", "")
            for item in (payload.get("data") or [])
            if isinstance(item, dict)
        ]

    async def warmup(
        self, provider: str | None = None, model: str | None = None
    ) -> None:
        """Load the local model into memory so the first reply is fast."""
        target = self.resolve(provider, model)
        if target.provider != "ollama":
            return
        payload: dict[str, Any] = {
            "model": target.model,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 1,
            "stream": False,
            **self._ollama_extras(),
        }
        response = await self._client.post(
            f"{target.base_url.rstrip('/')}/chat/completions",
            json=payload,
            timeout=180.0,
        )
        response.raise_for_status()

    def _ollama_extras(self) -> dict[str, Any]:
        """Ollama-only speed options: skip thinking, keep the model hot."""
        extras: dict[str, Any] = {}
        if self.env.ollama_reasoning:
            extras["reasoning_effort"] = self.env.ollama_reasoning
        if self.env.ollama_keep_alive:
            extras["keep_alive"] = self.env.ollama_keep_alive
        return extras

    def _openrouter_reasoning(self) -> dict[str, Any]:
        """Skip the hidden reasoning phase that delays the first visible token."""
        level = self.env.cloud_reasoning
        if level == "none":
            return {"reasoning": {"enabled": False}}
        if level in ("low", "medium", "high"):
            return {"reasoning": {"effort": level}}
        return {}

    # -- provider resolution -------------------------------------------
    def available(self) -> list[str]:
        result = ["pollinations"]
        if self.env.openrouter_key:
            result.append("openrouter")
        if self.env.groq_key:
            result.append("groq")
        result.append("ollama")
        return result

    def default_provider(self) -> str:
        if self.env.provider in PROVIDERS:
            return self.env.provider
        if self.env.openrouter_key:
            return "openrouter"
        if self.env.groq_key:
            return "groq"
        return "pollinations"

    def resolve(
        self, provider: str | None = None, model: str | None = None
    ) -> Resolved:
        name = (provider or self.default_provider()).strip().lower()
        spec = PROVIDERS.get(name)
        if spec is None:
            raise LLMError(
                f"Unknown provider '{name}'. Available: {', '.join(PROVIDERS)}"
            )

        api_key: str | None = None
        if name == "pollinations":
            api_key = self.env.pollinations_token
        elif name == "openrouter":
            api_key = self.env.openrouter_key
        elif name == "groq":
            api_key = self.env.groq_key
        if spec.needs_key and not api_key:
            raise LLMError(
                f"Provider '{name}' needs an API key. "
                f"Set {'OPENROUTER_API_KEY' if name == 'openrouter' else 'GROQ_API_KEY'} "
                "in the environment."
            )

        chosen = model
        if not chosen and provider is None:
            chosen = self.env.model
        chosen = chosen or spec.default_model

        if name == "ollama":
            base_url = self.env.ollama_url
            interval = 0.0
        else:
            base_url = spec.base_url
            interval = (
                self.env.pollinations_interval
                if name == "pollinations" and not api_key
                else 0.0
            )

        return Resolved(
            provider=name,
            base_url=base_url,
            model=chosen,
            api_key=api_key,
            interval=interval,
        )

    # -- chat ------------------------------------------------------------
    async def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        provider: str | None = None,
        model: str | None = None,
        on_text: TextCallback | None = None,
        on_status: StatusCallback | None = None,
        max_tokens: int = 4096,
    ) -> ChatResult:
        target = self.resolve(provider, model)

        emitted = False

        async def track(text: str) -> None:
            nonlocal emitted
            emitted = True
            if on_text:
                await on_text(text)

        try:
            return await self._stream_resolved(
                target,
                messages,
                tools=tools,
                on_text=track if on_text else None,
                on_status=on_status,
                max_tokens=max_tokens,
                attempts=(
                    5
                    if target.provider == "ollama"
                    else (1 if self.env.ollama_fallback_model else 3)
                ),
            )
        except LLMError as exc:
            fallback = self._local_fallback(target, emitted)
            if fallback is None:
                raise
            log.warning(
                "Provider %s failed (%s); falling back to local model %s",
                target.provider,
                exc,
                fallback.model,
            )
            if on_status:
                await on_status("⚠️ Cloud model unavailable — using the local model")
            try:
                return await self._stream_resolved(
                    fallback,
                    messages,
                    tools=tools,
                    on_text=on_text,
                    on_status=None,
                    max_tokens=max_tokens,
                    attempts=2,
                )
            except LLMError as local_exc:
                log.warning("Local fallback failed too: %s", local_exc)
                raise exc from None

    def _local_fallback(self, target: Resolved, emitted: bool) -> Resolved | None:
        """Use the local Ollama model when a cloud provider gives up."""
        if emitted or target.provider == "ollama":
            return None
        model = self.env.ollama_fallback_model
        if not model:
            return None
        return Resolved(
            provider="ollama",
            base_url=self.env.ollama_url,
            model=model,
            api_key=None,
            interval=0.0,
        )

    async def _stream_resolved(
        self,
        target: Resolved,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        on_text: TextCallback | None,
        on_status: StatusCallback | None,
        max_tokens: int,
        attempts: int = 5,
    ) -> ChatResult:
        payload: dict[str, Any] = {
            "model": target.model,
            "messages": messages,
            "stream": True,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if target.provider == "ollama":
            payload.update(self._ollama_extras())

        headers: dict[str, str] = {}
        if target.api_key:
            headers["Authorization"] = f"Bearer {target.api_key}"
        if target.provider == "openrouter":
            headers["HTTP-Referer"] = "https://github.com/openbot"
            headers["X-Title"] = "OpenBot"
            payload["provider"] = {"sort": "latency"}
            payload.update(self._openrouter_reasoning())

        await self._wait_for_slot(target, on_status)

        for attempt in range(1, attempts + 1):
            try:
                return await self._once(
                    target, payload, headers, on_text=on_text, on_status=on_status
                )
            except _RetryableError as exc:
                if attempt >= attempts:
                    raise LLMError(str(exc)) from None
                wait = exc.wait
                if on_status:
                    await on_status(f"⏳ {exc.reason} (retrying in {wait:.0f}s)")
                await asyncio.sleep(wait)
                await self._wait_for_slot(target, on_status)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if target.provider == "ollama" and isinstance(exc, httpx.ConnectError):
                    raise LLMError(
                        f"Cannot reach Ollama at {target.base_url}. "
                        "Start it with 'ollama serve' (or launch the Ollama app) "
                        "and try again."
                    ) from None
                if attempt >= attempts:
                    hint = (
                        f" Is Ollama running at {target.base_url}?"
                        if target.provider == "ollama"
                        else ""
                    )
                    raise LLMError(
                        f"Network error talking to {target.provider}: {exc!r}.{hint}"
                    ) from None
                wait = min(30.0, 2.0 * attempt)
                if on_status:
                    await on_status(f"⚠️ Network hiccup, retrying in {wait:.0f}s")
                await asyncio.sleep(wait)

        raise LLMError("Provider did not return an answer")

    async def _wait_for_slot(
        self, target: Resolved, on_status: StatusCallback | None
    ) -> None:
        if target.interval <= 0:
            return
        async with self._gate:
            wait = self._next_allowed.get(target.provider, 0.0) - time.monotonic()
            if wait > 0:
                if on_status:
                    await on_status(f"⏳ Free-tier cooldown: {wait:.0f}s")
                await asyncio.sleep(wait)
            self._next_allowed[target.provider] = (
                time.monotonic() + target.interval
            )

    async def _once(
        self,
        target: Resolved,
        payload: dict[str, Any],
        headers: dict[str, str],
        *,
        on_text: TextCallback | None,
        on_status: StatusCallback | None,
    ) -> ChatResult:
        url = f"{target.base_url.rstrip('/')}/chat/completions"
        async with self._client.stream(
            "POST", url, json=payload, headers=headers
        ) as response:
            if response.status_code != 200:
                body = (await response.aread()).decode("utf-8", "replace")
                raise self._error_from_response(target, response, body)

            content_type = response.headers.get("content-type", "")
            if "application/json" in content_type and "event-stream" not in content_type:
                raw = await response.aread()
                return self._parse_json_result(target, raw)

            content: list[str] = []
            reasoning: list[str] = []
            calls: list[dict[str, Any]] = []
            usage: dict[str, Any] = {}
            finish_reason: str | None = None

            async for line in response.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue

                if isinstance(chunk, dict) and chunk.get("error"):
                    raise LLMError(_error_message(chunk))

                choices = chunk.get("choices") or []
                if not choices:
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    continue
                choice = choices[0]
                delta = choice.get("delta") or choice.get("message") or {}
                finish_reason = choice.get("finish_reason") or finish_reason

                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    content.append(piece)
                    if on_text:
                        await on_text("".join(content))
                elif isinstance(piece, list):
                    for part in piece:
                        text = part.get("text") if isinstance(part, dict) else None
                        if text:
                            content.append(text)
                            if on_text:
                                await on_text("".join(content))

                thought = delta.get("reasoning") or delta.get("reasoning_content")
                if isinstance(thought, str) and thought:
                    reasoning.append(thought)

                for call in delta.get("tool_calls") or []:
                    _merge_tool_call(calls, call)

                if chunk.get("usage"):
                    usage = chunk["usage"]

            return ChatResult(
                content="".join(content).strip(),
                tool_calls=[c for c in calls if c["function"]["name"]],
                reasoning="".join(reasoning),
                provider=target.provider,
                model=target.model,
                usage=usage,
            )

    def _parse_json_result(
        self, target: Resolved, raw: bytes
    ) -> ChatResult:
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            raise LLMError("Provider returned an unreadable response") from None
        if data.get("error"):
            raise LLMError(_error_message(data))
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("Provider returned no choices")
        message = choices[0].get("message") or {}
        calls: list[dict[str, Any]] = []
        for call in message.get("tool_calls") or []:
            _merge_tool_call(calls, {**call, "index": len(calls)})
        return ChatResult(
            content=(message.get("content") or "").strip(),
            tool_calls=calls,
            provider=target.provider,
            model=target.model,
            usage=data.get("usage") or {},
        )

    def _error_from_response(
        self, target: Resolved, response: httpx.Response, body: str
    ) -> Exception:
        status = response.status_code
        message = ""
        try:
            parsed = json.loads(body)
            message = _error_message(parsed)
        except json.JSONDecodeError:
            message = body.strip()[:300]

        lowered = f"{message} {body}".lower()
        if status in (401, 403):
            return LLMError(
                f"{target.provider} rejected the credentials (HTTP {status}). "
                "Check the API key in your environment."
            )
        if status == 404:
            return LLMError(
                f"{target.provider} says model '{target.model}' does not exist. "
                "Use /model to pick another one."
            )
        if status in (402, 429, 503) or "rate limit" in lowered or "free limit" in lowered:
            wait = 20.0
            match = _RETRY_HINT.search(message) or _RETRY_HINT.search(body)
            if match:
                wait = min(180.0, float(match.group(1)) + 2.0)
            elif response.headers.get("retry-after", "").isdigit():
                wait = min(180.0, float(response.headers["retry-after"]) + 2.0)
            reason = (
                "Free-tier limit reached"
                if status == 402 or "free limit" in lowered
                else f"Provider busy (HTTP {status})"
            )
            self._next_allowed[target.provider] = max(
                self._next_allowed.get(target.provider, 0.0), time.monotonic() + wait
            )
            return _RetryableError(reason, wait)
        return LLMError(
            f"{target.provider} error HTTP {status}: {message[:300] or 'no details'}"
        )


class _RetryableError(RuntimeError):
    def __init__(self, reason: str, wait: float) -> None:
        super().__init__(f"{reason}; retry in {wait:.0f}s")
        self.reason = reason
        self.wait = wait


def _merge_tool_call(calls: list[dict[str, Any]], call: dict[str, Any]) -> None:
    index = call.get("index")
    if index is None:
        index = len(calls)
    while len(calls) <= index:
        calls.append(
            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
        )
    slot = calls[index]
    if call.get("id"):
        slot["id"] = call["id"]
    function = call.get("function") or {}
    if function.get("name"):
        slot["function"]["name"] += function["name"]
    args = function.get("arguments")
    if isinstance(args, str):
        slot["function"]["arguments"] += args
    elif isinstance(args, dict):
        slot["function"]["arguments"] += json.dumps(args, ensure_ascii=False)


def _error_message(payload: Any) -> str:
    if not isinstance(payload, dict):
        return str(payload)[:300]
    error = payload.get("error")
    if isinstance(error, str):
        return error
    if isinstance(error, dict):
        return str(
            error.get("message") or error.get("detail") or error.get("code") or error
        )
    return str(payload.get("message") or payload.get("detail") or "")[:300]
