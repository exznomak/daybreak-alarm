"""The Bluetooth speaker: find it, pair it, remember it.

Everything goes through `bluetoothctl`, which comes with BlueZ on every Linux system. The chosen speaker is
kept in data/speaker.json as {"mac", "name", "native_volume"}:

* native_volume true:  the speaker has let the computer set its own volume at least once, so a missing or low
                       volume later is a fault worth repairing (see sound.py).
* native_volume false: the speaker never offered it, so Daybreak makes the sound itself quieter or louder.
* native_volume null:  not known yet.
"""
import asyncio
import contextlib
import copy
import logging
import re
from pathlib import Path

from storage import load_json, write_json

LOG = logging.getLogger("daybreak")
MAC = re.compile(r"^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$")
AUDIO_SINK = "0000110b"  # Bluetooth's number for "plays music sent to it" (A2DP sink)
EMPTY = {"mac": None, "name": None, "native_volume": None}
SCAN_SECONDS = 14
PAIR_SECONDS = 30
MAX_DEVICES = 60


class PairingError(ValueError):
    """A plain-language problem the page shows as it is."""


def validate(value):
    if not isinstance(value, dict) or set(value) != set(EMPTY):
        raise ValueError("Invalid saved speaker")
    if value["mac"] is not None and (not isinstance(value["mac"], str) or not MAC.match(value["mac"])):
        raise ValueError("Invalid saved speaker address")
    if value["name"] is not None and (not isinstance(value["name"], str) or not 1 <= len(value["name"]) <= 248):
        raise ValueError("Invalid saved speaker name")
    if value["native_volume"] not in (None, True, False):
        raise ValueError("Invalid saved speaker volume type")
    return copy.deepcopy(value)


def parse_info(text):
    """The useful lines of `bluetoothctl info`."""
    row = {"name": "", "paired": False, "connected": False, "audio": False, "temporary": False}
    bonded = True  # older BlueZ does not say
    for line in text.splitlines():
        name, separator, value = line.strip().partition(":")
        if not separator:
            continue
        value = value.strip()
        if name == "Alias" or (name == "Name" and not row["name"]):
            row["name"] = "".join(c for c in value if c.isprintable())[:248]
        elif name in ("Paired", "Connected"):
            row[name.lower()] = value == "yes"
        elif name == "Bonded":
            bonded = value == "yes"
        elif name == "Icon" and value.startswith("audio-"):
            row["audio"] = True
        elif name == "Class":
            with contextlib.suppress(ValueError):
                # Bits 8-12 of the class number are the kind of device; 4 is audio.
                row["audio"] |= (int(value.split()[0], 16) >> 8) & 0x1f == 4
        elif name == "UUID" and AUDIO_SINK in value.lower():
            row["audio"] = True
    if row["paired"] and not bonded:
        row["paired"], row["temporary"] = False, True
    return row


class Speaker:
    def __init__(self, directory, run):
        self.path = Path(directory) / "speaker.json"
        self.run = run  # async (argv, timeout) -> (exit code, output)
        self.notice = None
        self.value = copy.deepcopy(EMPTY)
        try:
            self.value, _ = load_json(self.path, validate)
        except (OSError, ValueError, TypeError, KeyError):
            if self.path.exists():
                self.notice = "The saved speaker could not be read. Choose your speaker again."
        self.found = []
        self.lock = asyncio.Lock()

    @property
    def mac(self):
        return self.value["mac"]

    @property
    def name(self):
        return self.value["name"] or "Bluetooth speaker"

    @property
    def software_volume(self):
        return self.value["native_volume"] is False

    @property
    def working(self):
        return self.lock.locked()

    def save(self, **patch):
        value = validate({**self.value, **patch})
        if value != self.value:
            self.notice = write_json(self.path, value, validate)
            self.value = value

    def learn_volume(self, native):
        """Remember how this speaker's volume works. Once it has been native it stays native."""
        if self.value["native_volume"] is True or self.value["native_volume"] is native:
            return
        LOG.info("speaker_volume_type native=%s", native)
        try:
            self.save(native_volume=native)
        except OSError:
            self.value["native_volume"] = native  # still right for this run
            LOG.warning("speaker_save_failed")

    def view(self):
        volume = {None: None, True: "speaker", False: "software"}[self.value["native_volume"]]
        return {"mac": self.mac, "name": self.value["name"], "volume_control": volume, "working": self.working,
                "notice": self.notice, "found": self.found}

    async def info(self, mac):
        return parse_info((await self.run(["bluetoothctl", "info", mac], 10))[1])

    async def ready(self):
        """Is there a Bluetooth adapter, and is it switched on?"""
        code, output = await self.run(["bluetoothctl", "list"], 10)
        if code == 124:
            raise PairingError("Bluetooth is not answering on this computer. Restart it and try again.")
        if "Controller" not in output:
            raise PairingError("No Bluetooth adapter found on this computer. Plug one in, or restart it.")
        await self.run(["bluetoothctl", "power", "on"], 10)
        _, output = await self.run(["bluetoothctl", "show"], 10)
        if "Powered: yes" not in output:
            raise PairingError("Bluetooth is switched off on this computer and could not be switched on.")

    async def scan(self):
        """Look for speakers in pairing mode, and list the ones this computer already knows."""
        if self.working:
            raise PairingError("Already looking for speakers. Wait a moment.")
        async with self.lock:
            await self.ready()
            await self.run(["bluetoothctl", "--timeout", str(SCAN_SECONDS), "scan", "on"], SCAN_SECONDS + 10)
            _, output = await self.run(["bluetoothctl", "devices"], 10)
            addresses = []
            for line in output.splitlines():
                match = re.search(r"Device ((?:[0-9A-F]{2}:){5}[0-9A-F]{2})\b", line)
                if match and match.group(1) not in addresses:
                    addresses.append(match.group(1))
            limit = asyncio.Semaphore(4)

            async def read(mac):
                async with limit:
                    return {"mac": mac, **await self.info(mac)}
            rows = await asyncio.gather(*(read(mac) for mac in addresses[:MAX_DEVICES]))
            self.found = sorted(({"mac": row["mac"], "name": row["name"] or row["mac"], "paired": row["paired"]}
                                 for row in rows if row["audio"]), key=lambda row: (not row["paired"], row["name"].lower()))
            LOG.info("speaker_scan devices=%d speakers=%d", len(addresses), len(self.found))
        return self.view()

    async def choose(self, mac):
        """Pair with a speaker, connect to it and make it the alarm speaker."""
        if not isinstance(mac, str) or not MAC.match(mac):
            raise PairingError("Choose a speaker from the list.")
        if self.working:
            raise PairingError("Still busy with a speaker. Wait a moment.")
        async with self.lock:
            await self.ready()
            row = await self.info(mac)
            if row["temporary"]:  # paired without a saved key: it could never reconnect, so start over
                await self.run(["bluetoothctl", "remove", mac], 15)
            if not row["paired"]:
                # BlueZ saves the pairing key only while the adapter is "pairable".
                _, output = await self.run(["bluetoothctl", "show"], 10)
                pairable = "Pairable: yes" in output
                if not pairable:
                    await self.run(["bluetoothctl", "pairable", "on"], 10)
                # BlueZ forgets unpaired devices soon after a search ends, so keep searching while pairing.
                search = asyncio.create_task(
                    self.run(["bluetoothctl", "--timeout", str(PAIR_SECONDS), "scan", "on"], PAIR_SECONDS + 5))
                try:
                    for _ in range(12):
                        row = await self.info(mac)
                        if row["name"]:
                            break
                        await asyncio.sleep(1)
                    await self.run(["bluetoothctl", "--agent", "NoInputNoOutput", "pair", mac], PAIR_SECONDS)
                finally:
                    search.cancel()
                    await asyncio.gather(search, return_exceptions=True)
                    if not pairable:
                        await self.run(["bluetoothctl", "pairable", "off"], 10)
                row = await self.info(mac)
                if not row["paired"]:
                    raise PairingError("The speaker did not pair. Put it in pairing mode, keep it close, and try again.")
            await self.run(["bluetoothctl", "trust", mac], 10)
            # Also when already connected: pairing alone does not open the music channel.
            await self.run(["bluetoothctl", "connect", mac], 25)
            row = await self.info(mac)
            if not row["connected"]:
                raise PairingError("Paired, but the speaker did not connect. Disconnect it from your phone and try again.")
            if not row["audio"]:
                raise PairingError("That device does not play music over Bluetooth. Choose a speaker.")
            previous = self.mac
            if previous == mac:
                self.save(name=row["name"] or mac)
            else:
                self.save(mac=mac, name=row["name"] or mac, native_volume=None)
                if previous:
                    await self.run(["bluetoothctl", "disconnect", previous], 15)
            self.found = []
            LOG.info("speaker_chosen")
        return self.view()

    async def forget(self):
        """Unpair the alarm speaker, for example to give it away or to pair it from scratch."""
        if self.working:
            raise PairingError("Still busy with a speaker. Wait a moment.")
        async with self.lock:
            mac = self.mac
            if mac:
                self.save(**EMPTY)
                await self.run(["bluetoothctl", "remove", mac], 15)
                self.found = []
                LOG.info("speaker_forgotten")
        return self.view()
