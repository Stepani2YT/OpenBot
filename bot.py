"""OpenBot entry point.

Reads the Telegram token from ``tgbot_token.txt`` and starts long polling.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import sys
import threading
import time
import urllib.request
from datetime import datetime
from html import escape
from platform import node

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from openbot.config import (
    DATA_DIR,
    DB_PATH,
    INBOX_DIR,
    LOG_PATH,
    SETTINGS_PATH,
    WORKSPACE_DIR,
    Env,
    Settings,
    read_bot_token,
)
from openbot.llm import LLMClient
from openbot.session_end import start_session_end_watcher
from openbot.storage import Store
from openbot.telegram_bot import BotApp, register_access, router

log = logging.getLogger("openbot")

STOP_TEXT = (
    "🔴 <b>{title}</b>\n\n"
    "🖥 {host}\n"
    "🕒 {time}\n"
    "📴 {reason}"
)

_shutdown_lock = threading.Lock()
_shutdown_sent = False

# One process per machine: a second copy would fight over getUpdates (409).
_LOCK_PORT = 48620
_lock_socket: socket.socket | None = None


def acquire_single_instance_lock() -> None:
    global _lock_socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", _LOCK_PORT))
        sock.listen(1)
    except OSError:
        sock.close()
        message = (
            "OpenBot is already running. Close the other copy first "
            f"(localhost port {_LOCK_PORT} is taken)."
        )
        log.error(message)
        raise SystemExit(message) from None
    _lock_socket = sock


def setup_logging() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"
    )

    handlers: list[logging.Handler] = []
    # pythonw.exe (autostart) has no console: stderr is None there.
    if sys.stderr is not None:
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        handlers.append(console)

    file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    file_handler.setFormatter(formatter)
    handlers.append(file_handler)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers = handlers
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _stop_text(title: str, reason: str) -> str:
    return STOP_TEXT.format(
        title=escape(title),
        host=escape(node() or "PC"),
        time=datetime.now().strftime("%d.%m.%Y %H:%M"),
        reason=escape(reason),
    )


def make_shutdown_sender(token: str, settings: Settings):
    """Build a synchronous sender, usable from the Win32 message thread.

    The shutdown notice must not depend on the asyncio loop: during Ctrl+C or a
    Windows shutdown the loop may already be closing, so a plain HTTP request
    with a hard deadline is the reliable option.
    """

    def send(reason: str, title: str = "OpenBot остановлен") -> None:
        global _shutdown_sent
        with _shutdown_lock:
            if _shutdown_sent:
                return
            _shutdown_sent = True

        owners = settings.allowed_users
        if not owners:
            log.info("No owner yet - shutdown notice skipped")
            return

        text = _stop_text(title, reason)
        deadline = time.monotonic() + 3.0
        for chat_id in owners:
            remaining = deadline - time.monotonic()
            if remaining <= 0.2:
                log.warning("Shutdown notice deadline reached")
                break
            payload = json.dumps(
                {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
            ).encode("utf-8")
            request = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(request, timeout=remaining) as response:
                    log.info(
                        "Shutdown notice sent to %s (HTTP %s)",
                        chat_id,
                        response.getcode(),
                    )
            except Exception as exc:  # noqa: BLE001 - the process is stopping
                log.warning("Shutdown notice to %s failed: %s", chat_id, exc)

    return send


async def main() -> None:
    setup_logging()
    acquire_single_instance_lock()
    token = read_bot_token()
    if ":" not in token:
        raise SystemExit(
            "The token in tgbot_token.txt does not look valid. "
            "It should look like 123456789:AAE... (get it from @BotFather)."
        )

    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    INBOX_DIR.mkdir(parents=True, exist_ok=True)

    env = Env.from_environ()
    store = Store(DB_PATH)
    settings = Settings(SETTINGS_PATH)
    llm = LLMClient(env)
    app = BotApp(store=store, settings=settings, env=env, llm=llm)

    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dispatcher = Dispatcher()
    register_access(settings)
    dispatcher.include_router(router)

    me = await bot.get_me()
    target = llm.resolve()
    log.info("OpenBot started as @%s (id %s)", me.username, me.id)
    log.info("Provider: %s | model: %s", target.provider, target.model)
    if env.mixed_mode:
        local_model = env.local_model or env.ollama_fallback_model
        log.info(
            "Mode: mixed | cloud: %s/%s | local: ollama/%s",
            target.provider,
            target.model,
            local_model,
        )
    log.info("Workspace: %s", WORKSPACE_DIR)
    if target.provider == "ollama":
        try:
            models = await llm.probe()
        except Exception as exc:  # noqa: BLE001 - a warning is enough here
            log.warning(
                "Ollama is not reachable at %s (%s). Start it with 'ollama serve'.",
                target.base_url,
                exc,
            )
        else:
            log.info("Ollama is up; installed models: %s", ", ".join(models) or "(none)")
            if not any(name == target.model or name.startswith(target.model + ":") for name in models):
                log.warning(
                    "Model '%s' is not installed. Run: ollama pull %s",
                    target.model,
                    target.model,
                )
            try:
                await asyncio.wait_for(llm.warmup(), timeout=120)
                log.info(
                    "Local model loaded into memory (keep-alive: %s)",
                    env.ollama_keep_alive or "Ollama default",
                )
            except Exception as exc:  # noqa: BLE001 - warming up is best effort
                log.warning("Model warm-up failed: %s", exc)
    if env.mixed_mode:
        local_model = env.local_model or env.ollama_fallback_model
        try:
            models = await llm.probe()
        except Exception as exc:  # noqa: BLE001 - warn, mixed mode still starts
            log.warning(
                "Mixed mode: Ollama is not reachable at %s (%s). File and "
                "command tasks will fail until it is running.",
                env.ollama_url,
                exc,
            )
        else:
            if not any(
                name == local_model or name.startswith(local_model + ":")
                for name in models
            ):
                log.warning(
                    "Mixed mode: local model '%s' is not installed. Run: ollama pull %s",
                    local_model,
                    local_model,
                )
            else:
                try:
                    await asyncio.wait_for(
                        llm.warmup("ollama", local_model), timeout=120
                    )
                    log.info(
                        "Local model ready (keep-alive: %s)",
                        env.ollama_keep_alive or "Ollama default",
                    )
                except Exception as exc:  # noqa: BLE001 - warming up is best effort
                    log.warning("Local model warm-up failed: %s", exc)
    if not settings.allowed_users:
        log.info("No users configured yet - the first /start becomes the owner")

    shutdown_sender = make_shutdown_sender(token, settings)
    if env.shutdown_notice:
        watching = start_session_end_watcher(
            lambda reason: shutdown_sender(reason, "Ваш ПК выключается...")
        )
        if not watching:
            log.info("Windows shutdown watcher is not active")

    await bot.set_my_commands(
        [
            BotCommand(command="new", description="Start a new conversation"),
            BotCommand(command="clear", description="Clear the chat history"),
            BotCommand(command="stop", description="Cancel the current task"),
            BotCommand(command="model", description="Show or change the AI model"),
            BotCommand(command="local", description="Answer the next message locally"),
            BotCommand(command="cloud", description="Answer the next message in the cloud"),
            BotCommand(command="status", description="Bot and provider status"),
            BotCommand(command="files", description="List workspace files"),
            BotCommand(command="screenshot", description="Take a screenshot"),
            BotCommand(command="memory", description="Show long-term memory"),
            BotCommand(command="export", description="Export the conversation"),
            BotCommand(command="help", description="Help"),
        ]
    )

    stop_reason = "Остановлен вручную"
    try:
        await dispatcher.start_polling(
            bot,
            app=app,
            allowed_updates=["message", "callback_query"],
        )
    except asyncio.CancelledError:
        stop_reason = "Остановлен вручную"
        raise
    except Exception as exc:  # noqa: BLE001 - reported to the owner, then re-raised
        stop_reason = f"Ошибка: {type(exc).__name__}"
        raise
    finally:
        if env.shutdown_notice:
            shutdown_sender(stop_reason)
        await app.close()
        await llm.close()
        store.close()
        await bot.session.close()
        log.info("OpenBot stopped")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nBye.")
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - clear message instead of traceback wall
        logging.getLogger("openbot").exception("Fatal error: %s", exc)
        raise
