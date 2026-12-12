"""Configuration: paths, token file, persisted settings and environment."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _app_root() -> Path:
    """Folder that holds data/, workspace/, .env and the token file.

    A PyInstaller build keeps the Python code inside ``_internal``, so the
    user-visible folder is the one with the executable, not the package.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


ROOT = _app_root()
DATA_DIR = ROOT / "data"
WORKSPACE_DIR = ROOT / "workspace"
INBOX_DIR = WORKSPACE_DIR / "inbox"
DB_PATH = DATA_DIR / "openbot.sqlite3"
SETTINGS_PATH = DATA_DIR / "settings.json"
TOKEN_PATH = ROOT / "tgbot_token.txt"
LOG_PATH = DATA_DIR / "openbot.log"
ENV_PATH = ROOT / ".env"
BOT_RULES_PATH = ROOT / "Bot.md"


def load_env_file(path: Path = ENV_PATH) -> None:
    """Load KEY=VALUE pairs from ``.env``; real environment variables win."""
    if not path.exists():
        return
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def read_bot_token(path: Path = TOKEN_PATH) -> str:
    """Read a Telegram bot token from a plain text file.

    Blank lines and lines starting with ``#`` are ignored, so the file can
    keep a short comment next to the token.
    """
    if not path.exists():
        raise SystemExit(
            f"Bot token file not found: {path}\n"
            "Create it and paste the token you got from @BotFather (one line)."
        )
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip().strip('"').strip("'")
        if line and not line.startswith("#"):
            return line
    raise SystemExit(f"No bot token found inside {path}.")


class Settings:
    """Small JSON-backed store for users and global defaults."""

    def __init__(self, path: Path = SETTINGS_PATH) -> None:
        self.path = path
        self._data: dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        if self.path.exists():
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                self._data = {}
        self._data.setdefault("allowed_users", [])

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self.path)

    # -- users ---------------------------------------------------------
    @property
    def allowed_users(self) -> list[int]:
        return [int(u) for u in self._data.get("allowed_users", [])]

    def is_allowed(self, user_id: int) -> bool:
        return user_id in self.allowed_users

    def add_user(self, user_id: int) -> bool:
        if self.is_allowed(user_id):
            return False
        self._data.setdefault("allowed_users", []).append(int(user_id))
        self.save()
        return True

    def remove_user(self, user_id: int) -> bool:
        users = self._data.get("allowed_users", [])
        if int(user_id) not in [int(u) for u in users]:
            return False
        self._data["allowed_users"] = [u for u in users if int(u) != int(user_id)]
        self.save()
        return True

    # -- generic -------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value
        self.save()


@dataclass(frozen=True)
class Env:
    """Optional provider credentials / overrides, read from the environment."""

    provider: str | None
    model: str | None
    openrouter_key: str | None
    groq_key: str | None
    pollinations_token: str | None
    pollinations_interval: float
    ollama_url: str
    ollama_keep_alive: str = "30m"
    ollama_reasoning: str = "none"
    ollama_fallback_model: str = "openbot-qwen3"
    cloud_reasoning: str = "none"
    mixed_mode: bool = False
    local_model: str = "openbot-qwen3"
    shutdown_notice: bool = True

    @classmethod
    def from_environ(cls) -> "Env":
        load_env_file()

        def clean(name: str) -> str | None:
            value = os.environ.get(name, "").strip()
            return value or None

        try:
            interval = float(os.environ.get("POLLINATIONS_INTERVAL", "45"))
        except ValueError:
            interval = 45.0

        stop_notice = os.environ.get("OPENBOT_SHUTDOWN_NOTICE", "1").strip().lower()

        # Ollama speed knobs. Thinking is off by default: Qwen3 otherwise
        # generates hundreds of hidden tokens before every visible answer.
        reasoning = (clean("OPENBOT_OLLAMA_REASONING") or "none").lower()
        if reasoning in ("default", "auto", "ollama"):
            reasoning = ""  # omit the field and let Ollama decide
        cloud_reasoning = (clean("OPENBOT_CLOUD_REASONING") or "none").lower()
        if cloud_reasoning in ("default", "auto", "on"):
            cloud_reasoning = ""
        keep_alive = clean("OLLAMA_KEEP_ALIVE")
        if keep_alive is None:
            keep_alive = "30m"

        mixed = os.environ.get("OPENBOT_MIXED_MODE", "0").strip().lower()
        fallback_model = clean("OLLAMA_FALLBACK_MODEL") or "openbot-qwen3"
        local_model = clean("OPENBOT_LOCAL_MODEL") or fallback_model

        return cls(
            provider=clean("OPENBOT_PROVIDER"),
            model=clean("OPENBOT_MODEL"),
            openrouter_key=clean("OPENROUTER_API_KEY"),
            groq_key=clean("GROQ_API_KEY"),
            pollinations_token=clean("POLLINATIONS_TOKEN"),
            pollinations_interval=max(0.0, interval),
            ollama_url=clean("OLLAMA_URL") or "http://127.0.0.1:11434/v1",
            ollama_keep_alive=keep_alive,
            ollama_reasoning=reasoning,
            ollama_fallback_model=fallback_model,
            cloud_reasoning=cloud_reasoning,
            mixed_mode=mixed not in ("0", "false", "no", "off", ""),
            local_model=local_model,
            shutdown_notice=stop_notice not in ("0", "false", "no", "off"),
        )
