"""Tapo plugs that switch on around the alarm: a coffee maker, a lamp, a heater fan.

Scheduled alarms only; there is no way to switch a plug by hand from here. A plug is known by its hardware
address (MAC), so a new network address never makes Daybreak switch the wrong device.
"""
import asyncio
import base64
import collections
import copy
import ipaddress
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from devices import lamp_identity, identity_matches, native_retryable, native_error_category
from storage import load_json, write_json, SettingsUnavailableError

LOG = logging.getLogger("daybreak")
UTC = timezone.utc
PLUG_ID = re.compile(r"^[0-9a-f]{12}$")  # the plug's MAC address
PLUG_MODELS = re.compile(r"^P1(00|05|10|10M|15|25|25M)$")
MAX_PLUGS = 12
ROW = {"name", "ip", "enabled", "offset_minutes"}
TERMINAL = {"on", "failed", "missed", "cancelled", "uncertain"}


def plug_model(model):
    """True for single Tapo plugs, with or without a region suffix such as (EU). Power strips are not supported."""
    return isinstance(model, str) and bool(PLUG_MODELS.match(model.split("(")[0].strip()))


def plug_name(info):
    try:
        name = base64.b64decode(info.get("nickname", ""), validate=True).decode("utf-8").strip()
    except (ValueError, TypeError):
        name = ""
    return "".join(c for c in name if c.isprintable())[:64] or "Tapo plug"


def validate_settings(value):
    if not isinstance(value, dict) or len(value) > MAX_PLUGS or any(not isinstance(k, str) or not PLUG_ID.match(k) for k in value):
        raise ValueError("Invalid alarm plug settings")
    for row in value.values():
        if not isinstance(row, dict) or set(row) != ROW or type(row["enabled"]) is not bool:
            raise ValueError("Invalid alarm plug setting")
        if not isinstance(row["name"], str) or not 1 <= len(row["name"]) <= 64:
            raise ValueError("Invalid alarm plug name")
        if type(row["offset_minutes"]) is not int or not -120 <= row["offset_minutes"] <= 0:
            raise ValueError("Plug timing must be a whole number from -120 to 0 minutes")
        ip = ipaddress.IPv4Address(row["ip"])
        if not ip.is_private or ip.is_loopback or ip.is_multicast or ip.is_unspecified or ip.is_link_local:
            raise ValueError("Alarm plugs require local addresses")
    return copy.deepcopy(value)


def validate_journal(value):
    if not isinstance(value, dict) or len(value) > 20:
        raise ValueError("Invalid plug action history")
    for key, row in value.items():
        if not isinstance(key, str) or len(key) > 100 or datetime.fromisoformat(key).tzinfo is None:
            raise ValueError("Invalid plug occurrence")
        if not isinstance(row, dict) or set(row) != {"wake", "actions"} \
                or not isinstance(row["actions"], dict) or any(not PLUG_ID.match(k) for k in row["actions"]):
            raise ValueError("Invalid plug occurrence")
        if datetime.fromisoformat(row["wake"]).tzinfo is None:
            raise ValueError("Invalid plug wake time")
        for action in row["actions"].values():
            if not isinstance(action, dict) or set(action) != {"status", "due"}:
                raise ValueError("Invalid plug action")
            if action["status"] not in TERMINAL | {"pending", "attempting"} or datetime.fromisoformat(action["due"]).tzinfo is None:
                raise ValueError("Invalid plug action")
    return copy.deepcopy(value)


class AlarmPlugs:
    def __init__(self, directory, username, password, clock=None, supported=True):
        self.directory = Path(directory)
        self.username, self.password = username, password
        self.supported = supported
        self.clock = clock or (lambda: datetime.now(UTC))
        self.notice = None
        self.settings = {}
        self.journal = {}
        self.storage_ok = True
        for filename, attr, validator in (("alarm-plugs.json", "settings", validate_settings),
                                           ("alarm-plug-actions.json", "journal", validate_journal)):
            path = self.directory / filename
            try:
                result, recovered = load_json(path, validator)
                setattr(self, attr, result)
                if recovered:
                    # Recovered history might predate a completed power command.
                    # Fail closed until reviewed instead of replaying an action.
                    self.storage_ok = False
                    self.notice = "Alarm plug storage recovered from backup. Review and save plug settings before use."
            except FileNotFoundError:
                if path.exists() or path.with_name(path.name + ".bak").exists():
                    self.storage_ok = False
            except (OSError, ValueError, TypeError, KeyError):
                self.storage_ok = False
                self.notice = "Alarm plug storage could not be read. Review and save plug settings before use."
        self.tasks = {}
        self.retry_at = {}
        self.failures = {}
        self.blocked = set()
        self.candidates = {}
        self.locks = collections.defaultdict(asyncio.Lock)
        self.status = collections.defaultdict(lambda: {"available": None, "last_seen": None, "result": "Not checked"})
        self.check_task = None
        self.last_discovery = float("-inf")
        self.discovery_lock = asyncio.Lock()
        self.scan_lock = asyncio.Lock()

    def save_journal(self):
        self.journal = dict(sorted(self.journal.items(), key=lambda item: item[1]["wake"])[-20:])
        try:
            self.notice = write_json(self.directory / "alarm-plug-actions.json", self.journal, validate_journal)
        except OSError:
            self.storage_ok = False
            self.notice = "Plug action history could not be saved. Plug actions paused."
            raise

    def view(self):
        latest = {}
        for row in sorted(self.journal.values(), key=lambda row: row["wake"]):
            for key, action in row["actions"].items():
                if action["status"] != "pending":
                    latest[key] = dict(action)
        return {"supported": self.supported, "notice": self.notice, "checking": bool(self.check_task and not self.check_task.done()),
                "devices": [{"id": key, **row, **self.status[key], "last_action": latest.get(key)}
                            for key, row in sorted(self.settings.items(), key=lambda item: item[1]["name"].lower())]}

    async def update(self, enabled=None, offset_minutes=None):
        if not self.supported:
            raise ValueError("Alarm plugs need your Tapo account. See the guide.")
        if enabled is None and offset_minutes is None:
            raise ValueError("Choose plug settings to save")
        if enabled is not None and (not isinstance(enabled, dict) or not enabled or set(enabled) - set(self.settings) or any(type(v) is not bool for v in enabled.values())):
            raise ValueError("Choose plugs from the list only")
        if offset_minutes is not None and (not isinstance(offset_minutes, dict) or not offset_minutes or set(offset_minutes) - set(self.settings)
                                           or any(type(v) is not int or not -120 <= v <= 0 for v in offset_minutes.values())):
            raise ValueError("Use whole minutes from -120 to 0")
        settings = copy.deepcopy(self.settings)
        for key, value in (enabled or {}).items():
            settings[key]["enabled"] = value
        for key, value in (offset_minutes or {}).items():
            settings[key]["offset_minutes"] = value
        write_json(self.directory / "alarm-plugs.json", settings, validate_settings)
        self.settings = settings
        for key, value in (enabled or {}).items():
            if not value:
                await self.cancel(device=key)
        if not self.storage_ok:
            # Explicit review abandons interrupted/history-uncertain occurrences.
            for row in self.journal.values():
                for action in row["actions"].values():
                    if action["status"] not in TERMINAL:
                        action["status"] = "cancelled"
        self.save_journal()
        self.storage_ok = True
        self.blocked.clear()
        return self.view()

    async def _broadcast(self):
        """{mac: ip} of every supported plug that answers on the network."""
        from tapo import ApiClient
        found = {}
        async with asyncio.timeout(7):
            discovery = await ApiClient.discover_devices_raw(os.getenv("TAPO_DISCOVERY_TARGET", "255.255.255.255"), timeout_s=4)
            async for item in discovery:
                try:
                    result = item.get()
                    info = result.message.get("result", result.message)
                    mac = lamp_identity(info).get("mac")
                    if mac and plug_model(info.get("device_model")):
                        found.setdefault(mac, set()).add(result.ip)
                except Exception:
                    continue
        return {mac: addresses.pop() for mac, addresses in found.items() if len(addresses) == 1}

    async def discover(self):
        async with self.discovery_lock:
            now = asyncio.get_running_loop().time()
            if now - self.last_discovery < 30:
                return
            self.last_discovery = now
            # Candidates only; connect() still signs in and checks the MAC.
            self.candidates.update({mac: ip for mac, ip in (await self._broadcast()).items() if mac in self.settings})

    async def scan(self):
        """Add the plugs on the network to the list, switched off for the alarm until the owner ticks them.
        Plugs that are not used and no longer answer leave the list. Never changes a plug's power."""
        if not self.supported:
            raise ValueError("Alarm plugs need your Tapo account. See the guide.")
        async with self.scan_lock:
            try:
                found = await self._broadcast()
            except Exception:
                raise ValueError("The search for plugs failed. Try again.") from None

            async def read(mac, ip):
                try:
                    async with asyncio.timeout(9):
                        device = await self._sign_in(ip)
                        info = await device.get_device_info_json()
                    if plug_model(info.get("model")) and lamp_identity(info).get("mac") == mac:
                        return mac, {"name": plug_name(info), "ip": ip, "enabled": False, "offset_minutes": 0}
                except Exception as error:
                    LOG.warning("plug_scan_failed ip=%s category=%s", ip, native_error_category(error))
                return None
            rows = dict(filter(None, await asyncio.gather(*(read(*item) for item in list(found.items())[:MAX_PLUGS]))))
            settings = {key: row for key, row in self.settings.items() if row["enabled"] or key in found}
            for mac, row in rows.items():
                old = settings.get(mac)
                if old:
                    settings[mac] = {**old, "name": row["name"], "ip": row["ip"]}
                elif len(settings) < MAX_PLUGS:
                    settings[mac] = row
                self.status[mac].update(available=True, last_seen=self.clock().isoformat(), result="Found")
            write_json(self.directory / "alarm-plugs.json", settings, validate_settings)
            self.settings = settings
            LOG.info("plug_scan answered=%d listed=%d", len(found), len(settings))
            return self.view()

    async def _sign_in(self, host):
        from tapo import ApiClient
        # The library's P100 client speaks to every single plug model.
        return await ApiClient(self.username, self.password, timeout_s=4).p100(host)

    async def connect(self, key):
        candidates = [self.settings[key]["ip"]]
        for attempt in range(2):
            host = candidates[-1]
            try:
                async with asyncio.timeout(9):
                    device = await self._sign_in(host)
                    info = await device.get_device_info_json()
                    if not plug_model(info.get("model")) or not identity_matches({"mac": key}, lamp_identity(info)):
                        raise ValueError("Alarm plug identity mismatch")
                    if type(info.get("device_on")) is not bool:
                        raise ValueError("Invalid plug power state")
                    if host != self.settings[key]["ip"]:
                        updated = copy.deepcopy(self.settings)
                        updated[key]["ip"] = host
                        write_json(self.directory / "alarm-plugs.json", updated, validate_settings)
                        self.settings = updated
                    self.status[key].update(available=True, last_seen=self.clock().isoformat())
                    return device, info
            except Exception as error:
                if attempt or (not native_retryable(error) and not isinstance(error, ValueError)):
                    raise
                await self.discover()
                candidate = self.candidates.get(key)
                if not candidate or candidate == host:
                    raise error
                candidates.append(candidate)

    def start_check(self):
        if self.supported and (not self.check_task or self.check_task.done()):
            self.blocked.clear()
            self.check_task = asyncio.create_task(self.check())

    async def check(self):
        async def read(key):
            async with self.locks[key]:
                try:
                    await self.connect(key)
                    self.status[key]["result"] = "Connection verified (no power change)"
                except Exception as error:
                    self.status[key].update(available=False, result="Connection failed")
                    LOG.warning("plug_check_failed name=%s category=%s", self.settings[key]["name"], native_error_category(error))
        await asyncio.gather(*(read(key) for key in list(self.settings)))

    async def cancel(self, occurrence=None, device=None):
        selected = [(token, task) for token, task in self.tasks.items()
                    if (occurrence is None or token[0] == occurrence) and (device is None or token[1] == device)]
        for token, task in selected:
            task.cancel()
        if selected:
            await asyncio.gather(*(task for _, task in selected), return_exceptions=True)
        changed = False
        for key, row in self.journal.items():
            if occurrence is not None and key != occurrence:
                continue
            for plug, action in row["actions"].items():
                if (device is None or plug == device) and action["status"] not in TERMINAL:
                    action["status"] = "cancelled"
                    self.status[plug]["result"] = "Cancelled; power unchanged"
                    changed = True
        if changed:
            try:
                self.save_journal()
            except OSError:
                self.storage_ok = False
                self.notice = "Plug cancellation could not be saved. Plug actions paused."

    async def close(self):
        tasks = list(self.tasks.values()) + ([self.check_task] if self.check_task else [])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def occurrence_start(self, start, wake):
        return min([start] + [wake + timedelta(minutes=row["offset_minutes"])
                              for row in self.settings.values() if row["enabled"]])

    async def cancel_current(self, config, occurrences, finished, skip):
        # Record cancellation even if Stop arrives before the first scheduler tick.
        now = self.clock()
        for start, wake, key in occurrences:
            if (self.supported and self.storage_ok and config["enabled"] and any(row["enabled"] for row in self.settings.values())
                    and self.occurrence_start(start, wake) <= now < wake + timedelta(seconds=60) and key not in self.journal):
                self.journal[key] = {"wake": wake.isoformat(), "actions": {
                    plug: {"due": (wake + timedelta(minutes=row["offset_minutes"])).isoformat(), "status": "cancelled"}
                    for plug, row in self.settings.items()}}
                try:
                    self.save_journal()
                except OSError:
                    pass
        await self.cancel()

    def tick(self, config, occurrences, finished, skip, manual=False):
        if not self.supported or not self.storage_ok or manual:
            return
        now = self.clock()
        try:
            if config["enabled"] and not manual:
                for start, wake, key in occurrences:
                    if self.settings and self.occurrence_start(start, wake) <= now < wake + timedelta(seconds=60) and key not in finished and key != skip and key not in self.journal:
                        self.journal[key] = {"wake": wake.isoformat(), "actions": {
                            plug: {"due": (wake + timedelta(minutes=row["offset_minutes"])).isoformat(),
                                   "status": "pending" if row["enabled"] else "cancelled"}
                            for plug, row in self.settings.items()}}
                        self.save_journal()
            for key, row in list(self.journal.items()):
                if key == skip:
                    continue  # also cover a reboot between saving Skip and cancelling armed plugs
                for plug, action in row["actions"].items():
                    token = (key, plug)
                    if action["status"] in TERMINAL or (token in self.tasks and not self.tasks[token].done()):
                        continue
                    due, wake = datetime.fromisoformat(action["due"]), datetime.fromisoformat(row["wake"])
                    deadline = min(due + timedelta(seconds=60), wake) if due < wake else due + timedelta(seconds=60)
                    if now >= deadline:
                        action["status"] = "missed"
                        self.status[plug]["result"] = "Missed turn-on window"
                        self.save_journal()
                    elif now >= due and plug not in self.blocked and now.timestamp() >= self.retry_at.get(token, 0):
                        self.tasks[token] = asyncio.create_task(self.perform(key, plug, deadline))
        except (OSError, ValueError, TypeError, KeyError):
            self.storage_ok = False
            self.notice = "Plug action history could not be saved. Plug actions paused."
            LOG.warning("plug_storage_failed")

    async def perform(self, key, plug, deadline):
        token = (key, plug)
        action = self.journal[key]["actions"][plug]
        try:
            async with self.locks[plug]:
                async with asyncio.timeout(max(.001, (deadline - self.clock()).total_seconds())):
                    device, info = await self.connect(plug)
                    if action["status"] in TERMINAL or not self.settings[plug]["enabled"] or self.clock() >= deadline:
                        return
                    if action["status"] == "attempting":
                        # After uncertain delivery/restart, observe only. Never turn
                        # a plug back on if someone has since switched it off.
                        action["status"] = "on" if info["device_on"] else "uncertain"
                    elif info["device_on"]:
                        action["status"] = "on"
                    else:
                        action["status"] = "attempting"
                        self.save_journal()  # Durable intent BEFORE the power command.
                        if self.clock() >= deadline:
                            action["status"] = "missed"
                            self.save_journal()
                            return
                        await device.on()
                        info = await device.get_device_info_json()
                        if not identity_matches({"mac": plug}, lamp_identity(info)):
                            raise ValueError("Plug identity changed")
                        action["status"] = "on" if info.get("device_on") is True else "uncertain"
                    self.save_journal()
                    self.status[plug].update(available=True, last_seen=self.clock().isoformat(),
                                             result="On confirmed" if action["status"] == "on" else "Power change unconfirmed; not repeated")
                    LOG.info("plug_action name=%s status=%s occurrence=%s", self.settings[plug]["name"], action["status"], key)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.status[plug].update(available=False, result="Turn-on not confirmed; checking again within the time window")
            count = self.failures.get(token, 0) + 1
            self.failures[token] = count
            self.retry_at[token] = self.clock().timestamp() + (2, 5, 10)[min(count - 1, 2)]
            if isinstance(error, OSError) and self.notice:
                self.storage_ok = False
            description = str(error).upper()
            if not native_retryable(error) or any(t in description for t in ("HASH_MISMATCH", "AUTH_ATTEMPTS_LIMIT")):
                self.blocked.add(plug)
                action["status"] = "failed"
                self.status[plug]["result"] = "Authentication or identity check failed; review connection"
                try:
                    self.save_journal()
                except OSError:
                    self.storage_ok = False
            LOG.warning("plug_action_failed name=%s category=%s", self.settings[plug]["name"], native_error_category(error))
