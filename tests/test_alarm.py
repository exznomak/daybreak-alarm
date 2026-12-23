import asyncio
import copy
import json
import tempfile
import unittest
import os
import io
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock, patch

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from app import create_app
from devices import DemoAdapter
from sunrise import DEFAULT, UTC, Engine, validate, windows


class StartupTests(unittest.TestCase):
    def test_startup_ignores_old_key_and_never_generates_or_prints_one(self):
        import app
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = root / "data"
            with patch.object(app, "ROOT", root), patch.dict(os.environ, {"SUNRISE_ACCESS_KEY": "unused-old-key"}, clear=True), \
                 patch.object(app, "configured_adapter", return_value=DemoAdapter()), patch.object(app.web, "run_app"), patch.object(app, "setup_logging"):
                output = io.StringIO()
                with redirect_stdout(output):
                    app.main()
                self.assertFalse((data / "access-key").exists())
                self.assertNotIn("unused-old-key", output.getvalue())
                self.assertNotIn("access key", output.getvalue().lower())
                # Existing legacy files are ignored and preserved, even if they
                # cannot be decoded as an access key.
                (data / "access-key").write_bytes(b"\xfflegacy")
                with redirect_stdout(io.StringIO()):
                    app.main()
                self.assertEqual((data / "access-key").read_bytes(), b"\xfflegacy")


class DateTests(unittest.TestCase):
    def test_old_config_migrates_without_changing_schedule_or_curve(self):
        old = {key: copy.deepcopy(DEFAULT[key]) for key in ("enabled", "wake_time", "duration", "timezone", "days")}
        old["stages"] = [{"position": 0, "brightness": 1, "kind": "color", "color": "#ff1800", "kelvin": 2500},
                         {"position": 1, "brightness": 100, "kind": "white", "color": "#ffffff", "kelvin": 4000}]
        self.assertEqual(validate(old), DEFAULT)
        old["adjustments"] = {"warmth": 0, "dimming": 0, "color_only": False, "white_start": 40}
        old["alarm_date"] = None
        self.assertEqual(validate(old), DEFAULT)
        # A dimmed, warmer old curve keeps its end point.
        old["adjustments"].update(warmth=30, dimming=50)
        old["stages"][-1]["kelvin"] = 3000
        migrated = validate(old)
        self.assertEqual((migrated["warmth"], migrated["curve"]["kelvin"][-1][1]), (30, 3000))
        self.assertLess(migrated["max_brightness"], 100)

    def test_date_is_one_occurrence_even_outside_repeat_days_and_next_week(self):
        config = copy.deepcopy(DEFAULT)
        config.update(alarm_date="2027-01-03", days=[0])
        occurrences = list(windows(config, datetime(2026, 10, 12, tzinfo=UTC)))
        self.assertEqual(len(occurrences), 1)
        self.assertEqual(occurrences[0][1].astimezone(ZoneInfo(config["timezone"])).date().isoformat(), "2027-01-03")

    def test_date_keeps_midnight_and_dst_rules(self):
        config = copy.deepcopy(DEFAULT)
        config.update(alarm_date="2026-10-12", wake_time="00:10")
        start, wake, _ = next(windows(config, datetime(2026, 10, 11, tzinfo=UTC)))
        self.assertEqual(start.astimezone(ZoneInfo(config["timezone"])).date().isoformat(), "2026-10-11")
        self.assertEqual(wake - start, timedelta(minutes=30))
        config.update(alarm_date="2027-03-14", wake_time="02:30")
        [(_, wake, key)] = list(windows(config, datetime(2027, 3, 14, tzinfo=UTC)))
        self.assertEqual((wake, key), (datetime(2027, 3, 14, 8, tzinfo=UTC), "2027-03-14T03:00:00-05:00"))
        config.update(alarm_date="2026-11-01", wake_time="01:30")
        self.assertEqual(len(list(windows(config, datetime(2026, 11, 1, tzinfo=UTC)))), 1)

    def test_invalid_dates_are_rejected(self):
        for value in ("2026-02-30", "20261012", "2026-1-2", "", 4, True):
            config = copy.deepcopy(DEFAULT)
            config["alarm_date"] = value
            with self.subTest(value=value), self.assertRaises((ValueError, TypeError)):
                validate(config)


class OneTimeEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = datetime(2026, 10, 12, 11, 29, 59, tzinfo=UTC)
        self.engine = Engine(Path(self.temp.name) / "alarm.json", DemoAdapter(), clock=lambda: self.now)
        self.engine.config.update(enabled=True, alarm_date="2026-10-12")

    async def asyncTearDown(self):
        await self.engine.stop(mark=False)
        self.temp.cleanup()

    async def test_completion_disables_and_persists_one_time_alarm(self):
        async def advance(seconds):
            self.now += timedelta(seconds=seconds)
            await asyncio.sleep(0)
        self.engine.sleep = advance
        await self.engine.tick()
        await self.engine.task
        self.assertFalse(self.engine.config["enabled"])
        restarted = Engine(self.engine.path, DemoAdapter(), clock=lambda: self.now)
        self.assertFalse(restarted.config["enabled"])
        self.assertEqual(len(restarted.finished), 1)
        self.assertIsNone(restarted.next_alarm())

    async def test_finishing_old_run_does_not_disable_new_date(self):
        key = next(windows(self.engine.config, self.now))[2]
        self.engine.config["alarm_date"] = "2026-10-13"
        self.engine.remember(key)
        self.assertTrue(self.engine.config["enabled"])
        self.assertIsNotNone(self.engine.next_alarm())

    async def test_manual_test_does_not_consume_one_time_alarm(self):
        self.engine.remember(None)
        self.assertTrue(self.engine.config["enabled"])
        self.assertEqual(self.engine.finished, [])

    async def test_expired_alarm_is_disabled_after_controller_was_off(self):
        self.now = datetime(2026, 10, 13, 11, tzinfo=UTC)
        await self.engine.tick()
        self.assertFalse(self.engine.config["enabled"])
        self.assertFalse(self.engine.active())
        self.assertIn("missed", self.engine.state["error"])


class AlarmApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        # Sunday in Chicago; Monday in UTC. Tomorrow must mean Monday locally.
        self.now = datetime(2026, 10, 12, 4, 30, tzinfo=UTC)
        self.engine = Engine(Path(self.temp.name) / "alarm.json", DemoAdapter(), clock=lambda: self.now)
        self.engine.schedule = AsyncMock()  # Exercise the API without its clock loop.
        self.client = TestClient(TestServer(create_app(self.engine)), cookie_jar=CookieJar(unsafe=True))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def put(self, payload):
        response = await self.client.put("/api/alarm", json=payload)
        return response, await response.json()

    async def test_phone_changes_only_schedule_preserving_curve_and_adjustments(self):
        original = copy.deepcopy(self.engine.config)
        response, body = await self.put({"enabled": True, "wake_time": "07:10", "when": "tomorrow"})
        self.assertEqual(response.status, 200)
        self.assertEqual((body["today"], body["date"], body["when"]), ("2026-10-11", "2026-10-12", "tomorrow"))
        for key in ("curve", "max_brightness", "warmth", "duration", "days"):
            self.assertEqual(self.engine.config[key], original[key])
        self.assertEqual(json.loads(self.engine.path.read_text())["config"]["alarm_date"], "2026-10-12")
        latest = copy.deepcopy(self.engine.config)
        latest["curve"]["kelvin"][-1][1] = 3000
        latest["duration"] = 45
        self.engine.config = latest
        response, body = await self.put({"wake_time": "08:00"})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.engine.config["duration"], 45)
        self.assertEqual(self.engine.config["curve"]["kelvin"][-1][1], 3000)

    async def test_repeat_choices_clear_date_and_preserve_custom_days(self):
        self.engine.config.update(alarm_date="2026-10-15", days=[1, 3])
        response, _ = await self.put({"when": "custom"})
        self.assertEqual(response.status, 200)
        self.assertIsNone(self.engine.config["alarm_date"])
        self.assertEqual(self.engine.config["days"], [1, 3])
        for when, days in (("everyday", list(range(7))), ("weekdays", list(range(5)))):
            response, body = await self.put({"when": when})
            self.assertEqual(response.status, 200)
            self.assertEqual(body["when"], when)
            self.assertEqual(self.engine.config["days"], days)

    async def test_day_circles_save_exact_days_and_replace_one_time_date(self):
        self.engine.config["alarm_date"] = "2026-10-15"
        original = copy.deepcopy(self.engine.config)
        response, body = await self.put({"enabled": True, "wake_time": "07:20", "days": [1, 3, 5]})
        self.assertEqual(response.status, 200)
        self.assertEqual(body["days"], [1, 3, 5])
        self.assertIsNone(self.engine.config["alarm_date"])
        for key in ("curve", "max_brightness", "warmth", "duration"):
            self.assertEqual(self.engine.config[key], original[key])
        wake = datetime.fromisoformat(body["next"]["wake"]).astimezone(ZoneInfo(body["timezone"]))
        self.assertEqual(wake.weekday(), 1)

    async def test_day_picker_rejects_empty_duplicate_and_invalid_days(self):
        original = copy.deepcopy(self.engine.config)
        for days in ([], [0, 0], [7], [True], "Monday"):
            response, _ = await self.put({"days": days})
            self.assertEqual(response.status, 400)
            self.assertEqual(self.engine.config, original)
        response, _ = await self.put({"days": [0], "when": "tomorrow"})
        self.assertEqual(response.status, 400)

    async def test_main_page_partial_save_preserves_phone_schedule(self):
        await self.put({"enabled": True, "when": "tomorrow", "wake_time": "08:10"})
        response = await self.client.patch("/api/config", json={"duration": 45})
        self.assertEqual(response.status, 200)
        self.assertEqual((self.engine.config["wake_time"], self.engine.config["alarm_date"], self.engine.config["duration"]), ("08:10", "2026-10-12", 45))
        response = await self.client.patch("/api/config", json={"unknown": True})
        self.assertEqual(response.status, 400)
        self.assertEqual(self.engine.config["duration"], 45)
        # A cached pre-date page cannot remove a one-time alarm merely by
        # omitting a field it did not understand.
        old = copy.deepcopy(self.engine.config)
        del old["alarm_date"]
        response = await self.client.put("/api/config", json=old)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.engine.config["alarm_date"], "2026-10-12")

    async def test_invalid_or_past_alarm_is_not_saved(self):
        self.engine.config["enabled"] = True
        original = copy.deepcopy(self.engine.config)
        for payload in ({"when": "date", "date": "2026-10-11", "wake_time": "06:00"},
                        {"when": "date", "date": "2026-02-30"}, {"when": "date"},
                        {"enabled": "yes"}, {"wake_time": "bad"}, {"duration": 5}, {"when": "wrong"}):
            response, _ = await self.put(payload)
            self.assertEqual(response.status, 400, payload)
            self.assertEqual(self.engine.config, original)

    async def test_completed_occurrence_cannot_be_reenabled_accidentally(self):
        await self.put({"when": "tomorrow"})
        self.engine.finished.append(next(windows(self.engine.config, self.now))[2])
        response, _ = await self.put({"enabled": True})
        self.assertEqual(response.status, 400)
        self.assertFalse(self.engine.config["enabled"])

    async def test_off_stops_scheduled_run_without_turning_lamps_off(self):
        await self.put({"enabled": True, "when": "tomorrow"})
        self.engine.state.update(kind="scheduled")
        self.engine.stop = AsyncMock()
        response, _ = await self.put({"enabled": False})
        self.assertEqual(response.status, 200)
        self.engine.stop.assert_awaited_once_with()

    async def test_assets_open_without_key_and_cross_origin_protection_remains(self):
        for asset in ("/alarm.html", "/alarm.css", "/alarm.js", "/alarm-icon.svg", "/alarm-icon.png"):
            response = await self.client.get(asset)
            self.assertEqual(response.status, 200)
        response = await self.client.put("/api/alarm", json={"enabled": True}, headers={"Origin": "http://other.example"})
        self.assertEqual(response.status, 403)

    async def test_main_page_is_the_alarm_and_advanced_has_the_full_controls(self):
        main = await (await self.client.get("/")).text()
        self.assertIn("alarm.js", main)
        advanced = await self.client.get("/advanced")
        self.assertEqual(advanced.status, 200)
        self.assertIn("ui.js", await advanced.text())
        self.client.session.cookie_jar.clear()
        response = await self.client.get("/api/alarm")
        self.assertEqual(response.status, 200)
        response = await self.client.put("/api/alarm", json={"enabled": True})
        self.assertEqual(response.status, 200)
        self.assertNotIn("Set-Cookie", response.headers)
