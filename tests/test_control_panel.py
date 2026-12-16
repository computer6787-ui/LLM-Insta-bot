import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from aiohttp.test_utils import TestClient, TestServer

from control_server import ControlApplication, make_app


class FakeSupervisor:
    def __init__(self):
        self.running = False

    def status(self):
        return {"running": self.running, "pid": 4321 if self.running else None}

    async def start(self):
        self.running = True

    async def stop(self):
        self.running = False


class ControlPanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.supervisor = FakeSupervisor()
        self.origin = "https://squad-control.vercel.app"
        self.app = ControlApplication(
            supervisor=self.supervisor,
            mute_file=root / "auto_muted_until.txt",
            admin_username="admin",
            admin_password="password",
            allowed_origin=self.origin,
            log_path=root / "missing.log",
        )
        self.client = TestClient(TestServer(make_app(self.app)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp_dir.cleanup()

    async def request(
        self,
        path,
        *,
        method="GET",
        body=None,
        token=None,
    ) -> tuple[int, Any]:
        headers = {"Origin": self.origin}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        response = await self.client.request(
            method,
            path,
            json=body,
            headers=headers,
        )
        try:
            payload = await response.json()
        except (json.JSONDecodeError, ValueError):
            payload = await response.text()
        return response.status, payload

    async def test_control_endpoints_require_login_and_manage_bot_process(self):
        status, _ = await self.request("/api/status")
        self.assertEqual(status, 401)

        status, login = await self.request(
            "/api/login",
            method="POST",
            body={"username": "admin", "password": "password"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(login["expires_in"], 30 * 24 * 60 * 60)
        token = login["token"]

        status, started = await self.request(
            "/api/bot",
            method="POST",
            body={"action": "start"},
            token=token,
        )
        self.assertEqual(status, 200)
        self.assertTrue(started["running"])

        status, muted = await self.request(
            "/api/mute",
            method="POST",
            body={"muted": True},
            token=token,
        )
        self.assertEqual(status, 200)
        self.assertTrue(muted["muted"])
        self.assertEqual(self.app.mute_file.read_text(encoding="utf-8"), "permanent")

        status, snapshot = await self.request("/api/status", token=token)
        self.assertEqual(status, 200)
        self.assertTrue(snapshot["running"])
        self.assertTrue(snapshot["muted"])
        self.assertIn("logs", snapshot)
        self.assertNotIn("messages", snapshot)

        status, unmuted = await self.request(
            "/api/mute",
            method="POST",
            body={"muted": False},
            token=token,
        )
        self.assertEqual(status, 200)
        self.assertFalse(unmuted["muted"])
        self.assertEqual(self.app.mute_file.read_text(encoding="utf-8"), "")

        status, stopped = await self.request(
            "/api/bot",
            method="POST",
            body={"action": "stop"},
            token=token,
        )
        self.assertEqual(status, 200)
        self.assertFalse(stopped["running"])

        status, _ = await self.request(
            "/api/logout",
            method="POST",
            body={},
            token=token,
        )
        self.assertEqual(status, 200)
        status, _ = await self.request("/api/status", token=token)
        self.assertEqual(status, 401)

    async def test_database_backed_controls_are_removed(self):
        token = await self.app.valid_login("admin", "password", "test-client")
        self.assertIsNotNone(token)
        for path, body in (
            ("/api/message", {"text": "hello"}),
            ("/api/message/retry", {"id": 1}),
        ):
            status, _ = await self.request(
                path,
                method="POST",
                body=body,
                token=token,
            )
            self.assertEqual(status, 404)

    async def test_invalid_login_and_unconfigured_origins_are_rejected(self):
        status, _ = await self.request(
            "/api/login",
            method="POST",
            body={"username": "admin", "password": "wrong"},
        )
        self.assertEqual(status, 401)

        response = await self.client.options(
            "/api/status",
            headers={"Origin": "https://attacker.example"},
        )
        self.assertEqual(response.status, 403)
        self.assertEqual(await response.json(), {"error": "Origin not allowed."})

    async def test_dashboard_and_health_check_are_public_routes(self):
        response = await self.client.get("/")
        self.assertEqual(response.status, 200)
        self.assertIn(
            b"Sign in to your hosted Instagram bot",
            await response.read(),
        )
        self.assertNotIn(b"Send to squad", (await response.text()).encode())

        response = await self.client.get("/healthz")
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.text(), "ok")


if __name__ == "__main__":
    unittest.main()
