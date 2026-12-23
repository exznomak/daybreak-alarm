import base64
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from devices import LightConnectionError, TapoNativeAdapter, native_device_info, native_error_category


class FirmwareTests(unittest.IsolatedAsyncioTestCase):
    def bulb(self, **changes):
        raw = dict(model="L535", nickname=base64.b64encode(b"Console Lamp").decode(),
                   mac="00-11-22-33-44-55", device_id="lamp-id")
        raw.update(changes)
        return SimpleNamespace(
            get_device_info=AsyncMock(side_effect=Exception(
                'Serde(Error("missing field `dynamic_light_effect_enable`", line: 1, column: 1064))')),
            get_device_info_json=AsyncMock(return_value=raw), set=Mock(), off=AsyncMock())

    async def test_old_firmware_keeps_typed_info(self):
        info = SimpleNamespace(model="L535", nickname="Sink M")
        bulb = self.bulb()
        bulb.get_device_info = AsyncMock(return_value=info)
        self.assertIs(await native_device_info(bulb), info)
        bulb.get_device_info_json.assert_not_awaited()

    async def test_new_firmware_connects_without_writes(self):
        bulb = self.bulb()
        adapter = TapoNativeAdapter(["192.168.1.10"], "account", "secret")
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=AsyncMock(return_value=bulb))):
            self.assertEqual(await adapter.connect(), ["Console Lamp"])
        self.assertEqual(adapter.entries[0].identity["mac"], "001122334455")
        bulb.set.assert_not_called()
        bulb.off.assert_not_awaited()
        await adapter.close()

    async def test_raw_identity_and_model_must_still_match(self):
        for changes in ({"mac": "aa-bb-cc-dd-ee-ff"}, {"model": "L930"}):
            bulb = self.bulb(**changes)
            adapter = TapoNativeAdapter(["192.168.1.10"], "account", "secret",
                                        identities={"192.168.1.10": {"mac": "001122334455"}})
            with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=AsyncMock(return_value=bulb))):
                with self.assertRaises(LightConnectionError):
                    await adapter.connect()
            bulb.set.assert_not_called()
            bulb.off.assert_not_awaited()
            await adapter.close()

    async def test_invalid_raw_response_is_rejected(self):
        for changes in ({"model": None}, {"mac": None, "device_id": None}, {"nickname": "not base64!"}):
            with self.assertRaises(ValueError):
                await native_device_info(self.bulb(**changes))

    async def test_auth_timeout_and_other_schema_errors_are_not_masked(self):
        for message in ("Invalid credentials", "SessionTimeout", 'Serde(missing field `model`)'):
            bulb = self.bulb()
            error = Exception(message)
            bulb.get_device_info.side_effect = error
            with self.assertRaises(Exception) as raised:
                await native_device_info(bulb)
            self.assertIs(raised.exception, error)
            bulb.get_device_info_json.assert_not_awaited()

    async def test_expired_session_recovers_through_new_firmware_parser(self):
        bulb = self.bulb()
        adapter = TapoNativeAdapter(["192.168.1.10"], "account", "secret")
        clock = [100.0]
        adapter.monotonic = lambda: clock[0]
        client = SimpleNamespace(l535=AsyncMock(return_value=bulb))
        with patch("tapo.ApiClient", return_value=client):
            await adapter.connect()
            error = Exception("TapoResponseError(SESSION_TIMEOUT)")
            self.assertEqual(native_error_category(error), "session-expired")
            bulb.off.side_effect = error
            self.assertFalse(await adapter._send(adapter.entries[0]))
            self.assertIsNone(adapter.entries[0].device)
            self.assertFalse(adapter.entries[0].blocked)
            clock[0] += 3
            bulb.off.side_effect = None
            await adapter.connect()
            self.assertTrue(await adapter._send(adapter.entries[0]))
            self.assertTrue(adapter.ready)
            self.assertEqual(client.l535.await_count, 2)
        await adapter.close()
