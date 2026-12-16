# OpenBot

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![aiogram 3](https://img.shields.io/badge/aiogram-3-2CA5E0?logo=telegram&logoColor=white)](https://aiogram.dev/)
[![Windows](https://img.shields.io/badge/Windows-10%20%2F%2011-0078D4?logo=windows&logoColor=white)](https://github.com/Stepani2YT/OpenBot/releases/tag/v1.0.0)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Персональный ИИ-ассистент в Telegram для Windows — лёгкая альтернатива [OpenClaw](https://openclaw.ai/) без отдельного приложения, с инструментами, памятью и резервом на локальной Ollama.

```text
Telegram ──► aiogram-бот ──► цикл агента ──► LLM (OpenRouter / Ollama)
                                  ├── shell (PowerShell / bash)
                                  ├── файлы в workspace/ и на ПК
                                  ├── веб-поиск и загрузка страниц
                                  └── MEMORY.md (долговременная память)
```

## Установщик

[Скачать установщик OpenBot v1.0.0 на GitHub](https://github.com/Stepani2YT/OpenBot/releases/tag/v1.0.0)

## Возможности

* **Цикл агента** — нативный function calling (до 8 шагов на запрос) и потоковый вывод в одно редактируемое сообщение Telegram.
* **Инструменты** — фоновый shell без окна консоли, скриншоты, чтение/запись/список/удаление файлов, веб-поиск, загрузка страниц и отправка файлов в Telegram.
* **Контроль доступа** — папки вне `workspace/` требуют нажатия **Разрешить** (на одну задачу), а опасные команды (`Remove-Item -Recurse`, `rm -rf`, `format`, `shutdown`, `git push --force`) — подтверждения ✅/❌.
* **Память и приватность** — история диалогов в SQLite и долговременные факты в `MEMORY.md` (`remember`). Первый `/start` закрепляет владельца в `data/settings.json`.
* **Быстрый старт и офлайн-резерв** — OpenRouter отвечает ~1 с; при лимите или сбое сети бот автоматически переключается на локальную Ollama.
* **Компактность** — установщик `OpenBot-Setup-1.0.0.exe` занимает ~41 МБ и не требует Python на целевом ПК (модель Ollama ~5 ГБ нужна только для локального или смешанного режима). Лицензия MIT.

## Ограничения

* Скорость ответа зависит от железа ПК и выбранного провайдера.

## Быстрый старт из исходников

```powershell
git clone https://github.com/Stepani2YT/OpenBot.git
cd OpenBot
pip install -r requirements.txt
python bot.py
```

Нужен Python 3.11+. Токен от [@BotFather](https://t.me/BotFather) кладётся одной строкой в `tgbot_token.txt`. Для запуска без окна консоли в Windows используйте `start_openbot.vbs` (или `start_bot.bat` с консолью).

## Модели и скорость

| Провайдер | Модель | Где работает | Примечания |
| --- | --- | --- | --- |
| **OpenRouter** *(по умолчанию)* | `nvidia/nemotron-3.5-lightning:free` | облако | бесплатно, вызов инструментов, ответ ~1 с |
| **Ollama** *(резерв)* | `openbot-qwen3` (Qwen3 8B Q4) | локально, GPU/CPU | контекст 16k, без ключей, офлайн |
| Pollinations | `openai-fast` (GPT-OSS 20B) | облако | без ключа, 1 запрос / 45 с |
| Groq | `openai/gpt-oss-120b` | облако | бесплатный ключ, очень быстро |

* `OPENBOT_OLLAMA_REASONING=none` и `OPENBOT_CLOUD_REASONING=none` отключают скрытые токены рассуждений ради быстрого ответа (`default`, `low`, `medium`, `high` возвращают их).
* `OLLAMA_KEEP_ALIVE=30m` удерживает локальную модель в памяти, а OpenRouter сортирует провайдеров по задержке (`provider: {sort: latency}`).
* Переключение в чате: `/model ollama/openbot-qwen3`, `/model openrouter/nvidia/nemotron-3.5-lightning:free` или `/model reset`.

### Смешанный режим

При `OPENBOT_MIXED_MODE=1` обычный чат идёт в OpenRouter (без инструментов), а команды, файлы, скриншоты, память и вложения — в локальную Ollama (`OPENBOT_LOCAL_MODEL=openbot-qwen3`). Разовое переключение: `/local` или `/cloud`.

```ini
OPENBOT_PROVIDER=openrouter
OPENBOT_MODEL=nvidia/nemotron-3.5-lightning:free
OPENROUTER_API_KEY=sk-or-...
OPENBOT_MIXED_MODE=1
OPENBOT_LOCAL_MODEL=openbot-qwen3
```

### Локальная модель Ollama

```powershell
winget install Ollama.Ollama
ollama pull qwen3:8b
ollama create openbot-qwen3 -f ollama/Modelfile
```
