import asyncio
import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from app import create_app
from devices import DemoAdapter, TapoNativeAdapter
from sunrise import DEFAULT, Engine, UTC, compile_sunrise
from tests.test_reliability_update import bulb


class FeatureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = datetime(2026, 10, 14, 10, tzinfo=UTC)
        self.engine = Engine(Path(self.temp.name) / "alarm.json", DemoAdapter(), clock=lambda: self.now)
        self.engine.config["enabled"] = True
        self.engine.save()

    async def asyncTearDown(self):
        await self.engine.stop(mark=False)
        self.temp.cleanup()

    async def test_skip_persists_without_editing_schedule_and_undo_restores_next(self):
        before = copy.deepcopy(self.engine.config)
        next_alarm = self.engine.next_alarm()
        await self.engine.skip_next()
        self.assertEqual(self.engine.config, before)
        self.assertNotEqual(self.engine.next_alarm(), next_alarm)
        restarted = Engine(self.engine.path, DemoAdapter(), clock=lambda: self.now)
        self.assertEqual(restarted.skipped_alarm(), self.engine.skipped_alarm())
        self.now = datetime.fromisoformat(next_alarm["start"])
        await restarted.tick()
        self.assertFalse(restarted.active())
        await restarted.skip_next(undo=True)
        self.assertEqual(restarted.next_alarm(), next_alarm)

    async def test_failed_skip_write_does_not_claim_skip_succeeded(self):
        before = self.engine.next_alarm()
        with patch("features.write_json", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                await self.engine.skip_next()
        self.assertEqual(self.engine.next_alarm(), before)

    async def test_history_survives_restart_and_is_bounded(self):
        async def advance(seconds):
            self.now += timedelta(seconds=seconds)
            await asyncio.sleep(0)
        self.engine.sleep = advance
        await self.engine.start(seconds=1)
        await self.engine.task
        row = self.engine.features.value["history"][-1]
        self.assertEqual((row["status"], row["confirmed"], row["total"]), ("complete", 2, 2))
        for _ in range(22):
            self.engine.features.record(row, self.engine.monotonic())
        restarted = Engine(self.engine.path, DemoAdapter())
        self.assertEqual(len(restarted.features.value["history"]), 20)
        self.assertEqual(set(json.loads(self.engine.path.read_text())), {"config", "finished"})

    async def test_profiles_validate_and_do_not_change_alarm_or_curve(self):
        self.engine.schedule = AsyncMock()
        before = copy.deepcopy(self.engine.config)
        profile = {key: copy.deepcopy(before[key]) for key in ("duration", "curve", "max_brightness", "warmth")}
        profile["duration"] = 45
        async with TestClient(TestServer(create_app(self.engine))) as client:
            result = await client.put("/api/features", json={"profile_name": "Gentle", "profile": profile})
            self.assertEqual(result.status, 200)
            self.assertEqual(self.engine.config, before)
            self.assertEqual(self.engine.features.value["profiles"]["Gentle"]["duration"], 45)
            profile["curve"]["brightness"][0][1] = 500
            result = await client.put("/api/features", json={"profile_name": "Bad", "profile": profile})
            self.assertEqual(result.status, 400)
            self.assertNotIn("Bad", self.engine.features.value["profiles"])

    def test_old_lamp_matching_entries_keep_only_the_brightness_trim(self):
        value = self.engine.features.validate({**self.engine.features.value,
                                               "calibration": {"mac:aa": {"brightness": 80, "white_start": 40}}})
        self.assertEqual(value["calibration"], {"mac:aa": {"brightness": 80}})
        for bad in ({"brightness": 5}, {"white_start": 40}, {"brightness": 80, "other": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.engine.features.validate({**self.engine.features.value, "calibration": {"mac:aa": bad}})

    async def test_calibration_is_per_lamp_neutral_by_default_and_final_is_confirmed(self):
        first, first_builder = bulb()
        second, second_builder = bulb(mac="aabbccddee11")
        adapter = TapoNativeAdapter(["192.168.1.10", "192.168.1.11"], "account", "secret")
        adapter.devices = [first, second]
        adapter.entries[0].identity = {"mac": "aabbccddee10"}
        sunrise = compile_sunrise(DEFAULT)
        adapter.prepare_run(sunrise, {"mac:aabbccddee10": {"brightness": 50}})
        frame = {"brightness": 35, "kind": "white", "kelvin": 2500, "rgb": [255, 255, 255]}
        await adapter.submit(frame, progress=.5)
        await adapter.finish_delivery(frame, progress=.5)
        first_builder.brightness.assert_called_with(sunrise.sample(.5, trim=50)["brightness"])
        second_builder.brightness.assert_called_with(35)
        final = {**frame, "brightness": 100, "kelvin": 4000}
        await adapter.submit(final, progress=1)
        self.assertEqual(await adapter.finish_delivery(final, progress=1), [])
        first_builder.brightness.assert_called_with(50)
        second_builder.brightness.assert_called_with(100)
        # Stable identity, rather than its old IP, owns the matching settings.
        adapter.entries[0].host = "192.168.1.99"
        self.assertEqual(adapter._lamp_frame(adapter.entries[0], final, 1)["brightness"], 50)
        await adapter.close()
