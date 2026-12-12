"""Tools the assistant can use: shell, files, web, memory."""

from __future__ import annotations

import asyncio
import base64
import inspect
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, unquote, urlparse

import httpx


class ToolError(Exception):
    """A tool failed in a way the model should see and can recover from."""


@dataclass
class ToolContext:
    workspace: Path
    approver: Callable[[str], Awaitable[bool]]
    file_sender: Callable[[Path], Awaitable[str]]
    client: httpx.AsyncClient


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": (
                "Run a shell command on the user's computer. On Windows this is "
                "PowerShell, elsewhere bash. The working directory is the agent "
                "workspace. Use it to inspect the system, install nothing "
                "destructively, process files, run Python, etc. Dangerous commands "
                "are shown to the user for approval first."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Command to execute"},
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "Timeout, 5-300 seconds (default 60)",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read a text file. Anywhere on the PC is allowed, but paths "
                "outside the workspace need the user's approval first."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative or absolute path"},
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum characters to return (default 20000)",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Create or overwrite a text file. Parent folders are created "
                "automatically. Paths outside the workspace need the user's "
                "approval first."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": (
                "List files and folders. Anywhere on the PC is allowed, but "
                "paths outside the workspace need the user's approval first."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Directory path (default '.')",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": (
                "Delete a single file. Always asks the user for confirmation."
            ),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_file",
            "description": (
                "Send a file to the user in Telegram. Paths outside the "
                "workspace need the user's approval first."
            ),
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "take_screenshot",
            "description": (
                "Capture the user's screen (all monitors) and send the PNG to "
                "them in Telegram. Use it when the user asks for a screenshot or "
                "wants to see what is currently on screen."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": (
                "Download a web page and return it as plain text. Use it to read "
                "articles, documentation, APIs, etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum characters of text (default 8000)",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web with DuckDuckGo and get titles, URLs and snippets.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "max_results": {
                        "type": "integer",
                        "description": "1-10, default 5",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember",
            "description": (
                "Store a durable fact about the user or their preferences in "
                "MEMORY.md. It is included in every future conversation."
            ),
            "parameters": {
                "type": "object",
                "properties": {"fact": {"type": "string"}},
                "required": ["fact"],
            },
        },
    },
]

_SCREENSHOT_SCRIPT = r'''
param([string]$Path)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
public static class DpiHelper {
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
}
"@
[DpiHelper]::SetProcessDPIAware() | Out-Null
$bounds = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bitmap = New-Object System.Drawing.Bitmap($bounds.Width, $bounds.Height, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
$graphics = [System.Drawing.Graphics]::FromImage($bitmap)
$graphics.CopyFromScreen($bounds.Left, $bounds.Top, 0, 0, $bounds.Size)
$bitmap.Save($Path, [System.Drawing.Imaging.ImageFormat]::Png)
$graphics.Dispose()
$bitmap.Dispose()
Write-Output "$($bounds.Width)x$($bounds.Height)"
'''


async def capture_screen(destination: Path, timeout: float = 30.0) -> str:
    """Capture every monitor into ``destination`` without showing a window.

    Uses Windows' own GDI screen copy through PowerShell, so it needs no
    third-party Python package. Returns the resolution reported by Windows.
    """
    if os.name != "nt":
        raise ToolError("screenshots are only supported on Windows")

    destination = destination.resolve()
    await asyncio.to_thread(destination.parent.mkdir, parents=True, exist_ok=True)
    script = destination.with_suffix(".ps1")
    await asyncio.to_thread(script.write_text, _SCREENSHOT_SCRIPT, "utf-8")
    try:
        process = await asyncio.create_subprocess_exec(
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Path",
            str(destination),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise ToolError(f"screenshot timed out after {timeout:.0f}s") from None
    finally:
        await asyncio.to_thread(script.unlink, missing_ok=True)

    text = _decode_output(output).strip()
    if process.returncode != 0:
        raise ToolError(
            f"screenshot failed (exit {process.returncode}): {text[:500] or 'no details'}"
        )
    if not destination.exists() or destination.stat().st_size == 0:
        raise ToolError("screenshot was not created — is the screen locked?")
    return text or "captured"


def _prune_screenshots(folder: Path, keep: int = 20) -> None:
    """Keep the newest screenshots so the workspace does not grow forever."""
    try:
        shots = sorted(
            folder.glob("screenshot_*.png"), key=lambda p: p.stat().st_mtime
        )
    except OSError:
        return
    for old in shots[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass


DANGEROUS = re.compile(
    r"(\brm\s+-[a-z]*r|\brmdir\s+/s|\bdel\s+/[sqf]|\bformat\s+[a-z]:|"
    r"\bshutdown\b|\breboot\b|\breg\s+delete\b|\bRemove-Item\b.*-Recurse|"
    r"\bStop-Computer\b|\bRestart-Computer\b|\bmkfs\b|\bdd\s+if=|"
    r"\bgit\s+push\b.*--force|\bgit\s+reset\b.*--hard|"
    r"\b(curl|wget|iwr|Invoke-WebRequest)\b.*\|\s*(ba)?sh|"
    r"\b(iwr|Invoke-WebRequest)\b.*\|\s*iex|\bdrop\s+(table|database)\b)",
    re.IGNORECASE,
)

_SHELL_PRELUDE = (
    "$ProgressPreference='SilentlyContinue';"
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
}


class ToolBox:
    def __init__(self, ctx: ToolContext) -> None:
        self.ctx = ctx
        # Folders outside the workspace that the user allowed for this task.
        self._approved_scopes: set[str] = set()

    async def execute(self, name: str, arguments: dict[str, Any]) -> str:
        method = getattr(self, f"tool_{name}", None)
        if method is None:
            return f"ERROR: unknown tool '{name}'."
        try:
            return await _call_with_known_args(method, arguments)
        except ToolError as exc:
            return f"ERROR: {exc}"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced to the model
            return f"ERROR: {type(exc).__name__}: {exc}"

    # -- filesystem ---------------------------------------------------
    def _resolve(self, path: str) -> Path:
        raw = (path or ".").strip().strip('"').strip("'")
        candidate = Path(os.path.expanduser(raw))
        if not candidate.is_absolute():
            candidate = self.ctx.workspace / candidate
        try:
            return candidate.resolve()
        except OSError as exc:
            raise ToolError(f"invalid path: {exc}") from exc

    def _inside_workspace(self, target: Path) -> bool:
        return target == self.ctx.workspace or self.ctx.workspace in target.parents

    @staticmethod
    def _is_within(path_key: str, scope_key: str) -> bool:
        if path_key == scope_key:
            return True
        prefix = scope_key if scope_key.endswith(os.sep) else scope_key + os.sep
        return path_key.startswith(prefix)

    def _covered(self, target: Path) -> bool:
        key = os.path.normcase(str(target))
        return any(self._is_within(key, scope) for scope in self._approved_scopes)

    async def _check_access(self, target: Path, action: str) -> None:
        """Ask the user before touching anything outside the workspace.

        One confirmation covers a folder and its subfolders for the current
        task, so a request like "read these five photos" does not spam five
        prompts.
        """
        if self._inside_workspace(target):
            return

        scope = target if target.is_dir() else target.parent
        if self._covered(target):
            return

        approved = await self.ctx.approver(
            "Access outside the workspace\n\n"
            f"Action: {action}\n"
            f"Path: {target}\n"
            f"Folder allowed for this task: {scope}"
        )
        if not approved:
            raise ToolError(f"DENIED: the user did not allow access to '{target}'.")
        self._approved_scopes.add(os.path.normcase(str(scope)))

    async def tool_read_file(self, path: str, max_chars: int = 20_000) -> str:
        target = self._resolve(path)
        if not target.exists():
            raise ToolError(f"file not found: {target}")
        if not target.is_file():
            raise ToolError(f"not a file: {target}")
        if target.stat().st_size > 5_000_000:
            raise ToolError("file is larger than 5 MB; use run_shell to inspect it")
        await self._check_access(target, "read a file")
        # File I/O runs in a worker thread so a big file never blocks the bot.
        text = await asyncio.to_thread(
            target.read_text, encoding="utf-8", errors="replace"
        )
        limit = max(200, min(int(max_chars or 20_000), 60_000))
        if len(text) > limit:
            return text[:limit] + f"\n... [truncated, {len(text)} chars total]"
        return text or "(empty file)"

    async def tool_write_file(self, path: str, content: str) -> str:
        target = self._resolve(path)
        await self._check_access(target, "write a file")
        if len(content.encode("utf-8")) > 1_000_000:
            raise ToolError("content is larger than 1 MB")

        def write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        await asyncio.to_thread(write)
        return f"Wrote {len(content)} characters to {target}"

    async def tool_list_dir(self, path: str = ".") -> str:
        target = self._resolve(path)
        if not target.exists():
            raise ToolError(f"directory not found: {target}")
        await self._check_access(target, "list a folder")
        if target.is_file():
            return f"{target} ({target.stat().st_size} bytes)"

        def listing() -> str:
            entries = sorted(
                target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())
            )
            if not entries:
                return f"{target} is empty"
            lines = [f"{target}:"]
            for entry in entries[:200]:
                if entry.is_dir():
                    lines.append(f"  [dir]  {entry.name}/")
                else:
                    lines.append(f"  [file] {entry.name} ({entry.stat().st_size} B)")
            if len(entries) > 200:
                lines.append(f"  ... and {len(entries) - 200} more")
            return "\n".join(lines)

        return await asyncio.to_thread(listing)

    async def tool_delete_file(self, path: str) -> str:
        target = self._resolve(path)
        if not target.exists():
            raise ToolError(f"file not found: {target}")
        if target.is_dir():
            raise ToolError("refusing to delete a directory; delete files individually")
        where = "" if self._inside_workspace(target) else " outside the workspace"
        approved = await self.ctx.approver(f"Delete this file{where}?\n\n{target}")
        if not approved:
            return "DENIED: the user did not approve the deletion."
        await asyncio.to_thread(target.unlink)
        return f"Deleted {target}"

    async def tool_send_file(self, path: str) -> str:
        target = self._resolve(path)
        if not target.is_file():
            raise ToolError(f"not a file: {target}")
        if target.stat().st_size > 45 * 1024 * 1024:
            raise ToolError("file is larger than Telegram's 45 MB bot limit")
        await self._check_access(target, "send a file")
        return await self.ctx.file_sender(target)

    async def tool_take_screenshot(self) -> str:
        folder = self.ctx.workspace / "screenshots"
        name = f"screenshot_{datetime.now():%Y%m%d_%H%M%S_%f}.png"
        destination = folder / name
        resolution = await capture_screen(destination)
        await asyncio.to_thread(_prune_screenshots, folder, 20)
        size_kb = max(1, destination.stat().st_size // 1024)
        await self.ctx.file_sender(destination)
        return f"Screenshot sent to the user ({resolution}, {size_kb} KB)."

    # -- shell ---------------------------------------------------------
    async def tool_run_shell(self, command: str, timeout_seconds: int = 60) -> str:
        command = (command or "").strip()
        if not command:
            raise ToolError("empty command")
        if DANGEROUS.search(command):
            approved = await self.ctx.approver(f"Run this command?\n\n{command}")
            if not approved:
                return "DENIED: the user did not approve this command."
        timeout = max(5, min(int(timeout_seconds or 60), 300))

        if os.name == "nt":
            argv = [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _SHELL_PRELUDE + command,
            ]
            # The bot runs under pythonw.exe (no console), so without this flag
            # Windows opens a visible PowerShell window for every command.
            creationflags = subprocess.CREATE_NO_WINDOW
        else:
            argv = ["bash", "-lc", command]
            creationflags = 0

        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(self.ctx.workspace),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            creationflags=creationflags,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            return f"ERROR: command timed out after {timeout}s"
        except asyncio.CancelledError:
            process.kill()
            raise

        text = _decode_output(stdout).strip()
        if not text:
            text = "(no output)"
        if len(text) > 12_000:
            text = text[:12_000] + f"\n... [truncated, {len(text)} chars total]"
        return f"exit_code={process.returncode}\n{text}"

    # -- web -----------------------------------------------------------
    async def tool_fetch_url(self, url: str, max_chars: int = 8000) -> str:
        url = (url or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ToolError("url must start with http:// or https://")
        limit = max(500, min(int(max_chars or 8000), 40_000))
        try:
            response = await self.ctx.client.get(
                url,
                timeout=httpx.Timeout(30.0),
                follow_redirects=True,
                headers=_BROWSER_HEADERS,
            )
        except httpx.HTTPError as exc:
            raise ToolError(f"request failed: {exc}") from exc
        if response.status_code >= 400:
            raise ToolError(f"HTTP {response.status_code} for {url}")

        content_type = response.headers.get("content-type", "")
        body = response.text
        if "html" in content_type or body.lstrip().startswith("<"):
            body = await asyncio.to_thread(html_to_text, body)
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
        if len(body) > limit:
            body = body[:limit] + f"\n... [truncated, {len(body)} chars total]"
        return f"URL: {response.url}\n\n{body or '(no readable text)'}"

    async def tool_web_search(self, query: str, max_results: int = 5) -> str:
        query = (query or "").strip()
        if not query:
            raise ToolError("empty query")
        limit = max(1, min(int(max_results or 5), 10))

        results: list[tuple[str, str, str]] = []
        errors: list[str] = []

        # DuckDuckGo first (best snippets), Bing as a fallback when DDG
        # decides we look like a robot.
        try:
            response = await self.ctx.client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": query},
                timeout=httpx.Timeout(30.0),
                follow_redirects=True,
                headers=_BROWSER_HEADERS,
            )
            if response.status_code == 200:
                results = _parse_ddg(response.text, limit)
            else:
                errors.append(f"duckduckgo HTTP {response.status_code}")
        except httpx.HTTPError as exc:
            errors.append(f"duckduckgo: {exc}")

        if not results:
            try:
                response = await self.ctx.client.get(
                    "https://www.bing.com/search",
                    params={"q": query, "setlang": "en"},
                    timeout=httpx.Timeout(30.0),
                    follow_redirects=True,
                    headers=_BROWSER_HEADERS,
                )
                if response.status_code == 200:
                    results = _parse_bing(response.text, limit)
                else:
                    errors.append(f"bing HTTP {response.status_code}")
            except httpx.HTTPError as exc:
                errors.append(f"bing: {exc}")

        if not results:
            detail = "; ".join(errors) or "no results in the page"
            return f"No results found for '{query}' ({detail})."

        lines = [f"Results for '{query}':"]
        for index, (title, link, snippet) in enumerate(results, 1):
            lines.append(f"\n{index}. {title}\n   {link}")
            if snippet:
                lines.append(f"   {snippet}")
        return "\n".join(lines)

    # -- memory --------------------------------------------------------
    async def tool_remember(self, fact: str) -> str:
        fact = (fact or "").strip()
        if not fact:
            raise ToolError("empty fact")
        entry = f"- {datetime.now():%Y-%m-%d}: {fact}"
        memory = self.ctx.workspace / "MEMORY.md"

        def update() -> str:
            existing = memory.read_text(encoding="utf-8") if memory.exists() else ""
            if not existing:
                existing = "# Long-term memory\n\n"
            if entry in existing:
                return "Already remembered."
            memory.parent.mkdir(parents=True, exist_ok=True)
            memory.write_text(
                existing.rstrip("\n") + "\n" + entry + "\n", encoding="utf-8"
            )
            return f"Remembered: {fact}"

        return await asyncio.to_thread(update)


async def _call_with_known_args(
    method: Callable[..., Awaitable[str]], arguments: dict[str, Any]
) -> str:
    signature = inspect.signature(method)
    accepted = {
        name
        for name, param in signature.parameters.items()
        if param.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    filtered = {k: v for k, v in (arguments or {}).items() if k in accepted}
    return await method(**filtered)


class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "svg", "head"}
    _BLOCK = {
        "p", "div", "br", "li", "tr", "section", "article", "header", "footer",
        "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(markup)
    except Exception:  # noqa: BLE001 - broken HTML is still worth something
        return re.sub(r"<[^>]+>", " ", markup)
    text = "".join(parser.parts)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return text.strip()


_RESULT_LINK = re.compile(
    r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL
)
_RESULT_SNIPPET = re.compile(
    r'<a[^>]+class="result__snippet"[^>]*>(.*?)</a>', re.DOTALL
)
_BING_BLOCK = re.compile(r'<li class="b_algo".*?</li>', re.DOTALL)
_BING_TITLE = re.compile(
    r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL
)
_BING_SNIPPET = re.compile(
    r'<p[^>]*class="[^"]*b_lineclamp[^"]*"[^>]*>(.*?)</p>', re.DOTALL
)
_BING_SNIPPET_ALT = re.compile(
    r'<div class="b_caption"[^>]*>.*?<p[^>]*>(.*?)</p>', re.DOTALL
)


def _parse_bing(markup: str, limit: int) -> list[tuple[str, str, str]]:
    results: list[tuple[str, str, str]] = []
    for block in _BING_BLOCK.findall(markup):
        match = _BING_TITLE.search(block)
        if not match:
            continue
        link = _clean_bing_link(match.group(1))
        title = html_to_text(match.group(2)) or link
        snippet_match = _BING_SNIPPET.search(block) or _BING_SNIPPET_ALT.search(block)
        snippet = html_to_text(snippet_match.group(1)) if snippet_match else ""
        results.append((title, link, snippet))
        if len(results) >= limit:
            break
    return results


def _clean_bing_link(href: str) -> str:
    href = href.replace("&amp;", "&")
    if href.startswith("/"):
        href = "https://www.bing.com" + href
    if "bing.com/ck/a" in href:
        encoded = parse_qs(urlparse(href).query).get("u", [""])[0]
        if encoded.startswith("a1"):
            payload = encoded[2:]
            payload += "=" * (-len(payload) % 4)
            try:
                return base64.urlsafe_b64decode(payload).decode("utf-8", "replace")
            except (ValueError, UnicodeDecodeError):
                pass
    return href


def _parse_ddg(markup: str, limit: int) -> list[tuple[str, str, str]]:
    links = _RESULT_LINK.findall(markup)
    snippets = _RESULT_SNIPPET.findall(markup)
    results: list[tuple[str, str, str]] = []
    for index, (href, title) in enumerate(links[:limit]):
        link = _clean_ddg_link(href)
        clean_title = html_to_text(title) or link
        snippet = html_to_text(snippets[index]) if index < len(snippets) else ""
        results.append((clean_title, link, snippet))
    return results


def _clean_ddg_link(href: str) -> str:
    href = href.replace("&amp;", "&")
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
        target = parse_qs(parsed.query).get("uddg")
        if target:
            return unquote(target[0])
    return href


def _decode_output(data: bytes) -> str:
    """Decode shell output: UTF-8 when possible, otherwise the Windows OEM page."""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass

    encodings = ["cp866", "cp1251", "cp1252"]
    if os.name == "nt":
        try:
            import ctypes

            encodings.insert(0, f"cp{ctypes.windll.kernel32.GetOEMCP()}")
        except Exception:  # noqa: BLE001 - best effort only
            pass
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")
