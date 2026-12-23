"""Lights-off timer: a set time after a scheduled alarm's wake time.

Turns off the sunrise lamps and the plugs included in the alarm. Only alarms that actually ran arm it; tests, manual sunrises and
skipped alarms do not. A running or starting sunrise always takes priority.
"""
import asyncio
import copy
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from devices import lamp_identity, identity_matches, native_error_category
from storage import load_json, write_json

LOG = logging.getLogger("daybreak")
UTC = timezone.utc
DEFAULTS = {"enabled": False, "minutes": 60, "journal": {}}
MINUTES = (5, 240)
# How long after the due time the timer keeps trying before it gives up.
GRACE = timedelta(minutes=10)
RETRY_SECONDS = 60
# Immediate tries for the lamps before falling back to the one-minute retry.
QUICK_ATTEMPTS, QUICK_WAIT = 3, 5
TERMINAL = {"off", "partial", "missed"}
# The alarm was moved or switched off before its wake time: this morning no longer exists.
CANCELLED = "cancelled"


def validate(value):
    if not isinstance(value, dict) or set(value) != set(DEFAULTS):
        raise ValueError("Invalid lights-off settings")
    if type(value["enabled"]) is not bool:
        raise ValueError("Lights-off timer must be on or off")
    if type(value["minutes"]) is not int or not MINUTES[0] <= value["minutes"] <= MINUTES[1]:
        raise ValueError("Lights-off delay must be a whole number from %s to %s minutes" % MINUTES)
    journal = value["journal"]
    if not isinstance(journal, dict) or len(journal) > 20:
        raise ValueError("Invalid lights-off history")
    for key, row in journal.items():
        if not isinstance(key, str) or len(key) > 100 or datetime.fromisoformat(key).tzinfo is None:
            raise ValueError("Invalid lights-off occurrence")
        if not isinstance(row, dict) or row.get("status") not in TERMINAL | {"pending", CANCELLED}:
            raise ValueError("Invalid lights-off action")
        if set(row) != {"status"}:
            if row["status"] != "pending" or set(row) != {"status", "release"}:
                raise ValueError("Invalid lights-off action")
            if row["release"] is not None and datetime.fromisoformat(row["release"]).tzinfo is None:
                raise ValueError("Invalid lights-off release")
    return copy.deepcopy(value)


class AutoOff:
    def __init__(self, directory, clock=None):
        self.path = Path(directory) / "auto-off.json"
        self.clock = clock or (lambda: datetime.now(UTC))
        self.notice = None
        self.value = copy.deepcopy(DEFAULTS)
        try:
            self.value, recovered = load_json(self.path, validate)
            if recovered:
                self.notice = "Lights-off settings recovered from their backup."
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError):
            self.notice = "Lights-off settings could not be read. The timer is off; review and save it."
        self.task = None
        self.remaining = {}
        self.retry_at = {}
        self.result = None

    def save(self):
        journal = dict(sorted(self.value["journal"].items(), key=lambda item: datetime.fromisoformat(item[0]))[-20:])
        self.value["journal"] = journal
        self.notice = write_json(self.path, self.value, validate)

    def update(self, enabled=None, minutes=None):
        if enabled is None and minutes is None:
            raise ValueError("Choose lights-off settings to save")
        value = copy.deepcopy(self.value)
        if enabled is not None:
            value["enabled"] = enabled
        if minutes is not None:
            value["minutes"] = minutes
        value = validate(value)
        notice = write_json(self.path, value, validate)
        self.value, self.notice = value, notice
        LOG.info("auto_off_saved enabled=%s minutes=%s", value["enabled"], value["minutes"])

    def cancel(self, keys):
        """Drop the lights-off for occurrences that no longer exist, and keep them from being armed again."""
        journal = self.value["journal"]
        changed = [key for key in keys if journal.get(key, {"status": "pending"})["status"] == "pending"]
        if not changed:
            return
        for key in changed:
            journal[key] = {"status": CANCELLED}
            self.remaining.pop(key, None)
            self.retry_at.pop(key, None)
            LOG.info("auto_off_cancelled occurrence=%s", key)
        try:
            self.save()
        except (OSError, ValueError, TypeError, KeyError):
            self.notice = "Lights-off history could not be saved. Check controller storage."

    def undo_skip(self, key):
        if self.value["journal"].get(key, {}).get("status") == CANCELLED:
            del self.value["journal"][key]
            self.save()

    def due(self, key):
        """Count from wake or the release of a ringing/snoozed alarm, whichever comes later."""
        wake = datetime.fromisoformat(key)
        row = self.value["journal"].get(key, {})
        release = row.get("release", key)
        base = datetime.fromisoformat(release) if release else self.clock()
        return max(wake, base) + timedelta(minutes=self.value["minutes"])

    @staticmethod
    def ringing(engine, key):
        """That morning's alarm sound is still ringing, waiting to ring, or snoozed."""
        sound = getattr(engine, "sound", None)
        row = sound.value["journal"].get(key) if sound is not None else None
        return bool(row) and row["status"] in ("pending", "snoozed")

    def targets(self, engine):
        plugs = engine.plugs
        chosen = ["lamps"] if engine.adapter.targets else []
        if plugs is not None and plugs.supported:
            chosen += [key for key, row in plugs.settings.items() if row["enabled"]]
        return chosen

    def view(self, engine):
        pending = [key for key, row in self.value["journal"].items() if row["status"] == "pending"]
        upcoming = None
        if self.value["enabled"]:
            if pending:
                upcoming = self.due(pending[-1]).isoformat()
            else:
                following = engine.next_alarm()
                if following:
                    upcoming = (datetime.fromisoformat(following["wake"]) + timedelta(minutes=self.value["minutes"])).isoformat()
        done = [(key, row) for key, row in self.value["journal"].items() if row["status"] in TERMINAL]
        last = {"occurrence": done[-1][0], "status": done[-1][1]["status"]} if done else None
        names = self.names(engine, self.targets(engine))
        return {"enabled": self.value["enabled"], "minutes": self.value["minutes"], "devices": names,
                "next": upcoming, "last": last, "result": self.result, "notice": self.notice}

    def tick(self, engine):
        try:
            self._tick(engine)
        except (OSError, ValueError, TypeError, KeyError):
            self.notice = "Lights-off history could not be saved. Check controller storage."
            LOG.warning("auto_off_storage_failed")

    def _tick(self, engine):
        now = self.clock()
        journal = self.value["journal"]
        key = engine.state.get("key")
        # Arm from the run itself, so a missed or skipped alarm never switches lights off.
        if (self.value["enabled"] and engine.state.get("kind") == "scheduled" and key and key not in journal
                and key != engine.features.value["skip"] and now < self.due(key) + GRACE):
            journal[key] = {"status": "pending"}
            self.save()
            LOG.info("auto_off_armed occurrence=%s", key)
        if self.task and not self.task.done():
            return
        for key, row in list(journal.items()):
            if row["status"] != "pending":
                continue
            wake = datetime.fromisoformat(key)
            if key == engine.features.value["skip"]:
                continue
            if self.ringing(engine, key):
                # Save only on transitions, never on every scheduler tick.
                if "release" not in row or row["release"] is not None:
                    row["release"] = None
                    self.save()
                continue
            if row.get("release", key) is None:
                row["release"] = now.isoformat()
                self.save()
            due = self.due(key)
            if now >= due + GRACE:
                tried = key in self.remaining
                row["status"] = "partial" if tried else "missed"
                self.result = ("Some lights did not confirm off: " + ", ".join(self.names(engine, self.remaining[key]))) if tried else "Lights-off time passed while the timer was unavailable"
                self.remaining.pop(key, None)
                self.retry_at.pop(key, None)
                row.pop("release", None)
                self.save()
                LOG.warning("auto_off_%s occurrence=%s", row["status"], key)
            elif (self.value["enabled"] and now >= due and not engine.active() and not engine.lock.locked()
                  and now.timestamp() >= self.retry_at.get(key, 0)):
                self.task = asyncio.create_task(self.perform(engine, key))
                break

    @staticmethod
    def names(engine, targets):
        return ["Sunrise lamps" if key == "lamps" else engine.plugs.settings.get(key, {}).get("name", "Tapo plug") for key in targets]

    async def perform(self, engine, key):
        remaining = self.remaining.setdefault(key, self.targets(engine))
        for attempt in range(QUICK_ATTEMPTS):
            if "lamps" not in remaining:
                break
            if attempt:
                await asyncio.sleep(QUICK_WAIT)  # A lamp renewing its session is back within seconds.
            async with engine.lock:
                if engine.active() or self.ringing(engine, key):
                    return  # Sunrise takes priority; the next tick tries again.
                await engine.cancel_preflight()
            # The lamps are switched off outside the engine lock (the device adapter has its own): with
            # unreachable lamps this takes up to 40 s a try, and holding the lock blocked Stop, Skip and
            # the scheduler meanwhile. A sunrise that starts cancels this task instead (Engine._start).
            try:
                async with asyncio.timeout(40):
                    await engine.adapter.off()
                remaining.remove("lamps")
                engine.state["frame"] = None
            except asyncio.CancelledError:
                raise
            except Exception as error:
                LOG.warning("auto_off_lamps_failed attempt=%s reason=%s unavailable=%s", attempt + 1, type(error).__name__,
                            getattr(error, "failed_targets", []))
        for plug in [name for name in remaining if name != "lamps"]:
            try:
                await self.plug_off(engine.plugs, plug)
                remaining.remove(plug)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                engine.plugs.status[plug].update(available=False, result="Lights-off not confirmed")
                LOG.warning("auto_off_plug_failed name=%s category=%s", self.names(engine, [plug])[0], native_error_category(error))
        if remaining:
            self.retry_at[key] = self.clock().timestamp() + RETRY_SECONDS
            self.result = "Retrying lights-off: " + ", ".join(self.names(engine, remaining))
            return
        self.remaining.pop(key, None)
        self.retry_at.pop(key, None)
        self.value["journal"][key].pop("release", None)
        self.value["journal"][key]["status"] = "off"
        self.result = "Lights turned off " + self.clock().isoformat()
        LOG.info("auto_off_done occurrence=%s", key)
        try:
            self.save()
        except OSError:
            self.notice = "Lights-off history could not be saved. Check controller storage."

    async def plug_off(self, plugs, key):
        async with plugs.locks[key]:
            async with asyncio.timeout(20):
                if not plugs.settings.get(key, {}).get("enabled"):
                    return
                device, info = await plugs.connect(key)
                if info["device_on"]:
                    await device.off()
                    info = await device.get_device_info_json()
                    if not identity_matches({"mac": key}, lamp_identity(info)) or info.get("device_on") is not False:
                        raise ValueError("Plug power-off unconfirmed")
                plugs.status[key].update(available=True, last_seen=self.clock().isoformat(),
                                         result="Off confirmed by the lights-off timer")

    async def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
