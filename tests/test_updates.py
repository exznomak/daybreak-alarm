import asyncio
import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer

from app import create_app
from devices import DemoAdapter, TapoNativeAdapter
from lamps import LampError, LampManager, configured_adapter, lamp_ips
from curves import CubicCurve, PRESETS, preset
from sunrise import DEFAULT, UTC, Engine, command_key, compile_sunrise, sample, validate


def curve_value(positions, values, progress):
    return CubicCurve(positions, values).at(progress)


def with_curve(brightness, kelvin, **extra):
    return {**copy.deepcopy(DEFAULT), "curve": {"brightness": brightness, "kelvin": kelvin}, **extra}


class SmootherTests(unittest.IsolatedAsyncioTestCase):
    def test_colour_runs_along_the_warm_path_and_never_reverses(self):
        frames = [sample(DEFAULT, i / 1000) for i in range(1001)]
        kelvins = [f["kelvin"] for f in frames]
        self.assertEqual(kelvins, sorted(kelvins))
        greens = [f["rgb"][1] for f in frames if f["kind"] == "color"]
        self.assertEqual(greens, sorted(greens))  # red -> orange -> peach
        keys = [command_key(f) for f in frames]
        self.assertLess(len(set(keys)), len(keys))  # repeated commands are skipped by the runner

    def test_presets_are_valid_and_keep_their_lengths(self):
        self.assertEqual([row["id"] for row in PRESETS], ["classic", "gentle", "quick", "natural", "philips", "lumie", "beurer"])
        for row in PRESETS:
            config = validate({**copy.deepcopy(DEFAULT), "curve": row["curve"], "duration": row["duration"]})
            self.assertEqual(sample(config, 1)["kind"], "white")
            self.assertEqual(sample(config, 0)["kind"], "color")
            self.assertEqual(sample(config, 0)["brightness"], 1)
        self.assertEqual([row["duration"] for row in PRESETS], [30, 45, 15, 30, 30, 30, 30])

    def test_natural_preset_stays_dim_and_ends_warm(self):
        config = validate({**copy.deepcopy(DEFAULT), "curve": preset("natural")["curve"]})
        half, end = sample(config, 0.5), sample(config, 1)
        self.assertEqual(half["kind"], "color")
        self.assertLessEqual(half["brightness"], 8)  # colour mode: a few % of the colour LEDs
        self.assertEqual((end["kind"], end["kelvin"], end["brightness"]), ("white", 2700, 100))

    def test_point_limit_accepts_8_and_rejects_9(self):
        for count in (8, 9):
            config = with_curve([[i / (count - 1), 10 * i] for i in range(count)], [[0, 600], [1, 4000]])
            if count == 8:
                validate(config)
            else:
                with self.assertRaises(ValueError):
                    validate(config)

    async def test_test_run_switches_to_white_once_at_the_same_light_level(self):
        with tempfile.TemporaryDirectory() as folder:
            now = datetime(2026, 10, 12, tzinfo=UTC)
            adapter = DemoAdapter()
            frames = []
            adapter.apply = AsyncMock(side_effect=lambda frame: frames.append(frame))
            async def advance(seconds):
                nonlocal now
                now += timedelta(seconds=seconds)
                await asyncio.sleep(0)
            engine = Engine(Path(folder) / "alarm.json", adapter, clock=lambda: now, sleep=advance)
            engine.config["max_brightness"] = 76
            await engine.start(seconds=30)
            await engine.task
            kinds = [f["kind"] for f in frames]
            switch = kinds.index("white")
            self.assertTrue(all(k == "white" for k in kinds[switch:]))
            self.assertLessEqual(abs(frames[switch - 1]["brightness"] * .4 - frames[switch]["brightness"]), 3)
            self.assertEqual((frames[-1]["kind"], frames[-1]["brightness"], frames[-1]["kelvin"]), ("white", 50, 4000))

    def test_fast_test_has_smaller_late_brightness_steps(self):
        config = {**copy.deepcopy(DEFAULT), "curve": preset("gentle")["curve"]}
        coarse = [sample(config, i / 30)["brightness"] for i in range(31)]
        fine = [sample(config, i / 120)["brightness"] for i in range(121)]
        late = lambda values: max(b - a for a, b in zip(values[len(values) * 3 // 4:], values[len(values) * 3 // 4 + 1:]))
        self.assertLess(late(fine), late(coarse))
        self.assertLessEqual(late(fine), 3)

    def test_curve_does_not_overshoot_plateaus_or_reversing_stages(self):
        positions, values = [0, .3, .6, 1], [10, 70, 70, 20]
        for i in range(1001):
            p = i / 1000
            value = curve_value(positions, values, p)
            self.assertGreaterEqual(value, 10)
            self.assertLessEqual(value, 70)
            if .3 <= p <= .6:
                self.assertAlmostEqual(value, 70)

    def test_gentle_preset_stays_dim_longer(self):
        gentle = {**copy.deepcopy(DEFAULT), "curve": preset("gentle")["curve"]}
        levels = [compile_sunrise(gentle).light_at(i / 1000) for i in range(1001)]
        self.assertEqual(levels, sorted(levels))
        self.assertLess(sample(gentle, .4)["brightness"], sample(DEFAULT, .4)["brightness"])
        self.assertEqual(sample(gentle, 1)["kelvin"], 3500)

    def test_stage_boundaries_have_continuous_nonzero_slopes(self):
        positions, values, epsilon = [0, .5, 1], [1, 40, 70], .00001
        center = curve_value(positions, values, .5)
        left = (center - curve_value(positions, values, .5 - epsilon)) / epsilon
        right = (curve_value(positions, values, .5 + epsilon) - center) / epsilon
        self.assertGreater(left, 0)
        self.assertAlmostEqual(left, right, delta=.01)

    async def test_thirty_second_test_has_frequent_updates_and_finishes(self):
        with tempfile.TemporaryDirectory() as folder:
            now = datetime(2026, 10, 12, tzinfo=UTC)
            adapter = DemoAdapter()
            frames = []
            adapter.apply = AsyncMock(side_effect=lambda frame: frames.append(frame))
            async def advance(seconds):
                nonlocal now
                now += timedelta(seconds=seconds)
                await asyncio.sleep(0)
            engine = Engine(Path(folder) / "alarm.json", adapter, clock=lambda: now, sleep=advance)
            await engine.start(seconds=30)
            await engine.task
            self.assertGreater(len(frames), 20)
            self.assertEqual(frames[-1]["brightness"], 100)
            self.assertEqual(engine.state["status"], "complete")
            self.assertEqual(now.second, 30)

    async def test_unchanged_bulb_settings_are_not_resent_each_second(self):
        with tempfile.TemporaryDirectory() as folder:
            now = datetime(2026, 10, 12, tzinfo=UTC)
            adapter = DemoAdapter()
            adapter.apply = AsyncMock()
            async def advance(seconds):
                nonlocal now
                now += timedelta(seconds=seconds)
                await asyncio.sleep(0)
            engine = Engine(Path(folder) / "alarm.json", adapter, clock=lambda: now, sleep=advance)
            engine.config["curve"] = {"brightness": [[0, 50], [1, 50]], "kelvin": [[0, 3000], [1, 3000]]}
            await engine.start(seconds=30)
            await engine.task
            adapter.apply.assert_awaited_once()


class LampTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original = TapoNativeAdapter(["192.168.1.10"], "account", "secret")
        self.engine = Engine(Path(self.temp.name) / "alarm.json", self.original)
        self.manager = LampManager(self.engine)

    async def asyncTearDown(self):
        await self.engine.stop(mark=False)
        await self.engine.adapter.close()
        self.temp.cleanup()

    def test_ip_validation_rejects_non_local_targets(self):
        for ips in (["8.8.8.8"], ["127.0.0.1"], ["::1"], ["example.com"], [None], ["169.254.1.1"]):
            with self.subTest(ips=ips), self.assertRaises(ValueError):
                lamp_ips(ips)
        self.assertEqual(lamp_ips(["192.168.1.11", "192.168.1.11"]), ["192.168.1.11"])
        self.assertEqual(lamp_ips([]), [])  # taking the last lamp out leaves a sound alarm

    async def test_verified_selection_is_saved_and_reloaded_without_credentials(self):
        with patch.object(TapoNativeAdapter, "connect", AsyncMock(return_value=["Lamp"])):
            await self.manager.select(["192.168.1.11"])
        self.assertEqual(self.engine.adapter.ips, ["192.168.1.11"])
        self.assertEqual(json.loads(self.manager.path.read_text()), {
            "ips": ["192.168.1.11"], "models": {"192.168.1.11": "L535"}, "identities": {"192.168.1.11": {}},
            "names": {"192.168.1.11": "192.168.1.11"}})
        self.assertEqual(self.manager.path.stat().st_mode & 0o777, 0o600)
        with patch.dict(os.environ, {"SUNRISE_BACKEND": "tapo-native", "TAPO_IPS": "192.168.1.10",
                                     "TAPO_USERNAME": "account", "TAPO_PASSWORD": "secret"}):
            restored = configured_adapter(Path(self.temp.name))
            self.assertEqual(restored.ips, ["192.168.1.11"])

    async def test_failed_selection_keeps_previous_adapter_and_saved_ips(self):
        self.manager.path.write_text(json.dumps({"ips": self.original.ips}))
        before = self.manager.path.read_bytes()
        with patch.object(TapoNativeAdapter, "connect", AsyncMock(side_effect=Exception("secret"))):
            with self.assertRaises(LampError) as error:
                await self.manager.select(["192.168.1.12"])
        self.assertNotIn("secret", str(error.exception))
        self.assertIs(self.engine.adapter, self.original)
        self.assertEqual(self.manager.path.read_bytes(), before)

    async def test_selection_is_blocked_during_a_run(self):
        self.engine.task = asyncio.create_task(asyncio.Event().wait())
        with self.assertRaises(LampError):
            await self.manager.select(["192.168.1.11"])
        self.assertIs(self.engine.adapter, self.original)

    async def test_scan_filters_unsupported_devices_and_tolerates_bad_response(self):
        class Item:
            def __init__(self, host, model):
                self.result = SimpleNamespace(ip=host, message={"result": {"device_model": model}})
            def get(self):
                return self.result
        class Discovery:
            async def __aiter__(self):
                for item in (Item("192.168.1.11", "L535E(US)"), Item("192.168.1.12", "P110"),
                             Item("192.168.1.13", "L930"), Item("8.8.8.8", "L535")):
                    yield item
        def row(host, model):
            return {"ip": host, "name": "Bedroom" if model == "L535" else "Strip", "model": model,
                    "available": True, "error": None}
        with patch("tapo.ApiClient.discover_devices_raw", AsyncMock(return_value=Discovery())), \
             patch.object(self.manager, "_probe", AsyncMock(side_effect=row)) as probe:
            result = await self.manager.scan()
        self.assertEqual(probe.await_count, 2)
        probe.assert_any_await("192.168.1.11", "L535")
        probe.assert_any_await("192.168.1.13", "L930")
        self.assertEqual({item["ip"] for item in result["lamps"]},
                         {"192.168.1.10", "192.168.1.11", "192.168.1.13"})
        self.assertFalse(next(item for item in result["lamps"] if item["ip"] == "192.168.1.11")["selected"])

    async def test_strip_model_is_verified_saved_and_restored_alongside_bulb(self):
        strip = "192.168.1.13"
        self.manager.inventory[strip] = {"ip": strip, "name": "Strip", "model": "L930",
                                         "available": True, "error": None}
        with patch.object(TapoNativeAdapter, "connect", AsyncMock(return_value=["Lamp", "Strip"])):
            await self.manager.select(self.original.ips + [strip])
        saved = json.loads(self.manager.path.read_text())
        self.assertEqual(saved["models"], {"192.168.1.10": "L535", strip: "L930"})
        with patch.dict(os.environ, {"SUNRISE_BACKEND": "tapo-native", "TAPO_IPS": "192.168.1.10",
                                     "TAPO_USERNAME": "account", "TAPO_PASSWORD": "secret"}):
            restored = configured_adapter(Path(self.temp.name))
        self.assertEqual(restored.models, saved["models"])
        self.assertEqual(restored.ips, saved["ips"])

    def test_legacy_selection_loads_as_bulbs_without_writing_data(self):
        content = json.dumps({"ips": self.original.ips})
        self.manager.path.write_text(content)
        with patch.dict(os.environ, {"SUNRISE_BACKEND": "tapo-native", "TAPO_IPS": "192.168.1.10",
                                     "TAPO_USERNAME": "account", "TAPO_PASSWORD": "secret"}):
            restored = configured_adapter(Path(self.temp.name))
        self.assertEqual(restored.models, {"192.168.1.10": "L535"})
        self.assertEqual(self.manager.path.read_text(), content)

    async def test_manual_strip_model_bypasses_discovery_and_is_checked_against_device(self):
        from unittest.mock import Mock
        strip = SimpleNamespace(get_device_info=AsyncMock(return_value=SimpleNamespace(model="L930-5", nickname="Strip")),
                                set=Mock(), off=AsyncMock())
        client = SimpleNamespace(l930=AsyncMock(return_value=strip))
        with patch("tapo.ApiClient", return_value=client):
            result = await self.manager.probe("192.168.1.13", "L930")
        self.assertEqual(next(row for row in result["lamps"] if row["ip"] == "192.168.1.13")["model"], "L930")
        strip.set.assert_not_called()
        strip.off.assert_not_awaited()


class UpdateApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_presets_api_is_a_draft_and_a_preset_can_be_saved(self):
        original = copy.deepcopy(self.engine.config)
        response = await self.client.get("/api/presets")
        self.assertEqual(response.status, 200)
        presets = (await response.json())["presets"]
        self.assertEqual([row["id"] for row in presets], ["classic", "gentle", "quick", "natural", "philips", "lumie", "beurer"])
        self.assertEqual(self.engine.config, original)
        self.assertFalse(self.engine.path.exists())
        gentle = presets[1]
        updated = {**original, "curve": gentle["curve"], "duration": gentle["duration"]}
        self.assertEqual((await self.client.put("/api/config", json=updated)).status, 200)
        self.assertEqual(self.engine.config["duration"], 45)
        self.assertEqual(self.engine.config["wake_time"], original["wake_time"])
        self.assertEqual(self.engine.config["curve"], gentle["curve"])
        self.assertLess(len(json.dumps(updated).encode()), 4096)
        for old in ("/api/gentle", "/api/full-color"):
            self.assertIn((await self.client.post(old, json={})).status, (404, 405))

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", DemoAdapter())
        self.client = TestClient(TestServer(create_app(self.engine)), cookie_jar=CookieJar(unsafe=True))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def test_new_controls_open_directly_and_preset_does_not_save_alarm(self):
        self.assertEqual((await self.client.get("/api/lamps")).status, 200)
        original = copy.deepcopy(self.engine.config)
        self.assertEqual((await self.client.get("/api/presets")).status, 200)
        self.assertEqual(self.engine.config, original)
        self.assertFalse(self.engine.path.exists())

    async def test_thirty_second_api_run(self):
        response = await self.client.post("/api/run", json={"seconds": 30})
        self.assertEqual(response.status, 200)
        await asyncio.sleep(0)
        self.assertTrue(self.engine.active())
        await self.client.post("/api/stop", json={})
        self.assertFalse(self.engine.active())

    async def test_lamp_selection_api_preserves_alarm_and_hides_credentials(self):
        self.engine.adapter = TapoNativeAdapter(["192.168.1.10"], "account", "secret")
        with patch.object(TapoNativeAdapter, "connect", AsyncMock(return_value=["Lamp"])):
            response = await self.client.put("/api/lamps", json={"ips": ["192.168.1.11"]})
        self.assertEqual(response.status, 200)
        body = await response.text()
        self.assertNotIn("secret", body)
        self.assertNotIn("account", body)
        self.assertEqual(self.engine.adapter.ips, ["192.168.1.11"])
        self.assertEqual(self.engine.config, DEFAULT)
        self.assertFalse(self.engine.path.exists())
