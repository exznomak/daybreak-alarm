"""Small, bounded optional settings; the original alarm file stays compatible."""
import copy
import logging
from datetime import datetime

from storage import load_json, write_json

LOG = logging.getLogger("daybreak")
DEFAULTS = {"skip": None, "history": [], "profiles": {}, "calibration": {}}


class Features:
    def __init__(self, path, validate_profile):
        self.path, self.validate_profile = path, validate_profile
        self.notice = None
        self.pending = False
        self.next_retry = 0
        try:
            self.value, recovered = load_json(path, self.validate)
            if recovered:
                self.notice = "Extra settings recovered from their backup. Review skip-next and lamp matching."
        except (OSError, ValueError, TypeError, KeyError):
            self.value = copy.deepcopy(DEFAULTS)
            if path.exists() or path.with_name(path.name + ".bak").exists():
                self.notice = "Extra settings could not be read. Skip-next, profiles and lamp matching need review."

    def validate(self, value):
        if not isinstance(value, dict) or set(value) != set(DEFAULTS):
            raise ValueError("Invalid extra settings")
        skip = value["skip"]
        if skip is not None:
            if not isinstance(skip, str) or len(skip) > 100 or datetime.fromisoformat(skip).tzinfo is None:
                raise ValueError("Invalid skipped occurrence")
        history = value["history"]
        if not isinstance(history, list) or len(history) > 20:
            raise ValueError("Invalid run history")
        for row in history:
            if not isinstance(row, dict) or set(row) != {"started", "ended", "kind", "status", "confirmed", "total", "failed", "late_seconds", "recovery_seconds"}:
                raise ValueError("Invalid run history entry")
            if row["kind"] not in ("scheduled", "test") or row["status"] not in ("complete", "partial", "error", "cancelled"):
                raise ValueError("Invalid run result")
            for key in ("started", "ended"):
                if not isinstance(row[key], str) or datetime.fromisoformat(row[key]).tzinfo is None:
                    raise ValueError("Invalid history time")
            for key in ("confirmed", "total", "late_seconds", "recovery_seconds"):
                if type(row[key]) not in (int, float) or not 0 <= row[key] <= 100000:
                    raise ValueError("Invalid history count")
            if not isinstance(row["failed"], list) or len(row["failed"]) > 24 or any(not isinstance(n, str) or len(n) > 256 for n in row["failed"]):
                raise ValueError("Invalid history lamps")
        profiles = value["profiles"]
        if not isinstance(profiles, dict) or len(profiles) > 12:
            raise ValueError("Save at most 12 profiles")
        clean_profiles = {}
        for name, profile in profiles.items():
            if not isinstance(name, str) or not name.strip() or name != name.strip() or len(name) > 48:
                raise ValueError("Use a profile name of 1–48 characters")
            clean_profiles[name] = self.validate_profile(profile)
        calibration = value["calibration"]
        if not isinstance(calibration, dict) or len(calibration) > 48:
            raise ValueError("Invalid lamp matching settings")
        cleaned = {}
        for key, settings in calibration.items():
            # The white-handoff scale belonged to the old stage curve; only the brightness trim remains.
            if not isinstance(key, str) or len(key) > 160 or not isinstance(settings, dict) or set(settings) - {"white_start"} != {"brightness"}:
                raise ValueError("Invalid lamp matching entry")
            if type(settings["brightness"]) is not int or not 10 <= settings["brightness"] <= 100:
                raise ValueError("Lamp brightness trim must be 10–100%")
            cleaned[key] = {"brightness": settings["brightness"]}
        return copy.deepcopy({**value, "profiles": clean_profiles, "calibration": cleaned})

    def update(self, **patch):
        value = self.validate({**self.value, **patch})
        notice = write_json(self.path, value, self.validate)
        self.value, self.notice, self.pending = value, notice, False

    def record(self, row, now):
        self.value["history"] = (self.value["history"] + [row])[-20:]
        self.pending = True
        self.retry(now)

    def retry(self, now):
        if not self.pending or now < self.next_retry:
            return
        try:
            self.update()
        except OSError:
            self.notice = "Recent activity could not be saved. Check controller storage."
            self.next_retry = now + 30
            LOG.warning("activity_save_failed retry_in=30")
