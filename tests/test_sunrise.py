import asyncio
import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock, patch

from aiohttp import CookieJar, web
from aiohttp.test_utils import TestClient, TestServer
from app import create_app
from devices import DemoAdapter
from sunrise import DEFAULT, UTC, Engine, compile_sunrise, sample, validate, windows


class ProfileTests(unittest.TestCase):
    def test_final_stage_uses_real_white_and_full_brightness(self):
        final = sample(DEFAULT, 1)
        self.assertEqual((final["brightness"], final["kind"], final["kelvin"]), (100, "white", 4000))

    def test_light_output_has_no_dips_and_the_white_switch_keeps_the_level(self):
        sunrise = compile_sunrise(DEFAULT)
        light = [sunrise.light_at(p / 1000) for p in range(1001)]
        self.assertEqual(light, sorted(light))
        self.assertEqual((sample(DEFAULT, 0)["brightness"], sample(DEFAULT, 1)["brightness"]), (1, 100))
        frames = [sample(DEFAULT, p / 1000) for p in range(1001)]
        switch = next(i for i, frame in enumerate(frames) if frame["kind"] == "white")
        self.assertTrue(all(frame["kind"] == "color" for frame in frames[:switch]))
        self.assertTrue(all(frame["kind"] == "white" for frame in frames[switch:]))
        # Colour mode gives 40 % of white's output, so the commanded level drops while the light does not.
        before, after = frames[switch - 1], frames[switch]
        self.assertLessEqual(abs(before["brightness"] * .4 - after["brightness"]), 2)
        self.assertEqual(after["kelvin"], 2500)
        midpoint = sample(DEFAULT, .85)
        self.assertEqual(midpoint["kind"], "white")
        self.assertGreater(midpoint["kelvin"], 3000)
        self.assertLess(midpoint["kelvin"], 4000)
        self.assertEqual(frames[0]["rgb"][2], 0)  # starts deep red

    def test_invalid_values_cannot_be_saved(self):
        cases = []
        for field, value in [("duration", 0), ("days", []), ("days", [True]), ("enabled", "yes"), ("wake_time", "6:30")]:
            config = copy.deepcopy(DEFAULT)
            config[field] = value
            cases.append(config)
        for field, value in [("max_brightness", 5), ("max_brightness", True), ("warmth", 101), ("curve", {"brightness": [[0, 1], [1, 100]]})]:
            config = copy.deepcopy(DEFAULT)
            config[field] = value
            cases.append(config)
        for name, index, point in [("brightness", 1, [.2, 101]), ("brightness", 0, [.17, 4]), ("kelvin", 0, [0, 500]),
                                   ("kelvin", 1, [float("nan"), 1500]), ("brightness", 2, [.1, 40]), ("kelvin", -1, [1, "4000"])]:
            config = copy.deepcopy(DEFAULT)
            config["curve"][name][index] = point
            cases.append(config)
        config = copy.deepcopy(DEFAULT)
        config["curve"]["brightness"] = [[i / 9, 50] for i in range(10)]
        cases.append(config)
        for config in cases:
            with self.subTest(config=config):
                with self.assertRaises((ValueError, TypeError)):
                    validate(config)

    def test_midnight_sunrise_belongs_to_next_wake_day(self):
        config = copy.deepcopy(DEFAULT)
        config.update(wake_time="00:10", duration=30, days=[0])
        now = datetime(2026, 10, 11, 23, 55, tzinfo=ZoneInfo("America/Chicago")).astimezone(UTC)
        active = [(s, w) for s, w, _ in windows(config, now) if s <= now < w]
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0][0].astimezone(ZoneInfo("America/Chicago")).day, 11)
        self.assertEqual(active[0][1].astimezone(ZoneInfo("America/Chicago")).weekday(), 0)

    def test_dst_nonexistent_wake_time_rings_when_the_clock_jumps(self):
        config = copy.deepcopy(DEFAULT)
        config.update(wake_time="02:30", days=[6])
        records = [r for r in windows(config, datetime(2027, 3, 14, 6, tzinfo=UTC)) if r[2].startswith("2027-03-14")]
        self.assertEqual(len(records), 1)
        _, wake, key = records[0]
        self.assertEqual(wake, datetime(2027, 3, 14, 8, tzinfo=UTC))  # 03:00 CDT, the first time that exists
        self.assertEqual(key, "2027-03-14T03:00:00-05:00")
        self.assertEqual(datetime.fromisoformat(key), wake)  # sound, plugs and lights-off read the key

    def test_dst_repeated_wake_time_has_one_occurrence(self):
        config = copy.deepcopy(DEFAULT)
        config.update(wake_time="01:30", days=[6])
        records = [r for r in windows(config, datetime(2026, 11, 1, 5, tzinfo=UTC)) if r[2].startswith("2026-11-01")]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0][1].hour, 6)


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = datetime(2026, 10, 12, 11, tzinfo=UTC)
        self.adapter = DemoAdapter()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", self.adapter, clock=lambda: self.now)

    async def asyncTearDown(self):
        await self.engine.stop(mark=False)
        self.temp.cleanup()

    async def test_run_uses_elapsed_time_and_finishes_at_last_stage(self):
        frames = []
        self.adapter.apply = AsyncMock(side_effect=lambda frame: frames.append(frame))
        async def advance(seconds):
            self.now += timedelta(seconds=seconds)
            await asyncio.sleep(0)
        self.engine.sleep = advance
        self.engine.interval = 5
        await self.engine.start(seconds=12)
        await self.engine.task
        values = [f["brightness"] for f in frames]
        self.assertEqual((values[0], values[-1]), (1, 100))
        self.assertGreater(len(values), 4)
        self.assertEqual(self.now, datetime(2026, 10, 12, 11, 0, 12, tzinfo=UTC))
        for previous, current in zip(frames, frames[1:]):
            if previous["kind"] == current["kind"]:
                self.assertLessEqual(previous["brightness"], current["brightness"])
        self.assertEqual(self.engine.state["status"], "complete")

    async def test_stop_prevents_future_commands_and_off_is_separate(self):
        self.adapter.apply = AsyncMock()
        self.adapter.off = AsyncMock()
        await self.engine.start(seconds=120)
        await asyncio.sleep(0)
        await self.engine.stop()
        calls = self.adapter.apply.call_count
        await asyncio.sleep(.01)
        self.assertEqual(self.adapter.apply.call_count, calls)
        self.adapter.off.assert_not_awaited()
        await self.engine.stop(off=True)
        self.adapter.off.assert_awaited_once()

    async def test_completed_alarm_is_not_run_again_after_restart(self):
        self.engine.config["enabled"] = True
        self.now = datetime(2026, 10, 12, 11, 29, 59, tzinfo=UTC)
        async def advance(seconds):
            self.now += timedelta(seconds=seconds)
            await asyncio.sleep(0)
        self.engine.sleep = advance
        await self.engine.tick()
        await self.engine.task
        self.assertEqual(len(self.engine.finished), 1)
        self.now -= timedelta(seconds=1)
        restarted = Engine(self.engine.path, DemoAdapter(), clock=lambda: self.now)
        await restarted.tick()
        self.assertFalse(restarted.active())
        self.assertEqual(restarted.config["enabled"], True)

    async def test_restart_during_window_catches_up_without_restarting_at_red(self):
        self.engine.config["enabled"] = True
        self.now = datetime(2026, 10, 12, 11, 15, tzinfo=UTC)
        # A restart leaves the interrupted run on record; without one a late start eases in (test_late_start.py).
        ended = self.now - timedelta(seconds=5)
        self.engine.features.record({"started": (ended - timedelta(minutes=14)).isoformat(), "ended": ended.isoformat(),
                                     "kind": "scheduled", "status": "cancelled", "confirmed": 0, "total": 2, "failed": [],
                                     "late_seconds": 0, "recovery_seconds": 0}, 0)
        applied = asyncio.Event()
        self.adapter.apply = AsyncMock(side_effect=lambda frame: applied.set())
        await self.engine.tick()
        async with asyncio.timeout(1):
            await applied.wait()
        self.assertEqual(self.engine.state["progress"], .5)
        self.assertEqual(self.engine.state["frame"]["brightness"], 39)
        self.assertEqual(self.engine.state["frame"]["kind"], "white")

    async def test_failure_is_visible_without_leaking_credentials(self):
        self.adapter.apply = AsyncMock(side_effect=RuntimeError("password secret-token"))
        await self.engine.start(seconds=30)
        await self.engine.task
        self.assertEqual(self.engine.state["status"], "error")
        self.assertNotIn("secret", self.engine.state["error"])


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", DemoAdapter())
        self.client = TestClient(TestServer(create_app(self.engine)), cookie_jar=CookieJar(unsafe=True))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def test_no_key_required_and_cross_origin_control_blocked(self):
        response = await self.client.get("/api/status")
        self.assertEqual(response.status, 200)
        self.assertNotIn("Set-Cookie", response.headers)
        response = await self.client.post("/api/run", json={}, headers={"Origin": "http://unrelated.example"})
        self.assertEqual(response.status, 403)
        response = await self.client.post("/api/stop", data="{}", headers={"Content-Type": "text/plain"})
        self.assertEqual(response.status, 415)
        response = await self.client.post("/api/login", json={})
        self.assertEqual(response.status, 404)

    async def test_save_reload_and_reject_invalid_config(self):
        config = copy.deepcopy(DEFAULT)
        config["wake_time"] = "07:45"
        response = await self.client.put("/api/config", json=config)
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(self.engine.path.read_text())["config"]["wake_time"], "07:45")
        config["curve"]["brightness"][0][1] = 999
        response = await self.client.put("/api/config", json=config)
        self.assertEqual(response.status, 400)
        self.assertEqual(self.engine.config["curve"]["brightness"][0][1], 4)

    async def test_pages_stamp_asset_versions_and_assets_cache_for_good(self):
        import re
        page = await self.client.get("/advanced")
        self.assertEqual(page.headers["Cache-Control"], "no-cache")
        html = await page.text()
        link = re.search(r'/ui\.js\?v=(\d+)', html)
        self.assertIsNotNone(link)
        asset = await self.client.get("/ui.js?v=" + link.group(1))
        self.assertEqual(asset.headers["Cache-Control"], "public, max-age=31536000, immutable")
        self.assertIn("javascript", asset.headers["Content-Type"])
        stale = await self.client.get("/ui.js?v=1")
        self.assertEqual(stale.headers["Cache-Control"], "no-cache")
        again = await self.client.get("/ui.js?v=" + link.group(1), headers={"If-None-Match": asset.headers["ETag"]})
        self.assertEqual(again.status, 304)
        compressed = await self.client.get("/ui.js?v=" + link.group(1), headers={"Accept-Encoding": "gzip"}, auto_decompress=False)
        self.assertEqual(compressed.headers.get("Content-Encoding"), "gzip")
        self.assertEqual((await self.client.get("/api/status")).headers["Cache-Control"], "no-store")
        self.assertIn("/alarm.js?v=", await (await self.client.get("/")).text())

    async def test_test_run_cancel_and_assets(self):
        for asset in ("/", "/style.css", "/ui.js"):
            response = await self.client.get(asset)
            self.assertEqual(response.status, 200)
        response = await self.client.post("/api/run", json={"seconds": 120})
        self.assertEqual(response.status, 200)
        await asyncio.sleep(0)
        response = await self.client.get("/api/status")
        state = await response.json()
        self.assertEqual(state["backend"], "demo")
        self.assertEqual(state["status"], "running")
        response = await self.client.post("/api/stop", json={"off": True})
        self.assertEqual(response.status, 200)
        self.assertFalse(self.engine.active())


if __name__ == "__main__":
    unittest.main()
