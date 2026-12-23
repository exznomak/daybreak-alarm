"""Read-only lamp discovery and persistent, verified lamp selection."""
import asyncio
import ipaddress
import json
import os
import logging

from devices import TapoNativeAdapter, adapter_from_environment, native_model, lamp_identity, identity_matches
from sunrise import atomic_json
from storage import load_json

LOG = logging.getLogger("daybreak")


class LampError(Exception):
    pass


def lamp_ips(value):
    if not isinstance(value, list) or len(value) > 24:
        raise ValueError("Select at most 24 lamps.")
    addresses = []
    for host in value:
        if not isinstance(host, str):
            raise ValueError("Enter a local IPv4 address.")
        address = ipaddress.ip_address(host)
        if (address.version != 4 or not address.is_private or address.is_loopback
                or address.is_multicast or address.is_unspecified or address.is_link_local):
            raise ValueError("Enter a local IPv4 address.")
        addresses.append(str(address))
    return list(dict.fromkeys(addresses))


def validate_selection(saved):
    if not isinstance(saved, dict) or set(saved) - {"ips", "models", "identities", "names"}:
        raise ValueError("Invalid saved lamp selection")
    ips = lamp_ips(saved["ips"])
    result = {"ips": ips}
    if "models" in saved:
        if not isinstance(saved["models"], dict):
            raise ValueError("Invalid saved models")
        result["models"] = {host: native_model(saved["models"].get(host, "L535")) for host in ips}
    if "identities" in saved:
        if not isinstance(saved["identities"], dict):
            raise ValueError("Invalid lamp identities")
        identities = {}
        for host in ips:
            value = saved["identities"].get(host, {})
            if not isinstance(value, dict) or set(value) - {"mac", "device_id"}:
                raise ValueError("Invalid lamp identity")
            found = lamp_identity(value)
            if set(found) != set(value):
                raise ValueError("Invalid lamp identity")
            identities[host] = found
        result["identities"] = identities
    if "names" in saved:
        if not isinstance(saved["names"], dict):
            raise ValueError("Invalid saved lamp names")
        names = {}
        for host in ips:
            name = saved["names"].get(host, host)
            if not isinstance(name, str) or not name.strip() or len(name) > 256:
                raise ValueError("Invalid saved lamp name")
            names[host] = name
        result["names"] = names
    return result


def persist_selection(adapter, path):
    if isinstance(adapter, TapoNativeAdapter) and not getattr(adapter, "selection_invalid", False):
        adapter.set_persistence(lambda value: atomic_json(path, value, validate_selection))


def configured_adapter(data):
    adapter = adapter_from_environment()
    path = data / "lights.json"
    if isinstance(adapter, TapoNativeAdapter):
        try:
            saved, recovered = load_json(path, validate_selection)
            options = {"models": saved.get("models"), "identities": saved.get("identities"),
                       "names": saved.get("names")}
            adapter = type(adapter)(saved["ips"], adapter.username, adapter.password, **options)
            if recovered:
                adapter.selection_notice = "Lamp selection recovered from its last valid backup."
        except (OSError, ValueError, TypeError, KeyError):
            if path.exists() or path.with_name(path.name + ".bak").exists():
                adapter.selection_notice = "Saved lamp selection is unreadable. Alarm disabled; verify selected lamps."
                adapter.selection_invalid = True
                LOG.error("lamp_settings_unreadable alarm_disabled")
        persist_selection(adapter, path)
    return adapter


class LampManager:
    def __init__(self, engine):
        self.engine = engine
        self.path = engine.path.parent / "lights.json"
        self.inventory = {}
        self.lock = asyncio.Lock()

    @property
    def supported(self):
        return isinstance(self.engine.adapter, TapoNativeAdapter)

    def view(self):
        adapter = self.engine.adapter
        if not self.supported:
            return {"supported": False, "lamps": []}
        for host, row in list(self.inventory.items()):
            if host not in adapter.ips and any(entry.device is not None and
                    identity_matches(row.get("identity", {}), entry.identity) for entry in adapter.entries):
                del self.inventory[host]
        for entry in adapter.entries:
            self.inventory[entry.host] = {"ip": entry.host, "name": entry.name, "model": entry.model,
                                          "identity": dict(entry.identity), "available": entry.device is not None,
                                          "error": None if entry.device is not None else "Not connected"}
        for host, name in zip(adapter.ips, adapter.targets):
            if host not in self.inventory:
                self.inventory[host] = {"ip": host, "name": name, "model": adapter.models[host],
                                        "available": adapter.ready, "error": None}
            elif adapter.ready:
                self.inventory[host].update(name=name, available=True, error=None)
        return {"supported": True, "lamps": sorted(
            ({**row, "selected": host in adapter.ips} for host, row in self.inventory.items()),
            key=lambda row: (not row["selected"], row["name"].lower(), row["ip"]))}

    def require_idle(self):
        if not self.supported:
            raise ValueError("Lamp selection is available in direct Tapo mode.")
        if self.engine.active():
            raise LampError("Stop the sunrise or test before changing lamps.")

    async def _probe(self, host, model=None):
        adapter = self.engine.adapter
        candidate = None
        try:
            model = model or self.inventory.get(host, {}).get("model") or adapter.models.get(host)
            if model is None:
                from tapo import ApiClient
                async def identify():
                    discovery = await ApiClient.discover_devices_raw(host, timeout_s=3)
                    async for item in discovery:
                        result = item.get()
                        if result.ip == host:
                            info = result.message.get("result", result.message)
                            return native_model(info.get("device_model"))
                    raise ValueError("No discovery response.")
                model = await asyncio.wait_for(identify(), timeout=5)
            candidate = type(adapter)([host], adapter.username, adapter.password, models={host: native_model(model)})
            names = await asyncio.wait_for(candidate.connect(), timeout=25)
            return {"ip": host, "name": names[0], "model": candidate.models[host], "available": True, "error": None,
                    "identity": candidate.identities.get(host, {})}
        except Exception:
            raise LampError("Could not connect to this lamp. Check its IP, power, and Third-Party Compatibility.") from None
        finally:
            if candidate is not None:
                await candidate.close()

    async def probe(self, host, model=None):
        host = lamp_ips([host])[0]
        if model is not None:
            model = native_model(model)
        async with self.lock:
            self.require_idle()
            self.inventory[host] = await self._probe(host, model)
            await self._recover_selected([self.inventory[host]])
            return self.view()

    async def _recover_selected(self, discovered):
        async with self.engine.lock:
            # A scheduled sunrise may have started during a network scan.
            self.require_idle()
            if isinstance(self.engine.adapter, TapoNativeAdapter):
                await self.engine.cancel_preflight()
                await self.engine.adapter.recover_addresses(discovered)

    async def scan(self):
        async with self.lock:
            self.require_idle()
            self.view()
            adapter = self.engine.adapter
            if isinstance(adapter, TapoNativeAdapter):
                from tapo import ApiClient
                hosts = {}
                async def collect():
                    discovery = await ApiClient.discover_devices_raw(
                        os.getenv("TAPO_DISCOVERY_TARGET", "255.255.255.255"), timeout_s=5)
                    async for item in discovery:
                        try:
                            result = item.get()
                            info = result.message.get("result", result.message)
                            model = native_model(info.get("device_model"))
                            hosts[lamp_ips([result.ip])[0]] = model
                        except Exception:
                            continue
                        if len(hosts) >= 24:
                            break
                try:
                    await asyncio.wait_for(collect(), timeout=12)
                except Exception:
                    raise LampError("Network scan failed. You can add a lamp by its IP address instead.") from None
                semaphore = asyncio.Semaphore(4)
                discovered = []
                async def read(host):
                    async with semaphore:
                        try:
                            self.inventory[host] = await self._probe(host, hosts[host])
                            discovered.append(self.inventory[host])
                        except LampError:
                            self.inventory[host] = {"ip": host, "name": self.inventory.get(host, {}).get("name", host),
                                                    "model": hosts[host], "available": False, "error": "Could not connect"}
                await asyncio.gather(*(read(host) for host in hosts))
                await self._recover_selected(discovered)
            return self.view()

    async def select(self, ips):
        ips = lamp_ips(ips)
        async with self.lock, self.engine.lock:
            self.require_idle()
            await self.engine.cancel_preflight()
            previous = self.engine.adapter
            models = {host: native_model(self.inventory.get(host, {}).get("model")
                      or previous.models.get(host, "L535")) for host in ips}
            identities = {host: self.inventory.get(host, {}).get("identity") or previous.identities.get(host, {}) for host in ips}
            previous_names = {entry.host: entry.name for entry in previous.entries}
            names = {host: self.inventory.get(host, {}).get("name") or previous_names.get(host, host) for host in ips}
            candidate = type(previous)(ips, previous.username, previous.password, models=models, identities=identities, names=names)
            try:
                await asyncio.wait_for(candidate.connect(strict=True), timeout=60)
                saved = candidate.snapshot()
                atomic_json(self.path, saved, validate_selection)
            except asyncio.CancelledError:
                await candidate.close()
                raise
            except Exception:
                await candidate.close()
                raise LampError("Could not connect to every selected lamp. Your previous selection was kept.") from None
            self.engine.adapter = candidate
            await previous.close()
            persist_selection(candidate, self.path)
            self.engine.settings_notice = None
            LOG.info("lamp_selection_saved count=%s", len(ips))
            return self.view()
