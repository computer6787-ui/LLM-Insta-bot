import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class HangoutSettings:
    session_id: str
    session_file: Path
    database_path: Path
    heroes_file: Path
    poll_seconds: int
    member_refresh_seconds: int
    automatic_posts_enabled: bool
    klipy_api_key: str
    youtube_max_duration_seconds: int
    youtube_max_file_bytes: int
    youtube_cookie_file: Path | None = None
    database_url: str = ""
    instagram_dm_username: str = "fabarizz.here_"

    @classmethod
    def from_env(cls) -> "HangoutSettings":
        load_dotenv()
        poll_seconds = int(os.getenv("INSTAGRAM_POLL_SECONDS", "30"))
        member_refresh_seconds = int(os.getenv("MEMBER_REFRESH_SECONDS", "10800"))
        youtube_max_duration_seconds = int(os.getenv("YOUTUBE_MAX_DURATION_SECONDS", "300"))
        youtube_max_file_bytes = int(os.getenv("YOUTUBE_MAX_FILE_BYTES", str(20 * 1024 * 1024)))
        youtube_cookie_file_value = os.getenv("YOUTUBE_COOKIE_FILE", "").strip()
        youtube_cookie_file = Path(youtube_cookie_file_value) if youtube_cookie_file_value else None
        if youtube_cookie_file is not None and not youtube_cookie_file.is_absolute():
            youtube_cookie_file = ROOT / youtube_cookie_file
        if poll_seconds < 15:
            raise ValueError("INSTAGRAM_POLL_SECONDS must be at least 15 to keep polling modest.")
        if member_refresh_seconds < poll_seconds:
            raise ValueError("MEMBER_REFRESH_SECONDS must not be shorter than the message poll interval.")
        if youtube_max_duration_seconds <= 0 or youtube_max_file_bytes <= 0:
            raise ValueError("YouTube clip duration and size limits must be positive.")
        database_url = os.getenv("SUPABASE_DB_URL", "").strip()
        if (
            os.getenv("SUPABASE_DB_REQUIRED", "false").strip().lower() == "true"
            and not database_url
        ):
            raise ValueError("SUPABASE_DB_URL is required for this deployment.")
        if database_url:
            parsed_database_url = urlsplit(database_url)
            if parsed_database_url.scheme not in {"postgres", "postgresql"}:
                raise ValueError(
                    "SUPABASE_DB_URL must be a PostgreSQL connection URI "
                    "(postgresql://...), not an HTTPS Supabase project URL."
                )
            if not parsed_database_url.netloc:
                raise ValueError("SUPABASE_DB_URL must include a PostgreSQL hostname.")

        database_path = Path(os.getenv("BOT_DATABASE_PATH", str(ROOT / "data" / "hangout.sqlite3")))
        if not database_path.is_absolute():
            database_path = ROOT / database_path

        session_file = Path(
            os.getenv(
                "INSTAGRAM_SESSION_FILE",
                str(ROOT / "data" / "instagram_session.json"),
            )
        )
        if not session_file.is_absolute():
            session_file = ROOT / session_file

        return cls(
            session_id=os.getenv("INSTAGRAM_SESSIONID", "").strip(),
            session_file=session_file,
            database_path=database_path,
            heroes_file=ROOT / "heroes.json",
            poll_seconds=poll_seconds,
            member_refresh_seconds=member_refresh_seconds,
            automatic_posts_enabled=os.getenv("AUTO_POSTS_ENABLED", "true").strip().lower() == "true",
            klipy_api_key=os.getenv("KLIPY_API_KEY", "").strip(),
            youtube_max_duration_seconds=youtube_max_duration_seconds,
            youtube_max_file_bytes=youtube_max_file_bytes,
            youtube_cookie_file=youtube_cookie_file,
            database_url=database_url,
            instagram_dm_username=os.getenv(
                "INSTAGRAM_DM_USERNAME",
                "fabarizz.here_",
            ).strip().lstrip("@"),
        )
