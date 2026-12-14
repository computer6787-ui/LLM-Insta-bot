import hmac
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from bot.mobile_hangout.config import HangoutSettings
from bot.mobile_hangout.control import ControlQueue
from bot.mobile_hangout.storage import HangoutStore


ROOT = Path(__file__).resolve().parent
SESSION_SECONDS = 4 * 60 * 60
MAX_BODY_BYTES = 16 * 1024


class BotSupervisor:
    def __init__(self, root: Path = ROOT):
        self.root = root
        self._lock = threading.Lock()
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        with self._lock:
            if self.process is not None and self.process.poll() is None:
                return
            flags = (
                subprocess.CREATE_NEW_PROCESS_GROUP
                if os.name == "nt"
                else 0
            )
            self.process = subprocess.Popen(
                [sys.executable, str(self.root / "main.py")],
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            logging.info("Started bot process pid=%s.", self.process.pid)

    def stop(self) -> None:
        with self._lock:
            process = self.process
            if process is None or process.poll() is not None:
                return
            try:
                if os.name == "nt":
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.send_signal(signal.SIGINT)
                process.wait(timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            logging.info("Stopped bot process pid=%s.", process.pid)

    def status(self) -> dict[str, object]:
        process = self.process
        running = process is not None and process.poll() is None
        return {
            "running": running,
            "pid": process.pid if running and process else None,
        }


class ControlApplication:
    def __init__(
        self,
        *,
        supervisor: BotSupervisor,
        store: HangoutStore,
        queue: ControlQueue,
        admin_username: str,
        admin_password: str,
        allowed_origin: str,
        log_path: Path,
    ):
        self.supervisor = supervisor
        self.store = store
        self.queue = queue
        self.admin_username = admin_username
        self.admin_password = admin_password
        self.allowed_origin = allowed_origin.rstrip("/")
        self.log_path = log_path
        self.sessions: dict[str, float] = {}
        self.login_attempts: dict[str, list[float]] = {}
        self.lock = threading.Lock()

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
            store=HangoutStore(settings.database_path, settings.database_url),
            queue=ControlQueue(
                settings.database_path.parent / "control.sqlite3",
                settings.database_url,
            ),
            admin_username=username,
            admin_password=password,
            allowed_origin=origin,
            log_path=log_path,
        )

    def valid_login(self, username: str, password: str, remote: str) -> str | None:
        now = time.monotonic()
        with self.lock:
            attempts = [stamp for stamp in self.login_attempts.get(remote, []) if now - stamp < 60]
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
        with self.lock:
            self.sessions[token] = now + SESSION_SECONDS
        return token

    def valid_session(self, token: str) -> bool:
        now = time.monotonic()
        with self.lock:
            expiry = self.sessions.get(token)
            if expiry is None or expiry <= now:
                self.sessions.pop(token, None)
                return False
            return True

    def revoke_session(self, token: str) -> None:
        with self.lock:
            self.sessions.pop(token, None)

    def logs(self, limit: int = 150) -> list[str]:
        if not self.log_path.is_file():
            return []
        try:
            with self.log_path.open("rb") as log_file:
                log_file.seek(0, os.SEEK_END)
                size = log_file.tell()
                log_file.seek(max(0, size - 64 * 1024))
                lines = log_file.read().decode("utf-8", errors="replace").splitlines()
            return lines[-max(1, min(limit, 200)):]
        except OSError:
            logging.exception("Could not read the configured bot log file.")
            return []

    def status(self) -> dict[str, object]:
        muted_until = self.store.get_state("auto_muted_until", "") or ""
        is_muted = muted_until == "permanent"
        if muted_until and not is_muted:
            try:
                is_muted = datetime.fromisoformat(muted_until) > datetime.now(timezone.utc)
            except ValueError:
                self.store.set_state("auto_muted_until", "")
                muted_until = ""
        return {
            **self.supervisor.status(),
            "muted": is_muted,
            "muted_until": muted_until,
            "messages": self.queue.recent(10),
            "logs": self.logs(),
        }


def make_handler(app: ControlApplication):
    class ControlHandler(BaseHTTPRequestHandler):
        server_version = "HangoutControl/1.0"

        def log_message(self, format_string: str, *args) -> None:
            logging.info("Control API %s - %s", self.address_string(), format_string % args)

        def _headers(self, status: int, length: int, content_type: str = "application/json") -> None:
            origin = self.headers.get("Origin", "").rstrip("/")
            self.send_response(status)
            if origin and hmac.compare_digest(origin, app.allowed_origin):
                self.send_header("Access-Control-Allow-Origin", app.allowed_origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.end_headers()

        def _json(self, status: int, payload: dict[str, object]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._headers(status, len(body))
            self.wfile.write(body)

        def _body(self) -> dict[str, object] | None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            if length <= 0 or length > MAX_BODY_BYTES:
                return None
            try:
                payload = json.loads(self.rfile.read(length))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None
            return payload if isinstance(payload, dict) else None

        def _authorized(self) -> bool:
            scheme, _, token = self.headers.get("Authorization", "").partition(" ")
            if scheme.casefold() != "bearer" or not app.valid_session(token):
                self._json(401, {"error": "Login required."})
                return False
            return True

        def do_OPTIONS(self) -> None:
            origin = self.headers.get("Origin", "").rstrip("/")
            if not origin or not hmac.compare_digest(origin, app.allowed_origin):
                self._json(403, {"error": "Origin not allowed."})
                return
            self._headers(204, 0)

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            body = self._body()
            if body is None:
                self._json(400, {"error": "Invalid JSON request."})
                return
            if path == "/api/login":
                username = body.get("username")
                password = body.get("password")
                if not isinstance(username, str) or not isinstance(password, str):
                    self._json(400, {"error": "Username and password are required."})
                    return
                token = app.valid_login(username, password, self.client_address[0])
                if token is None:
                    self._json(401, {"error": "Login failed or rate limit reached."})
                    return
                self._json(200, {"token": token, "expires_in": SESSION_SECONDS})
                return
            if not self._authorized():
                return
            if path == "/api/logout":
                _, _, token = self.headers.get("Authorization", "").partition(" ")
                app.revoke_session(token)
                self._json(200, {"ok": True})
                return
            if path == "/api/bot":
                action = body.get("action")
                if action == "start":
                    app.supervisor.start()
                elif action == "stop":
                    app.supervisor.stop()
                elif action == "restart":
                    app.supervisor.stop()
                    app.supervisor.start()
                else:
                    self._json(400, {"error": "Action must be start, stop, or restart."})
                    return
                self._json(200, app.supervisor.status())
                return
            if path == "/api/mute":
                muted = body.get("muted")
                if not isinstance(muted, bool):
                    self._json(400, {"error": "Muted must be true or false."})
                    return
                app.store.set_state(
                    "auto_muted_until",
                    "permanent" if muted else "",
                )
                self._json(200, {"muted": muted})
                return
            if path == "/api/message":
                text = body.get("text")
                if not isinstance(text, str) or not text.strip() or len(text.strip()) > 900:
                    self._json(400, {"error": "Message must be 1–900 characters."})
                    return
                message_id = app.queue.enqueue(text.strip())
                self._json(202, {"id": message_id, "status": "pending"})
                return
            if path == "/api/message/retry":
                message_id = body.get("id")
                if type(message_id) is not int or message_id <= 0:
                    self._json(400, {"error": "A valid message id is required."})
                    return
                if not app.queue.retry(message_id):
                    self._json(409, {"error": "Only failed messages can be retried."})
                    return
                self._json(202, {"id": message_id, "status": "pending"})
                return
            self._json(404, {"error": "Not found."})

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/healthz":
                body = b"ok"
                self._headers(200, len(body), "text/plain; charset=utf-8")
                self.wfile.write(body)
                return
            if path in {"/", "/index.html"}:
                body = (ROOT / "web" / "index.html").read_bytes()
                self._headers(200, len(body), "text/html; charset=utf-8")
                self.wfile.write(body)
                return
            if path != "/api/status":
                self._json(404, {"error": "Not found."})
                return
            if self._authorized():
                self._json(200, app.status())

    return ControlHandler


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    app = ControlApplication.from_env()
    port = int(os.getenv("PORT", os.getenv("CONTROL_SERVER_PORT", "8765")))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(app))
    server.daemon_threads = True
    app.supervisor.start()
    logging.info("Control dashboard and API listening on port %s.", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Control API stopping.")
    finally:
        server.server_close()
        app.supervisor.stop()


if __name__ == "__main__":
    main()
