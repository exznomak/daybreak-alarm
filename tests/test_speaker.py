import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import sound
import speaker
from devices import NoLamps, adapter_from_environment
from plugs import AlarmPlugs, plug_model
from sound import WakeSound
from speaker import PairingError, Speaker, parse_info
from sunrise import Engine, windows

UTC = timezone.utc
BOX, PHONE, OLD = "00:11:22:33:44:55", "00:11:22:33:44:66", "00:11:22:33:44:77"


class Bluetooth:
    """Answers bluetoothctl and busctl the way BlueZ does."""

    def __init__(self, native=True):
        self.adapter, self.powers_on, self.powered, self.pairable = True, True, False, False
        self.native = native  # does the speaker let the computer set its volume?
        self.volume = 40
        self.calls = []
        self.devices = {
            BOX: {"Alias": "Kitchen: box", "Paired": "no", "Connected": "no", "Icon": "audio-card"},
            PHONE: {"Alias": "Phone", "Paired": "no", "Connected": "no", "Icon": "phone"},
            OLD: {"Alias": "Old speaker", "Paired": "yes", "Connected": "no", "Class": "0x00240404 (2360324)"},
        }
        self.pairs = self.connects = True

    async def __call__(self, argv, timeout):
        self.calls.append(" ".join(argv))
        if argv[0] == "bluetoothctl":
            words = [word for word in argv[1:]]
            while words and words[0].startswith("--"):
                words = words[2:]
            command, mac = words[0], words[-1]
            device = self.devices.get(mac)
            if command == "list":
                return 0, "Controller AA:AA:AA:AA:AA:AA pi [default]\n" if self.adapter else ""
            if command == "power":
                self.powered = self.powers_on
            elif command == "show":
                return 0, "Powered: %s\nPairable: %s\n" % tuple("yes" if on else "no" for on in (self.powered, self.pairable))
            elif command == "pairable":
                self.pairable = mac == "on"
            elif command == "devices":
                return 0, "".join("Device %s %s\n" % (m, d["Alias"]) for m, d in self.devices.items())
            elif command == "scan" and "30" in argv:
                await asyncio.sleep(30)
            elif command == "info" and device:
                return 0, "Device %s\n" % mac + "".join("\t%s: %s\n" % item for item in device.items())
            elif command == "pair" and self.pairs:
                device["Paired"], device["Bonded"] = "yes", "yes" if self.pairable else "no"
            elif command == "connect" and self.connects:
                device["Connected"] = "yes"
            elif command == "disconnect" and device:
                device["Connected"] = "no"
            elif command == "remove":
                self.devices.pop(mac, None)
            return 0, ""
        path = "/org/bluez/hci0/dev_%s/fd0" % BOX.replace(":", "_")
        if "tree" in argv:
            return 0, path + "\n" if self.devices[BOX]["Connected"] == "yes" else ""
        if not self.native:
            return 1, "Failed to get property Volume"
        if "set-property" in argv:
            self.volume = int(argv[-1])
        return 0, "q %d\n" % self.volume


class SavedPairingTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_pairing_is_saved_and_the_adapter_put_back(self):
        with tempfile.TemporaryDirectory() as folder:
            bluetooth = Bluetooth()
            speaker = Speaker(folder, bluetooth)
            await speaker.choose(BOX)
            self.assertEqual(bluetooth.devices[BOX]["Bonded"], "yes")
            self.assertFalse(bluetooth.pairable)
            self.assertIn("bluetoothctl connect " + BOX, bluetooth.calls)
            self.assertNotIn("bluetoothctl remove " + BOX, bluetooth.calls)

    async def test_a_pairing_without_a_saved_key_is_made_again(self):
        with tempfile.TemporaryDirectory() as folder:
            bluetooth = Bluetooth()
            box = bluetooth.devices[BOX]
            box.update(Paired="yes", Bonded="no")

            async def run(argv, timeout):
                result = await bluetooth(argv, timeout)
                if "remove" in argv:
                    bluetooth.devices[BOX] = {**box, "Paired": "no"}
                return result
            await Speaker(folder, run).choose(BOX)
            self.assertIn("bluetoothctl remove " + BOX, bluetooth.calls)
            self.assertEqual(bluetooth.devices[BOX]["Bonded"], "yes")

    async def test_a_pairing_that_cannot_be_saved_is_an_error(self):
        with tempfile.TemporaryDirectory() as folder:
            bluetooth = Bluetooth()

            async def run(argv, timeout):
                if "pairable" in argv:
                    return 1, ""
                return await bluetooth(argv, timeout)
            speaker = Speaker(folder, run)
            with self.assertRaisesRegex(PairingError, "did not pair"):
                await speaker.choose(BOX)
            self.assertIsNone(speaker.mac)


class SpeakerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.bluetooth = Bluetooth()
        self.speaker = Speaker(self.dir.name, self.bluetooth)

    def test_info_is_read_from_icon_class_or_service(self):
        self.assertTrue(parse_info("Icon: audio-headset")["audio"])
        self.assertTrue(parse_info("Class: 0x00240404 (2360324)")["audio"])
        self.assertTrue(parse_info("UUID: Audio Sink   (0000110b-0000-1000-8000-00805f9b34fb)")["audio"])
        self.assertFalse(parse_info("Class: 0x005a020c\nIcon: phone\nUUID: Audio Source (0000110a-0000-1000-8000)")["audio"])
        self.assertEqual(parse_info("\tAlias: Box: big\x1b\n")["name"], "Box: big")

    async def test_search_lists_speakers_only(self):
        value = await self.speaker.scan()
        self.assertEqual([row["mac"] for row in value["found"]], [OLD, BOX])  # known ones first, no phone
        self.assertFalse(value["working"])

    async def test_choosing_pairs_trusts_connects_and_is_remembered(self):
        value = await self.speaker.choose(BOX)
        self.assertEqual((value["mac"], value["name"]), (BOX, "Kitchen: box"))
        joined = "\n".join(self.bluetooth.calls)
        for step in ("pair " + BOX, "trust " + BOX, "connect " + BOX):
            self.assertIn(step, joined)
        self.assertEqual(Speaker(self.dir.name, self.bluetooth).mac, BOX)

    async def test_changing_speaker_lets_go_of_the_old_one(self):
        await self.speaker.choose(BOX)
        self.speaker.learn_volume(False)
        await self.speaker.choose(OLD)
        self.assertEqual(self.speaker.mac, OLD)
        self.assertIsNone(self.speaker.value["native_volume"])  # learned again for the new speaker
        self.assertEqual(self.bluetooth.devices[BOX]["Connected"], "no")

    async def test_failures_keep_the_previous_speaker_and_explain(self):
        await self.speaker.choose(OLD)
        self.bluetooth.pairs = False
        with self.assertRaisesRegex(PairingError, "did not pair"):
            await self.speaker.choose(BOX)
        self.bluetooth.pairs, self.bluetooth.connects = True, False
        with self.assertRaisesRegex(PairingError, "did not connect"):
            await self.speaker.choose(BOX)
        self.assertEqual(self.speaker.mac, OLD)
        for bad in (None, "", "; rm -rf /", "00:11:22:33:44", 5):
            with self.assertRaises(PairingError):
                await self.speaker.choose(bad)

    async def test_a_phone_is_refused(self):
        with self.assertRaisesRegex(PairingError, "does not play music"):
            await self.speaker.choose(PHONE)

    async def test_missing_or_blocked_bluetooth_is_explained(self):
        self.bluetooth.adapter = False
        with self.assertRaisesRegex(PairingError, "No Bluetooth adapter"):
            await self.speaker.scan()
        self.bluetooth.adapter, self.bluetooth.powers_on = True, False
        with self.assertRaisesRegex(PairingError, "switched off"):
            await self.speaker.scan()
        self.assertFalse(self.speaker.working)

    async def test_forget_unpairs(self):
        await self.speaker.choose(BOX)
        await self.speaker.forget()
        self.assertIsNone(self.speaker.mac)
        self.assertNotIn(BOX, self.bluetooth.devices)

    def test_native_volume_is_never_unlearned(self):
        self.speaker.learn_volume(False)
        self.speaker.learn_volume(True)
        self.speaker.learn_volume(False)
        self.assertIs(self.speaker.value["native_volume"], True)

    def test_damaged_file_asks_for_a_new_choice(self):
        Path(self.dir.name, "speaker.json").write_text("nonsense")
        damaged = Speaker(self.dir.name, self.bluetooth)
        self.assertIsNone(damaged.mac)
        self.assertIn("Choose your speaker again", damaged.notice)


class AnySpeakerSoundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for name in ("VOLUME_SETTLE", "REPAIR_SETTLE", "END_SILENCE"):
            self.addCleanup(setattr, sound, name, getattr(sound, name))
            setattr(sound, name, 0)

    async def make(self, native):
        self.bluetooth = Bluetooth(native)
        self.sound = WakeSound(self.dir.name, runner=self.bluetooth)
        self.sound.chime.write_bytes(b"wav")
        await self.sound.speaker.choose(BOX)

    async def filters(self, silent=False):
        """The ffmpeg sound filter play() would use."""
        seen = {}

        async def fake(*argv, **kwargs):
            seen["argv"] = list(argv)
            raise RuntimeError("not started in tests")
        with patch("asyncio.create_subprocess_exec", fake), self.assertRaises(RuntimeError):
            await self.sound.play(15, ramp=False, silent=silent)
        self.assertIn("bluealsa:DEV=%s,PROFILE=a2dp" % BOX, seen["argv"])
        return seen["argv"][seen["argv"].index("-af") + 1]

    async def test_no_speaker_means_no_sound_but_a_clear_answer(self):
        silent = WakeSound(self.dir.name, runner=Bluetooth())
        for act in (lambda: silent.update(enabled=True), lambda: silent.start(seconds=15)):
            with self.assertRaisesRegex(ValueError, "Choose a Bluetooth speaker"):
                act()
        self.assertIsNone(silent.view()["speaker"])

    async def test_speaker_with_its_own_volume(self):
        await self.make(native=True)
        await self.sound.set_volume(60)
        self.assertEqual(self.bluetooth.volume, 76)
        self.assertTrue(await self.sound.volume_ok(60))
        self.assertEqual(self.sound.speaker.view()["volume_control"], "speaker")
        self.assertNotIn("volume=", await self.filters())

    async def test_speaker_without_volume_control_is_made_quieter_in_software(self):
        await self.make(native=False)
        await self.sound.set_volume(50)
        self.assertTrue(await self.sound.volume_ok(50))  # not a fault for this kind of speaker
        self.assertEqual(self.sound.speaker.view()["volume_control"], "software")
        self.sound.value["volume"] = 50
        self.assertTrue((await self.filters()).startswith("volume=0.25,"))
        self.sound.value["volume"] = 100
        self.assertTrue((await self.filters()).startswith("volume=1.0,"))
        self.assertNotIn("volume=", await self.filters(silent=True))

    async def test_known_volume_going_missing_is_a_fault(self):
        await self.make(native=True)
        self.assertTrue(await self.sound.volume_ok(10))
        self.bluetooth.native = False
        self.assertFalse(await self.sound.volume_ok(60))
        self.assertFalse(self.sound.speaker.software_volume)

    async def test_no_audio_link_is_a_fault_and_teaches_nothing(self):
        await self.make(native=False)
        self.bluetooth.devices[BOX]["Connected"] = "no"
        self.assertFalse(await self.sound.volume_ok(60))
        self.assertIsNone(self.sound.speaker.value["native_volume"])

    async def test_scheduled_ring_on_a_software_volume_speaker_counts_as_played(self):
        await self.make(native=False)
        self.sound.play = AsyncMock(return_value=0)
        self.sound.update(enabled=True)
        key = datetime.now(UTC).isoformat()
        self.sound.value["journal"][key] = {"status": "pending"}
        await self.sound.start(key=key, seconds=30)
        self.assertEqual(self.sound.value["journal"][key], {"status": "played"})
        self.sound.play.assert_awaited_once()


class SoundOnlyTests(unittest.IsolatedAsyncioTestCase):
    def test_lamps_are_optional(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsInstance(adapter_from_environment(), NoLamps)
        with patch.dict("os.environ", {"TAPO_USERNAME": "a", "TAPO_PASSWORD": "b"}, clear=True):
            adapter = adapter_from_environment()
            self.assertEqual((adapter.name, adapter.targets), ("tapo-native", []))

    async def test_signed_in_without_lamps_runs_without_errors(self):
        with patch.dict("os.environ", {"TAPO_USERNAME": "a", "TAPO_PASSWORD": "b"}, clear=True):
            adapter = adapter_from_environment()
        for work in (adapter.connect, adapter.check, adapter.preflight, adapter.maintain_connections, adapter.off):
            await work()
        self.assertEqual(await adapter.finish_delivery({"kind": "white", "brightness": 1, "kelvin": 2700}), [])

    async def test_alarm_without_lamps_arms_the_sound(self):
        with tempfile.TemporaryDirectory() as folder:
            now = [datetime(2026, 11, 11, 6, 0, tzinfo=UTC)]
            engine = Engine(Path(folder) / "alarm.json", NoLamps(), clock=lambda: now[0])
            engine.update_config({**engine.config, "enabled": True, "timezone": "UTC", "wake_time": "06:30", "days": list(range(7))})
            engine.sound = WakeSound(folder, clock=lambda: now[0], runner=Bluetooth())
            engine.sound.chime.write_bytes(b"wav")
            engine.sound.speaker.save(mac=BOX, name="Box")
            engine.sound.update(enabled=True)
            engine.sound.start = lambda **kwargs: rings.append((now[0], kwargs["key"]))
            engine.sound.rehearse = AsyncMock()
            rings, wake = [], next(windows(engine.config, now[0] + timedelta(seconds=1)))
            for minute in range(0, 31):
                now[0] = datetime(2026, 11, 11, 6, minute, 1, tzinfo=UTC)
                await engine.tick()
                await asyncio.sleep(0)
            await engine.stop(mark=False)
            self.assertEqual(rings, [(now[0], "2026-11-11T06:30:00+00:00")])  # at the wake time, not before


class SpeakerApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_speaker_switches_the_sound_on_and_forgetting_switches_it_off(self):
        from aiohttp.test_utils import TestClient, TestServer
        from app import create_app
        with tempfile.TemporaryDirectory() as folder:
            engine = Engine(Path(folder) / "alarm.json", NoLamps())
            client = TestClient(TestServer(create_app(engine)))
            engine.sound.run = Bluetooth()
            engine.sound.chime.write_bytes(b"wav")
            await client.start_server()
            try:
                async def post(path, data):
                    response = await client.post("/api/speaker" + path, json=data)
                    return response.status, await response.json()
                status, value = await post("/scan", {})
                self.assertEqual((status, len(value["found"])), (200, 2))
                self.assertEqual((await post("/choose", {"mac": PHONE}))[0], 409)
                self.assertFalse(engine.sound.value["enabled"])
                self.assertEqual((await post("/choose", {"mac": BOX}))[1]["name"], "Kitchen: box")
                self.assertTrue(engine.sound.value["enabled"])
                engine.sound.update(enabled=False)
                await post("/choose", {"mac": OLD})
                self.assertFalse(engine.sound.value["enabled"])  # changing speaker keeps the owner's choice
                engine.sound.task = asyncio.create_task(asyncio.sleep(5))
                self.assertIn("in use", (await post("/choose", {"mac": BOX}))[1]["error"])
                engine.sound.task.cancel()
                engine.sound.update(enabled=True)
                self.assertIsNone((await post("/forget", {}))[1]["mac"])
                self.assertFalse(engine.sound.value["enabled"])
            finally:
                await client.close()


class PlugScanTests(unittest.IsolatedAsyncioTestCase):
    def test_models(self):
        for model in ("P100", "P110(EU)", "P125M(US)", "P115"):
            self.assertTrue(plug_model(model), model)
        for model in ("P300", "P304M(US)", "L530", "H100", None, ""):
            self.assertFalse(plug_model(model), model)

    async def test_search_adds_plugs_unticked_and_keeps_choices(self):
        found = [("192.168.1.21", "00-11-22-33-44-A1", "P110(EU)"), ("192.168.1.22", "00-11-22-33-44-A2", "P300(EU)")]

        async def discover(target, timeout_s):
            async def items():
                for ip, mac, model in found:
                    yield SimpleNamespace(get=lambda ip=ip, mac=mac, model=model: SimpleNamespace(
                        ip=ip, message={"result": {"mac": mac, "device_model": model}}))
            return items()
        device = SimpleNamespace(on=AsyncMock(), off=AsyncMock(), get_device_info_json=AsyncMock(return_value={
            "model": "P110", "mac": "00-11-22-33-44-A1", "nickname": "S2V0dGxl", "device_on": False}))
        client = SimpleNamespace(p100=AsyncMock(return_value=device))
        with tempfile.TemporaryDirectory() as folder, patch("tapo.ApiClient") as api:
            api.discover_devices_raw, api.return_value = discover, client
            plugs = AlarmPlugs(folder, "account", "secret")
            row, = (await plugs.scan())["devices"]
            self.assertEqual((row["id"], row["name"], row["enabled"]), ("0011223344a1", "Kettle", False))
            await plugs.update(enabled={"0011223344a1": True}, offset_minutes={"0011223344a1": -5})
            found[0] = ("192.168.1.99", *found[0][1:])
            row, = (await plugs.scan())["devices"]
            self.assertEqual((row["ip"], row["enabled"], row["offset_minutes"]), ("192.168.1.99", True, -5))
            found.clear()
            self.assertEqual(len((await plugs.scan())["devices"]), 1)  # in use: stays although unplugged now
            await plugs.update(enabled={"0011223344a1": False})
            self.assertEqual((await plugs.scan())["devices"], [])
            self.assertEqual(json.loads(Path(folder, "alarm-plugs.json").read_text()), {})
        device.on.assert_not_awaited()
        device.off.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
