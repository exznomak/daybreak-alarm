"""Local Tapo control (tapo-native) and a simulated demo backend."""
import asyncio
import base64
import colorsys
import ipaddress
import os
import re
import time
import logging
from dataclasses import dataclass, field
from types import SimpleNamespace

from curves import COLOR_OUTPUT, DEFAULT_COLOR_OUTPUT


class LightConnectionError(ConnectionError):
    def __init__(self, failed_targets, retryable=True):
        super().__init__("A selected light could not be reached.")
        self.failed_targets = failed_targets
        self.retryable = retryable


def native_retryable(error):
    if isinstance(error, (ValueError, TypeError, ImportError)):
        return False
    description = (type(error).__name__ + " " + str(error)).upper()
    return not any(word in description for word in (
        "TPAP_CREDENTIALS", "TPAP_AUTH_ATTEMPTS_LIMIT", "TPAP_HASH_MISMATCH",
        "INVALID_CREDENTIAL", "AUTHENTICATIONERROR", "AUTHENTICATION FAILED",
        "INCORRECT PASSWORD", "UNSUPPORTEDPROTOCOL", "UNSUPPORTED PROTOCOL"))


def native_error_category(error):
    """Report a fixed category, never an SDK payload or credential-bearing message."""
    if isinstance(error, IdentityMismatch):
        return "identity-mismatch"
    if not native_retryable(error):
        return "authentication-or-configuration"
    description = (type(error).__name__ + " " + str(error)).upper()
    if any(token in description for token in ("SESSION_TIMEOUT", "SESSION_EXPIRED", "SESSION EXPIRED", "-40401")):
        return "session-expired"
    if isinstance(error, TimeoutError) or "TIMEOUT" in description or "TIMED OUT" in description:
        return "transport-timeout"
    if any(token in description for token in ("CONNECTION RESET", "CONNECTIONRESET", "BROKEN PIPE")):
        return "connection-reset"
    if isinstance(error, OSError) or any(token in description for token in ("UNREACHABLE", "CONNECTION REFUSED", "CONNECTERROR")):
        return "unreachable"
    return "unknown"


def native_error_detail(error):
    """A short printable hint for the log, so an "unknown" category can be diagnosed.

    Query strings and long token-like runs are dropped here; the log formatter
    additionally masks the configured account name and password.
    """
    text = str(error).split("?", 1)[0]
    text = re.sub(r"[A-Za-z0-9+/=_-]{16,}", "~", text)
    text = re.sub(r"[^A-Za-z0-9_.:()~ -]", "", text)[:80].strip().replace(" ", "_")
    return type(error).__name__ + ":" + (text or "-")


class DemoAdapter:
    name = "demo"

    def __init__(self):
        self.targets = ["Bedside left (simulated)", "Bedside right (simulated)"]
        self.ready = True
        self.frame = None

    async def connect(self):
        return self.targets

    async def apply(self, frame):
        self.frame = frame

    async def off(self):
        self.frame = None

    async def close(self):
        pass


class NoLamps(DemoAdapter):
    """No lamps set up: Daybreak is a plain Bluetooth alarm clock."""
    name = "none"

    def __init__(self):
        super().__init__()
        self.targets = []


# Tapo lamps that make both colour and white, which a sunrise needs. The tapo library has a method of the same
# name for each (client.l535 and so on). Only L535 and L930 have been tried on real lamps.
LAMP_FAMILIES = ("L530", "L535", "L630", "L930")


def native_model(model):
    """Canonical supported family, including regional model suffixes."""
    if isinstance(model, str):
        for family in LAMP_FAMILIES:
            if model.startswith(family):
                return family
    raise ValueError("Supported lamps: " + ", ".join(LAMP_FAMILIES) + ".")


LOG = logging.getLogger("daybreak")

# Seconds until a lamp that failed N times in a row is tried again. A lamp switched off at the wall stays
# off for hours: after ten tries it is asked every 5 minutes, after twenty every 10 (it was every minute for
# good, with a network-wide discovery each time). A sunrise never waits that long: see RUN_RETRY.
RETRY_LADDER = (2, 5, 10, 30, 60)
RETRY_IDLE = ((20, 600), (10, 300))
RUN_RETRY = 60  # while lights are being driven (sunrise, manual lighting), a failed lamp is retried at least this often


def retry_delay(failures):
    for count, delay in RETRY_IDLE:
        if failures >= count:
            return delay
    return RETRY_LADDER[min(failures - 1, len(RETRY_LADDER) - 1)]


def lamp_identity(info):
    get = info.get if isinstance(info, dict) else lambda key, default=None: getattr(info, key, default)
    result = {}
    mac = get("mac", "")
    if isinstance(mac, str):
        mac = "".join(c for c in mac.lower() if c in "0123456789abcdef")
        if len(mac) == 12:
            result["mac"] = mac
    device_id = get("device_id", "")
    if isinstance(device_id, str) and device_id and len(device_id) <= 128:
        result["device_id"] = device_id.lower()
    return result


def identity_matches(expected, actual):
    # Discovery may hash device_id; MAC is stable across discovery and login.
    if expected.get("mac") and actual.get("mac"):
        return expected["mac"] == actual["mac"]
    return bool(expected.get("device_id") and expected["device_id"] == actual.get("device_id"))


class IdentityMismatch(ValueError):
    pass


async def native_device_info(device, report_compatibility=True):
    """Keep SDK parsing except for the L535 1.4.5 optional-effect field."""
    try:
        return await device.get_device_info()
    except Exception as error:
        if not (str(error).startswith("Serde(") and
                "missing field `dynamic_light_effect_enable`" in str(error)):
            raise
    # The SDK's JSON API uses the same authenticated session, but does not
    # require an effect field which Daybreak never uses. Do not invent defaults
    # for model or identity: the caller must still verify the actual lamp.
    info = await device.get_device_info_json()
    if not isinstance(info, dict) or not isinstance(info.get("model"), str) or not lamp_identity(info):
        raise ValueError("Invalid native lamp information")
    nickname = info.get("nickname", "")
    if not isinstance(nickname, str):
        raise ValueError("Invalid native lamp nickname")
    nickname = base64.b64decode(nickname, validate=True).decode("utf-8")
    if report_compatibility:
        LOG.info("lamp_info_compatibility model=%s missing=dynamic_light_effect_enable", native_model(info["model"]))
    return SimpleNamespace(model=info["model"], nickname=nickname,
                           mac=info.get("mac"), device_id=info.get("device_id"))


@dataclass
class LampConnection:
    host: str
    model: str
    identity: dict
    name: str
    device: object = None
    client: object = None
    task: object = None
    next_retry: float = 0
    failures: int = 0
    blocked: bool = False
    candidate_host: str = None
    rejected_hosts: set = field(default_factory=set)
    last_seen: float = None
    delivery_task: object = None
    pending_frame: object = None
    sending_frame: object = None
    delivered_frame: object = None
    io_lock: object = field(default_factory=asyncio.Lock)
    compat_logged: bool = False
    renewals: int = 0
    renew_logged: float = float("-inf")
    renew_category: str = None
    failed_at: float = 0
    fail_logged: float = float("-inf")
    fail_category: str = None


class TapoNativeAdapter:
    """Independent native lamp sessions, bounded parallel connects and identity recovery."""
    name = "tapo-native"

    def __init__(self, ips, username, password, models=None, identities=None, names=None):
        self.ips = list(dict.fromkeys(ips))
        if not username or not password:
            raise ValueError("Tapo lamps need TAPO_USERNAME and TAPO_PASSWORD.")
        for host in self.ips:
            address = ipaddress.ip_address(host)
            if not address.is_private or address.is_multicast or address.is_unspecified or address.is_loopback:
                raise ValueError("TAPO_IPS must contain local bulb IP addresses.")
        self.username, self.password = username, password
        self.devices = []
        self.ready = False
        if models is not None and not isinstance(models, dict):
            raise ValueError("Lamp models must be a mapping of IP to model.")
        if identities is not None and not isinstance(identities, dict):
            raise ValueError("Invalid saved lamp identities.")
        if names is not None and not isinstance(names, dict):
            raise ValueError("Invalid saved lamp names.")
        self.models = {host: native_model((models or {}).get(host, "L535")) for host in self.ips}
        self.identities = {host: lamp_identity((identities or {}).get(host, {})) for host in self.ips}
        self.entries = [LampConnection(host, self.models[host], self.identities[host],
                                       (names or {}).get(host) or host) for host in self.ips]
        self.targets = [entry.name for entry in self.entries]
        self.clients = []
        self._lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(4)
        self._initialized = False
        self._discovery_task = None
        self._last_discovery = float("-inf")
        self._persist = None
        self._saved_snapshot = None
        self._next_persist = 0
        self.monotonic = time.monotonic
        self.connect_timeout = 10
        # Allow the SDK's eight-second request timeout to finish before cancelling.
        self.send_timeout = 10
        self.generation = 0
        self._epoch = 0
        self.run_profiles = {}
        self.run_profile = None

    @staticmethod
    def lamp_key(entry):
        if entry.identity.get("mac"):
            return "mac:" + entry.identity["mac"]
        if entry.identity.get("device_id"):
            return "id:" + entry.identity["device_id"]
        return "ip:" + entry.host

    def prepare_run(self, profile, calibration):
        """Per-lamp frames: a brightness trim, and the lamp model's colour-mode output."""
        self.run_profile = profile
        trims = {key: settings["brightness"] for key, settings in calibration.items() if settings["brightness"] != 100}
        models = {entry.model for entry in self.entries if COLOR_OUTPUT.get(entry.model, DEFAULT_COLOR_OUTPUT) != DEFAULT_COLOR_OUTPUT}
        # Non-empty means frames differ per lamp, so the runner sends every cycle.
        self.run_profiles = {**trims, **{"model:" + model: 100 for model in models}}

    def _lamp_frame(self, entry, frame, progress=None):
        if self.run_profile is None or progress is None or not self.run_profiles:
            return frame
        trim = self.run_profiles.get(self.lamp_key(entry)) or self.run_profiles.get("ip:" + entry.host) or 100
        output = COLOR_OUTPUT.get(entry.model, DEFAULT_COLOR_OUTPUT)
        if trim == 100 and output == DEFAULT_COLOR_OUTPUT:
            return frame
        return self.run_profile.sample(progress, output, trim)

    @staticmethod
    def _command(frame):
        if frame is None:
            return None
        if frame["kind"] == "white":
            return frame["brightness"], "white", frame["kelvin"]
        h, s, _ = colorsys.rgb_to_hsv(*(value / 255 for value in frame["rgb"]))
        return frame["brightness"], "color", round(h * 360) % 360, max(1, round(s * 100))

    @property
    def failed_targets(self):
        return [entry.name for entry in self.entries if entry.device is None]

    @property
    def available_count(self):
        return sum(entry.device is not None for entry in self.entries)

    def snapshot(self):
        return {"ips": self.ips[:], "models": dict(self.models),
                "identities": {host: dict(value) for host, value in self.identities.items()},
                "names": {entry.host: entry.name for entry in self.entries}}

    def connection_status(self):
        return [{"name": entry.name, "key": self.lamp_key(entry), "ip": entry.host, "available": entry.device is not None,
                 "blocked": entry.blocked, "last_seen": entry.last_seen} for entry in self.entries]

    def set_persistence(self, callback):
        self._persist = callback
        self._saved_snapshot = self.snapshot()

    def _sync(self, persist=True):
        self.ips = [entry.host for entry in self.entries]
        self.models = {entry.host: entry.model for entry in self.entries}
        self.identities = {entry.host: dict(entry.identity) for entry in self.entries}
        self.targets = [entry.name for entry in self.entries]
        self.devices = [entry.device for entry in self.entries if entry.device is not None]
        self.clients = [entry.client for entry in self.entries if entry.client is not None]
        self.ready = all(entry.device is not None for entry in self.entries)
        value = self.snapshot()
        if persist and self._persist and value != self._saved_snapshot and self.monotonic() >= self._next_persist:
            try:
                self._persist(value)
                self._saved_snapshot = value
                self._next_persist = 0
            except OSError:
                self._next_persist = self.monotonic() + 60
                LOG.error("lamp_identity_save_failed")

    def _adopt_test_sessions(self):
        # The adapter's previous public attributes remain usable by SDK test doubles.
        if self.devices and not any(entry.device for entry in self.entries):
            for entry, device, name in zip(self.entries, self.devices, self.targets):
                entry.device, entry.name = device, name
            self._initialized = True

    def _failed(self, entry, error):
        entry.device = entry.client = None
        entry.failures += 1
        entry.blocked = not native_retryable(error) and not isinstance(error, IdentityMismatch)
        if entry.blocked:
            entry.rejected_hosts.add(entry.candidate_host or entry.host)
        entry.candidate_host = None
        entry.delivered_frame = None
        entry.failed_at = self.monotonic()
        entry.next_retry = entry.failed_at + retry_delay(entry.failures)
        self.generation += 1
        # One line when the lamp goes away, then one per hour (or per new cause) while it stays away;
        # lamp_connected marks its return. Every retry used to log: five lamps off for four hours wrote 410 lines.
        category = native_error_category(error)
        if entry.failures == 1 or category != entry.fail_category or self.monotonic() - entry.fail_logged >= 3600:
            LOG.warning("lamp_unavailable name=%s ip=%s reason=%s category=%s retryable=%s detail=%s failures=%s", entry.name, entry.host,
                        type(error).__name__, category, not entry.blocked, native_error_detail(error), entry.failures)
            entry.fail_category, entry.fail_logged = category, self.monotonic()
        self._sync()

    def _renewed(self, entry, error):
        entry.renewals += 1
        category = native_error_category(error)
        # One line per lamp per hour (or per new cause) keeps the log readable.
        if category != entry.renew_category or self.monotonic() - entry.renew_logged >= 3600:
            LOG.info("lamp_session_renewed name=%s category=%s detail=%s count=%s", entry.name, category,
                     native_error_detail(error), entry.renewals)
            entry.renew_category, entry.renew_logged = category, self.monotonic()

    async def _connect_one(self, entry, rediscover=False, persist=True, epoch=None, fresh=False):
        from tapo import ApiClient
        epoch = self._epoch if epoch is None else epoch
        try:
            if rediscover and entry.identity:
                await self._rediscover()
            if (entry.candidate_host or entry.host) in entry.rejected_hosts or (entry.blocked and not entry.candidate_host):
                # A credential failure at a reused IP can still be resolved by
                # read-only discovery. Never repeat login at that same address.
                entry.failed_at = self.monotonic()
                entry.next_retry = entry.failed_at + 60
                return
            async with entry.io_lock, self._semaphore:
                async with asyncio.timeout(self.connect_timeout) as limit:
                    host = entry.candidate_host or entry.host

                    async def sign_in():
                        client = ApiClient(self.username, self.password, timeout_s=8)
                        method = getattr(client, entry.model.lower())
                        return await method(host), client

                    if entry.device is not None and not fresh:
                        device, client = entry.device, entry.client
                    else:
                        device, client = await sign_in()
                    renewed = False
                    try:
                        info = await native_device_info(device, report_compatibility=entry.device is not device and not entry.compat_logged)
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        if entry.device is not device or not native_retryable(error):
                            raise
                        # An idle session going stale is routine. Sign in again
                        # once before reporting the lamp as unavailable.
                        limit.reschedule(asyncio.get_running_loop().time() + self.connect_timeout)
                        device, client = await sign_in()
                        info = await native_device_info(device, report_compatibility=not entry.compat_logged)
                        self._renewed(entry, error)
                        renewed = True
                    entry.compat_logged = True
                    if epoch != self._epoch:
                        raise asyncio.CancelledError
                    found = lamp_identity(info)
                    if entry.identity and not identity_matches(entry.identity, found):
                        raise IdentityMismatch("The IP belongs to another lamp")
                    if native_model(info.model) != entry.model:
                        raise IdentityMismatch("The IP belongs to another model") if entry.identity else ValueError("Model mismatch")
                    name = str(info.nickname or (entry.name if entry.name != entry.host else host))
                    session_changed = entry.device is not device
                    entry.device, entry.client = device, client
                    entry.host, entry.candidate_host = host, None
                    entry.identity = found or entry.identity
                    entry.name = name
                    entry.failures, entry.blocked, entry.next_retry = 0, False, 0
                    entry.last_seen = time.time()
                    if session_changed:
                        entry.delivered_frame = None
                        self.generation += 1
                    self._sync(persist)
                    if session_changed and not renewed:
                        LOG.info("lamp_connected name=%s ip=%s model=%s", entry.name, entry.host, entry.model)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._failed(entry, error)

    async def _collect_discovery(self):
        from tapo import ApiClient
        candidates = []
        try:
            async with asyncio.timeout(8):
                discovery = await ApiClient.discover_devices_raw(os.getenv("TAPO_DISCOVERY_TARGET", "255.255.255.255"), timeout_s=4)
                async for item in discovery:
                    try:
                        found = item.get()
                        address = ipaddress.ip_address(found.ip)
                        if address.version != 4 or not address.is_private or address.is_loopback or address.is_multicast or address.is_unspecified or address.is_link_local:
                            continue
                        info = found.message.get("result", found.message)
                        candidates.append((str(address), native_model(info.get("device_model")), lamp_identity(info)))
                    except Exception:
                        continue
            for entry in self.entries:
                if entry.device is not None or not entry.identity:
                    continue
                matches = {host for host, model, identity in candidates if model == entry.model and identity_matches(entry.identity, identity)}
                if len(matches) == 1:
                    host = matches.pop()
                    if any(other is not entry and other.host == host for other in self.entries):
                        continue
                    if host != entry.host and host not in entry.rejected_hosts:
                        LOG.info("lamp_address_found name=%s old=%s new=%s", entry.name, entry.host, host)
                        entry.candidate_host = host
            # New addresses are persisted only after authenticated identity verification.
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOG.warning("lamp_discovery_failed reason=%s", type(error).__name__)

    async def _rediscover(self):
        if self._discovery_task and not self._discovery_task.done():
            await asyncio.shield(self._discovery_task)
        elif self.monotonic() - self._last_discovery >= 60:
            self._last_discovery = self.monotonic()
            self._discovery_task = asyncio.create_task(self._collect_discovery())
            await asyncio.shield(self._discovery_task)

    async def recover_addresses(self, discovered):
        """Reconcile picker discoveries with selected identities, without light writes.

        Probe results nominate an address; a fresh authenticated read still has
        to match the selected identity before _connect_one commits that address.
        """
        async with self._lock:
            epoch = self._epoch
            pending = [entry.task for entry in self.entries if entry.task and not entry.task.done()]
            if pending:
                await asyncio.gather(*(asyncio.shield(task) for task in pending), return_exceptions=True)
            if epoch != self._epoch:
                raise asyncio.CancelledError
            recover = []
            for entry in self.entries:
                if not entry.identity:
                    continue
                matches = {row["ip"] for row in discovered
                           if row.get("available") and row.get("model") == entry.model
                           and identity_matches(entry.identity, row.get("identity", {}))}
                if len(matches) != 1:
                    continue
                host = matches.pop()
                if (host == entry.host or host in entry.rejected_hosts
                        or any(other is not entry and other.host == host for other in self.entries)):
                    continue
                entry.candidate_host = host
                recover.append(entry)
            await self._batch(recover, fresh=True)
            if epoch != self._epoch:
                raise asyncio.CancelledError
            self._sync()

    def _due(self, entry, cap=None):
        """Is a failed lamp's next try due? `cap` shortens a long idle wait while lights are being driven."""
        if entry.blocked and not entry.identity:
            return False
        retry = entry.next_retry if cap is None else min(entry.next_retry, entry.failed_at + cap)
        return retry <= self.monotonic()

    def _spawn(self, entry, rediscover=False, persist=True, fresh=False):
        if not entry.task or entry.task.done():
            entry.task = asyncio.create_task(self._connect_one(entry, rediscover, persist, self._epoch, fresh))
        return entry.task

    async def _batch(self, entries, rediscover=False, fresh=False):
        tasks = [self._spawn(entry, rediscover, persist=False, fresh=fresh) for entry in entries]
        if not tasks:
            return
        try:
            done, pending = await asyncio.wait(tasks, timeout=30)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for entry in entries:
                if entry.task in pending:
                    self._failed(entry, TimeoutError())
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def connect(self, strict=False, force=False):
        async with self._lock:
            epoch = self._epoch
            self._adopt_test_sessions()
            if not self.entries:
                return []  # signed in, but no lamps chosen yet
            if force:
                for entry in self.entries:
                    entry.blocked, entry.next_retry = False, 0
                    entry.rejected_hosts.clear()
                await self._batch(self.entries, rediscover=True, fresh=True)
                if epoch != self._epoch:
                    raise asyncio.CancelledError
                self._initialized = True
            elif not self._initialized:
                await self._batch(self.entries)
                if epoch != self._epoch:
                    raise asyncio.CancelledError
                self._initialized = True
                if not self.available_count:
                    await self._batch([entry for entry in self.entries if entry.blocked and entry.identity], rediscover=True)
            elif not self.available_count:
                due = [entry for entry in self.entries if self._due(entry, RUN_RETRY)]
                await self._batch(due, rediscover=True)
            else:
                for entry in self.entries:
                    if entry.device is None and self._due(entry, RUN_RETRY):
                        self._spawn(entry, rediscover=True)
            if epoch != self._epoch:
                raise asyncio.CancelledError
            self._sync()
            if not self.available_count or (strict and self.failed_targets):
                raise LightConnectionError(self.failed_targets, any(not entry.blocked for entry in self.entries if entry.device is None))
            return self.targets

    async def check(self):
        return await self.connect(force=True)

    async def maintain_connections(self, check_healthy=False):
        """Read existing sessions and reconnect only failed lamps whose retry is due."""
        async with self._lock:
            epoch = self._epoch
            if check_healthy:
                await self._batch([entry for entry in self.entries if entry.device is not None])
            if epoch != self._epoch:
                raise asyncio.CancelledError
            due = [entry for entry in self.entries if entry.device is None and self._due(entry)]
            await self._batch(due, rediscover=True)
            if epoch != self._epoch:
                raise asyncio.CancelledError
            self._initialized = True
            self._sync()

    async def preflight(self):
        """Establish fresh, verified sessions without changing any light state.

        Retry transient failures once, retaining successful lamps. Authentication
        failures stay blocked; only an explicit manual check may unblock them.
        The engine bounds this whole operation to 35 seconds.
        """
        async with self._lock:
            epoch = self._epoch
            if not self.entries:
                return []
            await self._batch([entry for entry in self.entries if not entry.blocked], fresh=True)
            if epoch != self._epoch:
                raise asyncio.CancelledError
            failed = [entry for entry in self.entries if entry.device is None and (not entry.blocked or entry.identity)]
            if failed:
                await asyncio.sleep(2)
                if epoch != self._epoch:
                    raise asyncio.CancelledError
                await self._batch(failed, rediscover=True, fresh=True)
            if epoch != self._epoch:
                raise asyncio.CancelledError
            self._initialized = True
            self._sync()
            if not self.available_count:
                raise LightConnectionError(self.failed_targets, any(not entry.blocked for entry in self.entries))
            return self.targets

    async def _send(self, entry, frame=None):
        try:
            async with entry.io_lock, asyncio.timeout(self.send_timeout):
                device = entry.device
                if device is None:
                    return False
                if frame is None:
                    await device.off()
                else:
                    builder = device.set().brightness(frame["brightness"])
                    if frame["kind"] == "white":
                        builder = builder.color_temperature(frame["kelvin"])
                    else:
                        h, s, _ = colorsys.rgb_to_hsv(*(value / 255 for value in frame["rgb"]))
                        builder = builder.hue_saturation(round(h * 360) % 360, max(1, round(s * 100)))
                    await builder.send(device)
                entry.last_seen = time.time()
                return True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._failed(entry, error)
            return False

    async def _deliver(self, entry):
        """One request in flight and at most one newer frame per lamp."""
        try:
            while entry.pending_frame is not None and entry.device is not None:
                frame, entry.pending_frame = entry.pending_frame, None
                entry.sending_frame = frame
                if not await self._send(entry, frame):
                    break
                entry.delivered_frame = frame
        finally:
            entry.pending_frame = entry.sending_frame = None

    async def submit(self, frame, progress=None):
        """Stream a frame without waiting for slower lamps to acknowledge it."""
        await self.connect()
        for entry in self.entries:
            if entry.device is None:
                continue
            lamp_frame = self._lamp_frame(entry, frame, progress)
            command = self._command(lamp_frame)
            if command == self._command(entry.pending_frame) or (entry.pending_frame is None and command == self._command(entry.sending_frame)):
                continue
            if (not entry.delivery_task or entry.delivery_task.done()) and command == self._command(entry.delivered_frame):
                continue
            entry.pending_frame = dict(lamp_frame)
            if not entry.delivery_task or entry.delivery_task.done():
                entry.delivery_task = asyncio.create_task(self._deliver(entry))

    async def finish_delivery(self, frame, progress=None):
        """Confirm the final frame, with a bounded wait for in-flight + latest."""
        tasks = [e.delivery_task for e in self.entries if e.delivery_task and not e.delivery_task.done()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=2 * self.send_timeout + 1)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for entry in self.entries:
                if entry.delivery_task in pending:
                    self._failed(entry, TimeoutError())
        return [entry.name for entry in self.entries if entry.device is None
                or self._command(entry.delivered_frame) != self._command(self._lamp_frame(entry, frame, progress))]

    async def cancel_delivery(self):
        tasks = [entry.delivery_task for entry in self.entries if entry.delivery_task and not entry.delivery_task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for entry in self.entries:
            entry.delivery_task = entry.pending_frame = entry.sending_frame = entry.delivered_frame = None

    async def apply(self, frame):
        await self.connect()
        await asyncio.gather(*(self._send(entry, frame) for entry in self.entries if entry.device is not None))
        self._sync()
        if self.entries and not self.available_count:
            raise LightConnectionError(self.failed_targets, any(not entry.blocked for entry in self.entries))

    async def off(self):
        await self.cancel_delivery()
        await self.connect()
        await asyncio.gather(*(self._send(entry) for entry in self.entries if entry.device is not None))
        if self.failed_targets:
            raise LightConnectionError(self.failed_targets, any(not entry.blocked for entry in self.entries if entry.device is None))

    async def close(self):
        self._epoch += 1
        await self.cancel_delivery()
        tasks = [entry.task for entry in self.entries if entry.task and not entry.task.done()]
        if self._discovery_task and not self._discovery_task.done():
            tasks.append(self._discovery_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for entry in self.entries:
            entry.device = entry.client = entry.task = None
        self._initialized = False
        self.generation += 1
        self._sync()


def adapter_from_environment():
    account = os.getenv("TAPO_USERNAME", ""), os.getenv("TAPO_PASSWORD", "")
    mode = os.getenv("SUNRISE_BACKEND", "").lower() or ("tapo-native" if all(account) else "none")
    if mode == "none":
        return NoLamps()
    if mode == "demo":
        return DemoAdapter()
    if mode == "tapo-native":
        return TapoNativeAdapter([ip.strip() for ip in os.getenv("TAPO_IPS", "").split(",") if ip.strip()], *account)
    raise ValueError("SUNRISE_BACKEND must be none, demo or tapo-native.")
