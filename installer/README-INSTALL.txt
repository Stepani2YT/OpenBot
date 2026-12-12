OpenBot - Installation
======================

OpenBot is a personal AI assistant that lives in Telegram and works on
your Windows PC. It needs Windows 10 or 11 (64-bit).

No Python installation is required: the installer contains a
self-contained OpenBot.exe with Python and every dependency bundled.
Setup copies the files, asks two questions and starts the bot.

There are two ways to install it.


1. Single-file setup (recommended)
----------------------------------

Run OpenBot-Setup-<version>.exe and follow the prompts.

The setup is per-user: it does NOT need administrator rights and does
not install anything for other accounts on the PC. It also does not
download Python or packages, so it finishes in seconds and works even
without an internet connection (the bot itself still needs internet).

You will be asked for:

  * A Telegram bot token.
    Create a bot with @BotFather in Telegram, then copy the token it
    gives you (looks like 123456789:AA...).

  * An AI provider.
    - OpenRouter    (recommended) fast free cloud model, needs a free key
                    from https://openrouter.ai/keys
    - Ollama        local model, works offline, downloads about 5 GB
    - Mixed         OpenRouter for normal chat, the local Ollama model
                    for creating/editing files and running commands.
                    Needs both a free OpenRouter key and about 5 GB.
    - Pollinations  keyless but slow

After setup, open Telegram and send /start to your bot.


Mixed mode
----------

Mixed mode is the best of both: the fast cloud model answers ordinary
questions, while the local model does everything on your PC - creating
and editing files, running commands, screenshots and attachments. If the
cloud model is busy or offline, the local model answers instead.

Use /local to handle the next message locally and /cloud to handle the
next message in the cloud. /model pins one model and disables the
automatic split; /model reset turns routing back on. /status shows the
active mode.


2. Portable ZIP
---------------

Unpack OpenBot-<version>.zip anywhere, then run:

    powershell -NoProfile -ExecutionPolicy Bypass -File installer\install.ps1

Add -InstallDir "D:\Apps\OpenBot" to choose the folder.


What the installer does
-----------------------

  * Copies the app and the bundled runtime to
    %LOCALAPPDATA%\Programs\OpenBot (by default).
  * Does NOT install or require Python, pip or a virtual environment.
  * Writes .env and tgbot_token.txt with your settings.
  * Adds OpenBot to the Startup folder so it starts at every logon.
  * Creates Start Menu shortcuts, including "OpenBot (console)" for
    debugging and "Uninstall OpenBot".
  * Registers OpenBot in Settings > Apps.


Files and privacy
-----------------

  * data\openbot.log       log file
  * data\openbot.sqlite3   conversations
  * workspace\             files the assistant creates
  * workspace\MEMORY.md    long-term memory
  * .env                   provider settings and API key
  * tgbot_token.txt        Telegram token

Nothing is uploaded except the messages sent to your chosen AI provider
and the Telegram Bot API. Screenshots and files stay on your PC unless
the assistant sends them to you in Telegram.


Starting and stopping
---------------------

OpenBot starts automatically at logon. To start it by hand, use the
Start Menu shortcut "OpenBot". To stop it, use Task Manager or run the
uninstaller.

Logs: %LOCALAPPDATA%\Programs\OpenBot\data\openbot.log


Uninstalling
------------

Use "Uninstall OpenBot" in the Start Menu, or Settings > Apps >
OpenBot > Uninstall.

By default your conversations and workspace files are kept in
data\ and workspace\. Delete the install folder afterwards to remove
everything.


Troubleshooting
---------------

  * Windows SmartScreen may warn because the setup EXE is not code-signed.
    Choose "More info" -> "Run anyway" if you trust the source.

  * "OpenBot is already running" - another copy is running. Close it in
    Task Manager and start again.

  * Telegram does not answer - check the log file first, then verify
    the token with @BotFather (/mybots).

  * OpenRouter errors - check that the key is valid at
    https://openrouter.ai/keys and that the model is still free.

  * Screenshots are black - Windows blocks capture while the screen is
    locked or a UAC prompt is open. Unlock the PC and retry.
