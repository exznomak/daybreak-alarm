"""Small, rotating application logs without credentials or protocol payloads."""
import hashlib
import logging
import os
import re
import socket
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote, quote_plus

LOG = logging.getLogger("daybreak")
LOG.addHandler(logging.NullHandler())


class SafeFormatter(logging.Formatter):
    converter = time.gmtime
    def __init__(self, secrets=()):
        super().__init__("%(asctime)s UTC %(levelname)s %(message)s")
        self.secrets = sorted({variant for secret in secrets if secret for variant in
                               (secret, quote(secret, safe=""), quote_plus(secret))}, key=len, reverse=True)

    def format(self, record):
        result = super().format(record)
        for secret in self.secrets:
            result = result.replace(secret, "[hidden]")
        return re.sub(r"[\x00-\x1f\x7f]", "?", result)


class PrivateRotatingHandler(RotatingFileHandler):
    def _open(self):
        stream = super()._open()
        Path(self.baseFilename).chmod(0o600)
        return stream


def setup_logging(data, secrets=()):
    folder = Path(data) / "logs"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.chmod(0o700)
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    for handler in list(LOG.handlers):
        handler.close()
        LOG.removeHandler(handler)
    formatter = SafeFormatter(secrets)
    disk = PrivateRotatingHandler(folder / "daybreak.log", maxBytes=1048576, backupCount=3, encoding="utf-8")
    (folder / "daybreak.log").chmod(0o600)
    disk.setFormatter(formatter)
    LOG.addHandler(disk)
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    LOG.addHandler(console)
    return LOG


def read_log(data):
    folder = Path(data) / "logs"
    lines = []
    for name in ("daybreak.log.3", "daybreak.log.2", "daybreak.log.1", "daybreak.log"):
        path = folder / name
        if path.exists():
            lines.extend(path.read_text(encoding="utf-8", errors="replace").splitlines())
            lines = lines[-1500:]
    return "\n".join(lines) + "\n" if lines else "No troubleshooting events recorded yet.\n"


SOURCE_FILES = ("*.py", "static/*.html", "static/*.js", "static/*.css")


def source_id(root):
    """Short fingerprint of the running code, for /api/health: the same files give the same id on any
    computer, so `python -c "import diagnostics; print(diagnostics.source_id('.'))"` in a checkout tells
    whether the alarm computer runs that version."""
    digest = hashlib.sha1()
    root = Path(root)
    for path in sorted((path for pattern in SOURCE_FILES for path in root.glob(pattern)), key=lambda path: path.as_posix()):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()[:10]


def systemd_notify(message):
    """Tell systemd the scheduler is alive. A no-op outside a systemd service."""
    path = os.getenv("NOTIFY_SOCKET")
    if not path:
        return
    if path.startswith("@"):
        path = "\0" + path[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.sendto(message.encode(), path)
    except OSError:
        pass
