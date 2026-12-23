import asyncio
import copy
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from devices import TapoNativeAdapter
from lamps import LampError, LampManager, configured_adapter, persist_selection, validate_selection
from storage import write_json
from sunrise import Engine

OLD, NEW = "192.168.1.140", "192.168.1.145"
IDENTITY = {"mac": "0011223344b1", "device_id": "bedroom-two"}
NAME = "BedroomT 2"


class AddressRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.adapter = TapoNativeAdapter([OLD], "account", "secret",
                                         identities={OLD: IDENTITY}, names={OLD: NAME})
        persist_selection(self.adapter, self.data / "lights.json")
        self.engine = Engine(self.data / "alarm.json", self.adapter)
        self.manager = LampManager(self.engine)
        self.bulbs = []

    async def asyncTearDown(self):
        await self.adapter.close()
        for bulb in self.bulbs:
            bulb.set.assert_not_called()
            bulb.off.assert_not_awaited()
        self.temp.cleanup()

    def bulb(self, identity=IDENTITY, name=NAME):
        bulb = SimpleNamespace(
            get_device_info=AsyncMock(return_value=SimpleNamespace(model="L535", nickname=name, **identity)),
            set=Mock(), off=AsyncMock())
        self.bulbs.append(bulb)
        return bulb

    def row(self, ip=NEW, **changes):
        return {"ip": ip, "name": NAME, "model": "L535", "available": True,
                "identity": dict(IDENTITY), "error": None, **changes}

    async def test_probe_recovers_selected_address_and_persists_name_without_light_writes(self):
        config, features = copy.deepcopy(self.engine.config), copy.deepcopy(self.engine.features.value)
        client = SimpleNamespace(l535=AsyncMock(return_value=self.bulb()))
        with patch("tapo.ApiClient", return_value=client):
            result = await self.manager.probe(NEW, "L535")
        self.assertEqual(self.adapter.ips, [NEW])
        self.assertEqual(client.l535.await_count, 2, "probe plus fresh identity verification")
        self.assertEqual([row["ip"] for row in result["lamps"]], [NEW])
        self.assertTrue(result["lamps"][0]["selected"])
        self.assertEqual(result["lamps"][0]["name"], NAME)
        saved = json.loads((self.data / "lights.json").read_text())
        self.assertEqual(saved["ips"], [NEW])
        self.assertEqual(saved["identities"], {NEW: IDENTITY})
        self.assertEqual(saved["names"], {NEW: NAME})
        self.assertEqual(self.engine.config, config)
        self.assertEqual(self.engine.features.value, features)

    async def test_scan_reconciles_before_filtering_duplicate_identity(self):
        async def discovery():
            yield SimpleNamespace(get=lambda: SimpleNamespace(ip=NEW, message={"result": {"device_model": "L535"}}))
        client = SimpleNamespace(l535=AsyncMock(return_value=self.bulb()))
        with patch("tapo.ApiClient", return_value=client) as api:
            api.discover_devices_raw = AsyncMock(return_value=discovery())
            result = await self.manager.scan()
        self.assertEqual(self.adapter.ips, [NEW])
        self.assertEqual(len(result["lamps"]), 1)
        self.assertTrue(result["lamps"][0]["available"])

    async def test_changed_identity_between_probe_and_reconnect_never_replaces_selection(self):
        correct, wrong = self.bulb(), self.bulb({"mac": "aabbccddeeff", "device_id": "another"})
        with patch("tapo.ApiClient", side_effect=[SimpleNamespace(l535=AsyncMock(return_value=correct)),
                                                 SimpleNamespace(l535=AsyncMock(return_value=wrong))]):
            await self.manager.probe(NEW, "L535")
        self.assertEqual(self.adapter.ips, [OLD])
        self.assertEqual(self.adapter.identities[OLD], IDENTITY)
        self.assertEqual(self.adapter.targets, [NAME])
        self.assertFalse(self.adapter.ready)
        if (self.data / "lights.json").exists():
            self.assertEqual(json.loads((self.data / "lights.json").read_text())["ips"], [OLD])

    async def test_stale_live_session_is_replaced_at_verified_new_address(self):
        self.adapter.entries[0].device = self.bulb(name="Old session")
        self.adapter._sync()
        fresh = self.bulb()
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=AsyncMock(return_value=fresh))):
            await self.manager.probe(NEW, "L535")
        self.assertEqual(self.adapter.ips, [NEW])
        self.assertIs(self.adapter.entries[0].device, fresh)

    async def test_another_lamp_at_old_address_does_not_replace_saved_identity_or_name(self):
        wrong = self.bulb({"mac": "aabbccddeeff"}, name="Wrong lamp")
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=AsyncMock(return_value=wrong))):
            await self.manager.probe(OLD, "L535")
        self.assertEqual(self.adapter.ips, [OLD])
        self.assertEqual(self.adapter.identities[OLD], IDENTITY)
        self.assertEqual(self.adapter.targets, [NAME])
        self.assertFalse(self.adapter.ready)

    async def test_unselected_or_ambiguous_discoveries_do_not_change_selection(self):
        for rows in ([self.row(identity={"mac": "aabbccddeeff"})],
                     [self.row(), self.row("192.168.1.146")],
                     [self.row(available=False)], [self.row(model="L930")]):
            with patch("tapo.ApiClient") as api:
                await self.adapter.recover_addresses(rows)
                api.assert_not_called()
            self.assertEqual(self.adapter.ips, [OLD])

    async def test_address_owned_by_another_selected_lamp_is_not_adopted(self):
        other = TapoNativeAdapter([OLD, NEW], "account", "secret", identities={OLD: IDENTITY, NEW: {"mac": "aabbccddeeff"}})
        try:
            with patch("tapo.ApiClient") as api:
                await other.recover_addresses([self.row()])
                api.assert_not_called()
            self.assertEqual(other.ips, [OLD, NEW])
        finally:
            await other.close()

    async def test_reconciliation_does_not_interrupt_an_active_sunrise(self):
        self.engine.active = Mock(return_value=True)
        with self.assertRaises(LampError):
            await self.manager._recover_selected([self.row()])
        self.assertEqual(self.adapter.ips, [OLD])

    async def test_sunrise_starting_during_probe_prevents_reconciliation(self):
        async def probe(*args):
            self.engine.active = Mock(return_value=True)
            return self.row()
        self.manager._probe = probe
        with self.assertRaises(LampError):
            await self.manager.probe(NEW, "L535")
        self.assertEqual(self.adapter.ips, [OLD])

    async def test_failed_reconnect_retains_name_and_leaves_discovered_row_visible(self):
        client = SimpleNamespace(l535=AsyncMock(side_effect=TimeoutError()))
        self.manager.inventory[NEW] = self.row()
        with patch("tapo.ApiClient", return_value=client):
            await self.manager._recover_selected([self.row()])
        result = self.manager.view()["lamps"]
        self.assertEqual({row["ip"] for row in result}, {OLD, NEW})
        selected = next(row for row in result if row["selected"])
        self.assertEqual(selected["name"], NAME)
        self.assertFalse(selected["available"])

    async def test_saved_name_survives_restart_with_lamp_offline(self):
        write_json(self.data / "lights.json", self.adapter.snapshot(), validate_selection)
        with patch.dict(os.environ, {"SUNRISE_BACKEND": "tapo-native", "TAPO_IPS": OLD,
                                    "TAPO_USERNAME": "account", "TAPO_PASSWORD": "secret"}, clear=True):
            restored = configured_adapter(self.data)
        try:
            with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=AsyncMock(side_effect=TimeoutError()))):
                with self.assertRaises(ConnectionError):
                    await restored.connect()
            self.assertEqual(restored.targets, [NAME])
            self.assertEqual(restored.connection_status()[0]["name"], NAME)
            self.assertFalse(restored.ready)
        finally:
            await restored.close()

    async def test_empty_nickname_does_not_erase_last_known_name(self):
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=AsyncMock(return_value=self.bulb(name="")))):
            await self.adapter.recover_addresses([self.row()])
        self.assertEqual(self.adapter.targets, [NAME])
        self.assertEqual(self.adapter.ips, [NEW])

    async def test_close_during_recovery_cannot_persist_new_address(self):
        entered = asyncio.Event()
        async def connect(host):
            entered.set()
            await asyncio.Event().wait()
        with patch("tapo.ApiClient", return_value=SimpleNamespace(l535=connect)):
            task = asyncio.create_task(self.adapter.recover_addresses([self.row()]))
            await entered.wait()
            await self.adapter.close()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.adapter.ips, [OLD])


class SavedNameValidationTests(unittest.TestCase):
    def test_old_selection_format_remains_valid(self):
        saved = {"ips": [OLD], "identities": {OLD: IDENTITY}, "models": {OLD: "L535"}}
        self.assertEqual(validate_selection(saved), saved)

    def test_names_are_validated_and_missing_names_fall_back_to_ip(self):
        self.assertEqual(validate_selection({"ips": [OLD], "names": {}})["names"], {OLD: OLD})
        for names in ([], {OLD: None}, {OLD: ""}, {OLD: " "}, {OLD: "x" * 257}):
            with self.assertRaises(ValueError):
                validate_selection({"ips": [OLD], "names": names})


if __name__ == "__main__":
    unittest.main()
