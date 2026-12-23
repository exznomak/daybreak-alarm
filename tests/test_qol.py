import asyncio
import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from devices import DemoAdapter, LightConnectionError, TapoNativeAdapter, native_retryable
from sunrise import DEFAULT, UTC, Engine, compile_sunrise, sample, validate, windows


class CurveSettingTests(unittest.TestCase):
    def test_warmth_lowers_the_colour_but_not_the_light(self):
        warm = {**copy.deepcopy(DEFAULT), "warmth": 100}
        for p in (0, .3, .5, .8, 1):
            self.assertEqual(compile_sunrise(warm).light_at(p), compile_sunrise(DEFAULT).light_at(p))
        self.assertEqual(sample(warm, 1)["kelvin"], 2800)
        self.assertLessEqual(sample(warm, .2)["kelvin"], sample(DEFAULT, .2)["kelvin"])

    def test_maximum_brightness_scales_how_bright_it_looks(self):
        dim = {**copy.deepcopy(DEFAULT), "max_brightness": 50}
        self.assertEqual(sample(dim, 1)["brightness"], 18)  # half as bright to the eye is 18 % light
        self.assertEqual(sample(dim, 0)["brightness"], 1)

    def test_white_only_and_colour_only_curves(self):
        white = {**copy.deepcopy(DEFAULT), "curve": {"brightness": [[0, 50], [1, 100]], "kelvin": [[0, 3000], [1, 4000]]}}
        self.assertTrue(all(sample(white, p / 10)["kind"] == "white" for p in range(11)))
        ember = {**copy.deepcopy(DEFAULT), "curve": {"brightness": [[0, 4], [1, 30]], "kelvin": [[0, 600], [1, 1800]]}}
        self.assertTrue(all(sample(ember, p / 10)["kind"] == "color" for p in range(11)))

    def test_too_bright_for_colour_mode_switches_to_white_early(self):
        bright = {**copy.deepcopy(DEFAULT), "curve": {"brightness": [[0, 90], [1, 100]], "kelvin": [[0, 1000], [1, 4000]]}}
        frame = sample(bright, 0)
        self.assertEqual((frame["kind"], frame["kelvin"]), ("white", 2500))

    def test_per_model_colour_output_keeps_light_equal(self):
        sunrise = compile_sunrise(DEFAULT)
        default, dimmer = sunrise.sample(.3), sunrise.sample(.3, color_output=.2)
        self.assertEqual(default["kind"], "color")
        self.assertAlmostEqual(dimmer["brightness"], default["brightness"] * 2, delta=2)
        self.assertAlmostEqual(sunrise.sample(.3, trim=50)["brightness"], default["brightness"] / 2, delta=1)

    def test_slower_moves_start_without_moving_wake_time(self):
        config = copy.deepcopy(DEFAULT)
        now = datetime(2026, 10, 12, 0, tzinfo=UTC)
        first = next(windows(config, now))
        config["duration"] = 60
        second = next(windows(config, now))
        self.assertEqual(first[1], second[1])
        self.assertEqual(first[0] - second[0], timedelta(minutes=30))


class LegacyTests(unittest.TestCase):
    def test_saved_stage_alarm_loads_without_rewriting_the_file(self):
        legacy = {key: copy.deepcopy(DEFAULT[key]) for key in ("enabled", "wake_time", "duration", "timezone", "days", "alarm_date")}
        legacy["adjustments"] = {"warmth": 0, "dimming": 0, "color_only": False, "white_start": 100}
        legacy["stages"] = [{"position": i / 59, "brightness": 1 + i, "kind": "color" if i < 30 else "white",
                             "color": "#ff1400", "kelvin": 2500 + 25 * max(0, i - 29)} for i in range(60)]
        legacy["stages"][-1]["position"] = 1
        migrated = validate(legacy)
        self.assertEqual(set(migrated), set(DEFAULT))
        self.assertEqual(migrated["curve"]["kelvin"][-1][1], 3250)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "alarm.json"
            path.write_text(json.dumps({"config": legacy, "finished": []}))
            original_bytes = path.read_bytes()
            engine = Engine(path, DemoAdapter())
            self.assertEqual(engine.config, migrated)
            self.assertIsNone(engine.settings_notice)
            self.assertEqual(path.read_bytes(), original_bytes)

    def test_broken_old_settings_are_rejected(self):
        for stages in (None, [], [{"position": 0}], "x"):
            config = {key: copy.deepcopy(DEFAULT[key]) for key in ("enabled", "wake_time", "duration", "timezone", "days")}
            config["stages"] = stages
            with self.subTest(stages=stages), self.assertRaises(ValueError):
                validate(config)


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = datetime(2026, 10, 12, tzinfo=UTC)
        self.adapter = DemoAdapter()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", self.adapter, clock=lambda: self.now)
        self.sleep_states = []
        async def advance(seconds):
            self.sleep_states.append(copy.deepcopy(self.engine.state))
            self.now += timedelta(seconds=seconds)
            await asyncio.sleep(0)
        self.engine.sleep = advance

    async def asyncTearDown(self):
        await self.engine.stop(mark=False)
        self.temp.cleanup()

    async def test_transient_failure_resumes_at_elapsed_progress(self):
        frames = []
        async def apply(frame):
            frames.append(frame)
            if len(frames) == 1:
                raise LightConnectionError(["Console Lamp"])
        self.adapter.apply = AsyncMock(side_effect=apply)
        self.adapter.close = AsyncMock()
        await self.engine.start(seconds=30)
        await self.engine.task
        self.assertEqual(self.engine.state["status"], "complete")
        self.assertEqual(frames[-1]["brightness"], 100)
        self.assertGreater(frames[1]["brightness"], frames[0]["brightness"])
        self.assertEqual(self.sleep_states[0]["status"], "recovering")
        self.assertEqual(self.sleep_states[0]["failed_targets"], ["Console Lamp"])
        self.adapter.close.assert_awaited_once()

    async def test_recovery_is_bounded_by_the_window_and_hides_protocol_errors(self):
        self.adapter.connect = AsyncMock(side_effect=LightConnectionError(["TV Lamp Small"]))
        self.adapter.apply = AsyncMock()
        await self.engine.start(seconds=120, key="scheduled-example")
        await self.engine.task
        self.assertEqual((self.now - datetime(2026, 10, 12, tzinfo=UTC)).total_seconds(), 120)
        self.assertGreater(self.adapter.connect.await_count, 4)
        self.adapter.apply.assert_not_awaited()
        self.assertEqual(self.engine.state["status"], "error")
        self.assertIn("TV Lamp Small", self.engine.state["error"])
        self.assertIn("scheduled-example", self.engine.finished)

    async def test_authentication_failure_is_not_retried(self):
        self.adapter.connect = AsyncMock(side_effect=LightConnectionError(["Console Lamp"], retryable=False))
        await self.engine.start(seconds=120)
        await self.engine.task
        self.adapter.connect.assert_awaited_once()
        self.assertEqual(self.sleep_states, [])
        self.assertEqual(self.engine.state["status"], "error")
        self.assertFalse(native_retryable(Exception("TPAP_CREDENTIALS secret")))
        self.assertFalse(native_retryable(Exception("TPAP_AUTH_ATTEMPTS_LIMIT")))
        self.assertTrue(native_retryable(TimeoutError()))

    async def test_no_late_commands_after_recovery_window_ends(self):
        self.adapter.connect = AsyncMock(side_effect=LightConnectionError(["Console Lamp"]))
        self.adapter.apply = AsyncMock()
        await self.engine.start(seconds=3)
        await self.engine.task
        self.adapter.apply.assert_not_awaited()
        self.assertEqual(self.adapter.connect.await_count, 2)
        self.assertEqual(self.engine.state["status"], "error")
        self.assertEqual(self.now.second, 3)

    async def test_stop_cancels_pending_retry(self):
        self.adapter.connect = AsyncMock(side_effect=LightConnectionError(["Console Lamp"]))
        self.adapter.apply = AsyncMock()
        waiting = asyncio.Event()
        async def hold(seconds):
            waiting.set()
            await asyncio.Event().wait()
        self.engine.sleep = hold
        await self.engine.start(seconds=120)
        await asyncio.wait_for(waiting.wait(), timeout=1)
        await self.engine.stop()
        await asyncio.sleep(0)
        self.adapter.connect.assert_awaited_once()
        self.adapter.apply.assert_not_awaited()
        self.assertEqual(self.engine.state["status"], "stopped")
        self.assertIsNone(self.engine.state["recovery"])

    async def test_runner_applies_settings_to_actual_frames(self):
        frames = []
        self.adapter.apply = AsyncMock(side_effect=lambda frame: frames.append(frame))
        self.engine.config.update(max_brightness=76, warmth=100)
        await self.engine.start(seconds=30)
        await self.engine.task
        self.assertEqual(frames[-1]["brightness"], 50)
        self.assertEqual(frames[-1]["kelvin"], 2800)


class NativeRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_write_identifies_only_the_affected_lamp(self):
        def bulb(failure=None):
            builder = Mock()
            builder.brightness.return_value = builder
            builder.color_temperature.return_value = builder
            builder.send = AsyncMock(side_effect=failure)
            return SimpleNamespace(set=Mock(return_value=builder))
        adapter = TapoNativeAdapter(["192.168.1.10", "192.168.1.11"], "account", "secret")
        adapter.targets = ["Console Lamp", "TV Lamp Small"]
        adapter.devices = [bulb(), bulb(TimeoutError())]
        adapter.ready = True
        await adapter.apply({"brightness": 50, "kind": "white", "kelvin": 3000})
        self.assertEqual(adapter.failed_targets, ["TV Lamp Small"])
        self.assertEqual(adapter.available_count, 1)
        self.assertFalse(adapter.entries[1].blocked)
        await adapter.close()

    async def test_native_auth_error_is_sanitized_and_non_retryable(self):
        client = SimpleNamespace(l535=AsyncMock(side_effect=Exception("TPAP_CREDENTIALS secret")))
        adapter = TapoNativeAdapter(["192.168.1.10"], "account", "secret")
        with patch("tapo.ApiClient", return_value=client):
            with self.assertRaises(LightConnectionError) as caught:
                await adapter.connect()
        self.assertFalse(caught.exception.retryable)
        self.assertNotIn("secret", str(caught.exception))
        await adapter.close()


