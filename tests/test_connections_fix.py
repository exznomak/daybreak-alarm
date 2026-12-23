import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from devices import LightConnectionError, TapoNativeAdapter, native_error_category
from sunrise import Engine


class ConnectionFixTests(unittest.IsolatedAsyncioTestCase):
    def bulb(self, mac="aabbccddee10"):
        builder = Mock()
        builder.brightness.return_value = builder
        builder.color_temperature.return_value = builder
        builder.send = AsyncMock()
        bulb = SimpleNamespace(
            get_device_info=AsyncMock(return_value=SimpleNamespace(model="L535", nickname="Lamp", mac=mac)),
            set=Mock(return_value=builder), off=AsyncMock())
        return bulb, builder

    def adapter(self, hosts=None):
        hosts = hosts or ["192.168.1.10"]
        return TapoNativeAdapter(hosts, "account", "secret", identities={hosts[0]: {"mac": "aabbccddee10"}})

    async def test_preflight_replaces_old_sessions_without_light_writes(self):
        old, old_builder = self.bulb()
        fresh, fresh_builder = self.bulb()
        adapter = self.adapter()
        with patch("tapo.ApiClient", side_effect=[SimpleNamespace(l535=AsyncMock(return_value=old)),
                                                 SimpleNamespace(l535=AsyncMock(return_value=fresh))]):
            await adapter.connect()
            old.get_device_info.side_effect = Exception("SESSION_EXPIRED secret")
            await adapter.preflight()
        self.assertIs(adapter.entries[0].device, fresh)
        self.assertEqual(old.get_device_info.await_count, 1)
        for bulb, builder in ((old, old_builder), (fresh, fresh_builder)):
            bulb.set.assert_not_called()
            bulb.off.assert_not_awaited()
            builder.send.assert_not_awaited()
        await adapter.close()

    async def test_startup_retry_retains_successful_lamp(self):
        first, _ = self.bulb()
        second, _ = self.bulb("aabbccddee11")
        calls = []
        async def connect(host):
            calls.append(host)
            if host.endswith(".11") and calls.count(host) == 1:
                raise TimeoutError()
            return first if host.endswith(".10") else second
        adapter = self.adapter(["192.168.1.10", "192.168.1.11"])
        adapter._rediscover = AsyncMock()
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=connect)):
            await adapter.preflight()
        self.assertEqual(calls.count("192.168.1.10"), 1)
        self.assertEqual(calls.count("192.168.1.11"), 2)
        self.assertEqual(adapter.available_count, 2)
        await adapter.close()

    async def test_preflight_does_not_repeat_blocked_credentials(self):
        adapter = self.adapter()
        adapter.entries[0].blocked = True
        adapter._rediscover = AsyncMock()
        with patch("tapo.ApiClient") as client:
            with self.assertRaises(LightConnectionError) as error:
                await adapter.preflight()
            client.assert_not_called()
        self.assertFalse(error.exception.retryable)
        self.assertTrue(adapter.entries[0].blocked)
        await adapter.close()

    async def test_fresh_connection_still_rejects_another_lamp_at_same_ip(self):
        wrong, builder = self.bulb("aabbccddee99")
        adapter = self.adapter()
        adapter._rediscover = AsyncMock()
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=AsyncMock(return_value=wrong))):
            with self.assertRaises(LightConnectionError):
                await adapter.preflight()
        builder.send.assert_not_awaited()
        wrong.set.assert_not_called()
        wrong.off.assert_not_awaited()
        await adapter.close()

    async def test_request_longer_than_old_deadline_can_finish(self):
        bulb, builder = self.bulb()
        adapter = self.adapter()
        # Scale both the old/new deadlines and request by 100 to keep this fast.
        adapter.send_timeout /= 100
        async def slow_send(device):
            await asyncio.sleep(.05)
        builder.send.side_effect = slow_send
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=AsyncMock(return_value=bulb))):
            await adapter.apply({"kind": "white", "brightness": 40, "kelvin": 2500})
        self.assertTrue(adapter.ready)
        await adapter.close()

    async def test_refresh_waits_for_in_progress_write_to_same_lamp(self):
        old, builder = self.bulb()
        fresh, _ = self.bulb()
        entered, release = asyncio.Event(), asyncio.Event()
        async def send(device):
            entered.set()
            await release.wait()
        builder.send.side_effect = send
        adapter = self.adapter()
        with patch("tapo.ApiClient", side_effect=[SimpleNamespace(l535=AsyncMock(return_value=old)),
                                                 SimpleNamespace(l535=AsyncMock(return_value=fresh))]) as client:
            await adapter.connect()
            write = asyncio.create_task(adapter.apply({"kind": "white", "brightness": 40, "kelvin": 2500}))
            await entered.wait()
            refresh = asyncio.create_task(adapter.preflight())
            await asyncio.sleep(.01)
            self.assertEqual(client.call_count, 1)
            release.set()
            await asyncio.gather(write, refresh)
        self.assertIs(adapter.entries[0].device, fresh)
        await adapter.close()

    async def test_engine_uses_automatic_preflight_instead_of_manual_unblock(self):
        adapter = self.adapter()
        adapter.preflight = AsyncMock()
        adapter.check = AsyncMock()
        with tempfile.TemporaryDirectory() as folder:
            engine = Engine(Path(folder) / "alarm.json", adapter)
            await engine.preflight()
        adapter.preflight.assert_awaited_once()
        adapter.check.assert_not_awaited()

    async def test_close_during_preflight_does_not_reconnect_after_shutdown(self):
        entered = asyncio.Event()
        async def connect(host):
            entered.set()
            await asyncio.Event().wait()
        adapter = self.adapter()
        adapter._rediscover = AsyncMock()
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=connect)) as client:
            preflight = asyncio.create_task(adapter.preflight())
            await entered.wait()
            await adapter.close()
            with self.assertRaises(asyncio.CancelledError):
                await preflight
            self.assertEqual(client.call_count, 1)
            self.assertEqual(adapter.available_count, 0)
            self.assertFalse(adapter._initialized)

    def test_exception_payload_is_replaced_by_fixed_safe_category(self):
        secret = "secret private-token@example.com"
        self.assertEqual(native_error_category(Exception("SESSION_EXPIRED " + secret)), "session-expired")
        self.assertEqual(native_error_category(Exception("TPAP_CREDENTIALS " + secret)), "authentication-or-configuration")
        self.assertEqual(native_error_category(TimeoutError(secret)), "transport-timeout")
        self.assertEqual(native_error_category(Exception(secret)), "unknown")
        adapter = self.adapter()
        with self.assertLogs("daybreak", level="WARNING") as logs:
            adapter._failed(adapter.entries[0], Exception("SESSION_EXPIRED " + secret))
        self.assertNotIn(secret, " ".join(logs.output))
        self.assertIn("category=session-expired", " ".join(logs.output))
