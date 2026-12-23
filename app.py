"""Run on your home network; access the interface from a phone or computer."""
import ast
import hashlib
import re
import asyncio
import ipaddress
import socket
import contextlib
import copy
import json
import os
import logging
from pathlib import Path
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from aiohttp import web
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from devices import adapter_from_environment
from lamps import LampError, LampManager, configured_adapter
from sunrise import PRESETS, Engine, validate, windows
from diagnostics import setup_logging, read_log, source_id
from storage import SettingsUnavailableError
from plugs import AlarmPlugs
from auto_off import AutoOff
from speaker import PairingError
from sound import TEST_MAX_SECONDS, TEST_SECONDS, WakeSound

LOG = logging.getLogger("daybreak")

ROOT = Path(__file__).resolve().parent
BUILD = source_id(ROOT)  # fingerprint of the code files, see diagnostics.source_id


def load_env(path):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not key.replace("_", "").isalnum():
            raise ValueError("Invalid settings line. Use NAME=value, without shell commands.")
        value = value.strip()
        if value.startswith(("'", '"')):
            value = ast.literal_eval(value)
            if not isinstance(value, str):
                raise ValueError("Environment values must be text.")
        os.environ.setdefault(key.strip(), value)


def allowed_host(host):
    """Accept local names and private addresses only, which defeats DNS rebinding."""
    name = (urlsplit("//" + (host or "")).hostname or "").lower().rstrip(".")
    extra = {item.strip().lower() for item in os.getenv("SUNRISE_ALLOWED_HOSTS", "").split(",") if item.strip()}
    if name in extra | {"localhost", socket.gethostname().lower()}:
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return bool(name) and ("." not in name or name.endswith((".local", ".lan", ".home.arpa", ".internal")))
    return address.is_private or address.is_loopback


def error_text(error):
    """Show Daybreak's own validation message; hide library messages that echo input."""
    text = str(error)
    if type(error) is ValueError and text[:1].isupper() and len(text) <= 140 and not any(mark in text for mark in "'\"{}<>"):
        return text
    return "Invalid settings. Check times, days, stage positions, colors, and brightness."


ASSETS = {"style.css": "text/css", "ui.js": "text/javascript", "alarm.css": "text/css", "alarm.js": "text/javascript"}
ASSET_LINK = re.compile(r'(/(?:style\.css|ui\.js|alarm\.css|alarm\.js))\?v=[\w.-]+')


def create_app(engine):
    lamps = LampManager(engine)
    engine.plugs = AlarmPlugs(engine.path.parent, getattr(engine.adapter, "username", ""),
                              getattr(engine.adapter, "password", ""), clock=engine.clock,
                              supported=engine.adapter.name == "tapo-native")
    engine.auto_off = AutoOff(engine.path.parent, clock=engine.clock)
    engine.sound = WakeSound(engine.path.parent, clock=engine.clock)
    settings_lock = asyncio.Lock()

    @web.middleware
    async def protection(request, handler):
        if not allowed_host(request.host):
            return web.json_response({"error": "Open Daybreak using its local address."}, status=403)
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc != request.host:
                return web.json_response({"error": "Open this page directly on the controller."}, status=403)
            if request.content_type != "application/json":
                return web.json_response({"error": "Use a JSON request."}, status=415)
        try:
            response = await handler(request)
        except PairingError as error:
            response = web.json_response({"error": str(error)}, status=409)
        except SettingsUnavailableError as error:
            response = web.json_response({"error": str(error)}, status=409)
        except (ValueError, TypeError, KeyError, ZoneInfoNotFoundError, json.JSONDecodeError) as error:
            response = web.json_response({"error": error_text(error)}, status=400)
        except ConnectionError:
            response = web.json_response({"error": "Light connection failed. Check that the lamps have power and are on your Wi-Fi."}, status=502)
        except LampError as error:
            response = web.json_response({"error": str(error)}, status=409)
        except OSError:
            LOG.error("storage_operation_failed path=%s", request.path)
            response = web.json_response({"error": "Settings could not be saved. Check the controller's storage."}, status=503)
        # Pages and versioned assets set their own caching in static(); everything else is live data.
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
        if request.method not in ("GET", "HEAD"):
            LOG.info("request method=%s path=%s status=%s", request.method, request.path, response.status)
        return response

    app = web.Application(middlewares=[protection], client_max_size=16384)

    async def object_body(request):
        value = await request.json()
        if not isinstance(value, dict):
            raise ValueError("Use a JSON object.")
        return value

    def valid_keys(data):
        return {key for _, _, key in windows(data, engine.clock())} if data["enabled"] else set()

    async def stop_moved_sunrise(data):
        # A sunrise already running for a morning the new settings no longer have (alarm moved or off) stops,
        # leaving the lamps where they are.
        key = engine.state.get("key")
        if engine.state.get("kind") == "scheduled" and key and engine.active() and key not in valid_keys(data):
            await engine.stop()

    async def reconcile_sound(data):
        # Switching the alarm off or moving it cancels the sound and lights-off for mornings that no longer exist.
        # Lights-off for a wake time already passed is kept: that morning really happened.
        valid, now = valid_keys(data), engine.clock()
        candidates = [key for key, row in engine.auto_off.value["journal"].items() if row["status"] == "pending"]
        if engine.state.get("kind") == "scheduled" and engine.state.get("key"):
            candidates.append(engine.state["key"])
        engine.auto_off.cancel([key for key in dict.fromkeys(candidates)
                                if key not in valid and datetime.fromisoformat(key) > now])
        # The same for the sound: a morning whose wake time has passed keeps its ring or snooze
        # (editing tomorrow's alarm while snoozed must not silence today's).
        passed = {key for key in engine.sound.value["journal"] if datetime.fromisoformat(key) <= now}
        await engine.sound.reconcile(valid | passed)

    async def config(request):
        if request.method in ("PUT", "PATCH"):
            payload = await object_body(request)
            async with settings_lock:
                if request.method == "PATCH":
                    if not isinstance(payload, dict) or set(payload) - set(engine.config):
                        raise ValueError("Invalid alarm settings.")
                    payload = {**engine.config, **payload}
                if isinstance(payload, dict) and "alarm_date" not in payload:
                    payload = {**payload, "alarm_date": engine.config.get("alarm_date")}
                data = validate(payload)
                changed = any(data[field] != engine.config[field] for field in ("enabled", "wake_time", "timezone", "days", "alarm_date"))
                if changed:
                    await engine.plugs.cancel()
                if engine.config["enabled"] and not data["enabled"] and engine.state.get("kind") == "scheduled":
                    await engine.stop()
                elif changed:
                    await stop_moved_sunrise(data)
                engine.update_config(data)
                if changed:
                    await reconcile_sound(data)
        return web.json_response(engine.config)

    def lamp_warning():
        warning = engine.state.get("warning")
        if hasattr(engine.adapter, "failed_targets") and getattr(engine.adapter, "_initialized", False):
            failed = engine.adapter.failed_targets
            if failed:
                return "Unavailable lamps: " + ", ".join(failed)
            if warning and warning.startswith("Unavailable lamps: "):
                return None
        return warning

    def live_warning():
        plug_warning = engine.plugs.notice
        failed = [row["name"] for row in engine.plugs.view()["devices"]
                  if row["enabled"] and row["available"] is False]
        if failed:
            plug_warning = "Alarm plugs need attention: " + ", ".join(failed)
        return " · ".join(filter(None, (lamp_warning(), plug_warning))) or None

    def page_version():
        try:
            return str(max((ROOT / "static" / name).stat().st_mtime_ns for name in ("alarm.html", "alarm.js", "alarm.css")))
        except OSError:
            return None

    def alarm_view():
        data = engine.config
        now = engine.clock().astimezone(ZoneInfo(data["timezone"]))
        tomorrow = (now.date() + timedelta(days=1)).isoformat()
        if data.get("alarm_date"):
            when = "tomorrow" if data["alarm_date"] == tomorrow else "date"
        elif set(data["days"]) == set(range(5)):
            when = "weekdays"
        elif set(data["days"]) == set(range(7)):
            when = "everyday"
        else:
            when = "custom"
        return {"enabled": data["enabled"], "wake_time": data["wake_time"], "when": when,
                "date": data.get("alarm_date"), "days": data["days"],
                "today": now.date().isoformat(), "tomorrow": tomorrow,
                "timezone": data["timezone"], "duration": data["duration"], "next": engine.next_alarm(),
                "error": engine.state.get("error"), "warning": live_warning(),
                "notice": engine.storage_notice or engine.settings_notice or engine.features.notice,
                "skipped": engine.skipped_alarm(), "recent": engine.features.value["history"][-1:],
                "sound": engine.sound.view(), "lamps": len(engine.adapter.targets),
                "sunrise": engine.sunrise_control(), "page": page_version()}

    async def alarm(request):
        if request.method == "PUT":
            payload = await object_body(request)
            if not isinstance(payload, dict) or not payload or set(payload) - {"enabled", "wake_time", "days", "when", "date"}:
                raise ValueError("Invalid alarm settings.")
            async with settings_lock:
                # Apply just the changed fields to the current config, avoiding a
                # stale phone overwriting a curve edited on the full-settings page.
                data = copy.deepcopy(engine.config)
                for field in ("enabled", "wake_time"):
                    if field in payload:
                        data[field] = payload[field]
                if "days" in payload:
                    if "when" in payload or "date" in payload:
                        raise ValueError("Use repeat days or a one-time date, not both.")
                    data["days"] = payload["days"]
                    data["alarm_date"] = None
                when = payload.get("when")
                if when == "tomorrow":
                    data["alarm_date"] = alarm_view()["tomorrow"]
                elif when == "date":
                    if not payload.get("date"):
                        raise ValueError("Choose an alarm date.")
                    data["alarm_date"] = payload["date"]
                elif when in ("weekdays", "everyday", "custom"):
                    data["alarm_date"] = None
                    if when != "custom":
                        data["days"] = list(range(5 if when == "weekdays" else 7))
                elif "when" in payload or "date" in payload:
                    raise ValueError("Choose when the alarm should run.")
                data = validate(data)
                if data["enabled"] and data.get("alarm_date"):
                    occurrence = next(windows(data, engine.clock()), None)
                    if not occurrence or occurrence[1] <= engine.clock() or occurrence[2] in engine.finished:
                        return web.json_response({"error": "That alarm time has passed or already ran. Choose another time or date."}, status=400)
                changed = any(data[field] != engine.config[field] for field in ("enabled", "wake_time", "timezone", "days", "alarm_date"))
                if changed:
                    await engine.plugs.cancel()
                if engine.config["enabled"] and not data["enabled"] and engine.state.get("kind") == "scheduled":
                    await engine.stop()
                elif changed:
                    await stop_moved_sunrise(data)
                engine.update_config(data)
                if changed:
                    await reconcile_sound(data)
        return web.json_response(alarm_view())

    async def status(request):
        value = {**engine.state, "build": BUILD, "next": engine.next_alarm(), "backend": engine.adapter.name,
                                  "targets": engine.adapter.targets, "ready": engine.adapter.ready,
                                  "settings_notice": engine.settings_notice, "storage_notice": engine.storage_notice,
                                  "warning": live_warning(), "features_notice": engine.features.notice,
                                  "skipped": engine.skipped_alarm(), "recent": engine.features.value["history"][-5:]}
        if hasattr(engine.adapter, "connection_status"):
            value["lamps"] = engine.adapter.connection_status()
        value["plugs"] = engine.plugs.view()
        value["auto_off"] = engine.auto_off.view(engine)
        value["sound"] = engine.sound.view()
        if hasattr(engine.adapter, "failed_targets") and getattr(engine.adapter, "_initialized", False):
            failed = engine.adapter.failed_targets
            value.update(failed_targets=failed)
        response = web.json_response(value)
        if request.method == "GET" and len(response.body) >= 768:
            response.headers.add("Vary", "Accept-Encoding")
            if "gzip" in [v.strip().lower() for v in request.headers.get("Accept-Encoding", "").split(",")]:
                response.enable_compression(force=web.ContentCoding.gzip)
        return response

    async def health(request):
        heartbeat = engine.scheduler_heartbeat
        scheduler = heartbeat is not None and engine.monotonic() - heartbeat < 5 and not engine.state.get("scheduler_error")
        return web.json_response({"build": BUILD, "ok": scheduler, "scheduler": scheduler}, status=200 if scheduler else 503)

    async def plug_settings(request):
        if request.method == "PUT":
            data = await object_body(request)
            if not data or set(data) - {"enabled", "offset_minutes"} or any(value is None for value in data.values()):
                raise ValueError("Invalid alarm plug settings")
            async with settings_lock:
                await engine.plugs.update(data.get("enabled"), data.get("offset_minutes"))
        return web.json_response(engine.plugs.view())

    async def auto_off(request):
        if request.method == "PUT":
            data = await object_body(request)
            if not data or set(data) - {"enabled", "minutes"} or any(value is None for value in data.values()):
                raise ValueError("Invalid lights-off settings")
            async with settings_lock:
                engine.auto_off.update(data.get("enabled"), data.get("minutes"))
        return web.json_response(engine.auto_off.view(engine))

    async def sound(request):
        if request.method == "PUT":
            data = await object_body(request)
            if not data or set(data) - {"enabled", "volume", "lead", "gradual"} or any(value is None for value in data.values()):
                raise ValueError("Invalid wake-up sound settings")
            async with settings_lock:
                engine.sound.update(data.get("enabled"), data.get("volume"), data.get("lead"), data.get("gradual"))
                if data.get("enabled") is False:
                    await engine.sound.stop(temporary=True)  # switching the sound off silences it now
        return web.json_response(engine.sound.view())

    async def sound_test(request):
        data = await object_body(request)
        if set(data) - {"volume", "seconds"}:
            raise ValueError("Invalid sound test")
        # Test at the selected level without a fade-in. The page requests the default 15 s.
        seconds = data.get("seconds", TEST_SECONDS)
        if type(seconds) is not int or not 5 <= seconds <= TEST_MAX_SECONDS:
            raise ValueError("Test length must be 5 to %s seconds" % TEST_MAX_SECONDS)
        if "volume" in data:
            async with settings_lock:
                engine.sound.update(volume=data["volume"])
        engine.sound.start(seconds=seconds)
        return web.json_response(engine.sound.view())

    async def sound_snooze(request):
        await object_body(request)
        await engine.sound.snooze()
        return web.json_response(engine.sound.view())

    async def sound_stop(request):
        await object_body(request)
        # Stop under a test sound ends the test only; the morning's armed alarm still rings.
        await engine.sound.stop(alarms=engine.sound.ringing != "test")
        return web.json_response(engine.sound.view())

    async def speaker(request):
        return web.json_response(engine.sound.speaker.view())

    def speaker_idle():
        if engine.sound.busy():
            raise PairingError("The speaker is in use. Stop the sound first.")

    async def speaker_scan(request):
        await object_body(request)
        speaker_idle()
        return web.json_response(await engine.sound.speaker.scan())

    async def speaker_choose(request):
        data = await object_body(request)
        if set(data) != {"mac"}:
            raise PairingError("Choose a speaker from the list.")
        speaker_idle()
        first = engine.sound.speaker.mac is None
        await engine.sound.speaker.choose(data["mac"])
        if first:
            engine.sound.update(enabled=True)  # someone who has just set up a speaker wants to hear the alarm
        return web.json_response(engine.sound.speaker.view())

    async def speaker_forget(request):
        await object_body(request)
        async with settings_lock:
            if engine.sound.value["enabled"]:
                engine.sound.update(enabled=False)
            await engine.sound.stop(temporary=True)
        return web.json_response(await engine.sound.speaker.forget())

    async def plug_scan(request):
        await object_body(request)
        return web.json_response(await engine.plugs.scan())

    async def plug_check(request):
        await object_body(request)
        engine.plugs.start_check()
        return web.json_response(engine.plugs.view())

    async def logs(request):
        value = await asyncio.to_thread(read_log, engine.path.parent)
        return web.Response(text=value, content_type="text/plain", headers={"Content-Disposition": 'attachment; filename="daybreak-log.txt"'})

    async def skip(request):
        data = await object_body(request)
        if set(data) - {"undo"} or type(data.get("undo", False)) is not bool:
            raise ValueError("Invalid skip request")
        await engine.skip_next(data.get("undo", False))
        return web.json_response(alarm_view())

    async def sunrise_action(request):
        # Alarm page: stop this morning's sunrise (lamps off, sound/plugs/lights-off stay) or resume it.
        data = await object_body(request)
        if set(data) != {"action"} or data["action"] not in ("stop", "resume"):
            raise ValueError("Invalid sunrise request")
        if data["action"] == "stop":
            await engine.stop_sunrise()
        else:
            await engine.resume_sunrise()
        return web.json_response(alarm_view())

    async def features(request):
        if request.method == "PUT":
            data = await object_body(request)
            if set(data) - {"profile_name", "profile", "delete_profile", "calibration"}:
                raise ValueError("Invalid extra settings")
            async with settings_lock, engine.lock:
                patch = {}
                if "profile_name" in data:
                    profile = engine.validate_profile(data["profile"])
                    patch["profiles"] = {**engine.features.value["profiles"], data["profile_name"]: profile}
                if "delete_profile" in data:
                    if not isinstance(data["delete_profile"], str):
                        raise ValueError("Invalid profile name")
                    patch["profiles"] = {k: v for k, v in engine.features.value["profiles"].items() if k != data["delete_profile"]}
                if "calibration" in data:
                    if engine.active():
                        raise SettingsUnavailableError("Stop the sunrise before changing lamp matching.")
                    if not hasattr(engine.adapter, "connection_status"):
                        raise ValueError("Lamp matching requires native Tapo mode")
                    keys = {row["key"] for row in engine.adapter.connection_status()}
                    if not isinstance(data["calibration"], dict) or set(data["calibration"]) - keys:
                        raise ValueError("Choose selected lamps only")
                    patch["calibration"] = {**engine.features.value["calibration"], **data["calibration"]}
                engine.features.update(**patch)
        return web.json_response({**engine.features.value, "notice": engine.features.notice})

    async def presets(request):
        return web.json_response({"presets": PRESETS})

    async def lamp_list(request):
        if request.method == "PUT":
            data = await object_body(request)
            return web.json_response(await lamps.select(data.get("ips")))
        return web.json_response(lamps.view())

    async def lamp_scan(request):
        try:
            return web.json_response(await lamps.scan())
        except LampError:
            raise
        except Exception:
            raise LampError("Network scan failed. Try adding a lamp by IP.") from None

    async def lamp_probe(request):
        data = await object_body(request)
        return web.json_response(await lamps.probe(data.get("ip"), data.get("model")))

    async def connect(request):
        try:
            async with engine.lock:
                if engine.active():
                    return web.json_response({"targets": engine.adapter.targets, "backend": engine.adapter.name,
                                              "failed_targets": getattr(engine.adapter, "failed_targets", [])})
                await engine.cancel_preflight()
                check = getattr(engine.adapter, "check", engine.adapter.connect)
                engine.preflight_task = asyncio.create_task(asyncio.wait_for(check(), timeout=35))
                checking = engine.preflight_task
            # Stop/Start can cancel this task without waiting for a network deadline.
            targets = await checking
        except asyncio.CancelledError:
            return web.json_response({"error": "Connection check cancelled by another action."}, status=409)
        except Exception:
            return web.json_response({"error": "Could not connect to every light. Check their power, your Wi-Fi and your Tapo account."}, status=502)
        return web.json_response({"targets": targets, "backend": engine.adapter.name,
                                  "failed_targets": getattr(engine.adapter, "failed_targets", [])})

    async def run(request):
        data = await object_body(request)
        seconds = data.get("seconds")
        if seconds is not None and (type(seconds) is not int or not 30 <= seconds <= 300):
            raise ValueError("Test duration must be 30–300 seconds.")
        await engine.start(seconds=seconds)
        return web.json_response({"ok": True})

    async def stop(request):
        data = await object_body(request)
        off = data.get("off", False)
        if type(off) is not bool:
            raise ValueError("Off must be true or false.")
        await engine.stop(off=off)
        await engine.sound.stop()  # stopping the sunrise ends this morning's alarm sound too
        return web.json_response({"ok": True})

    async def static(request):
        # "/" is the simple alarm page, "/advanced" the full controls.
        filename = request.match_info.get("name", "alarm.html")
        if request.path == "/advanced":
            filename = "index.html"
        if filename not in ("index.html", "style.css", "ui.js", "alarm.html", "alarm.css", "alarm.js", "alarm-icon.svg", "alarm-icon.png"):
            raise web.HTTPNotFound()
        path = ROOT / "static" / filename
        if filename.endswith(".html"):
            # Stamp each script/style link with that file's own change time, so phones can keep the
            # files for good and still always get a new copy after any edit (no manual ?v= bumps needed).
            html = ASSET_LINK.sub(lambda m: m.group(1) + "?v=" + str((ROOT / "static" / m.group(1)[1:]).stat().st_mtime_ns // 1_000_000),
                                  path.read_text(encoding="utf-8"))
            return compressed(request, html.encode(), "text/html", "no-cache")
        if filename in ASSETS:
            fresh = request.query.get("v") == str(path.stat().st_mtime_ns // 1_000_000)
            return compressed(request, path.read_bytes(), ASSETS[filename],
                              "public, max-age=31536000, immutable" if fresh else "no-cache")
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    def compressed(request, body, content_type, cache):
        etag = '"' + hashlib.sha1(body).hexdigest()[:20] + '"'
        headers = {"Cache-Control": cache, "ETag": etag}
        if etag in request.headers.get("If-None-Match", ""):
            return web.Response(status=304, headers=headers)
        response = web.Response(body=body, content_type=content_type, charset="utf-8", headers=headers)
        response.enable_compression()
        return response

    app.router.add_route("GET", "/api/config", config)
    app.router.add_route("PUT", "/api/config", config)
    app.router.add_patch("/api/config", config)
    app.router.add_get("/api/alarm", alarm)
    app.router.add_put("/api/alarm", alarm)
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/plugs", plug_settings)
    app.router.add_put("/api/plugs", plug_settings)
    app.router.add_post("/api/plugs/check", plug_check)
    app.router.add_post("/api/plugs/scan", plug_scan)
    app.router.add_get("/api/speaker", speaker)
    app.router.add_post("/api/speaker/scan", speaker_scan)
    app.router.add_post("/api/speaker/choose", speaker_choose)
    app.router.add_post("/api/speaker/forget", speaker_forget)
    app.router.add_get("/api/auto-off", auto_off)
    app.router.add_put("/api/auto-off", auto_off)
    app.router.add_get("/api/sound", sound)
    app.router.add_put("/api/sound", sound)
    app.router.add_post("/api/sound/test", sound_test)
    app.router.add_post("/api/sound/stop", sound_stop)
    app.router.add_post("/api/sound/snooze", sound_snooze)
    app.router.add_get("/api/logs", logs)
    app.router.add_post("/api/skip", skip)
    app.router.add_post("/api/sunrise", sunrise_action)
    app.router.add_get("/api/features", features)
    app.router.add_put("/api/features", features)
    app.router.add_get("/api/presets", presets)
    app.router.add_get("/api/lamps", lamp_list)
    app.router.add_put("/api/lamps", lamp_list)
    app.router.add_post("/api/lamps/scan", lamp_scan)
    app.router.add_post("/api/lamps/probe", lamp_probe)
    app.router.add_post("/api/connect", connect)
    app.router.add_post("/api/run", run)
    app.router.add_post("/api/stop", stop)
    app.router.add_get("/", static)
    app.router.add_get("/{name}", static)

    async def lifetime(application):
        task = asyncio.create_task(engine.schedule())
        # Read information at startup to learn stable identities before a DHCP change.
        if hasattr(engine.adapter, "identities"):
            engine.start_preflight()
        yield
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await engine.stop(mark=False)
        await engine.auto_off.close()
        await engine.sound.close()
        await engine.plugs.close()
        await engine.adapter.close()
        LOG.info("controller_stopped")

    app.cleanup_ctx.append(lifetime)
    return app


def main():
    os.umask(0o077)
    load_env(Path(os.getenv("DAYBREAK_ENV", str(ROOT / ".env"))))
    data = Path(os.getenv("SUNRISE_DATA_DIR", str(ROOT / "data")))
    data.mkdir(parents=True, exist_ok=True)
    setup_logging(data, [os.getenv(key, "") for key in ("TAPO_USERNAME", "TAPO_PASSWORD")])
    LOG.info("controller_start build=%s", BUILD)
    adapter = configured_adapter(data)
    engine = Engine(data / "alarm.json", adapter)
    host = os.getenv("SUNRISE_HOST", "127.0.0.1")
    port = int(os.getenv("SUNRISE_PORT", "8765"))
    print("Daybreak lamps:", adapter.name, flush=True)
    if adapter.name == "demo":
        print("Simulation only. No physical lights are connected.", flush=True)
    web.run_app(create_app(engine), host=host, port=port, access_log=None)


if __name__ == "__main__":
    main()
