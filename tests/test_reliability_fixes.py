"""Session renewal, final-frame recovery, missed alarms, host checks and the watchdog heartbeat."""
import asyncio
import os
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import auto_off
from app import allowed_host, error_text, create_app
from auto_off import AutoOff
from devices import DemoAdapter, LightConnectionError, TapoNativeAdapter, native_error_detail
from diagnostics import systemd_notify
from sunrise import DEFAULT, Engine, windows

UTC = timezone.utc


class SessionRenewalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.adapter = TapoNativeAdapter(["192.168.1.10"], "account", "secret")
        self.adapter._rediscover = AsyncMock()
        self.sessions = []
        self.online = True
        def client_factory(*args, **kwargs):
            async def connect(host):
                if not self.online:
                    raise OSError("Network is unreachable")
                lamp = SimpleNamespace(get_device_info=AsyncMock(return_value=SimpleNamespace(
                    model="L535", nickname="Lamp", mac="001122334455")), set=Mock(), off=AsyncMock())
                self.sessions.append(lamp)
                return lamp
            return SimpleNamespace(l535=AsyncMock(side_effect=connect))
        self.sdk = patch("tapo.ApiClient", side_effect=client_factory)
        self.sdk.start()

    async def asyncTearDown(self):
        await self.adapter.close()
        self.sdk.stop()

    async def test_stale_session_is_renewed_without_marking_the_lamp_unavailable(self):
        await self.adapter.connect()
        generation = self.adapter.generation
        self.sessions[0].get_device_info.side_effect = Exception("Tapo(SessionTimeout)")
        with self.assertLogs("daybreak", "INFO") as logs:
            await self.adapter.maintain_connections(check_healthy=True)
        self.assertEqual(len(self.sessions), 2)
        entry = self.adapter.entries[0]
        self.assertIs(entry.device, self.sessions[1])
        self.assertEqual((entry.failures, entry.renewals, self.adapter.failed_targets), (0, 1, []))
        self.assertGreater(self.adapter.generation, generation)
        text = "\n".join(logs.output)
        self.assertIn("lamp_session_renewed", text)
        self.assertNotIn("lamp_unavailable", text)
        self.assertNotIn("lamp_connected", text)
        # A second renewal within the hour, same cause, stays out of the log.
        self.sessions[1].get_device_info.side_effect = Exception("Tapo(SessionTimeout)")
        with self.assertNoLogs("daybreak", "INFO"):
            await self.adapter.maintain_connections(check_healthy=True)
        self.assertEqual(entry.renewals, 2)

    async def test_failed_renewal_still_reports_the_lamp(self):
        await self.adapter.connect()
        self.sessions[0].get_device_info.side_effect = Exception("boom")
        self.online = False
        with self.assertLogs("daybreak", "WARNING") as logs:
            await self.adapter.maintain_connections(check_healthy=True)
        self.assertEqual(self.adapter.failed_targets, ["Lamp"])
        self.assertIn("detail=OSError:Network_is_unreachable", logs.output[0])

    async def test_authentication_failure_is_not_retried_in_place(self):
        await self.adapter.connect()
        self.sessions[0].get_device_info.side_effect = Exception("TPAP_CREDENTIALS rejected")
        await self.adapter.maintain_connections(check_healthy=True)
        self.assertEqual(len(self.sessions), 1)
        self.assertTrue(self.adapter.entries[0].blocked)

    def test_error_detail_is_short_and_drops_tokens(self):
        detail = native_error_detail(Exception("Http(http://192.168.1.5/app?token=abcdef0123456789abcdef) failed\n'x'"))
        self.assertEqual(detail, "Exception:Http(http:192.168.1.5app")
        long_token = native_error_detail(ValueError("key QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo= rejected"))
        self.assertEqual(long_token, "ValueError:key_~_rejected")
        self.assertLessEqual(len(native_error_detail(Exception("x" * 5 + " y" * 500))), 100)
        self.assertEqual(native_error_detail(Exception("")), "Exception:-")


class FinalFrameTests(unittest.IsolatedAsyncioTestCase):
    async def run_with(self, results):
        with tempfile.TemporaryDirectory() as folder:
            adapter = DemoAdapter()
            adapter.targets = ["A", "B"]
            adapter.submit = AsyncMock()
            adapter.finish_delivery = AsyncMock(side_effect=results)
            adapter.cancel_delivery = AsyncMock()
            engine = Engine(Path(folder) / "alarm.json", adapter, sleep=AsyncMock())
            engine.final_retry_interval = 20
            await engine.start(seconds=30)
            engine.task.get_coro  # the run task exists
            with patch.object(engine, "monotonic", side_effect=lambda c=iter(range(0, 100000, 40)): next(c)):
                await engine.task
            return engine, adapter

    async def test_lamp_missing_at_the_end_gets_the_final_setting(self):
        engine, adapter = await self.run_with([["B"], []])
        self.assertEqual(engine.state["status"], "complete")
        self.assertEqual(adapter.finish_delivery.await_count, 2)
        self.assertEqual(engine.features.value["history"][-1]["status"], "complete")

    async def test_lamp_that_stays_away_is_still_reported(self):
        engine, adapter = await self.run_with([["B"], ["B"], ["B"], ["B"], ["B"], ["B"]])
        self.assertEqual(engine.state["status"], "partial")
        self.assertEqual(engine.state["failed_targets"], ["B"])
        self.assertLessEqual(adapter.finish_delivery.await_count, 4)


class MissedAlarmTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "alarm.json"
        self.wake = datetime(2026, 11, 11, 10, 45, tzinfo=UTC)  # Wednesday 04:45 in Chicago
        self.now = self.wake + timedelta(hours=2)
        engine = Engine(self.path, DemoAdapter(), clock=lambda: self.now)
        engine.update_config({**DEFAULT, "enabled": True, "wake_time": "04:45", "days": list(range(7))})

    def tearDown(self):
        self.temp.cleanup()

    def saved_at(self, moment):
        os.utime(self.path, (moment.timestamp(), moment.timestamp()))

    async def restart(self):
        engine = Engine(self.path, DemoAdapter(), clock=lambda: self.now)
        await engine.tick()
        return engine

    async def test_alarm_that_passed_while_down_is_recorded_once(self):
        self.saved_at(self.wake - timedelta(days=1))
        engine = await self.restart()
        key = next(k for _, wake, k in windows(engine.config, self.now) if wake == self.wake)
        self.assertIn(key, engine.finished)
        self.assertIn("missed", engine.state["error"])
        self.assertEqual(engine.features.value["history"][-1]["status"], "error")
        again = await self.restart()
        self.assertEqual(len(again.features.value["history"]), 1)
        self.assertIsNone(again.state["error"])

    async def test_settings_changed_after_the_window_are_not_a_missed_alarm(self):
        self.saved_at(self.wake + timedelta(minutes=30))
        engine = await self.restart()
        self.assertEqual((engine.finished, engine.features.value["history"]), ([], []))

    async def test_old_and_skipped_and_disabled_alarms_are_ignored(self):
        self.saved_at(self.wake - timedelta(days=3))
        self.now = self.wake + timedelta(hours=13)
        self.assertEqual((await self.restart()).finished, [])
        self.now = self.wake + timedelta(hours=2)
        engine = Engine(self.path, DemoAdapter(), clock=lambda: self.now)
        engine.update_config({**engine.config, "enabled": False})
        self.saved_at(self.wake - timedelta(days=3))
        self.assertEqual((await self.restart()).finished, [])


class WebGuardTests(unittest.IsolatedAsyncioTestCase):
    def test_only_local_hosts_are_accepted(self):
        for host in ("192.168.1.30:8765", "127.0.0.1:8765", "localhost:8765", "raspberrypi.local:8765",
                     "Alarm-Pi.local", "alarm:8765", "alarm.lan", "[::1]:8765", socket.gethostname()):
            self.assertTrue(allowed_host(host), host)
        for host in ("evil.example.com:8765", "8.8.8.8:8765", "", "local.attacker.net", "192.168.1.30.nip.io"):
            self.assertFalse(allowed_host(host), host)
        with patch.dict(os.environ, {"SUNRISE_ALLOWED_HOSTS": "alarm.example.net, other"}):
            self.assertTrue(allowed_host("alarm.example.net:8765"))

    def test_error_text_shows_own_messages_only(self):
        self.assertEqual(error_text(ValueError("Sunrise duration must be 5–120 minutes.")), "Sunrise duration must be 5–120 minutes.")
        generic = error_text(KeyError("stages"))
        for error in (ValueError("time data '25:99' does not match format '%H:%M'"), ValueError("Invalid isoformat string: 'x'"),
                      TypeError("Bad"), ValueError("X" * 200)):
            self.assertEqual(error_text(error), generic)

    async def test_api_rejects_foreign_host_and_reports_real_errors(self):
        from aiohttp.test_utils import TestClient, TestServer
        with tempfile.TemporaryDirectory() as folder:
            engine = Engine(Path(folder) / "alarm.json", DemoAdapter())
            client = TestClient(TestServer(create_app(engine)))
            await client.start_server()
            try:
                self.assertEqual((await client.get("/api/health")).status, 200)
                for method in (client.get, client.post):
                    response = await method("/api/status", headers={"Host": "evil.example.com"})
                    self.assertEqual(response.status, 403)
                response = await client.put("/api/auto-off", json={"minutes": 2})
                self.assertEqual(response.status, 400)
                self.assertIn("5 to 240", (await response.json())["error"])
                response = await client.put("/api/alarm", json={"wake_time": "25:99"})
                self.assertIn("Invalid settings", (await response.json())["error"])
            finally:
                await client.close()


class WatchdogTests(unittest.TestCase):
    def test_heartbeat_reaches_the_notify_socket(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "notify")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
                server.bind(path)
                server.settimeout(2)
                with patch.dict(os.environ, {"NOTIFY_SOCKET": path}):
                    systemd_notify("WATCHDOG=1")
                self.assertEqual(server.recv(64), b"WATCHDOG=1")
        with patch.dict(os.environ, {"NOTIFY_SOCKET": "/nonexistent/socket"}):
            systemd_notify("WATCHDOG=1")
        with patch.dict(os.environ, clear=True):
            systemd_notify("WATCHDOG=1")


class AutoOffQuickRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_lamp_that_is_reconnecting_is_tried_again_at_once(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(auto_off, "QUICK_WAIT", 0):
            wake = datetime(2026, 11, 11, 10, 45, tzinfo=UTC)
            now = wake + timedelta(minutes=30)
            engine = Engine(Path(folder) / "alarm.json", DemoAdapter(), clock=lambda: now)
            engine.adapter.off = AsyncMock(side_effect=[LightConnectionError(["Sink L"]), None])
            engine.state.update(kind="scheduled", key=wake.isoformat())
            timer = AutoOff(folder, clock=lambda: now)
            timer.update(enabled=True, minutes=30)
            timer.tick(engine)
            await timer.task
            self.assertEqual(engine.adapter.off.await_count, 2)
            self.assertEqual(timer.value["journal"][wake.isoformat()]["status"], "off")


if __name__ == "__main__":
    unittest.main()
