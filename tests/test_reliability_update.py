import asyncio
import copy
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer
from app import create_app
from devices import DemoAdapter, LightConnectionError, TapoNativeAdapter
from sunrise import DEFAULT, Engine, UTC
import storage


def bulb(send=None, mac="aabbccddee10"):
    builder = Mock()
    for name in ("brightness", "color_temperature", "hue_saturation"):
        getattr(builder, name).return_value = builder
    builder.send = AsyncMock(side_effect=send)
    return SimpleNamespace(set=Mock(return_value=builder), off=AsyncMock(),
                           get_device_info=AsyncMock(return_value=SimpleNamespace(
                               model="L535", nickname=mac, mac=mac))), builder


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_lamp_does_not_delay_healthy_and_queue_keeps_only_latest(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow(device):
            entered.set()
            await release.wait()
        good, good_builder = bulb()
        bad, bad_builder = bulb(slow)
        adapter = TapoNativeAdapter(["192.168.1.10", "192.168.1.11"], "account", "secret")
        adapter.devices = [good, bad]
        frame = {"kind": "white", "brightness": 1, "kelvin": 2500}
        try:
            await adapter.submit(frame)
            await asyncio.wait_for(entered.wait(), 1)
            for level in range(2, 51):
                await adapter.submit({**frame, "brightness": level})
                await asyncio.sleep(0)
            self.assertEqual(good_builder.send.await_count, 50)
            self.assertEqual(bad_builder.send.await_count, 1)
            self.assertEqual(adapter.entries[1].pending_frame["brightness"], 50)
            release.set()
            final = {**frame, "brightness": 50}
            self.assertEqual(await adapter.finish_delivery(final), [])
            self.assertEqual(bad_builder.send.await_count, 2)
            self.assertEqual(bad_builder.brightness.call_args_list[-1].args, (50,))
        finally:
            await adapter.close()

    async def test_off_cancels_pending_delivery_before_switching_off(self):
        entered = asyncio.Event()
        async def slow(device):
            entered.set()
            await asyncio.Event().wait()
        device, builder = bulb(slow)
        adapter = TapoNativeAdapter(["192.168.1.10"], "account", "secret")
        adapter.devices = [device]
        await adapter.submit({"kind": "white", "brightness": 10, "kelvin": 2500})
        await entered.wait()
        await adapter.submit({"kind": "white", "brightness": 90, "kelvin": 2500})
        await adapter.off()
        await asyncio.sleep(0)
        device.off.assert_awaited_once()
        self.assertEqual(builder.send.await_count, 1)
        self.assertTrue(all(entry.pending_frame is None for entry in adapter.entries))
        await adapter.close()

    async def test_final_result_reports_lamp_that_failed_during_delivery(self):
        good, _ = bulb()
        bad, _ = bulb(lambda device: (_ for _ in ()).throw(TimeoutError()))
        adapter = TapoNativeAdapter(["192.168.1.10", "192.168.1.11"], "account", "secret")
        adapter.devices = [good, bad]
        frame = {"kind": "white", "brightness": 100, "kelvin": 3000}
        await adapter.submit(frame)
        self.assertEqual(await adapter.finish_delivery(frame), ["192.168.1.11"])
        await adapter.close()

    async def test_repeated_candidate_cannot_bypass_authentication_block(self):
        adapter = TapoNativeAdapter(["192.168.1.10"], "account", "secret",
                                    identities={"192.168.1.10": {"mac": "aabbccddee10"}})
        entry = adapter.entries[0]
        entry.candidate_host = "192.168.1.20"
        async def rediscover():
            # Even a repeated untrusted discovery result cannot override the block.
            entry.candidate_host = "192.168.1.20"
        adapter._rediscover = rediscover
        client = SimpleNamespace(l535=AsyncMock(side_effect=Exception("TPAP_CREDENTIALS secret")))
        with patch("tapo.ApiClient", return_value=client):
            with self.assertRaises(LightConnectionError):
                await adapter.connect()
            self.assertEqual(client.l535.await_count, 1)
            with self.assertRaises(LightConnectionError):
                await adapter.check()  # An explicit user check permits one retry.
            self.assertEqual(client.l535.await_count, 2)
        await adapter.close()


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", DemoAdapter())
        self.engine.save()

    async def asyncTearDown(self):
        await self.engine.stop(mark=False)
        self.temp.cleanup()

    async def test_stop_and_off_survive_history_write_failure_and_retry(self):
        entered = asyncio.Event()
        async def connect():
            entered.set()
            await asyncio.Event().wait()
        self.engine.adapter.connect = connect
        self.engine.adapter.off = AsyncMock()
        await self.engine.start(key="scheduled-test")
        await entered.wait()
        with patch("sunrise.write_json", side_effect=OSError("disk full")):
            await self.engine.stop(off=True)
        self.assertFalse(self.engine.active())
        self.engine.adapter.off.assert_awaited_once()
        self.assertIn("scheduled-test", self.engine.finished)
        self.assertTrue(self.engine.persistence_pending)
        self.engine.next_save_retry = 0
        await self.engine.tick()
        self.assertFalse(self.engine.persistence_pending)
        self.assertIn("scheduled-test", json.loads(self.engine.path.read_text())["finished"])

    def test_backup_failure_after_commit_does_not_diverge_memory_and_disk(self):
        replace = storage._replace
        calls = 0
        def fail_final_backup(path, value):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("disk full")
            return replace(path, value)
        changed = {**self.engine.config, "wake_time": "07:45"}
        with patch("storage._replace", side_effect=fail_final_backup):
            self.engine.update_config(changed)
        self.assertEqual(self.engine.config, changed)
        self.assertEqual(json.loads(self.engine.path.read_text())["config"], changed)
        self.assertIn("backup", self.engine.storage_notice)

    def test_precommit_failure_preserves_old_memory_and_disk(self):
        previous = self.engine.path.read_bytes()
        with patch("storage._replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.engine.update_config({**self.engine.config, "wake_time": "07:45"})
        self.assertEqual(self.engine.path.read_bytes(), previous)
        self.assertEqual(self.engine.config["wake_time"], "06:30")

    def test_directory_sync_failure_reports_committed_settings(self):
        sync = os.fsync
        def fail_directory(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("directory sync failed")
            sync(fd)
        with patch("storage.os.fsync", side_effect=fail_directory):
            self.engine.update_config({**self.engine.config, "wake_time": "07:45"})
        self.assertEqual(self.engine.config["wake_time"], "07:45")
        self.assertEqual(json.loads(self.engine.path.read_text())["config"]["wake_time"], "07:45")
        self.assertIn("durability", self.engine.storage_notice)


class WindowTests(unittest.IsolatedAsyncioTestCase):
    async def test_lamps_return_after_old_retry_limit_and_rejoin_current_progress(self):
        now = datetime(2026, 10, 14, 11, tzinfo=UTC)
        elapsed = 0
        frames = []
        adapter = DemoAdapter()
        async def connect():
            if elapsed < 90:
                raise LightConnectionError(["Lamp"])
        adapter.connect = connect
        adapter.apply = AsyncMock(side_effect=lambda frame: frames.append(frame))
        async def advance(seconds):
            nonlocal elapsed
            elapsed += seconds
            await asyncio.sleep(0)
        with tempfile.TemporaryDirectory() as folder:
            engine = Engine(Path(folder) / "alarm.json", adapter,
                            clock=lambda: now + timedelta(seconds=elapsed), sleep=advance)
            await engine.start(seconds=120, key="morning")
            await engine.task
            self.assertEqual(engine.state["status"], "complete")
            self.assertGreater(frames[0]["brightness"], 50)
            self.assertEqual(frames[-1]["brightness"], 100)
            self.assertEqual(elapsed, 120)

    async def test_stop_owns_startup_preflight_and_bad_json_is_400(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        adapter = DemoAdapter()
        adapter.identities = {}
        async def preflight():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        adapter.preflight = preflight
        with tempfile.TemporaryDirectory() as folder:
            engine = Engine(Path(folder) / "alarm.json", adapter)
            engine.schedule = AsyncMock()
            async with TestClient(TestServer(create_app(engine))) as client:
                await entered.wait()
                response = await client.post("/api/stop", json={})
                self.assertEqual(response.status, 200)
                self.assertTrue(cancelled.is_set())
                for path in ("run", "stop", "lamps/probe"):
                    for value in ([], None, "bad"):
                        response = await client.post("/api/" + path, data=json.dumps(value),
                                                     headers={"Content-Type": "application/json"})
                        self.assertEqual(response.status, 400, path)
