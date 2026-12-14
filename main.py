import asyncio
import logging
import os
import sys
from collections.abc import Coroutine
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()


def _logging_level(name: str, default: int) -> int:
    value = os.getenv(name)
    if not value:
        return default
    normalized = value.strip().upper()
    if normalized.isdigit():
        return int(normalized)
    return getattr(logging, normalized, default)


def _configure_logging() -> None:
    log_dir = Path(os.getenv("LOG_DIR", "logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = os.getenv("LOG_FILE", "bot.log")
    root_level = _logging_level("LOG_LEVEL", logging.INFO)
    console_level = _logging_level("LOG_CONSOLE_LEVEL", logging.INFO)
    file_level = _logging_level("LOG_FILE_LEVEL", logging.DEBUG)
    max_bytes = int(os.getenv("LOG_MAX_BYTES", str(10 * 1024 * 1024)))
    backup_count = int(os.getenv("LOG_BACKUP_COUNT", "5"))

    console_handler = logging.StreamHandler()
    console_handler.setLevel(console_level)
    console_handler.setFormatter(
        logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
    )
    file_handler = RotatingFileHandler(
        log_dir / log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(file_level)
    file_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s - %(levelname)s - %(name)s:%(lineno)d - "
            "%(funcName)s - %(message)s"
        )
    )
    logging.basicConfig(
        level=root_level,
        handlers=[console_handler, file_handler],
        force=True,
    )
    logging.getLogger("litellm").setLevel(logging.WARNING)
    logging.getLogger("LiteLLM").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def _run_async(coroutine: Coroutine[Any, Any, None]) -> None:
    if sys.platform == "win32":
        if sys.version_info >= (3, 12):
            asyncio.run(coroutine, loop_factory=asyncio.SelectorEventLoop)
        else:
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            asyncio.run(coroutine)
        return
    asyncio.run(coroutine)


async def run_bot() -> None:
    from bot.instagram_client import InstagramChallengeError
    from bot.mobile_hangout.ai_brain import AISettings
    from bot.mobile_hangout.app import HangoutApp
    from bot.mobile_hangout.config import HangoutSettings
    from bot.mobile_hangout.database import close_database_pools

    settings = HangoutSettings.from_env()
    ai_settings = AISettings.from_env()
    app = HangoutApp(settings, ai_settings)
    logging.info("Starting the Instagram Mobile Legends hangout bot.")
    try:
        await app.run()
    except InstagramChallengeError:
        logging.critical("Bot stopped because Instagram requires manual attention.")
        raise
    finally:
        await close_database_pools()


def main() -> None:
    _configure_logging()
    try:
        _run_async(run_bot())
    except KeyboardInterrupt:
        logging.info("Bot stopped by user.")
    except Exception:
        logging.exception("Fatal error; the bot stopped.")
        sys.exit(1)


if __name__ == "__main__":
    main()
