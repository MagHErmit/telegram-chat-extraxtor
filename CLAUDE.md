# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Telegram Media Downloader — a Python CLI tool that downloads media files (audio, documents, photos, videos, video notes, voice messages) from Telegram chats/channels using the Telethon library. It tracks the last processed message ID in `config.yaml` to support incremental downloads.

## Commands

```bash
# Install dependencies (auto-detects Python 3.8–3.13 and picks version-specific requirements)
make install

# Install dev dependencies (includes test/lint tools)
make dev_install

# Run the application
python3 media_downloader.py

# Run tests with coverage
make test

# Run a single test file
python3 -m pytest tests/test_media_downloader.py

# Run a single test by name
python3 -m pytest tests/test_media_downloader.py -k "test_function_name"

# Type checking
make static_type_check

# Linting
make pylint

# Both type checking and linting
make style_check
```

## Code Style

- Formatter: **Black** (v24.8.0)
- Import sorting: **isort** (profile: black)
- Type checking: **mypy** (`--ignore-missing-imports`)
- Linting: **pylint** (config in `pylintrc`)
- Pre-commit hooks enforce all of the above on `media_downloader.py` and `utils/` (tests excluded from mypy/pylint)

## Architecture

**Single-script core:** Nearly all application logic lives in `media_downloader.py`. There is no package structure beyond a small `utils/` module.

**Execution flow:**
1. `main()` reads `config.yaml`, calls `begin_import()`, then `update_config()` to persist state
2. `begin_import()` creates a Telethon client and iterates messages with `client.iter_messages()`
3. `process_messages()` dispatches a batch of messages to `download_media()` concurrently via `asyncio.gather()`
4. `download_media()` determines media type, checks format filters, handles filename sanitization, downloads the file with retry logic (3 attempts, 5s delay), and optionally saves message text to a `.txt` file

**Key state:**
- `FAILED_IDS` (list) — messages that failed download, persisted to `config.yaml` as `ids_to_retry`
- `DOWNLOADED_IDS` (list) — successfully downloaded message IDs
- `TOPIC_TITLE_CACHE` (dict keyed by `(chat_id, starter_msg_id)`) — caches forum topic titles to reduce API calls

**utils/ modules:**
- `file_management.py` — unique filename generation (`get_next_name`) and MD5-based duplicate detection (`manage_duplicate_file`)
- `log.py` — custom log filter to suppress noisy Telethon internals
- `meta.py` — app version/device/OS metadata for the Telethon client
- `updates.py` — checks GitHub releases API for newer versions

## Configuration

The app reads `config.yaml` at startup (see `config.yaml.example` for all options). Key fields: `api_id`, `api_hash`, `chat_id`, `last_read_message_id`, `media_types`, `file_formats`, `download_directory`, `start_date`/`end_date`, `max_messages`, `topic_id`, `proxy`.

## Testing

Tests are in `tests/` and mirror the source structure. Tests use `mock` and `unittest.mock` extensively to stub out the Telethon client and filesystem operations. A `config.yaml` file must exist (CI copies `config.yaml.example`) for tests to pass.
