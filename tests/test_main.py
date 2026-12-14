import asyncio
import unittest
from unittest.mock import patch

import main


class MainTests(unittest.TestCase):
    @staticmethod
    async def _noop() -> None:
        return None

    def test_windows_uses_selector_loop_factory_on_python_312_or_newer(self):
        coroutine = self._noop()
        try:
            with (
                patch.object(main.sys, "platform", "win32"),
                patch.object(main.sys, "version_info", (3, 14)),
                patch.object(main.asyncio, "run") as run,
            ):
                main._run_async(coroutine)

            run.assert_called_once_with(
                coroutine,
                loop_factory=asyncio.SelectorEventLoop,
            )
        finally:
            coroutine.close()

    def test_windows_runner_creates_a_selector_event_loop(self):
        loops = []

        async def capture_loop() -> None:
            loops.append(asyncio.get_running_loop())

        with patch.object(main.sys, "platform", "win32"):
            main._run_async(capture_loop())

        self.assertEqual(len(loops), 1)
        self.assertIsInstance(loops[0], asyncio.SelectorEventLoop)

    def test_windows_uses_selector_policy_on_python_311(self):
        coroutine = self._noop()
        policy = object()
        try:
            with (
                patch.object(main.sys, "platform", "win32"),
                patch.object(main.sys, "version_info", (3, 11)),
                patch.dict(
                    main.asyncio.__dict__,
                    {"WindowsSelectorEventLoopPolicy": lambda: policy},
                ),
                patch.object(main.asyncio, "set_event_loop_policy") as set_policy,
                patch.object(main.asyncio, "run") as run,
            ):
                main._run_async(coroutine)

            set_policy.assert_called_once_with(policy)
            run.assert_called_once_with(coroutine)
        finally:
            coroutine.close()
