"""Sunrise profile and clock-based runner. Device-independent and testable."""
import asyncio
import colorsys
import contextlib
import copy
import json
import math
import os
import time
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from devices import LightConnectionError
from curves import PRESETS, Sunrise, from_legacy, kelvin_rgb, preset, validate_curve
from diagnostics import systemd_notify
from storage import load_json, write_json, SettingsUnavailableError
from features import Features

LOG = logging.getLogger("daybreak")

UTC = timezone.utc


def system_timezone():
    """The computer's own time zone, for a first start. The alarm page offers the phone's when they differ."""
    names = [os.getenv("TZ", "")]
    with contextlib.suppress(OSError):
        names.append(os.path.realpath("/etc/localtime").partition("zoneinfo/")[2])
    with contextlib.suppress(OSError):
        names.append(Path("/etc/timezone").read_text(encoding="utf-8").strip())
    for name in names:
        with contextlib.suppress(ValueError, OSError, KeyError):
            if name and ZoneInfo(name):
                return name
    return "UTC"


DEFAULT = {
    "enabled": False, "wake_time": "06:30", "duration": 30,
    "timezone": system_timezone(), "days": [0, 1, 2, 3, 4], "alarm_date": None,
    "curve": preset("classic")["curve"], "max_brightness": 100, "warmth": 0,
}
LEGACY_ADJUSTMENTS = {"warmth": 0, "dimming": 0, "color_only": False, "white_start": 40}
# A scheduled sunrise that starts this many seconds late (alarm switched on or moved inside its window,
# Resume, controller down at the start) does not jump to where the curve is by now: it runs through the
# curve up to that point in EASE_SECONDS (off to bright white at once would be a rude awakening).
LATE_START, EASE_SECONDS = 10, 45
# A restart inside the window finds the lamps where the stopped run left them: no ease-in if it ended this recently.
EASE_SKIP_AFTER_RUN = 120


def migrate(data):
    """Settings saved before the two-curve model stored a list of stages."""
    if not isinstance(data, dict) or "stages" not in data:
        return data
    data = {**data}
    stages, adjustments = data.pop("stages"), data.pop("adjustments", None)
    if not isinstance(adjustments, dict):
        adjustments = LEGACY_ADJUSTMENTS
    if not isinstance(stages, list) or len(stages) < 2 or not all(isinstance(s, dict) for s in stages):
        raise ValueError("The alarm settings are incomplete.")
    try:
        data.update(from_legacy(stages, {**LEGACY_ADJUSTMENTS, **adjustments}))
    except (KeyError, TypeError) as error:
        raise ValueError("The alarm settings are incomplete.") from error
    return data


def validate(data):
    # Older full-settings pages and alarm files predate one-time alarms.
    if isinstance(data, dict) and "alarm_date" not in data:
        data = {**data, "alarm_date": None}
    data = migrate(data)
    if not isinstance(data, dict) or set(data) != set(DEFAULT):
        raise ValueError("The alarm settings are incomplete.")
    if type(data["enabled"]) is not bool:
        raise ValueError("Enabled must be true or false.")
    if type(data["max_brightness"]) is not int or not 10 <= data["max_brightness"] <= 100:
        raise ValueError("Maximum brightness must be 10–100%.")
    if type(data["warmth"]) is not int or not 0 <= data["warmth"] <= 100:
        raise ValueError("Warmth must be 0–100.")
    datetime.strptime(data["wake_time"], "%H:%M")
    if len(data["wake_time"]) != 5:
        raise ValueError("Choose a wake-up time in HH:MM format.")
    ZoneInfo(data["timezone"])
    alarm_date = data["alarm_date"]
    if alarm_date is not None and (not isinstance(alarm_date, str) or date.fromisoformat(alarm_date).isoformat() != alarm_date):
        raise ValueError("Choose a date in YYYY-MM-DD format.")
    if type(data["duration"]) is not int or not 5 <= data["duration"] <= 120:
        raise ValueError("Sunrise duration must be 5–120 minutes.")
    days = data["days"]
    if not isinstance(days, list) or not days or len(days) != len(set(days)):
        raise ValueError("Choose at least one repeat day, without duplicates.")
    if any(type(d) is not int or d not in range(7) for d in days):
        raise ValueError("Repeat days must be between Monday and Sunday.")
    data = {**data, "curve": validate_curve(data["curve"])}
    return copy.deepcopy(data)


def atomic_json(path, value, validator=None):
    return write_json(path, value, validator)


def validate_record(record):
    if not isinstance(record, dict) or set(record) - {"config", "finished", "scheduled_since"}:
        raise ValueError("Invalid saved alarm record")
    finished = record.get("finished", [])
    if not isinstance(finished, list) or any(not isinstance(k, str) or len(k) > 256 for k in finished):
        raise ValueError("Invalid completed alarm history")
    result = {"config": validate(record["config"]), "finished": list(dict.fromkeys(finished))[-20:]}
    if "scheduled_since" in record:
        if datetime.fromisoformat(record["scheduled_since"]).tzinfo is None:
            raise ValueError("Invalid schedule change time")
        result["scheduled_since"] = record["scheduled_since"]
    return result


PROFILE_KEYS = ("duration", "curve", "max_brightness", "warmth")


def compile_sunrise(config):
    return Sunrise(config["curve"], config["max_brightness"], config["warmth"])


def sample(config, progress):
    """One frame of a sunrise. The engine compiles the curve once per run instead."""
    return compile_sunrise(config).sample(progress)


def command_key(frame):
    """Compare the integer values the bulbs receive, avoiding duplicate requests."""
    if frame["kind"] == "white":
        return ("white", frame["brightness"], frame["kelvin"])
    h, s, _ = colorsys.rgb_to_hsv(*(n / 255 for n in frame["rgb"]))
    return ("color", frame["brightness"], round(h * 360) % 360, round(s * 100))


def windows(config, now):
    """The repeat day belongs to the wake time, even if sunrise starts the day before."""
    zone = ZoneInfo(config["timezone"])
    today = now.astimezone(zone).date()
    hour, minute = map(int, config["wake_time"].split(":"))
    dates = [date.fromisoformat(config["alarm_date"])] if config.get("alarm_date") else [today + timedelta(days=offset) for offset in range(-1, 9)]
    for wake_date in dates:
        if not config.get("alarm_date") and wake_date.weekday() not in config["days"]:
            continue
        wake = datetime(wake_date.year, wake_date.month, wake_date.day, hour, minute, tzinfo=zone, fold=0)
        utc = wake.astimezone(UTC)
        # Spring-forward: a wake time in the gap (02:xx in the US) does not exist. Ring when the clock
        # jumps (03:00), never later than set; the key is that real time, so sound, plugs and lights-off
        # agree. The gap starts on a whole hour in the US and EU. Fall-back times run once, at first occurrence.
        if utc.astimezone(zone).replace(tzinfo=None) != wake.replace(tzinfo=None):
            utc -= timedelta(minutes=minute)
            wake = utc.astimezone(zone)
        yield utc - timedelta(minutes=config["duration"]), utc, wake.isoformat()


class Engine:
    def __init__(self, path, adapter, interval=.5, clock=None, sleep=None, monotonic=None):
        self.path = Path(path)
        self.adapter = adapter
        self.interval = interval
        self.clock = clock or (lambda: datetime.now(UTC))
        # Preserve existing virtual-clock tests; production uses monotonic time.
        self.monotonic = monotonic or ((lambda: self.clock().timestamp()) if clock else time.monotonic)
        self.sleep = sleep or asyncio.sleep
        self.lock = asyncio.Lock()
        self.task = None
        self.preflight_task = None
        self.preflight_key = None
        self.next_connection_retry = 0
        self.next_connection_check = self.monotonic() + 60
        self.maintenance_error = None
        self.settings_notice = None
        self.storage_notice = None
        self.persistence_pending = False
        self.next_save_retry = 0
        self.scheduler_heartbeat = None
        self.final_retry_seconds, self.final_retry_interval = 60, 5
        self.missed_checked = False
        self.scheduled_since = None
        self.state = {"status": "idle", "progress": 0, "frame": None, "error": None, "kind": None}
        try:
            record, recovered = load_json(self.path, validate_record)
            self.config, self.finished = record["config"], record["finished"]
            if "scheduled_since" in record:
                self.scheduled_since = datetime.fromisoformat(record["scheduled_since"])
            if recovered:
                self.settings_notice = "Alarm settings recovered from the last valid backup."
        except (OSError, ValueError, TypeError, KeyError):
            self.config = copy.deepcopy(DEFAULT)
            self.finished = []
            if self.path.exists() or self.path.with_name(self.path.name + ".bak").exists():
                self.settings_notice = "Saved alarm settings are unreadable. Alarm disabled; review settings and save."
                LOG.error("alarm_settings_unreadable alarm_disabled")
        if getattr(adapter, "selection_notice", None):
            self.settings_notice = adapter.selection_notice
            if getattr(adapter, "selection_invalid", False):
                self.config["enabled"] = False
        self.features = Features(self.path.parent / "extras.json", self.validate_profile)
        self.plugs = None
        self.auto_off = None
        self.sound = None

    @staticmethod
    def validate_profile(value):
        if isinstance(value, dict) and set(value) == {"duration", "stages", "adjustments"}:
            value = {key: v for key, v in migrate({**value}).items()}
        if not isinstance(value, dict) or set(value) != set(PROFILE_KEYS):
            raise ValueError("Invalid named profile")
        checked = validate({**DEFAULT, **value})
        return {key: checked[key] for key in PROFILE_KEYS}

    def record(self, config, since):
        record = {"config": config, "finished": self.finished[-20:]}
        if since:
            record["scheduled_since"] = since.isoformat()
        return record

    def save(self):
        self.storage_notice = atomic_json(self.path, self.record(self.config, self.scheduled_since), validate_record)
        self.persistence_pending = False

    def update_config(self, config):
        if config["enabled"] and getattr(self.adapter, "selection_invalid", False):
            raise SettingsUnavailableError("Verify and save selected lamps on the full page before enabling the alarm.")
        fields = ("enabled", "wake_time", "timezone", "days", "alarm_date")
        changed = any(config.get(k) != self.config.get(k) for k in fields)
        since = self.clock() if changed else self.scheduled_since
        warning = atomic_json(self.path, self.record(config, since), validate_record)
        self.scheduled_since = since
        self.config = config
        self.storage_notice = warning
        self.persistence_pending = False
        self.settings_notice = None
        LOG.info("alarm_saved enabled=%s wake=%s days=%s duration=%s", config["enabled"], config["wake_time"], config["days"], config["duration"])

    async def cancel_preflight(self):
        if self.preflight_task and not self.preflight_task.done():
            self.preflight_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.preflight_task
        self.preflight_task = None

    def start_preflight(self):
        if not self.preflight_task or self.preflight_task.done():
            self.preflight_task = asyncio.create_task(self.preflight())
        return self.preflight_task

    async def preflight(self):
        LOG.info("preflight_start")
        try:
            async with asyncio.timeout(35):
                check = getattr(self.adapter, "preflight", None) or getattr(self.adapter, "check", self.adapter.connect)
                await check()
            failed = getattr(self.adapter, "failed_targets", [])
            total = len(self.adapter.targets)
            LOG.info("preflight_%s verified=%s total=%s unavailable=%s",
                     "partial" if failed else "complete", total - len(failed), total, failed)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOG.warning("preflight_failed reason=%s", type(error).__name__)

    async def maintain_connections(self, check_healthy):
        try:
            async with asyncio.timeout(35):
                await self.adapter.maintain_connections(check_healthy=check_healthy)
            self.maintenance_error = None
        except asyncio.CancelledError:
            raise
        except Exception as error:
            category = type(error).__name__
            if category != self.maintenance_error:
                LOG.warning("connection_maintenance_failed reason=%s", category)
            self.maintenance_error = category

    async def maybe_maintain_connections(self):
        # Never put network I/O on the scheduler path. Use the same owned task
        # as preflight so Start/Stop, selection, and shutdown can cancel it.
        if not hasattr(self.adapter, "maintain_connections") or self.lock.locked():
            return
        async with self.lock:
            now = self.monotonic()
            if (self.active() or (now < self.next_connection_retry and now < self.next_connection_check)
                    or (self.preflight_task and not self.preflight_task.done())):
                return
            check_healthy = now >= self.next_connection_check
            self.next_connection_retry = now + 5
            if check_healthy:
                self.next_connection_check = now + 60
            self.preflight_task = asyncio.create_task(self.maintain_connections(check_healthy))

    def remember(self, key):
        changed = False
        if key and key not in self.finished:
            self.finished.append(key)
            changed = True
        # Complete/stop only the one-time alarm that actually ran. A new
        # alarm set on the phone during a run must stay enabled.
        if key and self.config.get("alarm_date") and self.config["enabled"]:
            current = next(windows(self.config, self.clock()), None)
            if current and current[2] == key:
                self.config["enabled"] = False
                changed = True
        if changed:
            self.save_history()

    def save_history(self):
        # Safety actions and in-memory occurrence suppression must survive a
        # full/unwritable disk. Retry persistence independently of the run.
        try:
            self.save()
        except OSError:
            self.persistence_pending = True
            self.next_save_retry = self.monotonic() + 30
            self.storage_notice = "Stopped/completed alarm is remembered in memory, but could not be saved. Check storage before restarting the controller."
            LOG.error("alarm_history_save_failed retry_in=30")

    def active(self):
        return self.task is not None and not self.task.done()

    def next_alarm(self):
        now = self.clock()
        if not self.config["enabled"]:
            return None
        return next(({"start": start.isoformat(), "wake": wake.isoformat()} for start, wake, key in windows(self.config, now)
                     if wake > now and key not in self.finished and key != self.features.value["skip"]), None)

    def skipped_alarm(self):
        key = self.features.value["skip"]
        return key if key and datetime.fromisoformat(key) > self.clock() else None

    async def skip_next(self, undo=False):
        async with self.lock:
            if self.active():
                raise SettingsUnavailableError("Stop the running sunrise before skipping another alarm.")
            if undo:
                key = self.features.value["skip"]
                self.features.update(skip=None)
                if key and datetime.fromisoformat(key) > self.clock():
                    if self.sound:
                        self.sound.undo_skip(key)
                    if self.auto_off:
                        self.auto_off.undo_skip(key)
                return
            if not self.config["enabled"]:
                raise ValueError("Enable the alarm first.")
            now = self.clock()
            occurrence = next((item for item in windows(self.config, now)
                               if item[1] > now and item[2] not in self.finished), None)
            if not occurrence:
                raise ValueError("No upcoming alarm to skip.")
            key = occurrence[2]
            self.features.update(skip=key)
            if self.auto_off:
                self.auto_off.cancel([key])
            if self.plugs:
                await self.plugs.cancel(occurrence=key)
            if self.sound:
                await self.sound.stop(keys={key}, temporary=True)

    async def _cancel(self, mark=True):
        key = None
        if self.active():
            if mark and self.state.get("kind") == "scheduled":
                key = self.state.get("key")
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        self.task = None
        if hasattr(self.adapter, "cancel_delivery"):
            await self.adapter.cancel_delivery()
        if key:
            if self.plugs and mark:
                await self.plugs.cancel(occurrence=key)
            self.remember(key)

    async def stop(self, off=False, mark=True):
        async with self.lock:
            if self.plugs and mark:
                await self.plugs.cancel_current(self.config, list(windows(self.config, self.clock())),
                                                self.finished, self.features.value["skip"])
            await self.cancel_preflight()
            await self._cancel(mark)
            self.state.update(status="stopped", recovery=None, recovery_attempt=0, error=None)
            if off:
                await self.adapter.off()
                self.state["frame"] = None
            LOG.info("run_stopped off=%s", off)

    # ---- Stop / Resume sunrise (alarm page, only inside a sunrise window) ----
    # "Stop" ends the lights only: the wake-up sound, plugs and lights-off stay armed. The stopped morning is
    # kept in data/halted.json (its own file, so the alarm and extras files keep their old format) so the
    # scheduler does not start it again, even after a restart. "Resume" starts it again at the point it
    # would be at now, so it still ends at the wake-up time.
    def _halted_path(self):
        return self.path.parent / "halted.json"

    @staticmethod
    def _validate_halted(value):
        if not isinstance(value, dict) or set(value) != {"key"}:
            raise ValueError("Invalid stopped-sunrise record")
        key = value["key"]
        if key is not None and (not isinstance(key, str) or len(key) > 100 or datetime.fromisoformat(key).tzinfo is None):
            raise ValueError("Invalid stopped-sunrise occurrence")
        return {"key": key}

    @property
    def halted(self):
        if not hasattr(self, "_halted"):
            try:
                self._halted = load_json(self._halted_path(), self._validate_halted)[0]["key"]
            except (OSError, ValueError, TypeError, KeyError):
                self._halted = None
        return self._halted

    def _set_halted(self, key):
        self._halted = key
        try:
            write_json(self._halted_path(), {"key": key}, self._validate_halted)
        except OSError:
            LOG.error("halted_save_failed")  # kept in memory; only a restart inside the window would forget it

    def sunrise_window(self):
        """(start, wake, key) when now is inside an enabled, not skipped sunrise window, else None."""
        if not self.config["enabled"]:
            return None
        now = self.clock()
        return next(((start, wake, key) for start, wake, key in windows(self.config, now)
                     if start <= now < wake and key != self.features.value["skip"]), None)

    def sunrise_control(self):
        """What the alarm page offers right now: {"action": "stop"|"resume", "wake"} or None (hidden)."""
        window = self.sunrise_window()
        if not window:
            return None
        start, wake, key = window
        if self.active():
            if self.state.get("key") != key:
                return None  # a test run: not this alarm's sunrise
            action = "stop"
        elif key == self.halted or key in self.finished:
            action = "resume"  # stopped here, from the advanced page, by an error, or by switching the alarm off/on
        else:
            return None  # about to start by itself
        return {"action": action, "start": start.isoformat(), "wake": wake.isoformat()}

    async def stop_sunrise(self):
        window = self.sunrise_window()
        if not window or not self.active() or self.state.get("key") != window[2]:
            raise ValueError("No sunrise is running.")
        self._set_halted(window[2])  # before stopping, so the scheduler cannot start it again
        await self.stop(off=True, mark=False)
        LOG.info("sunrise_halted occurrence=%s", window[2])

    async def resume_sunrise(self):
        async with self.lock:
            window = self.sunrise_window()
            if not window:
                raise ValueError("The sunrise window has ended.")
            start, _, key = window
            if self.active():
                if self.state.get("key") == key:
                    return
                raise SettingsUnavailableError("Stop the test sunrise first.")
            if key == self.halted:
                self._set_halted(None)
            if key in self.finished:
                self.finished.remove(key)
                self.save_history()
            await self._start(start=start, key=key, ease=True)
            LOG.info("sunrise_resumed occurrence=%s", key)

    async def start(self, seconds=None, start=None, key=None):
        async with self.lock:
            await self._start(seconds, start, key)

    def lamps_follow_curve(self):
        """A scheduled run ended moments ago (controller restart): the lamps are still at its last frame."""
        last = self.features.value["history"][-1:]
        return bool(last) and last[0]["kind"] == "scheduled" and last[0]["status"] == "cancelled" and (
            0 <= (self.clock() - datetime.fromisoformat(last[0]["ended"])).total_seconds() < EASE_SKIP_AFTER_RUN)

    async def _start(self, seconds=None, start=None, key=None, ease=None):
        if self.auto_off:
            await self.auto_off.close()  # a lights-off in progress yields to the sunrise; it retries later
        if self.plugs and key is None:
            await self.plugs.cancel_current(self.config, list(windows(self.config, self.clock())),
                                            self.finished, self.features.value["skip"])
        await self.cancel_preflight()
        await self._cancel()
        profile = compile_sunrise(self.config)
        duration = seconds or self.config["duration"] * 60
        beginning = start or self.clock()
        origin = self.monotonic()
        offset = max(0, (self.clock() - beginning).total_seconds()) if key else 0
        if ease is None:
            ease = not self.lamps_follow_curve()
        ease = EASE_SECONDS if ease and offset >= LATE_START else 0
        self.state = {"status": "connecting", "progress": 0, "frame": None, "error": None,
                      "kind": "scheduled" if key else "test", "key": key,
                      "recovery": None, "recovery_attempt": 0, "failed_targets": []}
        self.task = asyncio.create_task(self._run(profile, duration, beginning, key, origin, offset, ease))

    async def _run(self, profile, duration, start, key, origin=None, offset=0, ease=0):
        origin = self.monotonic() if origin is None else origin
        if hasattr(self.adapter, "prepare_run"):
            self.adapter.prepare_run(profile, self.features.value["calibration"])
        timer_started = bool(key)
        writes, skipped, phase = 0, 0, None
        started = self.clock().isoformat()
        recovery_start, longest_recovery = None, 0
        result_status, confirmed = "cancelled", 0
        LOG.info("run_start kind=%s duration=%s catchup_seconds=%.1f ease=%s", "scheduled" if key else "test", duration, offset, ease)
        ease_origin = None  # set at the first frame, so time spent connecting does not use up the ease-in
        try:
            last_command = None
            retries = 0
            recovering = False
            while True:
                cycle_start = self.monotonic()
                try:
                    if recovering and offset + self.monotonic() - origin >= duration:
                        raise RuntimeError("Recovery window ended")
                    remaining_before_connect = duration - (offset + self.monotonic() - origin)
                    budget = min(45, max(.01, remaining_before_connect)) if key or recovering else 45
                    async with asyncio.timeout(budget):
                        await self.adapter.connect()
                    if asyncio.current_task().cancelling():
                        raise asyncio.CancelledError
                    if not timer_started:
                        origin, offset, timer_started = self.monotonic(), 0, True
                        cycle_start = origin
                    progress = max(0, min(1, (offset + self.monotonic() - origin) / duration))
                    if recovering and progress >= 1:
                        raise RuntimeError("Recovery window ended")
                    if key and progress >= 1 and self.monotonic() - cycle_start > .1:
                        raise RuntimeError("Connection completed after the sunrise window")
                    # Late start: climb the curve from its beginning to the present point, done by wake-up at the latest.
                    shown = progress
                    if ease and progress < 1:
                        if ease_origin is None:
                            ease_origin = self.monotonic()
                            ease = min(ease, duration - (offset + ease_origin - origin))
                        eased = (self.monotonic() - ease_origin) / ease if ease > 0 else 1
                        if eased < 1:
                            shown = progress * max(0, eased)
                        else:
                            ease = 0
                    frame = profile.sample(shown)
                    command = (getattr(self.adapter, "generation", 0), command_key(frame))
                    if command != last_command or getattr(self.adapter, "run_profiles", None):
                        async with asyncio.timeout(25):
                            if hasattr(self.adapter, "submit"):
                                await self.adapter.submit(frame, progress=shown)
                            else:
                                await self.adapter.apply(frame)
                        last_command = command
                        writes += 1
                    else:
                        skipped += 1
                except (LightConnectionError, ConnectionError, TimeoutError, OSError) as error:
                    if isinstance(error, LightConnectionError) and not error.retryable:
                        raise
                    retries += 1
                    if recovery_start is None:
                        recovery_start = self.monotonic()
                    recovering = True
                    failed = getattr(error, "failed_targets", [])
                    self.state.update(status="recovering", error=None, recovery_attempt=retries, failed_targets=failed,
                                      recovery="Reconnecting " + (", ".join(failed) or "your lights") + " within this sunrise window.")
                    LOG.warning("run_recovery attempt=%s targets=%s reason=%s", retries, failed, type(error).__name__)
                    with contextlib.suppress(Exception):
                        async with asyncio.timeout(5):
                            await self.adapter.close()
                    remaining = duration - (offset + self.monotonic() - origin)
                    if remaining <= 0:
                        raise RuntimeError("Recovery window ended") from None
                    await self.sleep(min((2, 5, 10, 30, 60)[min(retries - 1, 4)], remaining))
                    last_command = None
                    continue
                retries = 0
                if recovery_start is not None:
                    longest_recovery = max(longest_recovery, self.monotonic() - recovery_start)
                    recovery_start = None
                recovering = False
                failed = getattr(self.adapter, "failed_targets", [])
                self.state.update(status="running", progress=progress, frame=frame,
                                  recovery=None, recovery_attempt=0, failed_targets=failed,
                                  warning="Unavailable lamps: " + ", ".join(failed) if failed else None)
                if phase != frame["kind"]:
                    phase = frame["kind"]
                    LOG.info("run_phase mode=%s progress=%.3f brightness=%s kelvin=%s", phase, progress, frame["brightness"], frame["kelvin"])
                if progress >= 1:
                    if hasattr(self.adapter, "finish_delivery"):
                        failed = await self.adapter.finish_delivery(frame, progress=1)
                    self.remember(key)
                    if failed and hasattr(self.adapter, "finish_delivery"):
                        result_status = "partial"
                        failed = await self.settle_final(frame, failed)
                    confirmed = len(self.adapter.targets) - len(failed)
                    status = ("partial" if confirmed else "error") if failed else "complete"
                    result_status = status
                    self.state.update(status=status, failed_targets=failed,
                                      warning="Final setting not confirmed: " + ", ".join(failed) if failed else None)
                    LOG.info("run_%s writes=%s skipped=%s unavailable=%s", status, writes, skipped, failed)
                    return
                cadence = min(self.interval, duration / 120)
                elapsed = self.monotonic() - cycle_start
                remaining = duration - (offset + self.monotonic() - origin)
                await self.sleep(max(0, min(cadence - elapsed, remaining)))
        except asyncio.CancelledError:
            LOG.info("run_cancelled")
            raise
        except Exception as error:
            # Do not expose protocol exceptions, which can include credential-bearing URLs.
            failed = getattr(error, "failed_targets", self.state.get("failed_targets", []))
            self.state.update(status="error", recovery=None, failed_targets=failed,
                              error="Light control failed" + (": " + ", ".join(failed) if failed else "") + ". Check power, Wi-Fi, and the connection.")
            LOG.error("run_failed targets=%s reason=%s", failed, type(error).__name__)
            result_status = "error"
            self.remember(key)
        finally:
            if hasattr(self.adapter, "cancel_delivery"):
                await self.adapter.cancel_delivery()
            if recovery_start is not None:
                longest_recovery = max(longest_recovery, self.monotonic() - recovery_start)
            self.features.record({"started": started, "ended": self.clock().isoformat(),
                                  "kind": "scheduled" if key else "test", "status": result_status,
                                  "confirmed": confirmed, "total": len(self.adapter.targets),
                                  "failed": list(self.state.get("failed_targets", [])),
                                  "late_seconds": round(offset, 1), "recovery_seconds": round(longest_recovery, 1)}, self.monotonic())

    async def settle_final(self, frame, failed):
        """A lamp that was reconnecting at the last moment still gets the final setting."""
        deadline = self.monotonic() + self.final_retry_seconds
        for _ in range(max(1, round(self.final_retry_seconds / self.final_retry_interval))):
            if not failed or self.monotonic() >= deadline:
                break
            await self.sleep(self.final_retry_interval)
            try:
                async with asyncio.timeout(25):
                    await self.adapter.connect()
                    await self.adapter.submit(frame, progress=1)
                failed = await self.adapter.finish_delivery(frame, progress=1)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                failed = getattr(error, "failed_targets", None) or failed
        if not failed:
            LOG.info("run_final_recovered")
        return failed

    def note_missed(self, now):
        """After a restart, record a repeating alarm that passed while the controller was down."""
        if not self.config["enabled"] or self.config.get("alarm_date"):
            return
        try:
            saved = datetime.fromtimestamp(self.path.stat().st_mtime, UTC)
        except OSError:
            return
        for start, wake, key in windows(self.config, now):
            # Settings saved after the sunrise began mean the alarm was changed, not missed.
            if (now - timedelta(hours=12) < wake <= now and key not in self.finished
                    and key != self.features.value["skip"] and saved < start):
                LOG.error("alarm_missed occurrence=%s", key)
                self.state.update(status="error", error="The last alarm was missed because the controller was not running.")
                self.features.record({"started": start.isoformat(), "ended": now.isoformat(), "kind": "scheduled",
                                      "status": "error", "confirmed": 0, "total": len(self.adapter.targets), "failed": [],
                                      "late_seconds": 0, "recovery_seconds": 0}, self.monotonic())
                self.remember(key)

    async def tick(self):
        if not self.missed_checked:
            self.missed_checked = True
            self.note_missed(self.clock())
        if self.plugs:
            occurrences = [item for item in windows(self.config, self.clock())
                           if self.scheduled_since is None or item[1] > self.scheduled_since]
            self.plugs.tick(self.config, occurrences, self.finished,
                            self.features.value["skip"], manual=self.active() and self.state.get("kind") == "test")
        if self.auto_off:
            self.auto_off.tick(self)
        if self.sound:
            now = self.clock()
            begun = [key for start, wake, key in windows(self.config, now)
                     if self.config["enabled"] and start <= now and key != self.features.value["skip"]
                     and (self.scheduled_since is None or wake > self.scheduled_since)]
            self.sound.tick(self, scheduled=begun)
        self.features.retry(self.monotonic())
        if self.persistence_pending and self.monotonic() >= self.next_save_retry:
            self.save_history()
        if not self.config["enabled"] or self.active():
            return
        now = self.clock()
        if self.config.get("alarm_date"):
            occurrence = next(windows(self.config, now), None)
            if occurrence and occurrence[1] <= now:
                self.remember(occurrence[2])
                if occurrence[2] == self.features.value["skip"]:
                    return
                self.state.update(status="error", error="The one-time alarm was missed while the controller was unavailable.")
                return
        for start, wake, key in windows(self.config, now):
            if key == self.features.value["skip"]:
                continue
            if start <= now < wake and key not in self.finished and key != self.halted:
                await self.start(start=start, key=key)
                break
            if 0 < (start - now).total_seconds() <= 60 and key not in self.finished and key != self.preflight_key:
                self.preflight_key = key
                await self.cancel_preflight()
                self.start_preflight()
                break

    async def schedule(self):
        while True:
            try:
                await self.tick()
                await self.maybe_maintain_connections()
                self.scheduler_heartbeat = self.monotonic()
                systemd_notify("WATCHDOG=1")
                if self.state.pop("scheduler_error", None):
                    self.state["warning"] = None
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if self.state.get("scheduler_error") != type(error).__name__:
                    LOG.error("scheduler_failed reason=%s", type(error).__name__)
                self.state.update(scheduler_error=type(error).__name__, warning="Scheduler could not update. Check the troubleshooting log and controller storage.")
            await asyncio.sleep(1)
