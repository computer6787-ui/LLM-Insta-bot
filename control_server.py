import asyncio
import hmac
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import aiofiles
import aiofiles.os
import aiofiles.ospath
from aiohttp import web
from dotenv import load_dotenv

from bot.mobile_hangout.config import HangoutSettings

ROOT = Path(__file__).resolve().parent
SESSION_SECONDS = 30 * 24 * 60 * 60
MAX_BODY_BYTES = 16 * 1024


class _Supervisor(Protocol):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    def status(self) -> dict[str, object]: ...


class BotSupervisor:
    def __init__(self, root: Path = ROOT):
        self.root = root
        self._lock = asyncio.Lock()
        self.process: asyncio.subprocess.Process | None = None

    async def start(self) -> None:
        async with self._lock:
            if self.process is not None and self.process.returncode is None:
                return
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            self.process = await asyncio.create_subprocess_exec(
                sys.executable,
                str(self.root / "main.py"),
                cwd=self.root,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=flags,
            )
            logging.info("Started bot process pid=%s.", self.process.pid)

    async def stop(self) -> None:
        async with self._lock:
            process = self.process
            if process is None or process.returncode is not None:
                return
            try:
                if os.name == "nt":
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.send_signal(signal.SIGINT)
                await asyncio.wait_for(process.wait(), timeout=20)
            except (OSError, asyncio.TimeoutError):
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
            logging.info("Stopped bot process pid=%s.", process.pid)

    def status(self) -> dict[str, object]:
        process = self.process
        running = process is not None and process.returncode is None
        return {
            "running": running,
            "pid": process.pid if running and process else None,
        }


class ControlApplication:
    def __init__(
        self,
        *,
        supervisor: _Supervisor,
        mute_file: Path,
        admin_username: str,
        admin_password: str,
        allowed_origin: str,
        log_path: Path,
    ):
        self.supervisor = supervisor
        self.mute_file = mute_file
        self.admin_username = admin_username
        self.admin_password = admin_password
        self.allowed_origin = allowed_origin.rstrip("/")
        self.log_path = log_path
        self.sessions: dict[str, float] = {}
        self.login_attempts: dict[str, list[float]] = {}
        self.lock = asyncio.Lock()

    @classmethod
    def from_env(cls) -> "ControlApplication":
        load_dotenv()
        username = os.getenv("CONTROL_ADMIN_USERNAME", "").strip()
        password = os.getenv("CONTROL_ADMIN_PASSWORD", "")
        origin = os.getenv("CONTROL_PANEL_ORIGIN", "").strip()
        if not username or not password:
            raise ValueError(
                "Set CONTROL_ADMIN_USERNAME and CONTROL_ADMIN_PASSWORD before starting the control server."
            )
        if len(password) < 12:
            raise ValueError("CONTROL_ADMIN_PASSWORD must be at least 12 characters.")
        if origin:
            parsed_origin = urlsplit(origin)
            if (
                parsed_origin.scheme != "https"
                or not parsed_origin.netloc
                or parsed_origin.path
                or parsed_origin.query
                or parsed_origin.fragment
            ):
                raise ValueError(
                    "If set, CONTROL_PANEL_ORIGIN must be the exact HTTPS dashboard origin."
                )
        settings = HangoutSettings.from_env()
        log_dir = Path(os.getenv("LOG_DIR", "logs"))
        if not log_dir.is_absolute():
            log_dir = ROOT / log_dir
        log_path = log_dir / os.getenv("LOG_FILE", "bot.log")
        return cls(
            supervisor=BotSupervisor(),
            mute_file=settings.database_path.parent / "auto_muted_until.txt",
            admin_username=username,
            admin_password=password,
            allowed_origin=origin,
            log_path=log_path,
        )

    async def valid_login(self, username: str, password: str, remote: str) -> str | None:
        now = asyncio.get_running_loop().time()
        async with self.lock:
            attempts = [
                stamp
                for stamp in self.login_attempts.get(remote, [])
                if now - stamp < 60
            ]
            self.login_attempts[remote] = attempts
            self.sessions = {
                session: expiry
                for session, expiry in self.sessions.items()
                if expiry > now
            }
            if len(attempts) >= 5:
                return None
            attempts.append(now)
        if not (
            hmac.compare_digest(username.encode("utf-8"), self.admin_username.encode("utf-8"))
            and hmac.compare_digest(password.encode("utf-8"), self.admin_password.encode("utf-8"))
        ):
            return None
        token = secrets.token_urlsafe(32)
        async with self.lock:
            self.sessions[token] = now + SESSION_SECONDS
        return token

    async def valid_session(self, token: str) -> bool:
        now = asyncio.get_running_loop().time()
        async with self.lock:
            expiry = self.sessions.get(token)
            if expiry is None or expiry <= now:
                self.sessions.pop(token, None)
                return False
            return True

    async def revoke_session(self, token: str) -> None:
        async with self.lock:
            self.sessions.pop(token, None)

    async def logs(self, limit: int = 150) -> list[str]:
        if not await aiofiles.ospath.exists(str(self.log_path)):
            return []
        try:
            async with aiofiles.open(self.log_path, "rb") as log_file:
                await log_file.seek(0, os.SEEK_END)
                size = await log_file.tell()
                await log_file.seek(max(0, size - 64 * 1024))
                lines = (await log_file.read()).decode(
                    "utf-8",
                    errors="replace",
                ).splitlines()
            return lines[-max(1, min(limit, 200)):]
        except OSError:
            logging.exception("Could not read the configured bot log file.")
            return []

    async def status(self) -> dict[str, object]:
        muted_until = ""
        if await aiofiles.ospath.exists(str(self.mute_file)):
            async with aiofiles.open(
                self.mute_file,
                "r",
                encoding="utf-8",
            ) as file:
                muted_until = (await file.read()).strip()
        muted = muted_until == "permanent"
        if muted_until and not muted:
            try:
                muted = datetime.fromisoformat(muted_until) > datetime.now(timezone.utc)
            except ValueError:
                logging.error("Ignoring invalid auto_muted_until value in local state.")
                await aiofiles.os.makedirs(str(self.mute_file.parent), exist_ok=True)
                async with aiofiles.open(
                    self.mute_file,
                    "w",
                    encoding="utf-8",
                ) as file:
                    await file.write("")
                muted_until = ""
        return {
            **self.supervisor.status(),
            "muted": muted,
            "muted_until": muted_until,
            "logs": await self.logs(),
        }


def make_app(app: ControlApplication) -> web.Application:
    application = web.Application(client_max_size=MAX_BODY_BYTES)

    def apply_headers(response: web.Response, request: web.Request) -> web.Response:
        origin = request.headers.get("Origin", "").rstrip("/")
        if origin and hmac.compare_digest(origin, app.allowed_origin):
            response.headers["Access-Control-Allow-Origin"] = app.allowed_origin
            response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Cache-Control"] = "no-store"
        return response

    def json_response(
        request: web.Request,
        status: int,
        payload: dict[str, object],
    ) -> web.Response:
        return apply_headers(web.json_response(payload, status=status), request)

    async def parse_body(request: web.Request) -> dict[str, object] | None:
        try:
            payload = json.loads(await request.read())
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError, web.HTTPRequestEntityTooLarge):
            return None
        return payload if isinstance(payload, dict) else None

    async def authorized(request: web.Request) -> str | None:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.casefold() == "bearer" and await app.valid_session(token):
            return token
        return None

    async def handler(request: web.Request) -> web.StreamResponse:
        path = request.path
        if request.method == "OPTIONS":
            origin = request.headers.get("Origin", "").rstrip("/")
            if not origin or not hmac.compare_digest(origin, app.allowed_origin):
                return json_response(request, 403, {"error": "Origin not allowed."})
            return apply_headers(web.Response(status=204), request)

        if request.method == "GET":
            if path in {"/", "/index.html"}:
                async with aiofiles.open(ROOT / "web" / "index.html", "rb") as file:
                    body = await file.read()
                response = web.Response(
                    body=body,
                    content_type="text/html",
                    charset="utf-8",
                )
                return apply_headers(response, request)
            if path == "/healthz":
                return apply_headers(
                    web.Response(text="ok", content_type="text/plain", charset="utf-8"),
                    request,
                )
            if path != "/api/status":
                return json_response(request, 404, {"error": "Not found."})
            if await authorized(request) is None:
                return json_response(request, 401, {"error": "Login required."})
            return json_response(request, 200, await app.status())

        if request.method != "POST":
            return json_response(request, 404, {"error": "Not found."})

        body = await parse_body(request)
        if body is None:
            return json_response(request, 400, {"error": "Invalid JSON request."})
        if path == "/api/login":
            username = body.get("username")
            password = body.get("password")
            if not isinstance(username, str) or not isinstance(password, str):
                return json_response(
                    request,
                    400,
                    {"error": "Username and password are required."},
                )
            token = await app.valid_login(
                username,
                password,
                request.remote or "",
            )
            if token is None:
                return json_response(
                    request,
                    401,
                    {"error": "Login failed or rate limit reached."},
                )
            return json_response(
                request,
                200,
                {"token": token, "expires_in": SESSION_SECONDS},
            )

        token = await authorized(request)
        if token is None:
            return json_response(request, 401, {"error": "Login required."})
        if path == "/api/logout":
            await app.revoke_session(token)
            return json_response(request, 200, {"ok": True})
        if path == "/api/bot":
            action = body.get("action")
            if action == "start":
                await app.supervisor.start()
            elif action == "stop":
                await app.supervisor.stop()
            elif action == "restart":
                await app.supervisor.stop()
                await app.supervisor.start()
            else:
                return json_response(
                    request,
                    400,
                    {"error": "Action must be start, stop, or restart."},
                )
            return json_response(request, 200, app.supervisor.status())
        if path == "/api/mute":
            muted = body.get("muted")
            if not isinstance(muted, bool):
                return json_response(request, 400, {"error": "Muted must be true or false."})
            await aiofiles.os.makedirs(str(app.mute_file.parent), exist_ok=True)
            async with aiofiles.open(
                app.mute_file,
                "w",
                encoding="utf-8",
            ) as file:
                await file.write("permanent" if muted else "")
            return json_response(request, 200, {"muted": muted})
        return json_response(request, 404, {"error": "Not found."})

    application.router.add_route("*", "/", handler)
    application.router.add_route("*", "/{tail:.*}", handler)

    async def lifecycle(_: web.Application):
        await app.supervisor.start()
        try:
            yield
        finally:
            await app.supervisor.stop()

    application.cleanup_ctx.append(lifecycle)
    return application


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    app = ControlApplication.from_env()
    port = int(os.getenv("PORT", os.getenv("CONTROL_SERVER_PORT", "8765")))
    web.run_app(make_app(app), host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
