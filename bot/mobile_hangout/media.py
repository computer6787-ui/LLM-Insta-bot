import asyncio
import logging
import shutil
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote, urlsplit

import aiohttp
import aiofiles
import aiofiles.os
import aiofiles.tempfile
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from .config import HangoutSettings
from .storage import HangoutStore


KLIPY_API_BASE = "https://api.klipy.com"
MAX_KLIPY_VIDEO_BYTES = 20 * 1024 * 1024
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com"}


class YouTubeDownloadOptions(TypedDict, total=False):
    quiet: bool
    no_warnings: bool
    noplaylist: bool
    extract_flat: bool
    force_ipv4: bool
    socket_timeout: int
    retries: int
    fragment_retries: int
    max_filesize: int
    format: str
    merge_output_format: str
    outtmpl: str
    cookiefile: str


class MediaError(RuntimeError):
    pass


@dataclass(frozen=True)
class GifResult:
    gif_id: str
    title: str
    video_url: str


class KlipyService:
    def __init__(self, api_key: str, customer_id: str, store: HangoutStore):
        self.api_key = api_key
        self.customer_id = customer_id
        self.store = store

    async def find_new_gif(self, query: str) -> GifResult:
        if not self.api_key:
            raise MediaError("Set KLIPY_API_KEY in .env to enable /gif and automatic memes.")
        since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        recently_used = await self.store.recent_gif_ids(since)
        endpoint = f"{KLIPY_API_BASE}/api/v1/{quote(self.api_key, safe='')}/gifs/search"
        timeout = aiohttp.ClientTimeout(total=15)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for page in range(1, 6):
                    params = {
                        "q": query,
                        "page": page,
                        "per_page": 8,
                        "customer_id": self.customer_id,
                        "locale": "bd",
                        "content_filter": "high",
                        "format_filter": "mp4",
                    }
                    async with session.get(endpoint, params=params) as response:
                        if response.status != 200:
                            raise MediaError(f"KLIPY search failed with HTTP {response.status}.")
                        payload = await response.json()
                    if not isinstance(payload, dict):
                        raise MediaError("KLIPY returned an unexpected response shape.")
                    if not payload.get("result"):
                        raise MediaError("KLIPY returned an unsuccessful search response.")
                    response_data = payload.get("data", {})
                    if not isinstance(response_data, dict):
                        raise MediaError("KLIPY returned an unexpected GIF result shape.")
                    results = response_data.get("data", [])
                    if not isinstance(results, list):
                        raise MediaError("KLIPY returned an unexpected GIF result shape.")
                    for item in results:
                        if not isinstance(item, dict):
                            raise MediaError("KLIPY returned an unexpected GIF item.")
                        gif_id = str(item.get("id") or item.get("slug") or "")
                        video_url = self._mp4_url(item)
                        if gif_id and video_url and gif_id not in recently_used:
                            return GifResult(
                                gif_id,
                                str(item.get("title") or "GIF"),
                                video_url,
                            )
                    if len(results) < 8:
                        break
        except MediaError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            logging.warning("KLIPY request failed: %s", type(error).__name__)
            raise MediaError("KLIPY could not be reached. Try again later.") from error
        raise MediaError(
            "No unused KLIPY GIF with a video rendition was found in the first five result pages."
        )

    async def download_mp4(self, url: str, destination: Path) -> None:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "static.klipy.com"
            or not parsed.path.lower().endswith(".mp4")
        ):
            raise MediaError("KLIPY returned an invalid animation video URL.")

        timeout = aiohttp.ClientTimeout(total=15)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as response:
                    if response.status != 200:
                        raise MediaError(
                            f"KLIPY animation download failed with HTTP {response.status}."
                        )
                    length = response.headers.get("Content-Length")
                    if length and int(length) > MAX_KLIPY_VIDEO_BYTES:
                        raise MediaError("KLIPY animation exceeds the 20 MiB upload limit.")
                    chunks = []
                    size = 0
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        size += len(chunk)
                        if size > MAX_KLIPY_VIDEO_BYTES:
                            raise MediaError("KLIPY animation exceeds the 20 MiB upload limit.")
                        chunks.append(chunk)
            if not chunks:
                raise MediaError("KLIPY returned an empty animation video.")
            await aiofiles.os.makedirs(str(destination.parent), exist_ok=True)
            async with aiofiles.open(destination, "wb") as file:
                await file.write(b"".join(chunks))
        except MediaError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as error:
            logging.warning("KLIPY video download failed: %s", type(error).__name__)
            raise MediaError("KLIPY animation could not be downloaded.") from error

    @staticmethod
    def _gif_url(item: dict) -> str:
        return KlipyService._file_url(item, "gif")

    @staticmethod
    def _mp4_url(item: dict) -> str:
        return KlipyService._file_url(item, "mp4")

    @staticmethod
    def _file_url(item: dict, format_name: str) -> str:
        files = item.get("file", {})
        if not isinstance(files, dict):
            return ""
        for size in ("md", "sm", "hd"):
            size_data = files.get(size, {})
            if not isinstance(size_data, dict):
                continue
            file_data = size_data.get(format_name, {})
            if not isinstance(file_data, dict):
                continue
            candidate = file_data.get("url")
            if isinstance(candidate, str) and urlsplit(candidate).scheme == "https":
                return candidate
        return ""


class YouTubeService:
    def __init__(self, settings: HangoutSettings):
        self.max_duration = settings.youtube_max_duration_seconds
        self.max_bytes = settings.youtube_max_file_bytes
        self.cookie_file = settings.youtube_cookie_file

    async def search(self, query: str) -> list[dict[str, str]]:
        try:
            return await asyncio.to_thread(self._search, query)
        except DownloadError as error:
            logging.info("yt-dlp YouTube search failed: %s", error.msg)
            raise MediaError(
                "YouTube search failed. Try another query or paste a YouTube link."
            ) from error

    async def send_or_link(self, url: str, app, thread_id: int | None = None) -> None:
        if not self._is_allowed_url(url):
            await self._send_text(app, "Use a public HTTPS YouTube link.", thread_id)
            return
        async with aiofiles.tempfile.TemporaryDirectory(
            prefix="ml-hangout-video-",
        ) as temp_dir:
            requires_signin_verification = False
            try:
                path = await asyncio.to_thread(self._download_if_small, url, Path(temp_dir))
            except DownloadError as error:
                requires_signin_verification = self._requires_signin_verification(
                    error.msg
                )
                if requires_signin_verification:
                    logging.info(
                        "YouTube requires sign-in verification; sending the original link."
                    )
                else:
                    logging.info("yt-dlp could not download clip: %s", error.msg)
                path = None
            if path is None:
                if requires_signin_verification:
                    fallback = (
                        "YouTube requires sign-in verification to fetch that clip. "
                        f"Open the original video in YouTube: {url}"
                    )
                else:
                    fallback = (
                        "That clip is too long, too large, or couldn't be downloaded. "
                        f"Watch it here: {url}"
                    )
                await self._send_text(
                    app,
                    fallback,
                    thread_id,
                )
                return
            if thread_id is None:
                await app.send_video(path)
            else:
                await app.send_video(path, thread_id=thread_id)

    def _search(self, query: str) -> list[dict[str, str]]:
        options: YouTubeDownloadOptions = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "force_ipv4": True,
            "socket_timeout": 15,
            "retries": 0,
        }
        with ExitStack() as stack:
            if self.cookie_file is not None:
                cookie_dir = Path(
                    stack.enter_context(
                        tempfile.TemporaryDirectory(prefix="ml-youtube-search-")
                    )
                )
                options["cookiefile"] = str(
                    self._copy_cookie_file(self.cookie_file, cookie_dir)
                )
            with YoutubeDL(options) as downloader:  # type: ignore[reportArgumentType]
                metadata = downloader.extract_info(f"ytsearch4:{query}", download=False)
        if not isinstance(metadata, dict) or not isinstance(metadata.get("entries"), list):
            return []

        results = []
        for entry in metadata["entries"]:
            if len(results) == 4:
                break
            if not isinstance(entry, dict):
                continue
            url = entry.get("webpage_url") or entry.get("url")
            if not isinstance(url, str) or not self._is_allowed_url(url):
                continue
            title = entry.get("title")
            title = " ".join(title.split()) if isinstance(title, str) else "Untitled video"
            results.append({"title": title[:120], "url": url})
        return results

    @staticmethod
    def _requires_signin_verification(error_message: str) -> bool:
        normalized = error_message.casefold().replace("’", "'")
        return (
            "sign in to confirm" in normalized
            or "confirm you're not a bot" in normalized
        )

    @staticmethod
    async def _send_text(app, text: str, thread_id: int | None) -> None:
        if thread_id is None:
            await app.send_text(text)
        else:
            await app.send_text(text, thread_id=thread_id)

    @staticmethod
    def _copy_cookie_file(source: Path, directory: Path) -> Path:
        destination = directory / "cookies.txt"
        shutil.copyfile(source, destination)
        return destination

    def _download_if_small(self, url: str, directory: Path) -> Path | None:
        options: YouTubeDownloadOptions = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "force_ipv4": True,
            "socket_timeout": 15,
            "retries": 0,
            "fragment_retries": 0,
            "max_filesize": self.max_bytes,
            "format": "bestvideo[ext=mp4][vcodec^=avc1][height<=480]+"
            "bestaudio[ext=m4a]/best[ext=mp4][vcodec^=avc1][height<=480]",
            "merge_output_format": "mp4",
            "outtmpl": str(directory / "%(id)s.%(ext)s"),
        }
        if self.cookie_file is not None:
            options["cookiefile"] = str(
                self._copy_cookie_file(self.cookie_file, directory)
            )
        with YoutubeDL(options) as downloader:  # type: ignore[reportArgumentType]
            metadata = downloader.extract_info(url, download=False)
            if not isinstance(metadata, dict):
                return None
            duration = metadata.get("duration")
            estimated_size = metadata.get("filesize") or metadata.get("filesize_approx")
            if duration is None or duration > self.max_duration:
                return None
            if estimated_size is not None and estimated_size > self.max_bytes:
                return None
            downloaded = downloader.extract_info(url, download=True)
            if not isinstance(downloaded, dict):
                return None
            codec = downloaded.get("vcodec", "")
            if codec and not codec.startswith("avc1"):
                return None
        candidates = sorted(directory.glob("*.mp4"))
        if len(candidates) != 1 or candidates[0].stat().st_size > self.max_bytes:
            return None
        return candidates[0]

    @staticmethod
    def _is_allowed_url(url: str) -> bool:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return False
        return (
            parsed.scheme == "https"
            and parsed.hostname is not None
            and parsed.hostname.lower() in YOUTUBE_HOSTS
            and port in (None, 443)
            and parsed.username is None
            and parsed.password is None
        )
