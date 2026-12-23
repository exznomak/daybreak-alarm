import asyncio
import base64
import copy
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from devices import TapoNativeAdapter
from lamps import LampManager
from sunrise import Engine


class MaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = 100.0
        self.adapter = TapoNativeAdapter(["192.168.1.10", "192.168.1.11"], "account", "secret")
        self.adapter.monotonic = lambda: self.now
        self.adapter._rediscover = AsyncMock()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", self.adapter,
                             monotonic=lambda: self.now)
        self.lamps = [self.bulb(i) for i in range(2)]
        self.clients = [SimpleNamespace(l535=AsyncMock(return_value=lamp)) for lamp in self.lamps]
        self.online = True
        def client_factory(*args, **kwargs):
            client = SimpleNamespace()
            async def connect(host):
                if not self.online:
                    raise OSError("Network is unreachable")
                index = self.adapter.ips.index(host)
                return await self.clients[index].l535(host)
            client.l535 = AsyncMock(side_effect=connect)
            return client
        self.sdk = patch("tapo.ApiClient", side_effect=client_factory)
        self.sdk.start()

    def bulb(self, index):
        return SimpleNamespace(get_device_info=AsyncMock(return_value=SimpleNamespace(
            model="L535", nickname=f"Lamp {index}", mac=f"0011223344{index:02x}")),
            set=Mock(), off=AsyncMock())

    async def asyncTearDown(self):
        await self.engine.cancel_preflight()
        await self.adapter.close()
        self.sdk.stop()
        for lamp in self.lamps:
            lamp.set.assert_not_called()
            lamp.off.assert_not_awaited()
        self.temp.cleanup()

    async def maintenance(self):
        await self.engine.maybe_maintain_connections()
        if self.engine.preflight_task:
            await self.engine.preflight_task

    async def test_delayed_network_recovers_without_manual_check_or_enabled_alarm(self):
        self.online = False
        await self.engine.preflight()
        self.assertFalse(self.adapter.ready)
        self.assertFalse(self.engine.config["enabled"])
        before = copy.deepcopy(self.engine.config)
        # Mimic the failed boot preflight and later Wi-Fi availability.
        self.now += 40
        self.online = True
        await self.maintenance()
        self.assertTrue(self.adapter.ready)
        self.assertEqual(self.engine.config, before)
        self.assertTrue(all(e.last_seen for e in self.adapter.entries))

    async def test_healthy_reads_every_minute_reuse_clients_and_do_not_log_connects(self):
        await self.adapter.connect()
        sessions = [e.client for e in self.adapter.entries]
        generation = self.adapter.generation
        for lamp in self.lamps:
            lamp.get_device_info.reset_mock()
        await self.maintenance()
        self.now += 59
        await self.maintenance()
        self.assertTrue(all(l.get_device_info.await_count == 0 for l in self.lamps))
        self.now += 1
        with patch("devices.LOG.info") as log:
            await self.maintenance()
        log.assert_not_called()
        self.assertEqual([e.client for e in self.adapter.entries], sessions)
        self.assertEqual(self.adapter.generation, generation)
        self.assertTrue(all(l.get_device_info.await_count == 1 for l in self.lamps))
        self.now += 5
        await self.maintenance()
        self.assertTrue(all(l.get_device_info.await_count == 1 for l in self.lamps))

    async def test_expired_session_retries_only_failed_lamp_after_backoff(self):
        await self.adapter.connect()
        healthy_client = self.adapter.entries[1].client
        self.lamps[0].get_device_info.side_effect = Exception("SESSION_TIMEOUT")
        self.now += 60
        await self.maintenance()
        self.assertIsNone(self.adapter.entries[0].device)
        self.assertFalse(self.adapter.entries[0].blocked)
        attempts = self.clients[0].l535.await_count
        self.lamps[0].get_device_info.side_effect = None
        self.now += 1
        await self.maintenance()
        self.assertEqual(self.clients[0].l535.await_count, attempts)
        self.now += 4
        await self.maintenance()
        self.assertTrue(self.adapter.ready)
        self.assertEqual(self.clients[0].l535.await_count, attempts + 1)
        self.assertIs(self.adapter.entries[1].client, healthy_client)

    async def test_offline_backoff_is_respected(self):
        self.online = False
        await self.adapter.maintain_connections()
        first = [e.next_retry for e in self.adapter.entries]
        self.assertEqual(first, [102, 102])
        await self.adapter.maintain_connections()
        self.assertEqual([e.failures for e in self.adapter.entries], [1, 1])
        self.now = 102
        await self.adapter.maintain_connections()
        self.assertEqual([e.failures for e in self.adapter.entries], [2, 2])
        self.assertEqual([e.next_retry for e in self.adapter.entries], [107, 107])

    async def test_authentication_block_is_not_cleared_or_retried(self):
        await self.adapter.connect()
        self.lamps[0].get_device_info.side_effect = Exception("INVALID_CREDENTIAL")
        await self.adapter.maintain_connections(check_healthy=True)
        self.assertTrue(self.adapter.entries[0].blocked)
        calls = self.clients[0].l535.await_count
        self.now += 600
        await self.adapter.maintain_connections(check_healthy=True)
        self.assertEqual(self.clients[0].l535.await_count, calls)
        self.assertTrue(self.adapter.entries[0].blocked)

    async def test_identity_mismatch_is_never_adopted(self):
        await self.adapter.connect()
        original = dict(self.adapter.entries[0].identity)
        self.lamps[0].get_device_info.return_value.mac = "ffffffffffff"
        await self.adapter.maintain_connections(check_healthy=True)
        self.assertIsNone(self.adapter.entries[0].device)
        self.assertEqual(self.adapter.entries[0].identity, original)

    async def test_single_owned_pass_and_stop_cancellation(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.adapter.maintain_connections = AsyncMock(side_effect=blocked)
        await self.engine.maybe_maintain_connections()
        await entered.wait()
        owned = self.engine.preflight_task
        self.now += 60
        await self.engine.maybe_maintain_connections()
        self.assertIs(self.engine.preflight_task, owned)
        self.adapter.maintain_connections.assert_awaited_once()
        await asyncio.wait_for(self.engine.stop(), 1)
        self.assertTrue(cancelled.is_set())
        self.assertIsNone(self.engine.preflight_task)

    async def test_start_cancels_maintenance_before_run(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.adapter.maintain_connections = AsyncMock(side_effect=blocked)
        await self.engine.maybe_maintain_connections()
        await entered.wait()
        async def run(*args, **kwargs):
            self.assertTrue(cancelled.is_set())
        self.engine._run = AsyncMock(side_effect=run)
        await asyncio.wait_for(self.engine.start(seconds=30), 1)
        await self.engine.task
        self.engine._run.assert_awaited_once()

    async def test_active_run_and_existing_preflight_are_not_interrupted(self):
        self.engine.task = asyncio.create_task(asyncio.Event().wait())
        await self.engine.maybe_maintain_connections()
        self.assertIsNone(self.engine.preflight_task)
        self.engine.task.cancel()
        await asyncio.gather(self.engine.task, return_exceptions=True)
        self.engine.preflight_task = asyncio.create_task(asyncio.Event().wait())
        existing = self.engine.preflight_task
        await self.engine.maybe_maintain_connections()
        self.assertIs(self.engine.preflight_task, existing)

    async def test_cancelling_adapter_pass_cancels_pending_lamp_reads(self):
        await self.adapter.connect()
        entered = asyncio.Event()
        async def blocked():
            entered.set()
            await asyncio.Event().wait()
        self.lamps[0].get_device_info.side_effect = blocked
        task = asyncio.create_task(self.adapter.maintain_connections(check_healthy=True))
        await entered.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(all(e.task.done() for e in self.adapter.entries))
        self.assertFalse(self.adapter._lock.locked())
        self.assertTrue(all(not e.io_lock.locked() for e in self.adapter.entries))

    async def test_scheduled_preflight_takes_priority_over_maintenance(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.adapter.maintain_connections = AsyncMock(side_effect=blocked)
        await self.engine.maybe_maintain_connections()
        await entered.wait()
        self.engine.config.update(enabled=True, timezone="UTC", wake_time="07:00", duration=30,
                                  days=list(range(7)))
        self.engine.clock = lambda: datetime(2026, 10, 20, 6, 29, 30, tzinfo=timezone.utc)
        async def preflight():
            self.assertTrue(cancelled.is_set())
        self.adapter.preflight = AsyncMock(side_effect=preflight)
        await asyncio.wait_for(self.engine.tick(), 1)
        await self.engine.preflight_task
        self.adapter.preflight.assert_awaited_once()

    async def test_lamp_selection_cancels_maintenance_before_replacing_adapter(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.adapter.maintain_connections = AsyncMock(side_effect=blocked)
        await self.engine.maybe_maintain_connections()
        await entered.wait()
        try:
            await asyncio.wait_for(LampManager(self.engine).select([self.adapter.ips[0]]), 1)
            self.assertTrue(cancelled.is_set())
            self.assertIsNot(self.engine.adapter, self.adapter)
            self.assertTrue(self.engine.adapter.ready)
        finally:
            await self.engine.adapter.close()

    async def test_firmware_compatibility_read_is_quiet_during_maintenance(self):
        await self.adapter.connect()
        for index, lamp in enumerate(self.lamps):
            info = lamp.get_device_info.return_value
            lamp.get_device_info_json = AsyncMock(return_value=dict(
                model=info.model, mac=info.mac,
                nickname=base64.b64encode(info.nickname.encode()).decode()))
            lamp.get_device_info.side_effect = Exception(
                'Serde(Error("missing field `dynamic_light_effect_enable`"))')
        with patch("devices.LOG.info") as log:
            await self.adapter.maintain_connections(check_healthy=True)
        log.assert_not_called()
        self.assertTrue(self.adapter.ready)

    async def test_scheduler_remains_responsive_during_blocked_maintenance(self):
        entered = asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            await asyncio.Event().wait()
        self.adapter.maintain_connections = AsyncMock(side_effect=blocked)
        scheduler = asyncio.create_task(self.engine.schedule())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            heartbeat = self.engine.scheduler_heartbeat
            self.assertIsNotNone(heartbeat)
            self.now += 2
            await asyncio.sleep(1.05)
            self.assertGreater(self.engine.scheduler_heartbeat, heartbeat)
            self.adapter.maintain_connections.assert_awaited_once()
        finally:
            scheduler.cancel()
            await asyncio.gather(scheduler, return_exceptions=True)
