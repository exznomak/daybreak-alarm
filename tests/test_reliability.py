import asyncio
import copy
import io
import json
import logging
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import quote, quote_plus

from aiohttp.test_utils import TestClient, TestServer
from app import create_app
from curves import PRESETS, preset
from devices import DemoAdapter, LightConnectionError, TapoNativeAdapter
from diagnostics import LOG, SafeFormatter, read_log, setup_logging
from lamps import configured_adapter, validate_selection
from storage import load_json, write_json
from sunrise import DEFAULT, UTC, Engine, compile_sunrise, sample


class CurveCacheTests(unittest.TestCase):
    def test_compiled_curve_matches_the_one_shot_helper(self):
        configs = [DEFAULT] + [{**copy.deepcopy(DEFAULT), "curve": row["curve"], "max_brightness": 63, "warmth": 37} for row in PRESETS]
        for config in configs:
            compiled = compile_sunrise(config)
            for i in range(1001):
                self.assertEqual(compiled.sample(i / 1000), sample(config, i / 1000))


class TimerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.wall = datetime(2026, 10, 12, 11, tzinfo=UTC)
        self.mono = 100.0
        self.adapter = DemoAdapter()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", self.adapter,
                             clock=lambda: self.wall, monotonic=lambda: self.mono)
        self.progress = []
        async def advance(seconds):
            self.progress.append(self.engine.state["progress"])
            self.mono += seconds
            self.wall += timedelta(seconds=seconds)
            await asyncio.sleep(0)
        self.engine.sleep = advance

    async def asyncTearDown(self):
        await self.engine.stop(mark=False)
        self.temp.cleanup()

    async def test_forward_and_backward_wall_clock_jumps_do_not_change_fade(self):
        for jump in (3600, -3600):
            self.progress = []
            original_sleep = self.engine.sleep
            jumped = False
            async def advance(seconds):
                nonlocal jumped
                if not jumped:
                    self.wall += timedelta(seconds=jump)
                    jumped = True
                await original_sleep(seconds)
            self.engine.sleep = advance
            beginning = self.mono
            await self.engine.start(seconds=30)
            await self.engine.task
            self.assertAlmostEqual(self.mono - beginning, 30)
            self.assertEqual(self.progress, sorted(self.progress))
            self.assertEqual(self.engine.state["status"], "complete")
            self.assertEqual(self.engine.state["frame"]["brightness"], 100)
            self.engine.sleep = original_sleep

    async def test_manual_test_gets_full_duration_after_connection(self):
        frames = []
        connected = False
        async def connect():
            nonlocal connected
            if not connected:
                self.mono += 7
                self.wall += timedelta(seconds=7)
                connected = True
            return self.adapter.targets
        self.adapter.connect = AsyncMock(side_effect=connect)
        self.adapter.apply = AsyncMock(side_effect=lambda frame: frames.append(frame))
        beginning = self.mono
        await self.engine.start(seconds=30)
        await self.engine.task
        self.assertEqual(self.mono - beginning, 37)
        self.assertEqual((frames[0]["brightness"], frames[-1]["brightness"]), (1, 100))

    async def test_scheduled_catchup_stays_on_monotonic_deadline(self):
        beginning = self.mono
        await self.engine.start(seconds=30, start=self.wall - timedelta(seconds=5), key="scheduled-test")
        self.wall -= timedelta(hours=1)
        await self.engine.task
        self.assertEqual(self.mono - beginning, 25)
        self.assertAlmostEqual(self.progress[0], 5 / 30)

    async def test_rejoined_lamp_receives_current_plateau_frame(self):
        self.adapter.generation = 0
        self.engine.config["curve"] = {"brightness": [[0, 50], [1, 50]], "kelvin": [[0, 3000], [1, 3000]]}
        self.adapter.apply = AsyncMock()
        sleep = self.engine.sleep
        changed = False
        async def advance(seconds):
            nonlocal changed
            if not changed:
                self.adapter.generation += 1
                changed = True
            await sleep(seconds)
        self.engine.sleep = advance
        await self.engine.start(seconds=30)
        await self.engine.task
        self.assertEqual(self.adapter.apply.await_count, 2)

    async def test_preflight_is_read_only_and_once_per_occurrence(self):
        self.wall = datetime(2026, 10, 12, 10, 59, 15, tzinfo=UTC)
        self.engine.config["enabled"] = True
        self.adapter.connect = AsyncMock(return_value=self.adapter.targets)
        self.adapter.apply = AsyncMock()
        await self.engine.tick()
        await self.engine.preflight_task
        self.adapter.connect.assert_awaited_once()
        self.adapter.apply.assert_not_awaited()
        self.wall += timedelta(seconds=10)
        await self.engine.tick()
        self.assertEqual(self.adapter.connect.await_count, 1)


class StorageTests(unittest.TestCase):
    def test_corrupt_alarm_recovers_full_profile_and_completed_history(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "alarm.json"
            engine = Engine(path, DemoAdapter())
            engine.config.update(enabled=True, wake_time="07:45", curve=preset("gentle")["curve"], warmth=20, max_brightness=80)
            engine.finished = ["already-completed"]
            engine.save()
            expected = copy.deepcopy(engine.config)
            path.write_text("{broken")
            recovered = Engine(path, DemoAdapter())
            self.assertEqual(recovered.config, expected)
            self.assertEqual(recovered.finished, ["already-completed"])
            self.assertIn("recovered", recovered.settings_notice)
            self.assertEqual(len(list(path.parent.glob("alarm.json.corrupt-*"))), 1)
            self.assertEqual(json.loads(path.read_text())["config"], expected)

    def test_no_good_alarm_backup_disables_alarm_without_destroying_bad_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "alarm.json"
            path.write_text("bad-primary")
            path.with_name("alarm.json.bak").write_text("bad-backup")
            engine = Engine(path, DemoAdapter())
            self.assertFalse(engine.config["enabled"])
            self.assertIsNotNone(engine.settings_notice)
            self.assertEqual(path.read_text(), "bad-primary")

    def test_invalid_write_cannot_poison_good_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "lights.json"
            valid = {"ips": ["192.168.1.10"], "models": {"192.168.1.10": "L535"}}
            write_json(path, valid, validate_selection)
            with self.assertRaises(ValueError):
                write_json(path, {"ips": ["8.8.8.8"]}, validate_selection)
            self.assertEqual(json.loads(path.with_name("lights.json.bak").read_text()), valid)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_saved_lamp_identities_recover_and_bad_selection_disables_alarm(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "SUNRISE_BACKEND": "tapo-native", "TAPO_IPS": "192.168.1.10", "TAPO_USERNAME": "account", "TAPO_PASSWORD": "secret"
        }, clear=True):
            data = Path(folder)
            path = data / "lights.json"
            valid = {"ips": ["192.168.1.11"], "models": {"192.168.1.11": "L930"},
                     "identities": {"192.168.1.11": {"mac": "aabbccddee11"}}}
            write_json(path, valid, validate_selection)
            path.write_text("broken")
            adapter = configured_adapter(data)
            self.assertEqual(adapter.ips, ["192.168.1.11"])
            self.assertEqual(adapter.identities, valid["identities"])
            self.assertIn("recovered", adapter.selection_notice)
            engine = Engine(data / "alarm.json", DemoAdapter())
            engine.config["enabled"] = True
            engine.save()
            path.write_text("broken")
            path.with_name("lights.json.bak").write_text("broken")
            invalid = configured_adapter(data)
            recovered = Engine(engine.path, invalid)
            self.assertFalse(recovered.config["enabled"])
            self.assertTrue(invalid.selection_invalid)


class NativeConnectionTests(unittest.IsolatedAsyncioTestCase):
    def light(self, name, mac):
        builder = Mock()
        for method in ("brightness", "color_temperature", "hue_saturation"):
            getattr(builder, method).return_value = builder
        builder.send = AsyncMock()
        light = SimpleNamespace(get_device_info=AsyncMock(return_value=SimpleNamespace(model="L535", nickname=name, mac=mac, device_id="id-"+mac)),
                                set=Mock(return_value=builder), off=AsyncMock())
        return light, builder

    async def test_connections_are_parallel_but_bounded_to_four(self):
        hosts = ["192.168.1." + str(i) for i in range(10, 16)]
        active, maximum = 0, 0
        async def connect(host):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(.01)
            active -= 1
            return self.light(host, "aabbccddee"+host.split(".")[-1])[0]
        adapter = TapoNativeAdapter(hosts, "account", "secret")
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=connect)):
            await adapter.connect()
            self.assertEqual(maximum, 4)
            self.assertEqual(adapter.available_count, 6)
        await adapter.close()

    async def test_offline_lamp_does_not_block_healthy_lamp_or_recreate_its_client(self):
        good, builder = self.light("Healthy", "aabbccddee10")
        restored, _ = self.light("Restored", "aabbccddee11")
        calls = []
        reconnecting = asyncio.Event()
        release = asyncio.Event()
        retry = False
        async def connect(host):
            calls.append(host)
            if host.endswith(".10"):
                return good
            if not retry:
                raise TimeoutError()
            reconnecting.set()
            await release.wait()
            return restored
        adapter = TapoNativeAdapter(["192.168.1.10", "192.168.1.11"], "account", "secret")
        now = 0
        adapter.monotonic = lambda: now
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=connect)):
            await adapter.connect()
            self.assertEqual(adapter.available_count, 1)
            await adapter.apply({"kind": "white", "brightness": 40, "kelvin": 2500})
            builder.send.assert_awaited_once()
            now, retry = 3, True
            await adapter.connect()
            await reconnecting.wait()
            await adapter.apply({"kind": "white", "brightness": 41, "kelvin": 2500})
            self.assertEqual(builder.send.await_count, 2)
            self.assertEqual(adapter.available_count, 1)
            release.set()
            await adapter.entries[1].task
            self.assertEqual(adapter.available_count, 2)
            self.assertEqual(calls.count("192.168.1.10"), 1)
        await adapter.close()

    async def test_changed_ip_is_found_by_identity_and_verified_before_writes(self):
        wrong, wrong_builder = self.light("Same name", "aabbccddee99")
        expected, builder = self.light("Same name", "aabbccddee10")
        old, new = "192.168.1.10", "192.168.1.20"
        async def connect(host):
            return wrong if host == old else expected
        class Discovery:
            def __aiter__(self):
                async def entries():
                    result = SimpleNamespace(ip=new, message={"result": {"device_model": "L535", "mac": "AA-BB-CC-DD-EE-10"}})
                    yield SimpleNamespace(get=lambda: result)
                return entries()
        adapter = TapoNativeAdapter([old], "account", "secret", identities={old: {"mac": "aabbccddee10"}})
        saved = []
        adapter.set_persistence(lambda value: saved.append(copy.deepcopy(value)))
        now = 0
        adapter.monotonic = lambda: now
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=connect)), \
             patch("tapo.ApiClient.discover_devices_raw", new=AsyncMock(return_value=Discovery())):
            with self.assertRaises(LightConnectionError):
                await adapter.connect()
            self.assertEqual(saved, [])
            wrong.set.assert_not_called()
            now = 3
            await adapter.connect()
            self.assertEqual(adapter.ips, [new])
            self.assertEqual(saved[-1]["identities"][new]["mac"], "aabbccddee10")
            expected.set.assert_not_called()
            await adapter.apply({"kind": "white", "brightness": 40, "kelvin": 2500})
            builder.send.assert_awaited_once()
            wrong_builder.send.assert_not_awaited()
        await adapter.close()

    async def test_strict_selection_still_requires_all_lamps(self):
        good, _ = self.light("Healthy", "aabbccddee10")
        async def connect(host):
            if host.endswith(".11"):
                raise TimeoutError()
            return good
        adapter = TapoNativeAdapter(["192.168.1.10", "192.168.1.11"], "account", "secret")
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=connect)):
            with self.assertRaises(LightConnectionError):
                await adapter.connect(strict=True)
            self.assertEqual(adapter.available_count, 1)
        await adapter.close()

    async def test_reused_ip_auth_failure_can_find_known_lamp_without_retrying_wrong_login(self):
        expected, _ = self.light("Expected", "aabbccddee10")
        old, new = "192.168.1.10", "192.168.1.20"
        calls = []
        async def connect(host):
            calls.append(host)
            if host == old:
                raise Exception("TPAP_CREDENTIALS secret")
            return expected
        class Discovery:
            def __aiter__(self):
                async def entries():
                    found = SimpleNamespace(ip=new, message={"result": {"device_model": "L535", "mac": "aabbccddee10"}})
                    yield SimpleNamespace(get=lambda: found)
                return entries()
        adapter = TapoNativeAdapter([old], "account", "secret", identities={old: {"mac": "aabbccddee10"}})
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=connect)), \
             patch("tapo.ApiClient.discover_devices_raw", new=AsyncMock(return_value=Discovery())):
            await adapter.connect()
            self.assertEqual(calls, [old, new])
            self.assertEqual(adapter.ips, [new])
            expected.set.assert_not_called()
        await adapter.close()

    async def test_close_cancels_pending_connections_without_late_state_changes(self):
        entered = asyncio.Event()
        async def connect(host):
            entered.set()
            await asyncio.Event().wait()
        adapter = TapoNativeAdapter(["192.168.1.10"], "account", "secret")
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=connect)):
            work = asyncio.create_task(adapter.connect())
            await entered.wait()
            await adapter.close()
            with self.assertRaises(asyncio.CancelledError):
                await work
            self.assertFalse(adapter.ready)
            self.assertEqual(adapter.available_count, 0)


class LogTests(unittest.TestCase):
    def test_formatter_redacts_plain_and_encoded_secrets_and_control_characters(self):
        secret = "my&p ass!"
        formatter = SafeFormatter([secret])
        text = " ".join((secret, quote(secret, safe=""), quote_plus(secret))) + "\nforged"
        result = formatter.format(logging.LogRecord("daybreak", logging.INFO, "", 0, text, (), None))
        for value in (secret, quote(secret, safe=""), quote_plus(secret)):
            self.assertNotIn(value, result)
        self.assertNotIn("\n", result)

    def test_logs_rotate_with_private_permissions_and_bounded_history(self):
        original, level, propagate = list(LOG.handlers), LOG.level, LOG.propagate
        with tempfile.TemporaryDirectory() as folder, redirect_stderr(io.StringIO()):
            try:
                setup_logging(Path(folder), ["secret"])
                LOG.handlers[0].maxBytes = 120
                for i in range(12):
                    LOG.info("event-%s secret", i)
                files = list((Path(folder) / "logs").glob("daybreak.log*"))
                self.assertLessEqual(len(files), 4)
                for path in files:
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    self.assertNotIn("secret", path.read_text())
                self.assertIn("event-11", read_log(folder))
            finally:
                for handler in LOG.handlers:
                    handler.close()
                LOG.handlers = original
                LOG.setLevel(level)
                LOG.propagate = propagate


class ReliabilityApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", DemoAdapter())
        self.client = TestClient(TestServer(create_app(self.engine)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def test_failed_save_returns_clear_error_and_keeps_old_alarm(self):
        old = copy.deepcopy(self.engine.config)
        with patch("sunrise.write_json", side_effect=OSError("disk problem")):
            response = await self.client.patch("/api/config", json={"wake_time": "08:10"})
        self.assertEqual(response.status, 503)
        self.assertIn("storage", (await response.json())["error"])
        self.assertEqual(self.engine.config, old)

    async def test_logs_download_and_recovery_notice_are_available(self):
        folder = self.engine.path.parent / "logs"
        folder.mkdir()
        (folder / "daybreak.log").write_text("run_complete\n")
        response = await self.client.get("/api/logs")
        self.assertEqual(response.status, 200)
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertEqual(await response.text(), "run_complete\n")
        self.engine.settings_notice = "Settings recovered"
        response = await self.client.get("/api/status")
        self.assertEqual((await response.json())["settings_notice"], "Settings recovered")

    async def test_invalid_lamp_selection_cannot_be_enabled_by_phone(self):
        self.engine.adapter.selection_invalid = True
        response = await self.client.put("/api/alarm", json={"enabled": True, "days": [0]})
        self.assertEqual(response.status, 409)
        self.assertFalse(self.engine.config["enabled"])
