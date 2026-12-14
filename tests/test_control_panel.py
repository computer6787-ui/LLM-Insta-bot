import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from bot.mobile_hangout.control import ControlQueue
from control_server import ControlApplication, make_handler


class FakeStore:
    def __init__(self):
        self.values = {}

    def get_state(self, key, default=None):
        return self.values.get(key, default)

    def set_state(self, key, value):
        self.values[key] = value


class FakeSupervisor:
    def __init__(self):
        self.running = False

    def status(self):
        return {"running": self.running, "pid": 4321 if self.running else None}

    def start(self):
        self.running = True

    def stop(self):
        self.running = False


class FakeQueueCursor:
    def __init__(self, row=None, rowcount=1):
        self.row = row
        self.rowcount = rowcount

    def fetchone(self):
        return self.row


class FakePostgresQueueConnection:
    def __init__(self):
        self.queries = []

    def execute(self, query, parameters=()):
        self.queries.append((query, parameters))
        if query.startswith("SELECT"):
            return FakeQueueCursor({"id": 7, "text": "hello"})
        return FakeQueueCursor(rowcount=1)


class ControlPanelTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.queue = ControlQueue(root / "control.sqlite3")
        self.supervisor = FakeSupervisor()
        self.store = FakeStore()
        self.origin = "https://squad-control.vercel.app"
        self.app = ControlApplication(
            supervisor=self.supervisor,
            store=self.store,
            queue=self.queue,
            admin_username="admin",
            admin_password="password",
            allowed_origin=self.origin,
            log_path=root / "missing.log",
        )
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.app),
        )
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp_dir.cleanup()

    def request(self, path, *, method="GET", body=None, token=None):
        headers = {"Origin": self.origin}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(
            f"{self.base_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as error:
            with error:
                return error.code, json.loads(error.read())
        with response:
            return response.status, json.loads(response.read() or b"{}")

    def test_control_endpoints_require_login_and_support_panel_actions(self):
        status, _ = self.request("/api/status")
        self.assertEqual(status, 401)

        status, login = self.request(
            "/api/login",
            method="POST",
            body={"username": "admin", "password": "password"},
        )
        self.assertEqual(status, 200)
        token = login["token"]

        status, started = self.request(
            "/api/bot",
            method="POST",
            body={"action": "start"},
            token=token,
        )
        self.assertEqual(status, 200)
        self.assertTrue(started["running"])

        status, muted = self.request(
            "/api/mute",
            method="POST",
            body={"muted": True},
            token=token,
        )
        self.assertEqual(status, 200)
        self.assertTrue(muted["muted"])
        self.assertEqual(self.store.get_state("auto_muted_until"), "permanent")

        status, queued = self.request(
            "/api/message",
            method="POST",
            body={"text": "Queue up, team!"},
            token=token,
        )
        self.assertEqual(status, 202)
        self.assertEqual(queued["status"], "pending")
        self.assertEqual(self.queue.recent(1)[0]["text"], "Queue up, team!")

        status, snapshot = self.request("/api/status", token=token)
        self.assertEqual(status, 200)
        self.assertTrue(snapshot["running"])
        self.assertTrue(snapshot["muted"])
        message_id, _ = self.queue.claim_next()
        self.queue.mark_failed(message_id, "temporary failure")
        status, retried = self.request(
            "/api/message/retry",
            method="POST",
            body={"id": message_id},
            token=token,
        )
        self.assertEqual(status, 202)
        self.assertEqual(retried["status"], "pending")

        status, unmuted = self.request(
            "/api/mute",
            method="POST",
            body={"muted": False},
            token=token,
        )
        self.assertEqual(status, 200)
        self.assertFalse(unmuted["muted"])

        status, stopped = self.request(
            "/api/bot",
            method="POST",
            body={"action": "stop"},
            token=token,
        )
        self.assertEqual(status, 200)
        self.assertFalse(stopped["running"])

        status, _ = self.request(
            "/api/logout",
            method="POST",
            body={},
            token=token,
        )
        self.assertEqual(status, 200)
        status, _ = self.request("/api/status", token=token)
        self.assertEqual(status, 401)

    def test_invalid_login_and_bad_message_are_rejected(self):
        status, _ = self.request(
            "/api/login",
            method="POST",
            body={"username": "admin", "password": "wrong"},
        )
        self.assertEqual(status, 401)

        token = self.app.valid_login("admin", "password", "test-client")
        self.assertIsNotNone(token)
        status, _ = self.request(
            "/api/message",
            method="POST",
            body={"text": " "},
            token=token,
        )
        self.assertEqual(status, 400)

    def test_queue_tracks_send_success_and_failure(self):
        message_id = self.queue.enqueue("hello")
        self.assertEqual(self.queue.claim_next(), (message_id, "hello"))
        self.queue.mark_sent(message_id)
        self.assertEqual(self.queue.recent(1)[0]["status"], "sent")

        failed_id = self.queue.enqueue("failed message")
        self.queue.claim_next()
        self.queue.mark_failed(failed_id, "network issue")
        failed = self.queue.recent(1)[0]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "network issue")
        self.assertEqual(self.queue.recover_interrupted(), 0)
        self.assertTrue(self.queue.retry(failed_id))
        self.assertEqual(self.queue.claim_next(), (failed_id, "failed message"))
        self.queue.mark_sent(failed_id)
        recovered_id = self.queue.enqueue("interrupted send")
        self.assertEqual(self.queue.claim_next(), (recovered_id, "interrupted send"))
        self.assertEqual(self.queue.recover_interrupted(), 1)
        recovered = self.queue.recent(1)[0]
        self.assertEqual(recovered["status"], "failed")
        self.assertIn("status is unknown", recovered["error"])

    def test_only_one_worker_can_claim_a_pending_message(self):
        message_id = self.queue.enqueue("one time claim")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.queue.claim_next(), range(8)))

        claims = [result for result in results if result is not None]
        self.assertEqual(claims, [(message_id, "one time claim")])

    def test_postgres_queue_claim_uses_skip_locked_without_sqlite_transaction(self):
        connection = FakePostgresQueueConnection()
        self.queue.database.is_postgres = True

        @contextmanager
        def fake_connection():
            yield connection

        self.queue._connection = fake_connection
        self.assertEqual(self.queue.claim_next(), (7, "hello"))
        self.assertIn("FOR UPDATE SKIP LOCKED", connection.queries[0][0])
        self.assertNotIn("BEGIN IMMEDIATE", [query for query, _ in connection.queries])

    def test_preflight_rejects_unconfigured_web_origins(self):
        request = Request(
            f"{self.base_url}/api/status",
            headers={"Origin": "https://attacker.example"},
            method="OPTIONS",
        )
        with self.assertRaises(HTTPError) as raised:
            urlopen(request, timeout=3)
        self.assertEqual(raised.exception.code, 403)
        raised.exception.close()

    def test_dashboard_and_health_check_are_public_same_origin_routes(self):
        with urlopen(f"{self.base_url}/", timeout=3) as response:
            self.assertEqual(response.status, 200)
            self.assertIn(b"Sign in to your hosted Instagram bot", response.read())

        with urlopen(f"{self.base_url}/healthz", timeout=3) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), b"ok")


if __name__ == "__main__":
    unittest.main()
