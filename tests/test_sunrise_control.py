"""Stop / Resume sunrise on the alarm page: only inside the sunrise window, resume ends at the wake time."""
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from app import create_app
from devices import DemoAdapter
from sunrise import UTC, Engine

# Monday 2026-10-12, 05:30 in Chicago (CDT): inside the 05:15-05:45 sunrise.
INSIDE = datetime(2026, 10, 12, 10, 30, tzinfo=UTC)
KEY = "2026-10-12T05:45:00-05:00"


def make_engine(folder, clock):
    engine = Engine(Path(folder) / "alarm.json", DemoAdapter(), clock=clock)
    engine.config.update(enabled=True, wake_time="05:45", duration=30, days=[0, 1, 2, 3, 4])
    return engine


class SunriseControlEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = INSIDE
        self.engine = make_engine(self.temp.name, lambda: self.now)
        self.engine.adapter.off = AsyncMock()

    async def asyncTearDown(self):
        await self.engine.stop(mark=False)
        self.temp.cleanup()

    async def test_hidden_outside_the_window(self):
        for moment in (INSIDE - timedelta(minutes=16), INSIDE + timedelta(minutes=15)):  # 05:14, 05:45
            self.now = moment
            self.assertIsNone(self.engine.sunrise_control())
        self.now = INSIDE
        self.engine.config["enabled"] = False
        self.assertIsNone(self.engine.sunrise_control())
        with self.assertRaises(ValueError):
            await self.engine.stop_sunrise()

    async def test_hidden_when_skipped_or_about_to_start(self):
        self.assertIsNone(self.engine.sunrise_control())  # inside, not started yet: the scheduler starts it
        self.engine.features.update(skip=KEY)
        self.assertIsNone(self.engine.sunrise_control())

    async def test_stop_then_resume_ends_at_wake(self):
        await self.engine.tick()
        self.assertEqual(self.engine.state["key"], KEY)
        self.assertEqual(self.engine.sunrise_control()["action"], "stop")
        self.assertEqual(self.engine.sunrise_control()["wake"], "2026-10-12T10:45:00+00:00")

        await self.engine.stop_sunrise()
        self.assertFalse(self.engine.active())
        self.engine.adapter.off.assert_awaited_once()
        self.assertNotIn(KEY, self.engine.finished)  # not "done": sound, plugs and lights-off stay armed
        self.assertEqual(self.engine.sunrise_control()["action"], "resume")

        await self.engine.tick()  # the scheduler must not start it again
        self.assertFalse(self.engine.active())

        restarted = make_engine(self.temp.name, lambda: self.now)  # nor after a controller restart
        self.assertEqual(restarted.halted, KEY)
        await restarted.tick()
        self.assertFalse(restarted.active())

        self.now = INSIDE + timedelta(minutes=5)  # 05:35: 20 of 30 minutes have passed
        await self.engine.resume_sunrise()
        self.assertTrue(self.engine.active())
        self.assertEqual((self.engine.state["kind"], self.engine.state["key"]), ("scheduled", KEY))
        self.assertIsNone(self.engine.halted)
        self.assertEqual(self.engine.sunrise_control()["action"], "stop")
        await self.engine.resume_sunrise()  # a second tap while running changes nothing
        self.assertTrue(self.engine.active())

    async def test_resume_after_the_alarm_was_cancelled_another_way(self):
        self.engine.remember(KEY)  # e.g. Stop on the advanced page, or the alarm switched off and on
        self.assertEqual(self.engine.sunrise_control()["action"], "resume")
        await self.engine.resume_sunrise()
        self.assertNotIn(KEY, self.engine.finished)
        self.assertEqual(self.engine.state["key"], KEY)

    async def test_test_run_hides_the_control(self):
        await self.engine.start(seconds=60)
        self.assertIsNone(self.engine.sunrise_control())
        with self.assertRaises(ValueError):
            await self.engine.stop_sunrise()


class SunriseControlApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = INSIDE
        self.engine = make_engine(self.temp.name, lambda: self.now)
        self.engine.adapter.off = AsyncMock()
        self.engine.schedule = AsyncMock()
        self.client = TestClient(TestServer(create_app(self.engine)), cookie_jar=CookieJar(unsafe=True))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.engine.stop(mark=False)
        self.temp.cleanup()

    async def test_alarm_view_and_actions(self):
        body = await (await self.client.get("/api/alarm")).json()
        self.assertIsNone(body["sunrise"])
        await self.engine.tick()
        body = await (await self.client.get("/api/alarm")).json()
        self.assertEqual(body["sunrise"]["action"], "stop")
        response = await self.client.post("/api/sunrise", json={"action": "stop"})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["sunrise"]["action"], "resume")
        response = await self.client.post("/api/sunrise", json={"action": "resume"})
        self.assertEqual((await response.json())["sunrise"]["action"], "stop")

    async def test_bad_requests(self):
        for payload in ({}, {"action": "pause"}, {"action": "stop", "off": True}):
            response = await self.client.post("/api/sunrise", json=payload)
            self.assertEqual(response.status, 400)
        response = await self.client.post("/api/sunrise", json={"action": "stop"})  # nothing running
        self.assertEqual(response.status, 400)
        response = await self.client.post("/api/sunrise", json={"action": "stop"}, headers={"Origin": "http://other.example"})
        self.assertEqual(response.status, 403)


if __name__ == "__main__":
    unittest.main()
