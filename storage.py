"""Validated JSON persistence, with a last-good backup and bounded quarantine."""
import json
import logging
import os
import tempfile
import time
from pathlib import Path

LOG = logging.getLogger("daybreak")


class SettingsUnavailableError(RuntimeError):
    pass


def _quarantine(path):
    quarantine = path.with_name(path.name + ".corrupt-" + str(time.time_ns()))
    os.replace(path, quarantine)
    quarantine.chmod(0o600)
    for old in sorted(path.parent.glob(path.name + ".corrupt-*"))[:-2]:
        old.unlink()


def _replace(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            os.chmod(temporary, 0o600)
            json.dump(value, file, indent=2, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        try:
            directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            # The rename already committed. Reporting a failed save here leaves
            # callers using old settings while the next restart uses new ones.
            LOG.warning("settings_directory_sync_failed file=%s", path.name)
            return "Settings saved, but durability could not be confirmed. Check controller storage."
        return None
    finally:
        temporary.unlink(missing_ok=True)


def _read(path, validate):
    path = Path(path)
    if path.stat().st_size > 262144:
        raise ValueError("Settings file exceeds limit")
    return validate(json.loads(path.read_text(encoding="utf-8")))


def write_json(path, value, validate=None):
    path = Path(path)
    value = validate(value) if validate else value
    if validate and path.exists():
        try:
            previous = _read(path, validate)
        except (OSError, ValueError, TypeError, KeyError):
            _quarantine(path)  # Preserve damaged settings for troubleshooting.
        else:
            _replace(path.with_name(path.name + ".bak"), previous)
    warning = _replace(path, value)
    if validate:
        try:
            backup_warning = _replace(path.with_name(path.name + ".bak"), value)
            warning = warning or backup_warning
        except OSError:
            LOG.warning("settings_backup_failed file=%s", path.name)
            warning = warning or "Settings saved, but the backup could not be updated. Check controller storage."
    return warning


def load_json(path, validate):
    """Return (validated settings, recovered). Missing both files raises FileNotFoundError."""
    path = Path(path)
    backup = path.with_name(path.name + ".bak")
    if not path.exists() and not backup.exists():
        raise FileNotFoundError(path)
    try:
        current = _read(path, validate)
        try:
            # Seed upgrades immediately, without rewriting the original file.
            _replace(backup, current)
        except OSError:
            LOG.warning("settings_backup_seed_failed file=%s", path.name)
        return current, False
    except (OSError, ValueError, TypeError, KeyError):
        recovered = _read(backup, validate)
        if path.exists():
            _quarantine(path)
        _replace(path, recovered)
        LOG.warning("settings_recovered file=%s", path.name)
        return recovered, True
