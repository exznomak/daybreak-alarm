"""Wake-up sound on a Bluetooth speaker (BlueZ + BlueALSA). Pairing and choosing it: speaker.py.

Starts `lead` minutes before the wake time of a scheduled alarm that actually
ran (not tests, skipped or missed alarms; armed when the sunrise starts, so the
lead is capped at the sunrise length) and rings until Stop or Snooze is pressed,
with a MAX_RING safety cap. The chime is a short synthesized loop rendered once by
ffmpeg. Speaker tests start at the selected level. Scheduled playback fades in over RAMP_SECONDS ("gradual", on by default) or starts at full
volume; a retry after any failure in the same ring skips the fade. A speaker that drops out or is switched off is reconnected until Stop/Snooze.
Before the alarm a silent check streams silence and confirms the speaker took the volume.
"""
import asyncio
import contextlib
import copy
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from speaker import Speaker
from storage import load_json, write_json

CHILD_ENV = {k: v for k, v in os.environ.items() if k not in ("NOTIFY_SOCKET", "WATCHDOG_PID", "WATCHDOG_USEC")}

LOG = logging.getLogger("daybreak")
UTC = timezone.utc

DEFAULTS = {"enabled": False, "volume": 60, "lead": 0, "gradual": True, "journal": {}}
VOLUME, LEAD = (10, 100), (0, 60)
# Rings until Stop/Snooze; this only ends it if nobody is home to press Stop.
MAX_RING = timedelta(hours=3)
TERMINAL = {"played", "stopped", "failed", "missed"}
SNOOZE_MINUTES = 9
# How long after the wake time an alarm may still be armed, and after its snooze time a snooze may
# still ring. A pending ring nobody stopped keeps its claim for MAX_RING from when it was due.
GRACE = timedelta(minutes=60)
RAMP_SECONDS = 90
# The fade-in starts this far below the set volume and rises evenly in loudness (straight line in dB).
RAMP_FROM_DB = 30
CONNECT_RETRY = 10
# Every ending is soft: a fade, then this much silence before the Bluetooth stream closes.
END_FADE, END_SILENCE = 1.2, .4
# Playback that ran this long was really playing; a quicker exit is a failure to open the stream.
PLAYING_OK = 5
# A stream gets this long past its own length before it counts as hung (speaker gone mid-write).
PLAY_HANG = 30
# A stream whose audio falls this far behind the clock is stalled: the speaker is linked but not playing
# it. Some speakers do this now and then, and without the check the alarm would be silent.
STALL_LAG = 15
STALL_CHECK = 1  # seconds between stall checks
# Repairs, one step further each time the speaker still won't play: 1 = Bluetooth disconnect/reconnect,
# 2 = also restart bluealsa, 3 = also restart bluetoothd. Daybreak runs with NoNewPrivileges, so restarts
# are asked of the root unit daybreak-bt-repair.path by writing data/repair/request (see systemd/).
REPAIR_SETTLE = 3  # seconds for the link/services to come back before trying again
REPAIR_WAIT = 45  # the root unit removes the request when done; give up waiting after this
CONNECT_FAILS_BEFORE_RESTART = 6  # failed connects in a row (~1-2 min) before bluetoothd is restarted
# Silent speaker check before an alarm: stream silence through the alarm's exact path so a speaker that is
# linked but not playing is found and repaired before the wake time, not at it.
REHEARSE_BEFORE = timedelta(minutes=10)  # before the sound is due
REHEARSE_LATEST = timedelta(minutes=2)  # not started closer to the sound than this
REHEARSE_SECONDS = 20
REHEARSE_ROUNDS = 3
# The volume is set on the speaker itself when it allows that (Bluetooth "absolute volume"), through BlueZ, and
# read back afterwards: a command can get lost, and then the alarm would be silent while all looks fine.
# A speaker that never offers its volume gets the sound made quieter or louder by ffmpeg instead.
VOLUME_SETTLE = 1  # seconds before each read: the speaker ramps to the new volume
VOLUME_READS = 4
VOLUME_RECHECK = 30
VOLUME_REPAIRS = 3  # repairs per ring for an unconfirmed volume; after that the alarm plays anyway
TEST_SECONDS = 15
TEST_MAX_SECONDS = 180
# Original tune written to RMIT's alarm research (McFarlane & Dyer): a hummable
# melody, dominant pitch near 500 Hz (C5), 100-120 BPM. Four bars of 4/4 in C major
# at 110 BPM, resolving to C, then a bar of rest before the loop repeats.
BPM = 110
BEAT = 60 / BPM
C4, A3, F3, G3 = 261.63, 220.0, 174.61, 196.0
G4, C5, D5, E5, F5, G5, A5 = 392.0, 523.25, 587.33, 659.26, 698.46, 783.99, 880.0
MELODY = [  # (start beat, length in beats, Hz)
    (0, 1, C5), (1, 1, E5), (2, 2, G5),
    (4, 1, A5), (5, 1, G5), (6, 2, E5),
    (8, 1, F5), (9, 1, E5), (10, 1, D5), (11, 1, G4),
    (12, 3, C5),
]
BASS = [(0, 4, C4), (4, 4, A3), (8, 2, F3), (10, 2, G3), (12, 4, C4)]  # soft chord roots
LOOP_SECONDS = round(20 * BEAT, 4)  # 4 bars + 1 bar of rest
CHIME_VERSION = "2"


def _note(start_beat, beats, freq, gain, harmonics):
    """A soft mallet/bell note: 8 ms attack, decay scaled to the note length."""
    s = round(start_beat * BEAT, 4)
    x = "(t-%s)" % s
    decay = round(2.6 / (beats * BEAT), 3)
    tone = "+".join("%s*sin(%s*PI*%s*%s)" % (amp, 2 * n, freq, x) for n, amp in harmonics)
    return "%s*gte(t,%s)*(1-exp(-125*%s))*exp(-%s*%s)*(%s)" % (gain, s, x, decay, x, tone)


def chime_expression():
    # Gains peak near -3 dBFS (measured with ffmpeg volumedetect).
    notes = [_note(b, n, f, .46, ((1, 1), (2, .28), (3, .08))) for b, n, f in MELODY]
    notes += [_note(b, n, f, .28, ((1, 1), (2, .15))) for b, n, f in BASS]
    return "+".join(notes)


def validate(value):
    if not isinstance(value, dict) or set(value) != set(DEFAULTS):
        raise ValueError("Invalid wake-up sound settings")
    if type(value["enabled"]) is not bool:
        raise ValueError("Wake-up sound must be on or off")
    if type(value["gradual"]) is not bool:
        raise ValueError("Gradual alarm must be on or off")
    if type(value["volume"]) is not int or not VOLUME[0] <= value["volume"] <= VOLUME[1]:
        raise ValueError("Sound volume must be a whole number from %s to %s" % VOLUME)
    if type(value["lead"]) is not int or not LEAD[0] <= value["lead"] <= LEAD[1]:
        raise ValueError("Sound start must be %s to %s minutes before wake-up" % LEAD)
    journal = value["journal"]
    if not isinstance(journal, dict) or len(journal) > 20:
        raise ValueError("Invalid wake-up sound history")
    for key, row in journal.items():
        if not isinstance(key, str) or len(key) > 100 or datetime.fromisoformat(key).tzinfo is None:
            raise ValueError("Invalid wake-up sound occurrence")
        if not isinstance(row, dict) or row.get("status") not in TERMINAL | {"pending", "snoozed"}:
            raise ValueError("Invalid wake-up sound result")
        allowed = {"pending": {"deadline"}, "stopped": {"rearm"}, "snoozed": {"until"}}
        if set(row) - {"status"} - allowed.get(row["status"], set()) or row.get("rearm", True) is not True:
            raise ValueError("Invalid wake-up sound result")
        for field in ("until", "deadline"):
            if field in row or (field == "until" and row["status"] == "snoozed"):
                if not isinstance(row.get(field), str) or datetime.fromisoformat(row[field]).tzinfo is None:
                    raise ValueError("Invalid sound time")
    return copy.deepcopy(value)


class SpeakerError(RuntimeError):
    pass


class WakeSound:
    def __init__(self, directory, clock=None, runner=None):
        self.directory = Path(directory)
        self.path = self.directory / "sound.json"
        self.chime = self.directory / ("chime-v%s.wav" % CHIME_VERSION)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.run = runner or self._run  # tests replace the subprocess runner
        self.speaker = Speaker(self.directory, lambda argv, timeout: self.run(argv, timeout))
        self.transport = None  # BlueZ path of the speaker's open audio link
        self.notice = None
        self.value = copy.deepcopy(DEFAULTS)
        try:
            self.value, recovered = load_json(self.path, validate)
            if recovered:
                self.notice = "Wake-up sound settings recovered from their backup."
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError):
            self.notice = "Wake-up sound settings could not be read. Sound is off; review and save it."
        self.task = None
        self.process = None
        self.ringing = None  # "alarm" or "test" while playing
        self.current_key = None  # occurrence of the alarm that is ringing
        self.snooze_until = None  # set by snooze() just before it cancels the ring
        self.cancel_reason = None  # "stop", "snooze" or "shutdown": why the ring task was cancelled
        self.result = None
        self.sent = None  # seconds of audio the last stream really wrote (None: not measured)
        self.stalled = False  # the last stream stopped because the speaker took no audio
        self.heard = 0  # seconds of audio the speaker really took during the current/last ring
        self.repairs = 0  # repair steps since the speaker last really played
        self.check_task = None  # silent speaker check (see `checking`)
        self.rehearsal = None  # {"occurrence", "status": ok|repaired|failed, "at"} of the last check
        self.volume_confirmed = None
        self.check_key = None
        self.rehearsed = set()  # occurrences already checked (memory only: a restart may check again)
        self.repair_dir = self.directory / "repair"
        self.render_lock = asyncio.Lock()
        self.render_task = None
        self.next_render = datetime.min.replace(tzinfo=UTC)

    # --- settings -------------------------------------------------------
    def save(self):
        journal = dict(sorted(self.value["journal"].items(), key=lambda item: datetime.fromisoformat(item[0]))[-20:])
        self.value["journal"] = journal
        self.notice = write_json(self.path, self.value, validate)

    def update(self, enabled=None, volume=None, lead=None, gradual=None):
        if enabled is None and volume is None and lead is None and gradual is None:
            raise ValueError("Choose wake-up sound settings to save")
        if enabled is True and not self.speaker.mac:
            raise ValueError("Choose a Bluetooth speaker first.")
        value = copy.deepcopy(self.value)
        for field, new in (("enabled", enabled), ("volume", volume), ("lead", lead), ("gradual", gradual)):
            if new is not None:
                value[field] = new
        if enabled is True and not self.value["enabled"]:
            # Persist the unmute even if the next scheduler tick comes just after wake.
            value["journal"] = {k: row for k, row in value["journal"].items()
                                if not (row.get("rearm") and datetime.fromisoformat(k) > self.clock())}
        value = validate(value)
        self.notice = write_json(self.path, value, validate)
        self.value = value
        LOG.info("sound_saved enabled=%s volume=%s lead=%s gradual=%s",
                 value["enabled"], value["volume"], value["lead"], value["gradual"])

    def view(self):
        done = [(key, row) for key, row in self.value["journal"].items() if row["status"] in TERMINAL]
        last = {"occurrence": done[-1][0], "status": done[-1][1]["status"]} if done else None
        return {"volume_confirmed": self.volume_confirmed if self.ringing == "alarm" else None,
                "enabled": self.value["enabled"], "volume": self.value["volume"], "lead": self.value["lead"],
                "gradual": self.value["gradual"], "software_volume": self.speaker.software_volume,
                "speaker": self.speaker.name if self.speaker.mac else None,
                "ringing": self.ringing, "result": self.result, "last": last,
                "snoozed_until": self.snoozed()[1] if self.snoozed() else None,
                "snooze_minutes": SNOOZE_MINUTES, "notice": self.notice,
                "heard": round(self.heard), "checking": self.checking, "rehearsal": self.rehearsal,
                "armed": any(row["status"] == "pending" for row in self.value["journal"].values())}

    def snoozed(self):
        """(occurrence, until) of a snoozed alarm waiting to ring again, else None."""
        return next(((key, row["until"]) for key, row in self.value["journal"].items()
                     if row["status"] == "snoozed"), None)

    # --- scheduling -----------------------------------------------------
    def tick(self, engine, scheduled=None):
        """`scheduled`: alarm occurrences whose sunrise window has begun (from the engine's schedule)."""
        try:
            self._tick(engine, scheduled)
        except (OSError, ValueError, TypeError, KeyError):
            self.notice = "Wake-up sound history could not be saved. Check controller storage."
            LOG.warning("sound_storage_failed")

    def _tick(self, engine, scheduled):
        now = self.clock()
        # Rendering the tune can take a minute on a small computer: do it ahead of time, not at wake-up.
        if (self.value["enabled"] and not self.chime.exists() and not self.rendering()
                and now >= self.next_render):
            self.next_render = now + timedelta(minutes=10)  # retry spacing if a render fails
            self.render_task = asyncio.create_task(self.prerender())
        journal = self.value["journal"]
        # The engine passes every eligible occurrence, independently of the lights:
        # Daybreak down through the whole sunrise (restart after the start) still rings within GRACE.
        # A skipped alarm is not in `scheduled`; a stopped or cancelled one is already in the journal.
        key = engine.state.get("key")
        # An explicit schedule is authoritative, even when empty (moved, disabled or skipped).
        candidates = scheduled if scheduled is not None else (
            [key] if engine.state.get("kind") == "scheduled" and key else [])
        skip = getattr(getattr(engine, "features", None), "value", {}).get("skip")
        for key in dict.fromkeys(candidates):
            if key == skip:
                continue
            wake = datetime.fromisoformat(key)
            # Only a currently scheduled future wake can undo a temporary mute.
            rearm = journal.get(key, {}).get("rearm") and now < wake
            if self.value["enabled"] and (key not in journal or rearm) and now < wake + GRACE:
                journal[key] = {"status": "pending"}
                self.save()
                LOG.info("sound_armed occurrence=%s", key)
        # The sound starts `lead` minutes early, never before the sunrise (the alarm is only armed then).
        lead = timedelta(minutes=min(self.value["lead"], engine.config.get("duration", self.value["lead"])))
        for key, row in list(journal.items()):
            if key == skip or row["status"] not in ("pending", "snoozed"):
                continue
            wake = datetime.fromisoformat(row["until"] if row["status"] == "snoozed" else key)
            due = wake if row["status"] == "snoozed" else wake - lead
            # A ring nobody stopped keeps its claim for the whole MAX_RING from its start, also across a
            # controller restart (it was only GRACE before, so a restart after wake + 60 min ended it).
            expiry = wake + GRACE if row["status"] == "snoozed" else due + MAX_RING
            if "deadline" in row:
                expiry = datetime.fromisoformat(row["deadline"])
                due = expiry - MAX_RING
            if self.busy():
                if (self.checking or self.ringing == "test") and due <= now < expiry and not self.task.cancelling():
                    self.cancel_reason = "preempt"
                    self.task.cancel()
                continue
            if now >= expiry or not self.value["enabled"]:
                row.pop("deadline", None)
                snoozed = row.pop("until", None)
                row["status"] = "stopped" if snoozed and not self.value["enabled"] else "missed"
                self.result = "Wake-up sound did not play: its time passed" if self.value["enabled"] else None
                self.save()
                LOG.warning("sound_%s occurrence=%s", row["status"], key)
            elif now >= due:
                # A snooze rings for a fresh MAX_RING; a resumed ring only for what is left of its own.
                if row["status"] == "snoozed":
                    expiry = now + MAX_RING
                    journal[key] = {"status": "pending", "deadline": expiry.isoformat()}
                    self.save()
                self.start(key=key, seconds=(expiry - now).total_seconds())
                break
            elif (row["status"] == "pending" and key not in self.rehearsed
                  and due - REHEARSE_BEFORE <= now <= due - REHEARSE_LATEST):
                self.rehearsed.add(key)
                # Ends a minute before the sound is due at the latest, so the ring is never held up.
                budget = (due - now).total_seconds() - 60
                self.check_key = key
                self.task = self.check_task = asyncio.create_task(self.rehearse(key, budget))
                break

    @property
    def checking(self):
        return self.check_task is not None and not self.check_task.done()

    def busy(self):
        return self.task is not None and not self.task.done()

    def start(self, key=None, seconds=None):
        if not self.speaker.mac:
            raise ValueError("Choose a Bluetooth speaker first.")
        if self.busy():
            raise ValueError("The speaker check before the alarm is running; try again in a minute"
                             if self.checking else "The wake-up sound is already playing")
        seconds = seconds or MAX_RING.total_seconds()
        self.cancel_reason = None
        self.volume_confirmed = None
        self.ringing = "alarm" if key else "test"
        self.current_key = key
        self.task = asyncio.create_task(self.ring(key, seconds))
        return self.task

    async def _cancel_ring(self, reason):
        key = self.current_key
        if self.busy():
            self.cancel_reason = reason
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            if self.ringing == "test" and self.task.done():
                self.ringing = None
        return key

    async def stop(self, keys=None, alarms=True, temporary=False):
        """Stop the sound and cancel waiting/snoozed alarms (all, or only `keys`) so they do not ring.
        With alarms=False only a test sound is silenced."""
        if not alarms:
            if self.ringing == "test":
                await self._cancel_ring("stop")
            return
        waiting = {k for k, row in self.value["journal"].items()
                   if row["status"] == "pending" and k != self.current_key and "deadline" not in row
                   and datetime.fromisoformat(k) > self.clock()} if temporary else set()
        if keys is None or self.current_key in keys or (self.checking and self.check_key in keys):
            key = await self._cancel_ring("stop")
            self.settle(key, {"status": "stopped"}, "Sound stopped")
        changed = False
        for occurrence, row in self.value["journal"].items():
            if row["status"] in ("pending", "snoozed") and (keys is None or occurrence in keys):
                self.value["journal"][occurrence] = {"status": "stopped"}
                if occurrence in waiting:
                    self.value["journal"][occurrence]["rearm"] = True
                changed = True
                LOG.info("sound_cancelled occurrence=%s was=%s", occurrence, row["status"])
        if changed:
            self.result = "Alarm sound cancelled"
            with contextlib.suppress(OSError, ValueError):
                self.save()

    def undo_skip(self, key):
        self.rehearsed.discard(key)
        if self.value["journal"].get(key, {}).get("rearm"):
            del self.value["journal"][key]
            self.save()

    async def reconcile(self, valid_keys):
        """After the alarm is switched off or moved: cancel sound for occurrences that no longer exist."""
        stale = {key for key, row in self.value["journal"].items()
                 if row["status"] in ("pending", "snoozed") and key not in valid_keys}
        if stale:
            await self.stop(keys=stale, temporary=True)

    async def snooze(self):
        """Silence a ringing alarm and ring it again SNOOZE_MINUTES later. Lights are untouched."""
        if self.ringing != "alarm" or not self.busy():
            raise ValueError("Only a ringing alarm can be snoozed")
        until = self.clock() + timedelta(minutes=SNOOZE_MINUTES)
        self.snooze_until = until
        key = await self._cancel_ring("snooze")
        self.settle(key, {"status": "snoozed", "until": until.isoformat()}, "Snoozed for %s minutes" % SNOOZE_MINUTES)

    def settle(self, key, row, result):
        """Record Stop/Snooze when the ring task was cancelled before it started (its finally never ran)."""
        if key and self.value["journal"].get(key, {}).get("status") == "pending":
            self.value["journal"][key] = row
            self.ringing, self.current_key, self.snooze_until, self.result = None, None, None, result
            with contextlib.suppress(OSError, ValueError):
                self.save()

    async def close(self):
        """Controller shutdown: silence the speaker but keep a ringing or snoozed alarm on record, so it
        rings again after the restart within its remaining window."""
        await self._cancel_ring("shutdown")
        if self.rendering():
            self.render_task.cancel()
            await asyncio.gather(self.render_task, return_exceptions=True)

    # --- playback -------------------------------------------------------
    async def ring(self, key, seconds):
        label = "occurrence=%s" % key if key else "test"
        status = "failed"
        LOG.info("sound_start %s seconds=%s volume=%s", label, round(seconds), self.value["volume"])
        try:
            # Never wait behind a slow render at wake. play() already has an immediate beep fallback.
            if not key:
                await self.render_chime()
            if key:
                status = await self.ring_alarm(label, asyncio.get_running_loop().time() + seconds)
            else:
                await self.connect()  # a test fails fast; it does not wait for the speaker
                await self.set_volume(self.value["volume"])
                confirmed = await self.volume_ok(self.value["volume"])
                self.result = "Playing on the " + self.speaker.name
                # Test the selected level immediately. Only scheduled rings fade in.
                code = await self.play(seconds, ramp=False)
                status = "played" if code == 0 else "failed"
                self.result = ("Test sound played" if code == 0 and confirmed else
                               "Test sound played, but the speaker did not confirm the volume" if code == 0 else
                               "Test sound failed: the speaker is connected but not playing. Switch it off and on."
                               if self.stalled else "Test sound failed: playback error")
            LOG.info("sound_%s %s", status, label)
        except asyncio.CancelledError:
            reason = self.cancel_reason or "stop"
            if reason == "shutdown":
                status = None  # keep the journal row: the alarm rings again after the restart
                LOG.info("sound_interrupted_by_shutdown %s", label)
            elif reason == "snooze" and key:
                status = "snoozed"
                self.result = "Snoozed for %s minutes" % SNOOZE_MINUTES
                LOG.info("sound_snoozed %s until=%s", label, self.snooze_until.isoformat())
            else:
                status = "stopped"
                self.result = "Sound stopped"
                LOG.info("sound_stopped %s", label)
            raise
        except Exception as error:
            status = "failed"
            self.result = ("Wake-up sound failed: " if key else "Test sound failed: ") + (
                "the speaker did not connect. Is it on and in range?" if isinstance(error, SpeakerError) else "playback error")
            LOG.error("sound_failed %s reason=%s", label, type(error).__name__)
        finally:
            await self.kill()
            self.ringing = None
            self.current_key = None
            self.cancel_reason = None
            until, self.snooze_until = self.snooze_until, None
            if key and status and key in self.value["journal"]:
                self.value["journal"][key] = ({"status": "snoozed", "until": until.isoformat()}
                                              if status == "snoozed" else {"status": status})
                with contextlib.suppress(OSError, ValueError):
                    self.save()

    async def ring_alarm(self, label, deadline):
        """Keep the alarm sounding until the deadline: reconnect after dropouts, however long (a speaker
        switched off rings again when it comes back), and retry streams that fail to open. Only
        Stop/Snooze or the MAX_RING cap end it."""
        loop = asyncio.get_running_loop()
        self.heard = 0.0  # seconds the speaker has really been playing during this ring
        attempts = connect_fails = volume_faults = 0
        while True:
            attempts += 1
            remaining = deadline - loop.time()
            if remaining <= 1:  # time ran out while reconnecting or retrying
                self.result = ("Alarm ended after 3 hours without Stop (speaker unreachable at the end)" if self.heard
                               else "Wake-up sound failed: the speaker never played")
                return "played" if self.heard else "failed"
            try:
                await self.connect()
            except SpeakerError:
                self.result = ("Speaker connection lost, reconnecting" if self.heard
                               else "Speaker did not answer, retrying (is it on and in range?)")
                LOG.warning("sound_connect_failed %s heard=%d", label, self.heard)
                connect_fails += 1
                if connect_fails % CONNECT_FAILS_BEFORE_RESTART == 0:
                    await self.repair(3)  # a wedged Bluetooth stack also looks like a speaker that won't answer
                await asyncio.sleep(min(CONNECT_RETRY, max(0, deadline - loop.time())))
                continue
            except Exception as error:
                # A helper that could not even start (fork/OSError…) is not the speaker: retry, do not give up.
                self.result = "Wake-up sound failed to start, retrying"
                LOG.warning("sound_connect_error %s reason=%s", label, type(error).__name__)
                await asyncio.sleep(min(CONNECT_RETRY, max(0, remaining)))
                continue
            connect_fails = 0
            started = loop.time()
            self.sent, self.stalled = None, False
            try:
                await self.set_volume(self.value["volume"])  # the speaker may have reset its volume
                self.volume_confirmed = await self.volume_ok(self.value["volume"])
                if self.volume_confirmed:
                    volume_faults = 0
                if not self.volume_confirmed and volume_faults < VOLUME_REPAIRS:
                    # The speaker may still be at 0: playing now could be a silent alarm that looks fine.
                    volume_faults += 1
                    self.result = "Speaker did not take the volume, repairing the connection"
                    LOG.warning("sound_reconnect_after_volume %s fault=%d", label, volume_faults)
                    self.repairs += 1
                    await self.repair(self.repairs)
                    continue
                self.result = "Playing on the " + self.speaker.name
                started = loop.time()
                # Only the first attempt fades in. If every reconnect started the fade again,
                # an alarm on an unstable link would never get loud enough to hear.
                if started >= deadline:
                    continue
                monitor = asyncio.create_task(self.monitor_volume())
                try:
                    code = await self.play(deadline - started, ramp=self.value["gradual"] and attempts == 1)
                finally:
                    monitor.cancel()
                    await asyncio.gather(monitor, return_exceptions=True)
            except Exception as error:
                await self.kill()
                LOG.warning("sound_play_error %s reason=%s", label, type(error).__name__)
                code = None
            ran = loop.time() - started
            if code == 0:  # played for the whole remaining time: the safety cap was reached
                if not self.volume_confirmed:
                    self.result = "Wake-up sound failed verification: speaker volume unconfirmed"
                    return "failed"
                self.result = "Alarm rang for 3 hours without Stop and was turned off"
                return "played"
            # Only audio the speaker really took counts as heard, not the time a stuck stream stayed open.
            played = (ran if self.sent is None else min(ran, self.sent)) if self.volume_confirmed else 0
            if played >= PLAYING_OK:
                self.heard += played
                self.repairs = 0  # it really played: a later stall starts the repairs from the first step
            if self.stalled:
                self.result = "Speaker connected but not playing, repairing the connection"
                LOG.warning("sound_reconnect_after_stall %s heard=%d", label, self.heard)
                # A stalled speaker can stay linked but silent: a new stream on the same
                # link may stall the same way, so each stall in a row goes one step further (repair()).
                self.repairs += 1
                await self.repair(self.repairs)
                continue
            if played >= PLAYING_OK:
                self.result = "Speaker connection lost, reconnecting"
                LOG.warning("sound_playback_lost %s exit=%s ran=%d", label, code, ran)
            else:
                self.result = "Wake-up sound failed to start, retrying"
                LOG.warning("sound_open_failed %s exit=%s", label, code)
            await asyncio.sleep(min(3, max(0, deadline - loop.time())))

    async def monitor_volume(self):
        """Keep audio flowing while retrying a lost or unconfirmed volume command."""
        while True:
            await asyncio.sleep(VOLUME_RECHECK)
            if self.speaker.software_volume:
                continue  # the running stream already carries the volume
            try:
                percent = self.value["volume"]
                self.volume_confirmed = await self.volume_ok(percent)
                if not self.volume_confirmed:
                    await self.set_volume(percent)
                    self.volume_confirmed = await self.volume_ok(percent)
                    LOG.info("sound_volume_retry confirmed=%s", self.volume_confirmed)
            except Exception as error:
                self.volume_confirmed = False
                LOG.warning("sound_volume_check_error reason=%s", type(error).__name__)

    async def rehearse(self, key, budget):
        """Silent speaker check before an alarm: repair until silence streams in real time, or give up
        within `budget` seconds. Never makes a sound; the alarm rings at its time whatever this finds."""
        status, label = "failed", "occurrence=%s" % key
        LOG.info("sound_rehearsal_start %s", label)
        try:
            status = await asyncio.wait_for(self._rehearse(label), max(1, budget))
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except asyncio.TimeoutError:
            LOG.warning("sound_rehearsal_out_of_time %s", label)
        except Exception as error:
            LOG.warning("sound_rehearsal_error %s reason=%s", label, type(error).__name__)
        finally:
            await self.kill()
            self.rehearsal = {"occurrence": key, "status": status, "at": self.clock().isoformat()}
            if status == "failed":  # the page shows results that say "failed"
                self.result = "Speaker check before the alarm failed: the speaker is not playing. Switch it off and on."
            (LOG.info if status != "failed" else LOG.error)("sound_rehearsal_%s %s", status, label)

    async def _rehearse(self, label):
        for attempt in range(REHEARSE_ROUNDS):
            try:
                await self.connect()
            except SpeakerError:
                problem = "no connection"
            else:
                await self.set_volume(self.value["volume"])  # no sound yet
                if not await self.volume_ok(self.value["volume"]):
                    problem = "volume"
                elif await self.play(REHEARSE_SECONDS, ramp=False, silent=True) == 0:
                    if attempt == 0:
                        return "ok"
                    self.repairs = 0
                    return "repaired"
                else:
                    problem = "stalled" if self.stalled else "playback"
            LOG.warning("sound_rehearsal_problem %s attempt=%d problem=%s", label, attempt + 1, problem)
            if attempt + 1 < REHEARSE_ROUNDS:
                await self.repair(attempt + 1)
        self.repairs = REHEARSE_ROUNDS - 1  # the ring's first stall goes straight to the next step
        return "failed"

    async def repair(self, step):
        """One step of the ladder: drop the link, then also restart bluealsa, then also bluetoothd."""
        step = min(step, 3)
        LOG.warning("sound_repair step=%d", step)
        with contextlib.suppress(Exception):
            await self.run(["bluetoothctl", "disconnect", self.speaker.mac], 15)
        if step >= 2:
            await self.request_restart("bluetooth" if step >= 3 else "bluealsa")
        await asyncio.sleep(REPAIR_SETTLE)

    async def request_restart(self, what):
        """Ask the root unit daybreak-bt-repair to restart `what`; wait until it removes the request."""
        request = self.repair_dir / "request"
        try:
            self.repair_dir.mkdir(mode=0o700, exist_ok=True)
            temporary = self.repair_dir / "request.tmp"
            temporary.write_text(what + "\n")
            os.replace(temporary, request)
        except OSError as error:
            LOG.warning("sound_repair_request_failed what=%s reason=%s", what, type(error).__name__)
            return False
        loop = asyncio.get_running_loop()
        give_up = loop.time() + REPAIR_WAIT
        while request.exists():
            if loop.time() > give_up:
                # The root unit is missing or stuck: don't leave a request that fires later, mid-ring.
                with contextlib.suppress(OSError):
                    request.unlink()
                LOG.warning("sound_repair_timeout what=%s", what)
                return False
            await asyncio.sleep(.5)
        LOG.info("sound_repair_done what=%s", what)
        return True

    def rendering(self):
        return self.render_task is not None and not self.render_task.done()

    async def prerender(self):
        try:
            await self.render_chime()
        except Exception as error:
            LOG.warning("sound_chime_render_failed reason=%s", type(error).__name__)

    async def render_chime(self):
        async with self.render_lock:
            if not self.chime.exists():
                await self._render_chime()
                LOG.info("sound_chime_rendered version=%s", CHIME_VERSION)

    async def _render_chime(self):
        temporary = self.chime.with_suffix(".tmp.wav")
        code, _ = await self.run(["nice", "-n", "15", "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                                  "-i", "aevalsrc='%s':s=48000:c=stereo:d=%s" % (chime_expression(), LOOP_SECONDS),
                                  "-ac", "2", str(temporary)], 240)
        if code != 0:
            temporary.unlink(missing_ok=True)
            raise RuntimeError("Chime render failed")
        os.replace(temporary, self.chime)

    async def connect(self):
        _, output = await self.run(["bluetoothctl", "info", self.speaker.mac], 10)
        # "Connected" can also mean a bare link without the music channel, for example just after pairing.
        if "Connected: yes" not in output or not await self.find_transport():
            # Without --timeout, bluetoothctl exits as soon as the connect attempt finishes.
            await self.run(["bluetoothctl", "connect", self.speaker.mac], 25)
            _, output = await self.run(["bluetoothctl", "info", self.speaker.mac], 10)
            if "Connected: yes" not in output:
                # Newer BlueZ can keep a failed attempt open and answer every later one with "in progress".
                await self.run(["bluetoothctl", "disconnect", self.speaker.mac], 10)
                raise SpeakerError("not connected")
            # A2DP needs a moment after the link comes up before bluealsa exposes the PCM.
            await asyncio.sleep(2)

    async def find_transport(self):
        """The BlueZ path of the speaker's audio link, or None while there is none."""
        _, tree = await self.run(["busctl", "--system", "tree", "--list", "org.bluez"], 10)
        device = "/dev_%s/" % self.speaker.mac.replace(":", "_")
        self.transport = next((path for path in tree.split()
                               if device in path and path.rsplit("/", 1)[-1].startswith("fd")), None)
        return self.transport

    async def send_volume(self, percent, timeout=10):
        """Set the speaker's own volume (0-127 in Bluetooth). False when it does not take one."""
        if not self.transport:
            return False
        code, _ = await self.run(["busctl", "--system", "set-property", "org.bluez", self.transport,
                                  "org.bluez.MediaTransport1", "Volume", "q", str(round(percent * 1.27))], timeout)
        return code == 0

    async def set_volume(self, percent):
        await self.find_transport()
        if not await self.send_volume(percent) and not self.speaker.software_volume:
            LOG.warning("sound_volume_not_set")  # volume_ok decides what that means

    async def speaker_volume(self):
        """The speaker's own volume (0-127) as BlueZ has it, or None when its audio link has none."""
        if not await self.find_transport():
            return None
        code, output = await self.run(["busctl", "--system", "get-property", "org.bluez", self.transport,
                                       "org.bluez.MediaTransport1", "Volume"], 10)
        parts = output.split()
        return int(parts[1]) if code == 0 and len(parts) == 2 and parts[0] == "q" and parts[1].isdigit() else None

    async def volume_ok(self, percent):
        """Did the speaker take the volume? Too quiet or no answer is a fault; louder than asked is not.
        A speaker that has an audio link but has never offered a volume gets software volume instead."""
        want, got, linked = round(percent * 1.27), None, False
        for read in range(VOLUME_READS):
            await asyncio.sleep(VOLUME_SETTLE)
            before = got
            with contextlib.suppress(OSError):  # busctl missing or not startable: counts as no answer
                got = await self.speaker_volume()
                linked = linked or self.transport is not None
            if got is not None:
                self.speaker.learn_volume(True)
                if got >= want / 2:
                    return True
                if read and before is None:
                    # The volume appeared only now, after set_volume was too early for it.
                    await self.send_volume(percent)
            elif linked and self.speaker.software_volume:
                return True
        if linked and got is None and self.speaker.value["native_volume"] is None:
            self.speaker.learn_volume(False)
            return True
        LOG.warning("sound_volume_unconfirmed want=%d got=%s", want, got)
        return False

    def software_gain(self):
        """Loudness for speakers that keep their own volume: 100 % is full, 50 % is -12 dB, 10 % is -40 dB."""
        return round((self.value["volume"] / 100) ** 2, 4)

    async def play(self, seconds, ramp=True, silent=False):
        """Loop the chime (or, for the speaker check, silence) for `seconds`. Exit code 0 means it played
        the full time."""
        fade = ("volume='pow(10,%s*(min(1,t/%s)-1))':eval=frame" % (RAMP_FROM_DB / 20, RAMP_SECONDS)
                if ramp else "anull")
        if silent:
            source = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        elif self.chime.exists():
            source = ["-stream_loop", "-1", "-i", str(self.chime)]
        else:  # the chime could not be rendered: a plain 880 Hz beep, once a second, rather than silence
            source = ["-f", "lavfi", "-i", "sine=frequency=880:beep_factor=4:sample_rate=48000"]
            fade = "volume=3," + fade  # peaks near -2 dBFS, like the chime
        if self.speaker.software_volume and not silent:
            fade = "volume=%s,%s" % (self.software_gain(), fade)
        # End softly when the time runs out (tests, the safety cap): fade out, then a moment of silence so
        # the Bluetooth stream never closes mid-note, which the speaker plays as a clipped "cut off" noise.
        seconds = max(3, round(seconds))
        fade += ",afade=t=out:st=%.2f:d=%.2f" % (seconds - END_FADE - END_SILENCE, END_FADE)
        # -progress reports how much audio ffmpeg has handed to the speaker; it can only write as fast as
        # the speaker takes it, so audio falling behind the clock means the speaker is not playing.
        argv = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-nostats", "-progress", "pipe:1",
                *source, "-af", fade, "-t", str(seconds), "-ac", "2", "-f", "alsa",
                "bluealsa:DEV=%s,PROFILE=a2dp" % self.speaker.mac]
        self.sent, self.stalled = 0.0, False
        self.process = process = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=CHILD_ENV)
        reader = asyncio.create_task(self._read_progress(process))
        watch = asyncio.create_task(self._watch_stall(seconds))
        wait = asyncio.create_task(process.wait())
        try:
            # A write to a speaker that vanished can block ffmpeg for good: give up after PLAY_HANG extra
            # seconds, so the ring reconnects instead of staying silent until Stop.
            done, _ = await asyncio.wait({wait, watch}, timeout=seconds + PLAY_HANG,
                                         return_when=asyncio.FIRST_COMPLETED)
            if wait in done:
                return wait.result()
            if watch in done:
                self.stalled = True
                LOG.warning("sound_stalled sent=%d behind=%d", self.sent, watch.result())
            else:
                LOG.warning("sound_play_hung seconds=%s", seconds)
            await self.kill()
            return None
        finally:
            for task in (watch, wait, reader):
                task.cancel()
            await asyncio.gather(watch, wait, reader, return_exceptions=True)

    async def _read_progress(self, process):
        """Keep self.sent = seconds of audio ffmpeg has written (its out_time)."""
        stream = getattr(process, "stdout", None)
        if stream is None:
            return
        while True:
            line = await stream.readline()
            if not line:
                return
            name, _, value = line.decode("ascii", "replace").strip().partition("=")
            # out_time_ms is in microseconds too (an old ffmpeg naming mistake); "N/A" before the first frame.
            if name in ("out_time_us", "out_time_ms") and value.lstrip("-").isdigit():
                self.sent = max(self.sent, int(value) / 1e6)

    async def _watch_stall(self, seconds):
        """Return how far behind the clock the audio is, once that passes STALL_LAG."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        while True:
            await asyncio.sleep(STALL_CHECK)
            elapsed = loop.time() - started
            if elapsed >= seconds:
                await asyncio.Future()  # the stream's own end: PLAY_HANG decides from here
            behind = elapsed - self.sent
            if behind > STALL_LAG:
                return behind

    async def fade_out(self):
        """Stop/Snooze: ramp the speaker down and let silence reach it before the stream ends.
        Killing ffmpeg mid-note at full volume makes some speakers play a clipped cut-off noise."""
        if not self.transport or self.speaker.software_volume:
            return False
        try:
            for step in (.6, .35, .18, .07, 0):
                if not await self.send_volume(round(self.value["volume"] * step), 2):
                    return False
                await asyncio.sleep(.06)
            await asyncio.sleep(END_SILENCE)
        except Exception:
            return False
        return True

    async def kill(self):
        process, self.process = self.process, None
        if process and process.returncode is None:
            silent = await self.fade_out()
            with contextlib.suppress(ProcessLookupError):
                # End ffmpeg at once: SIGTERM makes it play out its ~3 s audio buffer first, which held up Stop.
                # Only a speaker whose volume could not be lowered (link lost) gets the gentle ending.
                process.kill() if silent or self.speaker.software_volume else process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 3)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            if silent:
                # Do not leave the speaker at zero: its owner may want music on it after the alarm.
                with contextlib.suppress(Exception):
                    await asyncio.sleep(END_SILENCE)
                    await self.send_volume(self.value["volume"], 2)

    @staticmethod
    async def _run(argv, timeout):
        process = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                                                       stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                       env=CHILD_ENV)
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as error:
            # Kill the helper on timeout and when Stop/Snooze cancels a connect in progress.
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await asyncio.shield(process.wait())
            if isinstance(error, asyncio.CancelledError):
                raise
            return 124, ""
        return process.returncode, output.decode("utf-8", "replace")
