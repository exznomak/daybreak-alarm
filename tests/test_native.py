import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from devices import LightConnectionError, TapoNativeAdapter


class NativeAdapterTests(unittest.IsolatedAsyncioTestCase):
    def adapter(self):
        return TapoNativeAdapter(["192.168.1.10"], "account@example.com", "not-a-real-password")

    async def test_connection_reads_info_without_changing_lights(self):
        bulb = SimpleNamespace(get_device_info=AsyncMock(return_value=SimpleNamespace(model="L535E", nickname="Console Lamp")),
                               off=AsyncMock(), set=Mock())
        client = SimpleNamespace(l535=AsyncMock(return_value=bulb))
        adapter = self.adapter()
        with patch("tapo.ApiClient", return_value=client):
            self.assertEqual(await adapter.connect(), ["Console Lamp"])
            bulb.set.assert_not_called()
            bulb.off.assert_not_awaited()
        await adapter.close()
        self.assertFalse(adapter.ready)

    async def test_color_white_and_off_use_native_sdk(self):
        builder = Mock()
        builder.brightness.return_value = builder
        builder.hue_saturation.return_value = builder
        builder.color_temperature.return_value = builder
        builder.send = AsyncMock()
        bulb = SimpleNamespace(set=Mock(return_value=builder), off=AsyncMock())
        adapter = self.adapter()
        adapter.devices = [bulb]
        adapter.ready = True
        await adapter.apply({"brightness": 3, "kind": "color", "rgb": [255, 0, 0], "kelvin": 2500})
        builder.brightness.assert_called_with(3)
        builder.hue_saturation.assert_called_with(0, 100)
        builder.send.assert_awaited_with(bulb)
        await adapter.apply({"brightness": 100, "kind": "white", "rgb": [255, 220, 170], "kelvin": 4000})
        builder.color_temperature.assert_called_with(4000)
        await adapter.off()
        bulb.off.assert_awaited_once()

    async def test_failed_write_invalidates_connection(self):
        builder = Mock()
        builder.brightness.return_value = builder
        builder.color_temperature.return_value = builder
        builder.send = AsyncMock(side_effect=RuntimeError("unreachable"))
        bulb = SimpleNamespace(set=Mock(return_value=builder))
        adapter = self.adapter()
        adapter.devices = [bulb]
        adapter.ready = True
        with self.assertRaises(ConnectionError):
            await adapter.apply({"brightness": 50, "kind": "white", "rgb": [255, 220, 170], "kelvin": 3000})
        self.assertFalse(adapter.ready)

    async def test_mixed_bulb_strip_connection_commands_and_reconnection(self):
        hosts = ["192.168.1.10", "192.168.1.13"]
        builders, lights, clients = [], [], []
        for model, name in (("L535E", "Console"), ("L930", "Strip")):
            builder = Mock()
            builder.brightness.return_value = builder
            builder.hue_saturation.return_value = builder
            builder.color_temperature.return_value = builder
            builder.send = AsyncMock()
            builders.append(builder)
            light = SimpleNamespace(get_device_info=AsyncMock(return_value=SimpleNamespace(model=model, nickname=name)),
                                    set=Mock(return_value=builder), off=AsyncMock())
            lights.append(light)
            clients.append(SimpleNamespace(l535=AsyncMock(return_value=light), l930=AsyncMock(return_value=light)))
        adapter = TapoNativeAdapter(hosts, "account", "secret", {hosts[1]: "L930"})
        with patch("tapo.ApiClient", side_effect=clients + clients):
            self.assertEqual(await adapter.connect(), ["Console", "Strip"])
            clients[0].l535.assert_awaited_with(hosts[0])
            clients[0].l930.assert_not_awaited()
            clients[1].l930.assert_awaited_with(hosts[1])
            clients[1].l535.assert_not_awaited()
            for light in lights:
                light.set.assert_not_called()
                light.off.assert_not_awaited()
            await adapter.apply({"brightness": 3, "kind": "color", "rgb": [255, 0, 0]})
            for builder, light in zip(builders, lights):
                builder.hue_saturation.assert_called_with(0, 100)
                builder.send.assert_awaited_with(light)
            builders[1].send.side_effect = RuntimeError("unreachable")
            await adapter.apply({"brightness": 17, "kind": "white", "kelvin": 2500})
            self.assertEqual(adapter.failed_targets, ["Strip"])
            self.assertFalse(adapter.ready)
            builders[1].send.side_effect = None
            await adapter.check()
            await adapter.apply({"brightness": 18, "kind": "white", "kelvin": 2500})
            self.assertEqual(clients[1].l930.await_count, 2)
            self.assertEqual(clients[0].l535.await_count, 2, "manual check renews both sessions")
            for builder in builders:
                builder.brightness.assert_called_with(18)
                builder.color_temperature.assert_called_with(2500)
            await adapter.off()
            for light in lights:
                light.off.assert_awaited_once()

    async def test_mismatched_model_is_rejected_without_writes_or_retry(self):
        strip = SimpleNamespace(get_device_info=AsyncMock(return_value=SimpleNamespace(model="L930", nickname="Strip")),
                                set=Mock(), off=AsyncMock())
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=AsyncMock(return_value=strip))):
            with self.assertRaises(LightConnectionError) as error:
                await self.adapter().connect()
        self.assertFalse(error.exception.retryable)
        strip.set.assert_not_called()
        strip.off.assert_not_awaited()
