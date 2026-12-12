"""The agent loop: system prompt, tool calling, history handling."""

from __future__ import annotations

import json
import logging
import platform
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from .config import BOT_RULES_PATH
from .llm import LLMClient
from .storage import Store
from .tools import TOOL_SPECS, ToolBox

log = logging.getLogger(__name__)

MAX_STEPS = 8
HISTORY_LIMIT = 40
MEMORY_CHARS = 4000
RULES_CHARS = 8000

SYSTEM_PROMPT = """\
You are OpenBot, a personal AI assistant that lives on the user's own computer \
and talks to them through Telegram. You are the no-install equivalent of \
OpenClaw: a self-hosted agent with real tools, persistent memory and a chat \
interface.

Environment
- Current date and time: {now}
- Platform: {platform}
- Workspace (your working folder): {workspace}
- Active model: {model} via {provider}

Rules
{rules}

Long-term memory
{memory}
"""

RULES_FALLBACK = """\
- Reply in the user's language; be concise, use light Markdown, no tables.
- Act instead of describing: use the tools; never invent tool output.
- Keep files inside the workspace; do not touch bot code, Bot.md or secrets.
- Destructive commands need the user's approval; if denied, stop and ask.
- Never claim success without checking the result.
"""


class Reporter(Protocol):
    async def status(self, text: str) -> None: ...

    async def on_text(self, text: str) -> None: ...

    async def finish(self, text: str) -> None: ...


class NullReporter:
    async def status(self, text: str) -> None:
        pass

    async def on_text(self, text: str) -> None:
        pass

    async def finish(self, text: str) -> None:
        pass


class Agent:
    def __init__(
        self,
        *,
        chat_id: int,
        store: Store,
        llm: LLMClient,
        toolbox: ToolBox,
        workspace: Path,
        provider: str | None = None,
        model: str | None = None,
        reporter: Reporter | None = None,
        history_chars: int = 120_000,
        input_chars: int = 200_000,
        tools_enabled: bool = True,
        route_label: str = "",
    ) -> None:
        self.chat_id = chat_id
        self.store = store
        self.llm = llm
        self.toolbox = toolbox
        self.workspace = workspace
        self.provider = provider
        self.model = model
        self.reporter: Reporter = reporter or NullReporter()
        self.history_chars = history_chars
        self.input_chars = input_chars
        self.tools_enabled = tools_enabled
        self.route_label = route_label

    async def respond(self, user_text: str) -> str:
        user_message = {"role": "user", "content": user_text}
        self.store.add_message(self.chat_id, user_message)

        history = _sanitize(
            self.store.get_messages(
                self.chat_id, limit=HISTORY_LIMIT, max_chars=self.history_chars
            )
        )
        if not self.tools_enabled:
            history = _plain_history(history)
        # The message we just stored is the last item; drop it from "history" so
        # it is not duplicated when building the transcript.
        if history and history[-1].get("role") == "user":
            history = history[:-1]

        conversation: list[dict[str, Any]] = [
            {"role": "system", "content": self._system_prompt()},
            *history,
            user_message,
        ]

        result_text = ""
        pending: list[dict[str, Any]] = []

        for step in range(MAX_STEPS):
            suffix = f" · {self.route_label}" if self.route_label else ""
            await self.reporter.status(
                ("🧠 Thinking…" if step == 0 else "🧠 Working…") + suffix
            )
            conversation = _fit_context(conversation, self.input_chars)
            result = await self.llm.stream(
                conversation,
                tools=TOOL_SPECS if self.tools_enabled else None,
                provider=self.provider,
                model=self.model,
                on_text=self.reporter.on_text,
                on_status=self.reporter.status,
            )

            if result.tool_calls:
                assistant = {
                    "role": "assistant",
                    "content": result.content or "",
                    "tool_calls": result.tool_calls,
                }
                conversation.append(assistant)
                pending.append(assistant)

                for call in result.tool_calls:
                    name = (call.get("function") or {}).get("name") or "?"
                    arguments = _parse_arguments(
                        (call.get("function") or {}).get("arguments")
                    )
                    await self.reporter.status(f"🔧 {name}{_preview(arguments)}")
                    output = await self.toolbox.execute(name, arguments)
                    tool_message = {
                        "role": "tool",
                        "tool_call_id": call.get("id") or name,
                        "name": name,
                        "content": output,
                    }
                    conversation.append(tool_message)
                    pending.append(tool_message)
                continue

            result_text = (result.content or "").strip()
            if result_text:
                pending.append({"role": "assistant", "content": result_text})
            break
        else:
            result_text = (
                "I stopped after several tool steps without reaching a final "
                "answer. Ask me to continue, or narrow the task down."
            )
            pending.append({"role": "assistant", "content": result_text})

        if not result_text:
            result_text = _fallback_from_tools(pending)

        self.store.add_messages(self.chat_id, pending)
        await self.reporter.finish(result_text)
        return result_text

    def _system_prompt(self) -> str:
        memory_path = self.workspace / "MEMORY.md"
        memory = ""
        if memory_path.exists():
            try:
                memory = memory_path.read_text(encoding="utf-8")[:MEMORY_CHARS].strip()
            except OSError:
                memory = ""
        return SYSTEM_PROMPT.format(
            now=datetime.now().strftime("%Y-%m-%d %H:%M (%A)"),
            platform=f"{platform.system()} {platform.release()} (Python {platform.python_version()})",
            workspace=str(self.workspace),
            model=self.model or "(provider default)",
            provider=self.provider or self.llm.default_provider(),
            rules=_load_rules(),
            memory=memory or "(nothing remembered yet)",
        ) + self._tool_note()

    def _tool_note(self) -> str:
        if self.tools_enabled:
            return ""
        return (
            "\nTools\n"
            "- This turn uses the cloud model for conversation only. You have no "
            "tools and cannot read, write, delete or run anything on this PC. "
            "Never claim that you did.\n"
        )


def _load_rules() -> str:
    """Read the editable rulebook (Bot.md); fall back to a minimal version."""
    try:
        text = BOT_RULES_PATH.read_text(encoding="utf-8-sig").strip()
    except OSError:
        text = ""
    return (text or RULES_FALLBACK.strip())[:RULES_CHARS]


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _preview(arguments: dict[str, Any], width: int = 70) -> str:
    if not arguments:
        return ""
    try:
        text = json.dumps(arguments, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(arguments)
    text = " ".join(text.split())
    if len(text) > width:
        text = text[: width - 1] + "…"
    return f" {text}"


def _fallback_from_tools(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") == "tool" and message.get("content"):
            content = str(message["content"])
            return f"Done. Last result:\n\n{content[:3000]}"
    return "I could not produce an answer. Try rephrasing the request."


def _fit_context(
    messages: list[dict[str, Any]], max_chars: int
) -> list[dict[str, Any]]:
    """Keep the newest messages within a character budget (local models)."""
    if not messages:
        return messages

    def size(message: dict[str, Any]) -> int:
        return len(json.dumps(message, ensure_ascii=False))

    total = size(messages[0])
    if sum(size(m) for m in messages) <= max_chars:
        return messages

    kept: list[dict[str, Any]] = []
    for message in reversed(messages[1:]):
        cost = size(message)
        if kept and total + cost > max_chars:
            break
        kept.insert(0, message)
        total += cost

    # Never start with a tool result whose assistant call was trimmed away.
    while kept and kept[0].get("role") == "tool":
        kept.pop(0)

    if not kept:
        # A single oversized message: keep it, plus the call it belongs to.
        kept = [messages[-1]]
        if kept[0].get("role") == "tool":
            for earlier in reversed(messages[1:-1]):
                if earlier.get("role") == "assistant" and earlier.get("tool_calls"):
                    kept.insert(0, earlier)
                    break
                if earlier.get("role") == "user":
                    kept.insert(0, earlier)
                    break
    return [messages[0], *kept]


def _plain_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only plain text turns for a chat-only cloud model."""
    cleaned: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "tool":
            continue
        if role == "assistant" and message.get("tool_calls"):
            content = (message.get("content") or "").strip()
            if content:
                cleaned.append({"role": "assistant", "content": content})
            continue
        cleaned.append(message)
    return cleaned


def _sanitize(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop tool messages that reference an unknown tool call."""
    cleaned: list[dict[str, Any]] = []
    open_calls: set[str] = set()
    for message in messages:
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in open_calls:
                log.debug("dropping orphan tool message %s", call_id)
                continue
            open_calls.discard(call_id)
            cleaned.append(message)
        elif role == "assistant" and message.get("tool_calls"):
            open_calls = {
                call.get("id") for call in message["tool_calls"] if call.get("id")
            }
            cleaned.append(message)
        else:
            open_calls = set()
            cleaned.append(message)
    return cleaned
