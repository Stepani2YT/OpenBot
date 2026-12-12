"""Choose the cloud or local model for one turn.

Mixed mode keeps ordinary conversation on the fast cloud model. Anything
that needs hands - creating/editing files, running commands, screenshots,
attachments or memory writes - goes to the local Ollama model instead.

If the cloud model fails, ``LLMClient`` already falls back to Ollama, so the
same local model acts as the safety net.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import Env

# Verbs that usually mean "do something on this PC".
_EN_ACTION = re.compile(
    r"\b(?:create|make|write|save|edit|modify|update|change|delete|remove|"
    r"rename|move|copy|append|replace|run|execute|launch|start|stop|kill|"
    r"install|uninstall|open|read|show|list|find|search|download|upload|"
    r"send|attach|take|capture|screenshot|remember|check|inspect|browse)\b",
    re.IGNORECASE,
)

# Things that live on the PC (or on the web, which also needs a tool).
_EN_OBJECT = re.compile(
    r"\b(?:file|files|folder|folders|directory|directories|path|disk|drive|"
    r"command|commands|terminal|console|powershell|cmd|bash|script|program|"
    r"process|processes|service|services|registry|screen|screenshot|image|photo|"
    r"document|desktop|downloads|documents|web|internet|site|page|url|browser|"
    r"link|config|settings|readme|bot|workspace|memory|ram|cpu)\b",
    re.IGNORECASE,
)

_RU_ACTION = re.compile(
    r"(?:созда|сдела|напиш|записа|запиши|сохрани|сохран|редактир|измен|"
    r"удал|переимен|переме|скопир|запуст|выполн|установ|откры|прочит|"
    r"покаж|найд|скача|загруз|отправ|сним|скрин|запомн|провер)",
    re.IGNORECASE,
)

_RU_OBJECT = re.compile(
    r"(?:файл|папк|директор|пут[ьи]|диск|команд|терминал|консол|"
    r"скрипт|программ|процесс|служб|реестр|экран|скрин|изображен|"
    r"фото|документ|рабочий стол|загрузк|интернет|сайт|страниц|"
    r"браузер|ссылк|настройк|конфиг|памят|мест|озу)",
    re.IGNORECASE,
)

# Short imperatives that are almost always actions, even without an object.
_EN_SHORT = re.compile(
    r"\b(?:run|execute|launch|install|uninstall|delete|remove|rename|move|"
    r"copy|download|upload|fetch|search|screenshot|remember)\b",
    re.IGNORECASE,
)

_RU_SHORT = re.compile(
    r"(?:запуст|выполн|установ|удал|переимен|переме|скопир|"
    r"скача|загруз|сним|скрин|запомн)",
    re.IGNORECASE,
)

# Asking what is visible requires a screenshot, even without an action verb.
_PERCEPTION = re.compile(
    r"\b(?:screen|screenshot|display|monitor)\b|(?:экран|скрин|монитор)",
    re.IGNORECASE,
)

# Questions about local state ("what files...", "how much space on disk")
# need tools even without an imperative verb.
_EN_STATE = re.compile(
    r"\b(?:what(?:'s| is| are)?|which|how many|how much|list|show)\b"
    r"[^?.!\n]{0,80}\b(?:files?|folders?|director(?:y|ies)|workspace|disk|"
    r"drives?|processes|services|memory|ram|cpu|installed)\b",
    re.IGNORECASE,
)

_RU_STATE = re.compile(
    r"(?:что|какие|сколько|покаж|список|перечисли)[^.!?\n]{0,80}"
    r"(?:файл|папк|директор|рабоч\w* стол|диск|процесс|служб|памят|озу|cpu|мест)",
    re.IGNORECASE,
)

# Windows/Unix paths, URLs and filenames with common extensions.
_PATH = re.compile(
    r"(?:[A-Za-z]:\\|\\\\|https?://|www\.|(?:^|\s)[~/]|"
    r"\.(?:txt|md|json|py|js|ts|html|css|csv|log|bat|ps1|sh|exe|zip|rar|"
    r"7z|png|jpe?g|gif|pdf|docx?|xlsx?|pptx?|mp3|mp4|wav|ini|cfg|yaml|yml|"
    r"toml)\b)",
    re.IGNORECASE,
)


def needs_local_action(text: str, *, has_attachment: bool = False) -> bool:
    """Return True when the request needs tools only the local model may use."""
    if has_attachment:
        return True
    if not text:
        return False

    if _PATH.search(text):
        return True
    if _PERCEPTION.search(text):
        return True
    if _EN_STATE.search(text) or _RU_STATE.search(text):
        return True
    if _EN_ACTION.search(text) and _EN_OBJECT.search(text):
        return True
    if _RU_ACTION.search(text) and _RU_OBJECT.search(text):
        return True
    if _EN_SHORT.search(text):
        return True
    if _RU_SHORT.search(text):
        return True
    return False


@dataclass(frozen=True)
class Route:
    provider: str | None
    model: str | None
    use_tools: bool
    label: str
    reason: str


class ModelRouter:
    """Decide which provider should answer the current turn."""

    def __init__(self, env: Env) -> None:
        self.env = env

    def choose(
        self,
        text: str,
        *,
        pinned_provider: str | None = None,
        pinned_model: str | None = None,
        has_attachment: bool = False,
        force: str | None = None,
    ) -> Route:
        if force == "local":
            return self._local("forced by /local")
        if force == "cloud":
            return self._cloud("forced by /cloud")

        if pinned_provider:
            # A pinned local model can still use every tool. A pinned cloud
            # model is chat-only in mixed mode, because that is the whole
            # point of the split.
            use_tools = (not self.env.mixed_mode) or pinned_provider == "ollama"
            return Route(
                provider=pinned_provider,
                model=pinned_model,
                use_tools=use_tools,
                label="local" if pinned_provider == "ollama" else "cloud",
                reason="model pinned with /model",
            )

        if not self.env.mixed_mode:
            return Route(
                provider=None,
                model=None,
                use_tools=True,
                label="default",
                reason="mixed mode is off",
            )

        if needs_local_action(text, has_attachment=has_attachment):
            return self._local("file/command task")

        return self._cloud("general conversation")

    def _local(self, reason: str) -> Route:
        return Route(
            provider="ollama",
            model=self.env.local_model or self.env.ollama_fallback_model,
            use_tools=True,
            label="local",
            reason=reason,
        )

    def _cloud(self, reason: str) -> Route:
        provider = self.env.provider
        model = self.env.model
        if provider in (None, "ollama"):
            # No explicit cloud provider: prefer OpenRouter, then the keyless
            # service. A local model name must not leak into a cloud request.
            provider = "openrouter" if self.env.openrouter_key else "pollinations"
            model = None
        return Route(
            provider=provider,
            model=model,
            use_tools=False,
            label="cloud",
            reason=reason,
        )
