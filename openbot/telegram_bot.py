"""Telegram interface: handlers, streaming output, approvals."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from aiogram import Bot, F, Router
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .agent import Agent
from .config import INBOX_DIR, WORKSPACE_DIR, Env, Settings
from .formatting import escape_html, prepare_messages, strip_tags, to_html
from .llm import PROVIDERS, LLMClient, LLMError
from .routing import ModelRouter
from .storage import Store
from .tools import ToolBox, ToolContext

log = logging.getLogger(__name__)
router = Router()

APPROVAL_TIMEOUT = 180.0
HELP_TEXT = """\
<b>OpenBot</b> — your personal AI assistant with real tools.

Just send a message. I can run PowerShell commands, read and write files, \
browse the web, and I remember things between conversations.

<b>Commands</b>
/new — start a fresh conversation
/clear — same as /new (wipe the bot's memory of this chat)
/stop — cancel the current task
/model — show or change the AI model
/local — answer the next message with the local model
/cloud — answer the next message with the cloud model
/status — provider, uptime, workspace info
/files — list the workspace
/screenshot — take a screenshot and send it
/memory — show long-term memory
/export — download the conversation as JSON
/id — your Telegram IDs
/help — this message

Examples:
<i>check how much free space is on disk</i>
<i>find the 5 biggest files in this folder</i>
<i>write a Python script that renames the photos by date and run it</i>
<i>what's new in the Python docs?</i>
"""


class BotApp:
    """Shared state for handlers."""

    def __init__(
        self, *, store: Store, settings: Settings, env: Env, llm: LLMClient
    ) -> None:
        self.store = store
        self.settings = settings
        self.env = env
        self.llm = llm
        self.router = ModelRouter(env)
        self.started_at = time.monotonic()
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; OpenBot/1.0)"},
        )
        self.locks: dict[int, asyncio.Lock] = {}
        self.tasks: dict[int, asyncio.Task[Any]] = {}
        self.pending: dict[str, asyncio.Future[bool]] = {}
        # A one-turn override set by /local or /cloud.
        self.forced_routes: dict[int, str] = {}

    async def close(self) -> None:
        await self.http.aclose()


class AccessMiddleware:
    """Only allow explicitly approved Telegram users."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def __call__(self, handler, event, data):  # noqa: ANN001
        user = data.get("event_from_user")
        if user is None or user.is_bot:
            return None
        if self.settings.is_allowed(user.id):
            return await handler(event, data)

        # First run: whoever sends /start becomes the owner.
        if not self.settings.allowed_users and _is_start(event):
            self.settings.add_user(user.id)
            log.info("Registered owner id=%s", user.id)
            await _notify(
                event,
                f"👋 You are now the owner of this bot (Telegram id <code>{user.id}</code>).",
            )
            return await handler(event, data)

        log.warning("Denied user id=%s", user.id)
        await _notify(
            event,
            "🔒 This is a private bot.\n"
            f"Your Telegram id is <code>{user.id}</code> — the owner can add it to "
            "<code>data/settings.json</code>.",
        )
        return None


def register_access(settings: Settings) -> None:
    middleware = AccessMiddleware(settings)
    router.message.outer_middleware(middleware)
    router.callback_query.outer_middleware(middleware)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


class TelegramReporter:
    """Streams model output into one editable Telegram message."""

    def __init__(self, bot: Bot, chat_id: int, message: Message) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message = message
        self.interval = 1.3
        self._last_edit = 0.0
        self._last_text = ""
        self._status_shown = False
        self._closed = False

    async def status(self, text: str) -> None:
        await self._edit(text, force=True, as_html=False)
        self._status_shown = True

    async def on_text(self, text: str) -> None:
        preview = text
        if len(preview) > 3500:
            preview = preview[:3500] + "\n…"
        # Show the first token immediately after a status line, then throttle.
        force = self._status_shown
        self._status_shown = False
        await self._edit(to_html(preview) + " ▌", force=force, as_html=True)

    async def finish(self, text: str) -> None:
        if self._closed:
            return
        self._closed = True
        text = (text or "").strip() or "Done."
        chunks = prepare_messages(text)
        if not chunks:
            chunks = ["Done."]
        await self._replace(chunks[0])
        for chunk in chunks[1:]:
            await self._send(chunk)

    # -- internals -----------------------------------------------------
    async def _edit(self, text: str, *, force: bool, as_html: bool) -> None:
        if self._closed or text == self._last_text:
            return
        now = time.monotonic()
        if not force and now - self._last_edit < self.interval:
            return
        self._last_edit = now
        self._last_text = text
        mode = ParseMode.HTML if as_html else None
        try:
            await self.message.edit_text(text, parse_mode=mode)
        except TelegramBadRequest as exc:
            error = str(exc).lower()
            if "message is not modified" in error:
                return
            if "message to edit not found" in error:
                try:
                    self.message = await self.bot.send_message(
                        self.chat_id, text, parse_mode=mode
                    )
                except TelegramBadRequest:
                    pass
                return
            try:
                await self.message.edit_text(strip_tags(text)[:3900])
            except TelegramBadRequest:
                pass

    async def _replace(self, html_text: str) -> None:
        try:
            await self.message.edit_text(html_text, parse_mode=ParseMode.HTML)
        except TelegramBadRequest as exc:
            error = str(exc).lower()
            if "message is not modified" in error:
                return
            if "message to edit not found" in error:
                await self._send(html_text)
                return
            await self._send(html_text)

    async def _send(self, html_text: str) -> None:
        try:
            await self.bot.send_message(self.chat_id, html_text, parse_mode=ParseMode.HTML)
        except TelegramBadRequest:
            await self.bot.send_message(self.chat_id, strip_tags(html_text)[:3900])


# ---------------------------------------------------------------------------
# Turn execution
# ---------------------------------------------------------------------------


async def run_turn(
    message: Message,
    prompt: str,
    app: BotApp,
    *,
    has_attachment: bool = False,
) -> None:
    chat_id = message.chat.id
    lock = app.locks.setdefault(chat_id, asyncio.Lock())
    if lock.locked():
        await message.answer(
            "⏳ I'm still working on the previous message. Send /stop to cancel it."
        )
        return

    async with lock:
        chat = app.store.get_chat(chat_id)
        force = app.forced_routes.pop(chat_id, None)
        route = app.router.choose(
            prompt,
            pinned_provider=chat["provider"],
            pinned_model=chat["model"],
            has_attachment=has_attachment,
            force=force,
        )
        route_label = route.label if (app.env.mixed_mode or force) else ""
        suffix = f" · {route_label}" if route_label else ""

        await message.bot.send_chat_action(chat_id, ChatAction.TYPING)
        placeholder = await message.answer(f"🧠 Thinking…{suffix}")
        reporter = TelegramReporter(message.bot, chat_id, placeholder)

        # Local models run with a compact context window; keep the transcript
        # short enough to leave room for the system prompt, tools and answer.
        local = route.provider == "ollama"
        history_chars = 16_000 if local else 120_000
        input_chars = 36_000 if local else 200_000
        toolbox = ToolBox(
            ToolContext(
                workspace=WORKSPACE_DIR,
                approver=lambda text: _request_approval(message.bot, chat_id, app, text),
                file_sender=lambda path: _send_file(message.bot, chat_id, path),
                client=app.http,
            )
        )
        agent = Agent(
            chat_id=chat_id,
            store=app.store,
            llm=app.llm,
            toolbox=toolbox,
            workspace=WORKSPACE_DIR,
            provider=route.provider,
            model=route.model,
            reporter=reporter,
            history_chars=history_chars,
            input_chars=input_chars,
            tools_enabled=route.use_tools,
            route_label=route_label,
        )

        task = asyncio.create_task(agent.respond(prompt))
        app.tasks[chat_id] = task
        try:
            await task
        except asyncio.CancelledError:
            await reporter.finish("⏹ Stopped.")
        except LLMError as exc:
            log.warning("LLM error: %s", exc)
            await reporter.finish(f"⚠️ {exc}")
        except Exception as exc:  # noqa: BLE001 - never kill the handler silently
            log.exception("Unexpected error while answering")
            await reporter.finish(f"⚠️ Unexpected error: {type(exc).__name__}: {exc}")
        finally:
            app.tasks.pop(chat_id, None)


async def _request_approval(
    bot: Bot, chat_id: int, app: BotApp, description: str
) -> bool:
    key = uuid.uuid4().hex[:10]
    future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    app.pending[key] = future

    preview = description.strip()
    if len(preview) > 2500:
        preview = preview[:2500] + "…"
    text = (
        "⚠️ <b>Approval needed</b>\n\n"
        f"<pre>{escape_html(preview)}</pre>\n"
        "Allow this action?"
    )
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Allow", callback_data=f"appr:{key}:yes"),
                InlineKeyboardButton(text="❌ Deny", callback_data=f"appr:{key}:no"),
            ]
        ]
    )
    notice = await bot.send_message(chat_id, text, reply_markup=keyboard)
    try:
        return await asyncio.wait_for(future, timeout=APPROVAL_TIMEOUT)
    except asyncio.TimeoutError:
        await bot.send_message(chat_id, "⌛ Approval timed out — action cancelled.")
        return False
    finally:
        app.pending.pop(key, None)
        try:
            await notice.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass


async def _send_file(bot: Bot, chat_id: int, path: Path) -> str:
    await bot.send_document(chat_id, FSInputFile(path))
    return f"Sent '{path.name}' to the user."


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "👋 Hi! I'm <b>OpenBot</b> — a self-hosted AI assistant with hands.\n\n"
        "I can run commands on this computer, read and write files, search the "
        "web, and remember what matters between conversations.\n\n"
        "Send me a task in plain language, or /help to see the commands."
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


@router.message(Command("new", "reset", "clear"))
async def cmd_new(message: Message, app: BotApp) -> None:
    task = app.tasks.get(message.chat.id)
    if task and not task.done():
        task.cancel()
    removed = app.store.clear_messages(message.chat.id)
    await message.answer(
        f"🧹 Chat cleared ({removed} messages). "
        "Long-term memory in MEMORY.md is kept."
    )


@router.message(Command("stop"))
async def cmd_stop(message: Message, app: BotApp) -> None:
    task = app.tasks.get(message.chat.id)
    if task and not task.done():
        task.cancel()
        await message.answer("⏹ Stopping…")
    else:
        await message.answer("Nothing is running.")


@router.message(Command("local"))
async def cmd_local(message: Message, app: BotApp) -> None:
    model = app.env.local_model or app.env.ollama_fallback_model
    app.forced_routes[message.chat.id] = "local"
    await message.answer(
        "🏠 The next message goes to the local model "
        f"<code>{escape_html(model)}</code> with all tools enabled."
    )


@router.message(Command("cloud"))
async def cmd_cloud(message: Message, app: BotApp) -> None:
    provider = app.env.provider
    model = app.env.model
    if provider in (None, "ollama"):
        provider = "openrouter" if app.env.openrouter_key else "pollinations"
        model = None
    try:
        target = app.llm.resolve(provider, model)
        label = f"<code>{target.provider}/{target.model}</code>"
    except LLMError as exc:
        label = f"⚠️ {escape_html(str(exc))}"
    app.forced_routes[message.chat.id] = "cloud"
    await message.answer(
        f"☁️ The next message goes to {label} for conversation only (no tools)."
    )


@router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    user = message.from_user
    await message.answer(
        f"User id: <code>{user.id if user else '?'}</code>\n"
        f"Chat id: <code>{message.chat.id}</code>"
    )


@router.message(Command("status"))
async def cmd_status(message: Message, app: BotApp) -> None:
    chat = app.store.get_chat(message.chat.id)
    provider = chat["provider"] or app.llm.default_provider()
    try:
        target = app.llm.resolve(provider, chat["model"])
        model_line = f"<code>{target.provider}/{target.model}</code>"
        interval = target.interval
    except LLMError as exc:
        model_line = f"⚠️ {escape_html(str(exc))}"
        interval = 0.0

    uptime = int(time.monotonic() - app.started_at)
    hours, minutes = divmod(uptime // 60, 60)
    memory = WORKSPACE_DIR / "MEMORY.md"
    memory_size = len(memory.read_text(encoding="utf-8")) if memory.exists() else 0
    lines = [
        f"<b>Model:</b> {model_line}",
        f"<b>Provider:</b> {PROVIDERS[provider].label if provider in PROVIDERS else provider}",
        f"<b>Messages here:</b> {app.store.count_messages(message.chat.id)}",
        f"<b>Workspace:</b> <code>{WORKSPACE_DIR}</code>",
        f"<b>Memory:</b> {memory_size} chars",
        f"<b>Uptime:</b> {hours}h {minutes:02d}m",
    ]
    if app.env.mixed_mode:
        local_model = app.env.local_model or app.env.ollama_fallback_model
        pinned = chat["provider"] is not None
        lines.append(
            "<b>Mode:</b> mixed — cloud for conversation, "
            f"<code>{escape_html(local_model)}</code> for files, commands "
            "and attachments"
            + (" (model pinned with /model)" if pinned else "")
        )
    if interval:
        lines.append(
            f"<b>Free tier:</b> one request every {interval:.0f}s "
            "(set OPENROUTER_API_KEY for faster replies)"
        )
    await message.answer("\n".join(lines))


@router.message(Command("model"))
async def cmd_model(message: Message, app: BotApp) -> None:
    chat = app.store.get_chat(message.chat.id)
    provider = chat["provider"] or app.llm.default_provider()
    args = (message.text or "").split(maxsplit=1)
    value = args[1].strip() if len(args) > 1 else ""

    if not value:
        try:
            target = app.llm.resolve(provider, chat["model"])
            current = f"<code>{target.provider}/{target.model}</code>"
        except LLMError as exc:
            current = f"⚠️ {escape_html(str(exc))}"
        available = "\n".join(
            f"  • {name} — {PROVIDERS[name].default_model}"
            for name in app.llm.available()
        )
        await message.answer(
            f"<b>Current model:</b> {current}\n\n"
            f"<b>Providers:</b>\n{available}\n\n"
            "Change with <code>/model provider/model</code>, "
            "for example <code>/model openrouter/google/gemma-4-31b-it:free</code>.\n"
            "<code>/model list</code> shows free OpenRouter models, "
            "<code>/model reset</code> restores the default."
            + (
                "\n\n<b>Mixed mode:</b> normally the cloud model handles "
                "conversation and the local model handles files, commands and "
                "attachments. A pinned model overrides that split; "
                "<code>/local</code> and <code>/cloud</code> force one turn."
                if app.env.mixed_mode
                else ""
            )
        )
        return

    if value.lower() == "reset":
        app.store.reset_chat(message.chat.id)
        if app.env.mixed_mode:
            await message.answer(
                "↩️ Automatic mixed-mode routing is active again: cloud for "
                "conversation, local model for files and commands."
            )
            return
        target = app.llm.resolve()
        await message.answer(
            f"↩️ Back to <code>{target.provider}/{target.model}</code>"
        )
        return

    if value.lower() in ("list", "ls"):
        await _list_models(message, app, provider)
        return

    if "/" in value:
        prefix, rest = value.split("/", 1)
        if prefix in PROVIDERS:
            provider, value = prefix, rest

    try:
        target = app.llm.resolve(provider, value)
    except LLMError as exc:
        await message.answer(f"⚠️ {escape_html(str(exc))}")
        return

    app.store.set_chat(message.chat.id, provider=target.provider, model=target.model)
    note = ""
    if app.env.mixed_mode:
        if target.provider == "ollama":
            note = (
                "\n\nMixed mode: while this is pinned, the local model handles "
                "every message with tools."
            )
        else:
            note = (
                "\n\nMixed mode: while a cloud model is pinned it answers "
                "conversation only, without tools. Use <code>/model reset</code> "
                "to restore automatic routing."
            )
    await message.answer(
        f"✅ Now using <code>{target.provider}/{target.model}</code>{note}"
    )


async def _list_models(message: Message, app: BotApp, provider: str) -> None:
    if provider == "ollama":
        try:
            models = await app.llm.probe()
        except Exception:  # noqa: BLE001 - listing is best effort
            models = []
        shown = "\n".join(f"  • <code>{m}</code>" for m in models[:30])
        await message.answer(
            "<b>Local Ollama models:</b>\n"
            f"{shown or '  (none installed)'}\n\n"
            "Use <code>/model ollama/&lt;model&gt;</code>."
        )
        return
    if provider == "openrouter" and app.env.openrouter_key:
        try:
            response = await app.http.get(
                "https://openrouter.ai/api/v1/models",
                headers={"Authorization": f"Bearer {app.env.openrouter_key}"},
            )
            models = [
                item["id"]
                for item in response.json().get("data", [])
                if str(item.get("id", "")).endswith(":free")
            ]
            models.sort()
            shown = "\n".join(f"  • <code>{m}</code>" for m in models[:25])
            await message.answer(
                "<b>Free OpenRouter models:</b>\n"
                f"{shown or '  (none available right now)'}\n\n"
                "Use <code>/model openrouter/&lt;model&gt;</code>."
            )
            return
        except (httpx.HTTPError, ValueError, KeyError):
            pass
    spec = PROVIDERS[provider]
    await message.answer(
        f"<b>{spec.label}</b>\n"
        f"Default: <code>{spec.default_model}</code>\n\n"
        "Use <code>/model provider/model</code> to switch."
    )


@router.message(Command("files"))
async def cmd_files(message: Message) -> None:
    args = (message.text or "").split(maxsplit=1)
    start = WORKSPACE_DIR / (args[1].strip() if len(args) > 1 else ".")
    try:
        resolved = start.resolve()
    except OSError:
        await message.answer("Invalid path.")
        return
    if resolved != WORKSPACE_DIR and WORKSPACE_DIR not in resolved.parents:
        await message.answer("Path is outside the workspace.")
        return
    if not resolved.exists():
        await message.answer(f"Not found: <code>{escape_html(str(resolved))}</code>")
        return

    lines: list[str] = []
    for path in sorted(resolved.rglob("*")):
        relative = path.relative_to(WORKSPACE_DIR)
        if len(relative.parts) > 3:
            continue
        marker = "📁" if path.is_dir() else "📄"
        size = "" if path.is_dir() else f" ({path.stat().st_size:,} B)"
        lines.append(f"{marker} <code>{escape_html(str(relative))}</code>{size}")
        if len(lines) >= 60:
            lines.append("… (truncated)")
            break
    await message.answer(
        "\n".join(lines) or "Workspace is empty.",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("screenshot", "screen", "shot"))
async def cmd_screenshot(message: Message, app: BotApp) -> None:
    chat_id = message.chat.id
    await message.bot.send_chat_action(chat_id, ChatAction.UPLOAD_PHOTO)
    toolbox = ToolBox(
        ToolContext(
            workspace=WORKSPACE_DIR,
            approver=lambda text: _request_approval(message.bot, chat_id, app, text),
            file_sender=lambda path: _send_file(message.bot, chat_id, path),
            client=app.http,
        )
    )
    result = await toolbox.execute("take_screenshot", {})
    if result.startswith("ERROR"):
        await message.answer(f"⚠️ {result}")


@router.message(Command("memory"))
async def cmd_memory(message: Message) -> None:
    path = WORKSPACE_DIR / "MEMORY.md"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if not text.strip():
        await message.answer(
            "Memory is empty. Ask me to remember something and it will be stored "
            f"in <code>{escape_html(str(path))}</code>."
        )
        return
    for chunk in prepare_messages(text):
        await message.answer(chunk, parse_mode=ParseMode.HTML)


@router.message(Command("export"))
async def cmd_export(message: Message, app: BotApp) -> None:
    history = app.store.export(message.chat.id)
    if not history:
        await message.answer("Nothing to export yet.")
        return
    payload = json.dumps(history, ensure_ascii=False, indent=2).encode("utf-8")
    document = BufferedInputFile(
        payload, filename=f"openbot-chat-{message.chat.id}.json"
    )
    await message.answer_document(document)


@router.callback_query(F.data.startswith("appr:"))
async def on_approval(callback: CallbackQuery, app: BotApp) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await callback.answer("Bad button data")
        return
    _, key, decision = parts
    approved = decision == "yes"
    future = app.pending.get(key)
    if future is None or future.done():
        await callback.answer("This request is no longer active.")
        return
    future.set_result(approved)
    await callback.answer("Allowed ✅" if approved else "Denied ❌")
    if callback.message:
        suffix = "\n\n✅ <b>Allowed</b>" if approved else "\n\n❌ <b>Denied</b>"
        try:
            await callback.message.edit_text(
                escape_html(callback.message.text or "") + suffix,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
        except TelegramBadRequest:
            pass


# ---------------------------------------------------------------------------
# Free-form messages and files
# ---------------------------------------------------------------------------


def _not_command(message: Message) -> bool:
    return not (message.text or "").startswith("/")


@router.message(F.text, _not_command)
async def on_text(message: Message, app: BotApp) -> None:
    prompt = (message.text or "").strip()
    if prompt:
        await run_turn(message, prompt, app)


@router.message(F.photo)
async def on_photo(message: Message, app: BotApp) -> None:
    path = await _download(message)
    if path is None:
        await message.answer("Could not download that photo.")
        return
    caption = (message.caption or "").strip() or "What is on this image?"
    await run_turn(
        message,
        f"{caption}\n\n[The user sent an image, saved as {path}]",
        app,
        has_attachment=True,
    )


@router.message(F.document)
async def on_document(message: Message, app: BotApp) -> None:
    path = await _download(message)
    if path is None:
        await message.answer("Could not download that file.")
        return
    caption = (message.caption or "").strip() or "Tell me what this file is and what I can do with it."
    await run_turn(
        message,
        f"{caption}\n\n[The user sent a file, saved as {path}]",
        app,
        has_attachment=True,
    )


@router.message(F.voice | F.audio | F.video | F.video_note | F.sticker)
async def on_unsupported(message: Message) -> None:
    await message.answer(
        "I can't process voice or video yet — please write it as text, "
        "or send it as a document."
    )


@router.message(F.text.startswith("/"))
async def on_unknown_command(message: Message) -> None:
    await message.answer("Unknown command. Try /help.")


async def _download(message: Message) -> Path | None:
    bot = message.bot
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if message.photo:
            file = await bot.get_file(message.photo[-1].file_id)
            name = f"photo_{datetime.now():%Y%m%d_%H%M%S}.jpg"
        elif message.document:
            file = await bot.get_file(message.document.file_id)
            original = message.document.file_name or "document.bin"
            name = f"{datetime.now():%Y%m%d_%H%M%S}_{_safe_name(original)}"
        else:
            return None
        destination = INBOX_DIR / name
        await bot.download_file(file.file_path, destination=destination)
        return destination
    except Exception:  # noqa: BLE001 - Telegram download failures are not fatal
        log.exception("File download failed")
        return None


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return cleaned[:80] or "file"


def _is_start(event: Any) -> bool:
    return isinstance(event, Message) and (event.text or "").startswith("/start")


async def _notify(event: Any, text: str) -> None:
    try:
        if isinstance(event, CallbackQuery):
            await event.bot.send_message(event.from_user.id, text)
            await event.answer()
        else:
            await event.answer(text)
    except TelegramBadRequest:
        pass
