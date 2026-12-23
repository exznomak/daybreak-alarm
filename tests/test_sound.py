import asyncio
import tempfile
import unittest
import unittest.mock
from unittest.mock import AsyncMock, patch
from datetime import datetime, timedelta, timezone

import sound
from sound import WakeSound as RealWakeSound, validate, DEFAULTS

UTC = timezone.utc
WAKE = datetime(2026, 12, 1, 6, 30, tzinfo=UTC)
KEY = WAKE.isoformat()


SPEAKER = "00:11:22:33:44:55"


class WakeSound(RealWakeSound):
    """With a speaker already chosen, and the 15 minutes early start these tests were written for."""

    def __init__(self, directory, *args, **kwargs):
        super().__init__(directory, *args, **kwargs)
        if not self.speaker.mac:
            self.speaker.save(mac=SPEAKER, name="Test speaker", native_volume=True)
            self.value["lead"] = 15
        self.transport = "/org/bluez/hci0/dev_00_11_22_33_44_55/fd0"


REAL_VOLUME_OK = RealWakeSound.volume_ok
REAL_FIND_TRANSPORT = RealWakeSound.find_transport


async def confirmed(self, percent):
    return True


async def linked(self):
    """The music channel is there, also when a runner answers busctl with nothing."""
    return await REAL_FIND_TRANSPORT(self) or "/org/bluez/hci0/dev_00_11_22_33_44_55/fd0"


def setUpModule():
    # These tests predate the volume read-back and their runners answer busctl with nothing: the speaker
    # confirms every volume here. VolumeTests use the real check.
    RealWakeSound.volume_ok = confirmed
    RealWakeSound.find_transport = linked


def tearDownModule():
    RealWakeSound.volume_ok = REAL_VOLUME_OK
    RealWakeSound.find_transport = REAL_FIND_TRANSPORT


class FakeEngine:
    def __init__(self, kind="scheduled", key=KEY):
        self.state = {"kind": kind, "key": key}
        self.config = {"duration": 30}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class SoundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.clock = Clock(WAKE - timedelta(minutes=20))
        self.calls = []

        async def runner(argv, timeout):
            self.calls.append(argv[0] + " " + argv[1] if len(argv) > 1 else argv[0])
            if argv[:2] == ["bluetoothctl", "info"]:
                return 0, "Alias: Test speaker\nConnected: yes\n"
            return 0, ""

        self.sound = WakeSound(self.dir.name, clock=self.clock, runner=runner)
        self.sound.chime.write_bytes(b"wav")
        self.played = []
        # The ring tests below predate the silent speaker check: they run without it (an empty window) and
        # with instant repairs; RehearsalTests cover the check and the repair ladder.
        for name, value in (("REHEARSE_BEFORE", timedelta(0)), ("REPAIR_SETTLE", 0), ("REPAIR_WAIT", .2)):
            self.addCleanup(setattr, sound, name, getattr(sound, name))
            setattr(sound, name, value)

        async def play(seconds, ramp=True):
            self.played.append(seconds)
            return 0
        self.sound.play = play

    def tearDown(self):
        self.dir.cleanup()

    def test_defaults_valid(self):
        self.assertEqual(validate(DEFAULTS), DEFAULTS)
        with self.assertRaises(ValueError):
            validate({**DEFAULTS, "volume": 5})

    async def test_disabled_never_arms(self):
        self.sound.tick(FakeEngine())
        self.assertEqual(self.sound.value["journal"], {})

    async def test_test_runs_do_not_arm(self):
        self.sound.update(enabled=True)
        self.sound.tick(FakeEngine(kind="test", key=None))
        self.assertEqual(self.sound.value["journal"], {})

    async def test_rings_at_wake_time(self):
        self.sound.update(enabled=True, lead=0)
        self.sound.tick(FakeEngine())
        self.assertEqual(self.sound.value["journal"][KEY]["status"], "pending")
        self.assertTrue(self.sound.view()["armed"])  # the page polls fast from here on
        self.assertFalse(self.sound.busy())
        self.clock.now = WAKE + timedelta(seconds=3)
        self.sound.tick(FakeEngine())
        self.assertTrue(self.sound.busy())
        await self.sound.task
        self.assertEqual(self.sound.value["journal"][KEY]["status"], "played")
        self.assertEqual(len(self.played), 1)
        self.assertAlmostEqual(self.played[0], sound.MAX_RING.total_seconds(), delta=5)  # rings until Stop
        self.assertIn("busctl --system", self.calls)

    async def test_too_late_is_missed(self):
        self.sound.update(enabled=True)
        self.sound.tick(FakeEngine())
        # A ring nobody stopped may resume until MAX_RING after it was due (lead 15 min).
        self.clock.now = WAKE - timedelta(minutes=15) + sound.MAX_RING
        self.sound.tick(FakeEngine())
        self.assertFalse(self.sound.busy())
        self.assertEqual(self.sound.value["journal"][KEY]["status"], "missed")

    async def test_restart_an_hour_after_wake_resumes_for_the_rest_of_the_cap(self):
        # A restart after wake + GRACE used to mark an unstopped ring "missed".
        self.sound.update(enabled=True)
        self.sound.tick(FakeEngine())
        self.clock.now = WAKE + timedelta(minutes=61)
        reloaded = WakeSound(self.dir.name, clock=self.clock, runner=self.sound.run)
        reloaded.play = self.sound.play
        reloaded.tick(FakeEngine(kind=None, key=None))
        self.assertTrue(reloaded.busy())
        await reloaded.task
        left = (sound.MAX_RING - timedelta(minutes=15 + 61)).total_seconds()
        self.assertAlmostEqual(self.played[0], left, delta=5)  # the 3-hour cap is not restarted

    async def test_stopping_a_test_sound_keeps_the_armed_alarm(self):
        # Stop under a test sound during the sunrise cancelled the morning's alarm.
        self.sound.update(enabled=True)
        self.sound.tick(FakeEngine())

        async def play(seconds, ramp=True):
            await asyncio.sleep(60)
            return 0
        self.sound.play = play
        self.sound.start(seconds=15)
        await asyncio.sleep(2.5)
        await self.sound.stop(alarms=False)
        self.assertIsNone(self.sound.ringing)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "pending"})
        self.clock.now = WAKE - timedelta(minutes=15)
        self.sound.tick(FakeEngine())
        self.assertTrue(self.sound.busy())
        await self.sound.stop()

    async def test_chime_render_failure_still_rings_with_a_beep(self):
        async def runner(argv, timeout):
            if argv[:2] == ["bluetoothctl", "info"]:
                return 0, "Alias: Test speaker\nConnected: yes\n"
            return (1, "") if "ffmpeg" in argv else (0, "")
        self.sound.run = runner
        self.sound.chime.unlink()
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=30)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "played"})
        self.assertEqual(len(self.played), 1)

    async def test_failing_chime_render_still_fails_a_test_sound(self):
        async def runner(argv, timeout):
            return (1, "") if "ffmpeg" in argv else (0, "Connected: yes\n")
        self.sound.run = runner
        self.sound.chime.unlink()
        await self.sound.start(seconds=15)
        self.assertIn("Test sound failed", self.sound.result)

    async def test_error_starting_playback_is_retried(self):
        attempts = []
        async def play(seconds, ramp=True):
            attempts.append(seconds)
            if len(attempts) == 1:
                raise BlockingIOError("fork failed")
            return 0
        self.sound.play = play
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=30)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "played"})

    async def test_stop_marks_stopped(self):
        self.sound.update(enabled=True)

        async def play(seconds, ramp=True):
            await asyncio.sleep(60)
            return 0
        self.sound.play = play
        self.sound.tick(FakeEngine())
        self.clock.now = WAKE
        self.sound.tick(FakeEngine())
        await asyncio.sleep(2.5)  # connect() waits 2 s for A2DP
        await self.sound.stop()
        self.assertEqual(self.sound.value["journal"][KEY]["status"], "stopped")
        self.assertIsNone(self.sound.ringing)

    async def test_speaker_unreachable_fails_test(self):
        async def runner(argv, timeout):
            return 1, "Connected: no\n"
        self.sound.run = runner
        await self.sound.start(seconds=15)
        self.assertIn("did not connect", self.sound.result)


    async def ring_forever(self):
        async def play(seconds, ramp=True):
            await asyncio.sleep(60)
            return 0
        self.sound.play = play
        self.sound.update(enabled=True)
        self.sound.tick(FakeEngine())
        self.clock.now = WAKE
        self.sound.tick(FakeEngine())
        await asyncio.sleep(.1)
        self.assertEqual(self.sound.ringing, "alarm")

    async def test_snooze_rings_again_later(self):
        await self.ring_forever()
        await self.sound.snooze()
        self.assertIsNone(self.sound.ringing)
        row = self.sound.value["journal"][KEY]
        self.assertEqual(row["status"], "snoozed")
        self.assertEqual(datetime.fromisoformat(row["until"]), WAKE + timedelta(minutes=sound.SNOOZE_MINUTES))
        self.assertIsNotNone(self.sound.view()["snoozed_until"])
        self.clock.now = WAKE + timedelta(minutes=sound.SNOOZE_MINUTES - 1)
        self.sound.tick(FakeEngine())
        self.assertFalse(self.sound.busy())
        self.clock.now = WAKE + timedelta(minutes=sound.SNOOZE_MINUTES)
        self.sound.tick(FakeEngine())
        await asyncio.sleep(.1)
        self.assertEqual(self.sound.ringing, "alarm")
        await self.sound.stop()
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "stopped"})

    async def test_mute_then_enable_restores_waiting_sound_only(self):
        self.sound.update(enabled=True, lead=0)
        self.sound.tick(FakeEngine())
        self.sound.update(enabled=False)
        await self.sound.stop(temporary=True)
        self.sound.update(enabled=True)
        # The next tick can be at the exact wake time.
        self.clock.now = WAKE
        self.sound.tick(FakeEngine())
        self.assertTrue(self.sound.busy())
        await self.sound.stop()
        self.sound.update(enabled=False)
        await self.sound.stop(temporary=True)
        self.sound.update(enabled=True)
        self.sound.tick(FakeEngine())
        self.assertFalse(self.sound.busy())

    async def test_restart_during_second_ring_preserves_its_deadline(self):
        await self.ring_forever()
        await self.sound.snooze()
        self.clock.now += timedelta(minutes=9)
        self.sound.tick(FakeEngine())
        await asyncio.sleep(.05)
        await self.sound.close()
        self.clock.now += timedelta(minutes=70)
        restored = WakeSound(self.dir.name, clock=self.clock, runner=self.sound.run)
        restored.start = unittest.mock.Mock()
        restored.tick(FakeEngine())
        restored.start.assert_called_once_with(key=KEY, seconds=110 * 60)

    async def test_alarm_preempts_a_preview(self):
        self.sound.update(enabled=True, lead=0)
        self.sound.play = unittest.mock.AsyncMock(side_effect=lambda *a, **k: 0)
        self.sound.render_chime = unittest.mock.AsyncMock(side_effect=self.slow_render)
        task = self.sound.start(seconds=15)
        await asyncio.sleep(0)
        self.clock.now = WAKE
        self.sound.tick(FakeEngine())
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
        self.sound.tick(FakeEngine())
        await asyncio.wait_for(self.sound.task, 2)
        self.sound.render_chime.assert_awaited_once()
        self.assertEqual(self.sound.value["journal"][KEY]["status"], "played")

    async def slow_render(self):
        await asyncio.sleep(60)

    async def test_snooze_survives_restart(self):
        await self.ring_forever()
        await self.sound.snooze()
        reloaded = WakeSound(self.dir.name, clock=self.clock, runner=self.sound.run)
        self.assertEqual(reloaded.value["journal"][KEY]["status"], "snoozed")

    async def test_stop_cancels_snooze(self):
        await self.ring_forever()
        await self.sound.snooze()
        await self.sound.stop()
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "stopped"})
        self.assertIsNone(self.sound.view()["snoozed_until"])
        self.clock.now = WAKE + timedelta(minutes=20)
        self.sound.tick(FakeEngine())
        self.assertFalse(self.sound.busy())

    async def test_test_sound_cannot_snooze(self):
        async def play(seconds, ramp=True):
            await asyncio.sleep(60)
            return 0
        self.sound.play = play
        self.sound.start(seconds=15)
        await asyncio.sleep(.1)
        with self.assertRaises(ValueError):
            await self.sound.snooze()
        await self.sound.stop()

    async def test_late_snooze_is_missed(self):
        await self.ring_forever()
        await self.sound.snooze()
        self.clock.now = WAKE + timedelta(minutes=sound.SNOOZE_MINUTES) + sound.GRACE
        self.sound.tick(FakeEngine())
        self.assertFalse(self.sound.busy())
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "missed"})


    async def test_starts_lead_minutes_early(self):
        self.sound.update(enabled=True, lead=15)
        self.sound.tick(FakeEngine())  # armed at sunrise start (WAKE - 20 min)
        self.assertFalse(self.sound.busy())
        self.clock.now = WAKE - timedelta(minutes=15, seconds=1)
        self.sound.tick(FakeEngine())
        self.assertFalse(self.sound.busy())
        self.clock.now = WAKE - timedelta(minutes=15)
        self.sound.tick(FakeEngine())
        self.assertTrue(self.sound.busy())
        await self.sound.stop()
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "stopped"})

    async def test_lead_capped_at_sunrise_length(self):
        self.sound.update(enabled=True, lead=30)
        engine = FakeEngine()
        engine.config["duration"] = 10
        self.sound.tick(engine)
        self.clock.now = WAKE - timedelta(minutes=11)
        self.sound.tick(engine)
        self.assertFalse(self.sound.busy())
        self.clock.now = WAKE - timedelta(minutes=10)
        self.sound.tick(engine)
        self.assertTrue(self.sound.busy())
        await self.sound.stop()

    async def test_restart_while_ringing_rings_again(self):
        # Bug 1: a graceful shutdown (deploy, watchdog, reboot) used to record the alarm as stopped.
        await self.ring_forever()
        await self.sound.close()
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "pending"})
        reloaded = WakeSound(self.dir.name, clock=self.clock, runner=self.sound.run)
        self.assertEqual(reloaded.value["journal"][KEY], {"status": "pending"})
        reloaded.play = self.sound.play
        self.clock.now = WAKE + timedelta(minutes=30)
        reloaded.tick(FakeEngine(kind=None, key=None))
        self.assertTrue(reloaded.busy())
        await reloaded.stop()
        self.assertEqual(reloaded.value["journal"][KEY], {"status": "stopped"})

    async def test_restart_while_snoozed_keeps_snooze(self):
        await self.ring_forever()
        await self.sound.snooze()
        await self.sound.close()
        reloaded = WakeSound(self.dir.name, clock=self.clock, runner=self.sound.run)
        self.assertEqual(reloaded.value["journal"][KEY]["status"], "snoozed")

    async def test_stop_cancels_alarm_waiting_to_ring(self):
        self.sound.update(enabled=True, lead=0)
        self.sound.tick(FakeEngine())  # armed during the sunrise, not ringing yet
        await self.sound.stop()
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "stopped"})
        self.clock.now = WAKE
        self.sound.tick(FakeEngine())
        self.assertFalse(self.sound.busy())

    async def test_reconcile_cancels_only_stale_occurrences(self):
        # Bug 2: switching the alarm off or moving it must cancel the old morning's sound.
        later = (WAKE + timedelta(days=1)).isoformat()
        self.sound.update(enabled=True)
        self.sound.value["journal"][later] = {"status": "pending"}
        await self.ring_forever()
        await self.sound.reconcile({later})
        self.assertIsNone(self.sound.ringing)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "stopped"})
        self.assertEqual(self.sound.value["journal"][later], {"status": "pending"})

    async def test_dropout_reconnects_and_keeps_ringing(self):
        # Bug 4: a brief Bluetooth dropout used to end the alarm for good.
        sound.PLAYING_OK, sound.RAMP_SECONDS = 0, .05
        self.addCleanup(lambda: (setattr(sound, "PLAYING_OK", 5), setattr(sound, "RAMP_SECONDS", 90)))
        exits = [1, 0]  # plays through the whole fade, then drops; after reconnecting it plays to the end
        async def play(seconds, ramp=True):
            self.played.append(ramp)
            await asyncio.sleep(.06)
            return exits.pop(0)
        self.sound.play = play
        self.sound.update(enabled=True)
        task = self.sound.start(key=KEY, seconds=30)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await task
        self.assertEqual(self.played, [True, False])  # the fade was heard: no second fade after the dropout
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "played"})

    async def test_dropout_during_the_fade_retries_at_full_volume(self):
        # Each reconnect restarted the fade near -30 dB, so the alarm was never heard.
        sound.PLAYING_OK, old = 0, sound.PLAYING_OK
        self.addCleanup(setattr, sound, "PLAYING_OK", old)
        exits = [1, 0]
        async def play(seconds, ramp=True):
            self.played.append(ramp)
            return exits.pop(0)
        self.sound.play = play
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=30)
        self.assertEqual(self.played, [True, False])

    async def test_first_stream_after_a_failed_connect_starts_at_full_volume(self):
        sound.CONNECT_RETRY, old = 0, sound.CONNECT_RETRY
        self.addCleanup(setattr, sound, "CONNECT_RETRY", old)
        answers = ["no", "no"]  # info before and after the first connect attempt
        async def runner(argv, timeout):
            if argv[:2] == ["bluetoothctl", "info"]:
                return 0, "Alias: Test speaker\nConnected: %s\n" % (answers.pop(0) if answers else "yes")
            return 0, ""
        async def play(seconds, ramp=True):
            self.played.append(ramp)
            return 0
        self.sound.run, self.sound.play = runner, play
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=30)
        self.assertEqual(self.played, [False])

    async def test_speaker_test_skips_fade_without_changing_alarm(self):
        async def play(seconds, ramp=True):
            self.played.append(ramp)
            return 0

        self.sound.play = play
        self.sound.update(enabled=True, volume=65, gradual=True)
        await self.sound.start(seconds=15)
        self.assertEqual(self.sound.view()["volume"], 65)
        self.assertTrue(self.sound.view()["gradual"])
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=30)
        self.assertEqual(self.played, [False, True])

    async def test_gradual_off_starts_at_full_volume(self):
        async def play(seconds, ramp=True):
            self.played.append(ramp)
            return 0
        self.sound.play = play
        self.sound.update(enabled=True, gradual=False)
        self.assertFalse(self.sound.view()["gradual"])
        task = self.sound.start(key=KEY, seconds=30)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await task
        await self.sound.start(seconds=5)
        self.assertEqual(self.played, [False, False])

    async def test_stream_that_fails_to_open_is_retried_and_reported(self):
        # Bug 3: a stream that would not open was recorded as "stopped at the speaker" and hidden.
        seen = []
        async def play(seconds, ramp=True):
            seen.append(self.sound.result)
            return 1 if len(seen) == 1 else 0
        self.sound.play = play
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=30)
        self.assertEqual(len(seen), 2)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "played"})

    async def test_speaker_gone_for_long_keeps_ringing_when_it_returns(self):
        # A speaker unreachable for minutes (dropout or switched off) no longer ends the alarm.
        sound.PLAYING_OK, sound.CONNECT_RETRY = 0, 0
        self.addCleanup(lambda: (setattr(sound, "PLAYING_OK", 5), setattr(sound, "CONNECT_RETRY", 10)))
        unreachable = [0]  # bluetoothctl info answers "no" this many more times
        async def runner(argv, timeout):
            if argv[:2] == ["bluetoothctl", "info"]:
                answer = "no" if unreachable[0] > 0 else "yes"
                unreachable[0] -= 1
                return 0, "Alias: Test speaker\nConnected: %s\n" % answer
            return 0, ""
        streams = []
        async def play(seconds, ramp=True):
            streams.append(ramp)
            if len(streams) == 1:
                unreachable[0] = 20  # the speaker goes away mid-ring and stays away for many attempts
                return 1
            return 0
        self.sound.run, self.sound.play = runner, play
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=30)
        self.assertEqual(len(streams), 2)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "played"})

    async def test_stop_while_reconnecting_is_recorded(self):
        sound.PLAYING_OK, sound.CONNECT_RETRY = 0, .01
        self.addCleanup(lambda: (setattr(sound, "PLAYING_OK", 5), setattr(sound, "CONNECT_RETRY", 10)))
        connected = [True]
        async def runner(argv, timeout):
            if argv[:2] == ["bluetoothctl", "info"]:
                return 0, "Alias: Test speaker\nConnected: %s\n" % ("yes" if connected[0] else "no")
            return 0, ""
        async def play(seconds, ramp=True):
            connected[0] = False
            return 1
        self.sound.run, self.sound.play = runner, play
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        task = self.sound.start(key=KEY, seconds=30)
        await asyncio.sleep(.2)
        self.assertTrue(self.sound.busy())  # still trying to get the speaker back
        await self.sound.stop()
        self.assertTrue(task.done())
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "stopped"})

    async def test_hung_stream_gives_up_so_the_ring_can_reconnect(self):
        class HungProcess:
            returncode = None
            def __init__(self):
                self.ended = asyncio.Event()
            async def wait(self):
                await self.ended.wait()
                return -9
            def terminate(self):
                self.ended.set()
            def kill(self):
                self.ended.set()
        process = HungProcess()
        async def spawn(*argv, **kw):
            return process
        sound.PLAY_HANG, old = -2.9, sound.PLAY_HANG  # play(3 s) gives up after 0.1 s
        self.addCleanup(setattr, sound, "PLAY_HANG", old)
        with unittest.mock.patch.object(sound.asyncio, "create_subprocess_exec", spawn):
            self.sound.play = WakeSound.play.__get__(self.sound)
            code = await asyncio.wait_for(self.sound.play(3, ramp=False), 5)
        self.assertIsNone(code)
        self.assertTrue(process.ended.is_set())

    def _progress_process(self, rate):
        """A fake ffmpeg whose -progress output says it writes `rate` seconds of audio per second."""
        class Process:
            returncode = None
            def __init__(self):
                self.stdout = asyncio.StreamReader()
                self.ended = asyncio.Event()
                self.feeder = asyncio.get_running_loop().create_task(self.feed())
            async def feed(self):
                loop = asyncio.get_running_loop()
                start = loop.time()
                while not self.ended.is_set():
                    await asyncio.sleep(.02)
                    self.stdout.feed_data(b"out_time_us=%d\nprogress=continue\n"
                                          % int((loop.time() - start) * rate * 1e6))
            async def wait(self):
                await self.ended.wait()
                return -9
            def terminate(self):
                self.ended.set()
            def kill(self):
                self.ended.set()
        return Process()

    async def _play_real(self, process, seconds):
        async def spawn(*argv, **kw):
            return process
        with unittest.mock.patch.object(sound.asyncio, "create_subprocess_exec", spawn):
            return await asyncio.wait_for(WakeSound.play(self.sound, seconds, ramp=False), 5)

    async def test_stream_the_speaker_does_not_take_is_stopped_as_stalled(self):
        # The speaker stayed linked but took no audio; the alarm was silent for 3 h, logged "played".
        for name, value in (("STALL_LAG", .15), ("STALL_CHECK", .02)):
            self.addCleanup(setattr, sound, name, getattr(sound, name))
            setattr(sound, name, value)
        process = self._progress_process(rate=0)
        code = await self._play_real(process, 30)
        self.assertIsNone(code)
        self.assertTrue(self.sound.stalled)
        self.assertTrue(process.ended.is_set())

    async def test_stream_keeping_up_with_the_clock_is_not_stalled(self):
        for name, value in (("STALL_LAG", .15), ("STALL_CHECK", .02), ("PLAY_HANG", -2.5)):
            self.addCleanup(setattr, sound, name, getattr(sound, name))
            setattr(sound, name, value)
        process = self._progress_process(rate=1)
        await self._play_real(process, 3)  # runs .5 s, then PLAY_HANG ends it: no stall in between
        self.assertFalse(self.sound.stalled)
        self.assertGreater(self.sound.sent, .3)

    async def test_alarm_on_a_silent_speaker_reconnects_and_ends_as_failed(self):
        sound.PLAYING_OK, old = 0, sound.PLAYING_OK
        self.addCleanup(setattr, sound, "PLAYING_OK", old)
        streams = []
        async def runner(argv, timeout):
            self.calls.append(" ".join(argv[:2]))
            if argv[:2] == ["bluetoothctl", "info"]:
                return 0, "Alias: Test speaker\nConnected: yes\n"
            return 0, ""
        async def play(seconds, ramp=True):
            streams.append(ramp)
            self.sound.sent, self.sound.stalled = 0.0, True
            await asyncio.sleep(.05)
            return None
        self.sound.run, self.sound.play = runner, play
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=4.2)  # stall, 3 s pause, stall, then time is up
        self.assertGreaterEqual(len(streams), 2)  # tried again after the stall
        self.assertEqual(streams, [True] + [False] * (len(streams) - 1))  # only the first attempt fades in
        self.assertIn("bluetoothctl disconnect", self.calls)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "failed"})
        self.assertIn("never played", self.sound.result)

    async def test_stall_after_real_playback_still_counts_as_played(self):
        sound.PLAYING_OK, old = 0, sound.PLAYING_OK
        self.addCleanup(setattr, sound, "PLAYING_OK", old)
        exits = [None, 0]
        async def play(seconds, ramp=True):
            if exits[0] is None:
                self.sound.sent, self.sound.stalled = 120.0, True  # played two minutes, then stalled
            return exits.pop(0)
        self.sound.play = play
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=30)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "played"})

    async def test_hung_stream_counts_only_audio_really_sent(self):
        # A stream open for hours that wrote almost nothing was not heard.
        sound.PLAYING_OK, old = .5, sound.PLAYING_OK
        self.addCleanup(setattr, sound, "PLAYING_OK", old)
        async def play(seconds, ramp=True):
            self.sound.sent = .1
            await asyncio.sleep(seconds)  # "ran" the whole time
            return None
        self.sound.play = play
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=1.5)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "failed"})

    async def test_stalled_test_sound_says_why(self):
        async def play(seconds, ramp=True):
            self.sound.stalled = True
            return None
        self.sound.play = play
        await self.sound.start(seconds=5)
        self.assertIn("not playing", self.sound.result)

    async def test_speaker_never_answering_is_a_visible_failure(self):
        sound.CONNECT_RETRY = .05
        self.addCleanup(setattr, sound, "CONNECT_RETRY", 10)
        async def runner(argv, timeout):
            return 1, "Connected: no\n"
        self.sound.run = runner
        self.sound.update(enabled=True)
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=1.5)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "failed"})
        self.assertIn("failed", self.sound.result)

    def test_lead_and_gradual_are_checked(self):
        with self.assertRaises(ValueError):
            validate({**DEFAULTS, "gradual": "yes"})
        with self.assertRaises(ValueError):
            validate({**DEFAULTS, "lead": 61})

    async def test_stop_fades_out_before_ending_the_stream(self):
        # Killing ffmpeg mid-note at full volume made the speaker emit a clipped cut-off noise.
        events = []

        async def runner(argv, timeout):
            if "set-property" in argv:
                events.append(argv[-1])
            return 0, ""

        class Process:
            returncode = None

            def terminate(self):
                events.append("terminate")

            def kill(self):
                events.append("kill")

            async def wait(self):
                return -15
        self.sound.run, self.sound.process = runner, Process()
        self.sound.value["volume"] = 80
        await self.sound.kill()
        # Silent before the stream closes, then ended at once (SIGTERM would play out ~3 s of buffer first).
        self.assertEqual(events[-3:], ["0", "kill", "102"])  # and the speaker is not left at zero (102 = 80 %)
        volumes = [int(v) for v in events[:-2]]
        self.assertEqual(volumes, sorted(volumes, reverse=True))  # a downward ramp, no jumps up

    async def test_timed_playback_ends_with_fade_and_silence(self):
        captured = {}

        async def fake_exec(*argv, **kwargs):
            captured["argv"] = argv
            raise RuntimeError("not started in tests")
        with unittest.mock.patch("asyncio.create_subprocess_exec", fake_exec), self.assertRaises(RuntimeError):
            await WakeSound.play(self.sound, 15)
        argv = list(captured["argv"])
        self.assertIn("afade=t=out:st=13.40:d=1.20", argv[argv.index("-af") + 1])
        self.assertEqual(argv[argv.index("-t") + 1], "15")


class RehearsalTests(unittest.IsolatedAsyncioTestCase):
    """Silent speaker check before the alarm, and the repair ladder (a linked but silent speaker)."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.clock = Clock(WAKE - timedelta(minutes=30))
        self.calls, self.plays, self.restarts = [], [], []

        async def runner(argv, timeout):
            self.calls.append(" ".join(argv[:2]))
            if argv[:2] == ["bluetoothctl", "info"]:
                return 0, "Alias: Test speaker\nConnected: yes\n"
            return 0, ""
        self.sound = WakeSound(self.dir.name, clock=self.clock, runner=runner)
        self.sound.chime.write_bytes(b"wav")
        self.sound.update(enabled=True, lead=0)  # sound due at WAKE; the check window is WAKE-10..WAKE-2 min
        self.outcomes = []  # per play(): 0 = kept up, "stall" = speaker took no audio

        async def play(seconds, ramp=True, silent=False):
            self.plays.append((round(seconds), ramp, silent))
            outcome = self.outcomes.pop(0) if self.outcomes else 0
            self.sound.stalled = outcome == "stall"
            self.sound.sent = 0.0 if self.sound.stalled else None
            return 0 if outcome == 0 else None
        self.sound.play = play
        for name, value in (("REPAIR_SETTLE", 0), ("REPAIR_WAIT", 2)):
            self.addCleanup(setattr, sound, name, getattr(sound, name))
            setattr(sound, name, value)
    async def asyncSetUp(self):
        # Stand-in for the root unit daybreak-bt-repair: does the restart and removes the request.
        async def root_unit():
            request = self.sound.repair_dir / "request"
            while True:
                if request.exists():
                    self.restarts.append(request.read_text().strip())
                    request.unlink()
                await asyncio.sleep(.01)
        self.root = asyncio.create_task(root_unit())
        self.addAsyncCleanup(self._stop_root)

    async def _stop_root(self):
        self.root.cancel()
        await asyncio.gather(self.root, return_exceptions=True)

    def arm(self):
        self.sound.value["journal"][KEY] = {"status": "pending"}

    async def tick_at(self, minutes_before_wake):
        self.clock.now = WAKE - timedelta(minutes=minutes_before_wake)
        self.sound.tick(FakeEngine())
        if self.sound.task:
            await self.sound.task

    async def test_check_streams_silence_before_the_alarm_once(self):
        self.arm()
        await self.tick_at(12)  # too early
        self.assertEqual(self.plays, [])
        await self.tick_at(10)
        self.assertEqual(self.plays, [(sound.REHEARSE_SECONDS, False, True)])  # silent, no fade
        self.assertEqual(self.sound.rehearsal["status"], "ok")
        self.assertFalse(self.sound.checking)
        await self.tick_at(9)  # not checked twice
        self.assertEqual(len(self.plays), 1)
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "pending"})  # the alarm still rings
        await self.tick_at(0)
        self.assertEqual(self.plays[-1][2], False)  # the real ring, not silent
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "played"})

    async def test_no_check_too_close_to_the_alarm(self):
        self.arm()
        await self.tick_at(1)
        self.assertEqual(self.plays, [])
        self.assertIsNone(self.sound.rehearsal)

    async def test_silent_speaker_is_repaired_before_the_alarm(self):
        self.arm()
        self.outcomes = ["stall", "stall", 0]
        await self.tick_at(10)
        self.assertEqual(self.sound.rehearsal["status"], "repaired")
        self.assertEqual(self.restarts, ["bluealsa"])  # step 1 disconnect only, step 2 restarts bluealsa
        self.assertEqual(self.calls.count("bluetoothctl disconnect"), 2)
        self.assertEqual(self.sound.repairs, 0)

    async def test_check_that_never_passes_is_reported_and_the_ring_goes_on_repairing(self):
        self.arm()
        self.outcomes = ["stall"] * sound.REHEARSE_ROUNDS
        await self.tick_at(10)
        self.assertEqual(self.sound.rehearsal["status"], "failed")
        self.assertEqual(self.sound.view()["rehearsal"]["status"], "failed")
        self.assertIn("failed", self.sound.view()["result"])  # what the alarm page shows
        self.outcomes = ["stall", 0]
        await self.tick_at(0)
        self.assertEqual(self.restarts, ["bluealsa", "bluetooth"])  # the ring's first stall: the last step
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "played"})

    async def test_check_never_holds_up_the_alarm(self):
        self.arm()
        async def hang(seconds, ramp=True, silent=False):
            await asyncio.sleep(60)
        self.sound.play = hang
        self.clock.now = WAKE - timedelta(minutes=10)
        self.sound.tick(FakeEngine())
        self.sound.task.cancel()  # stands in for the budget running out (asyncio.wait_for)
        await asyncio.gather(self.sound.task, return_exceptions=True)
        self.assertFalse(self.sound.checking)
        budget = []
        async def quick(key, seconds):
            budget.append(seconds)
        self.sound.rehearse = quick
        self.sound.rehearsed.clear()
        await self.tick_at(3)
        self.assertEqual(budget, [120])  # due in 3 min, ends a minute before

    async def test_rehearsal_out_of_time_is_a_failure(self):
        self.arm()
        async def hang(seconds, ramp=True, silent=False):
            await asyncio.sleep(60)
        self.sound.play = hang
        await asyncio.wait_for(self.sound.rehearse(KEY, .1), 5)
        self.assertEqual(self.sound.rehearsal["status"], "failed")
        self.assertFalse(self.sound.checking)

    async def test_stalls_in_a_row_climb_the_ladder_and_reset_after_real_playback(self):
        sound.PLAYING_OK, old = .05, sound.PLAYING_OK
        self.addCleanup(setattr, sound, "PLAYING_OK", old)
        steps = []
        real_repair = self.sound.repair
        async def repair(step):
            steps.append(step)
            await real_repair(step)
        self.sound.repair = repair
        sent = [0.0, 0.0, 0.0, 300.0, 0.0]  # 3 silent stalls, then 5 min of real audio that stalls, then a stall
        async def play(seconds, ramp=True, silent=False):
            if not sent:
                return 0
            self.sound.sent, self.sound.stalled = sent.pop(0), True
            if self.sound.sent:
                await asyncio.sleep(.1)  # really played for a while before this stall
            return None
        self.sound.play = play
        self.arm()
        await self.sound.start(key=KEY, seconds=60)
        self.assertEqual(steps, [1, 2, 3, 1, 2])
        self.assertEqual(self.restarts, ["bluealsa", "bluetooth", "bluealsa"])

    async def test_speaker_that_never_answers_gets_bluetooth_restarts(self):
        sound.CONNECT_RETRY, old = 0, sound.CONNECT_RETRY
        self.addCleanup(setattr, sound, "CONNECT_RETRY", old)
        answers = ["no"] * (sound.CONNECT_FAILS_BEFORE_RESTART * 2) * 2  # info before and after each connect
        async def runner(argv, timeout):
            self.calls.append(" ".join(argv[:2]))
            if argv[:2] == ["bluetoothctl", "info"]:
                return 0, "Alias: Test speaker\nConnected: %s\n" % (answers.pop(0) if answers else "yes")
            return 0, ""
        self.sound.run = runner
        self.arm()
        await self.sound.start(key=KEY, seconds=60)
        self.assertEqual(self.restarts, ["bluetooth", "bluetooth"])
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "played"})

    async def test_missing_root_unit_does_not_leave_a_request_behind(self):
        await self._stop_root()
        sound.REPAIR_WAIT = .1
        self.assertFalse(await self.sound.request_restart("bluealsa"))
        self.assertFalse((self.sound.repair_dir / "request").exists())

    async def test_test_sound_during_the_check_says_why(self):
        self.arm()
        async def slow(seconds, ramp=True, silent=False):
            await asyncio.sleep(.2)
            return 0
        self.sound.play = slow
        self.clock.now = WAKE - timedelta(minutes=10)
        self.sound.tick(FakeEngine())
        with self.assertRaisesRegex(ValueError, "speaker check"):
            self.sound.start(seconds=5)
        await self.sound.task

    async def test_status_shows_heard_and_check(self):
        view = self.sound.view()
        self.assertEqual((view["heard"], view["checking"], view["rehearsal"]), (0, False, None))


class SoundEndpointTests(unittest.IsolatedAsyncioTestCase):
    """The alarm endpoints must cancel the sound of mornings that no longer exist (bug 2) and
    switching the sound off must silence it (bug 5). Future dates only: the speaker stays silent."""

    async def asyncSetUp(self):
        from pathlib import Path
        from aiohttp import CookieJar
        from aiohttp.test_utils import TestClient, TestServer
        from app import create_app
        from devices import DemoAdapter
        from sunrise import Engine, windows
        self.temp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", DemoAdapter())
        self.client = TestClient(TestServer(create_app(self.engine)), cookie_jar=CookieJar(unsafe=True))
        await self.client.start_server()
        snd = self.engine.sound
        snd.chime.write_bytes(b"wav")  # no 45 s render during tests

        async def runner(argv, timeout):
            raise AssertionError("tests must not touch the speaker")
        snd.run = runner
        snd.speaker.save(mac=SPEAKER, name="Test speaker", native_volume=True)
        snd.update(enabled=True, lead=15)
        response = await self.client.put("/api/alarm", json={"enabled": True, "wake_time": "06:30", "when": "everyday"})
        self.assertEqual(response.status, 200)
        now = self.engine.clock()
        # Occurrences two or more days away: real keys, but far from ringing.
        self.keys = [key for _, wake, key in windows(self.engine.config, now) if wake > now + timedelta(days=2)][:2]
        for key in self.keys:
            snd.value["journal"][key] = {"status": "pending"}

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    def rows(self):
        return [self.engine.sound.value["journal"][key]["status"] for key in self.keys]

    async def test_switching_the_alarm_off_cancels_its_sound(self):
        await self.client.put("/api/alarm", json={"enabled": False})
        self.assertEqual(self.rows(), ["stopped", "stopped"])

    async def test_moving_the_alarm_cancels_the_old_time_only(self):
        await self.client.put("/api/alarm", json={"wake_time": "07:00"})
        self.assertEqual(self.rows(), ["stopped", "stopped"])

    async def test_unrelated_save_keeps_the_sound(self):
        await self.client.put("/api/alarm", json={"wake_time": "06:30"})
        self.assertEqual(self.rows(), ["pending", "pending"])

    async def test_sunrise_stop_ends_the_sound(self):
        await self.client.post("/api/stop", json={})
        self.assertEqual(self.rows(), ["stopped", "stopped"])

    async def test_switching_the_sound_off_cancels_it(self):
        await self.client.put("/api/sound", json={"enabled": False})
        self.assertEqual(self.rows(), ["stopped", "stopped"])

    async def test_editing_the_alarm_keeps_a_snooze_whose_wake_time_passed(self):
        # Setting tomorrow's time while snoozed silenced this morning's alarm.
        snd, now = self.engine.sound, self.engine.clock()
        past = (now - timedelta(minutes=10)).isoformat()
        snd.value["journal"][past] = {"status": "snoozed", "until": (now + timedelta(minutes=5)).isoformat()}
        await self.client.put("/api/alarm", json={"wake_time": "07:00"})
        self.assertEqual(snd.value["journal"][past]["status"], "snoozed")
        self.assertEqual(self.rows(), ["stopped", "stopped"])  # future mornings at the old time still go

    async def test_stop_under_a_test_sound_keeps_the_alarm(self):
        from unittest.mock import AsyncMock
        snd = self.engine.sound
        snd.connect, snd.set_volume = AsyncMock(), AsyncMock()

        async def play(seconds, ramp=True):
            await asyncio.sleep(60)
            return 0
        snd.play = play
        await self.client.post("/api/sound/test", json={})
        await asyncio.sleep(.1)
        self.assertEqual(snd.ringing, "test")
        response = await self.client.post("/api/sound/stop", json={})
        self.assertEqual(response.status, 200)
        self.assertIsNone(snd.ringing)
        self.assertEqual(self.rows(), ["pending", "pending"])

    async def test_default_and_custom_test_lengths_skip_fade_in(self):
        from unittest.mock import AsyncMock
        snd = self.engine.sound
        snd.connect, snd.set_volume = AsyncMock(), AsyncMock()
        lengths = []

        async def play(seconds, ramp=True):
            lengths.append((seconds, ramp))
            return 0
        snd.play = play
        for bad in (4, 181, "100", 99.5):
            response = await self.client.post("/api/sound/test", json={"seconds": bad})
            self.assertEqual(response.status, 400)
        response = await self.client.post("/api/sound/test", json={"seconds": 100})
        self.assertEqual(response.status, 200)
        await snd.task
        await self.client.post("/api/sound/test", json={})
        await snd.task
        self.assertEqual(lengths, [(100, False), (15, False)])


class SoundFromScheduleTests(unittest.IsolatedAsyncioTestCase):
    """The alarm sound arms from the schedule, not only from the sunrise run."""

    async def asyncSetUp(self):
        from pathlib import Path
        from devices import DemoAdapter
        from sunrise import Engine
        self.dir = tempfile.TemporaryDirectory()
        self.clock = Clock(datetime(2026, 12, 7, 12, 40, tzinfo=UTC))  # 06:40 CST, 5 min after a 06:35 wake
        self.engine = Engine(Path(self.dir.name) / "alarm.json", DemoAdapter(), clock=self.clock)
        self.engine.config.update(enabled=True, wake_time="06:35", timezone="America/Chicago",
                                  days=list(range(7)), duration=30)
        self.engine.missed_checked = True
        self.sound = WakeSound(self.dir.name, clock=self.clock)
        self.sound.chime.write_bytes(b"wav")
        self.rang = []
        async def play(seconds, ramp=True):
            self.rang.append(seconds)
            await asyncio.sleep(60)
            return 0
        async def runner(argv, timeout):
            return 0, "Alias: Test speaker\nConnected: yes\n"
        self.sound.play, self.sound.run = play, runner
        self.sound.update(enabled=True)
        self.engine.sound = self.sound
        self.key = "2026-12-07T06:35:00-06:00"

    async def asyncTearDown(self):
        await self.sound.close()
        await self.engine.stop()
        self.dir.cleanup()

    async def ticks(self):
        for _ in range(2):
            await self.engine.tick()
            await asyncio.sleep(.05)

    async def test_new_schedule_does_not_ring_for_past_wake_even_after_restart(self):
        from sunrise import Engine
        from devices import DemoAdapter
        self.engine.config["enabled"] = False
        self.engine.update_config(dict(self.engine.config, enabled=True))
        self.engine = Engine(self.engine.path, DemoAdapter(), clock=self.clock)
        self.engine.sound = self.sound
        await self.ticks()
        self.assertNotIn(self.key, self.sound.value["journal"])
        self.assertFalse(self.rang)

    async def test_undo_skip_after_halt_restores_waiting_sound(self):
        self.clock.now -= timedelta(minutes=25)
        self.sound.update(lead=0)
        await self.ticks()
        await self.engine.stop_sunrise()
        await self.engine.skip_next()
        await self.engine.skip_next(undo=True)
        await self.ticks()
        self.assertTrue(self.sound.view()["armed"])

    async def test_skip_after_halt_cancels_sound_and_timer(self):
        from auto_off import AutoOff
        self.clock.now -= timedelta(minutes=25)
        self.sound.update(lead=0)
        timer = self.engine.auto_off = AutoOff(self.dir.name, clock=self.clock)
        timer.update(enabled=True)
        await self.ticks()
        await self.engine.stop_sunrise()
        await self.engine.skip_next()
        self.clock.now += timedelta(minutes=20)
        await self.ticks()
        self.assertFalse(self.rang)
        self.assertEqual(timer.value["journal"][self.key]["status"], "cancelled")

    async def test_controller_down_through_the_whole_sunrise_still_rings(self):
        await self.ticks()  # first tick after a restart: the sunrise window is over, no run started
        self.assertNotEqual(self.engine.state.get("kind"), "scheduled")
        self.assertEqual(self.sound.value["journal"][self.key]["status"], "pending")
        self.assertEqual(self.sound.ringing, "alarm")

    async def test_skipped_or_disabled_alarm_does_not_ring(self):
        self.engine.features.value["skip"] = self.key
        await self.ticks()
        self.assertNotIn(self.key, self.sound.value["journal"])
        self.engine.features.value["skip"] = None
        self.engine.config["enabled"] = False
        await self.ticks()
        self.assertNotIn(self.key, self.sound.value["journal"])

    async def test_stopped_alarm_is_not_armed_again(self):
        self.sound.value["journal"][self.key] = {"status": "stopped"}
        await self.ticks()
        self.assertIsNone(self.sound.ringing)

    async def test_too_late_after_wake_does_not_ring(self):
        self.clock.now = datetime(2026, 12, 7, 13, 40, tzinfo=UTC)  # wake + 65 min, past GRACE
        await self.ticks()
        self.assertNotIn(self.key, self.sound.value["journal"])


if __name__ == "__main__":
    unittest.main()


class MusicChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_bare_link_is_not_enough(self):
        """Just after pairing a speaker is "connected" without the channel that carries music."""
        for tree, connects in (("/org/bluez/hci0/dev_00_11_22_33_44_55\n", True),
                               ("/org/bluez/hci0/dev_00_11_22_33_44_55/sep1/fd0\n", False)):
            calls = []

            async def runner(argv, timeout):
                calls.append(argv[1])
                return 0, tree if "tree" in argv else "Connected: yes\n"
            with tempfile.TemporaryDirectory() as folder, \
                    patch.object(RealWakeSound, "find_transport", REAL_FIND_TRANSPORT), \
                    patch("sound.asyncio.sleep", AsyncMock()):
                await WakeSound(folder, runner=runner).connect()
            self.assertEqual("connect" in calls, connects)


class VolumeTests(unittest.IsolatedAsyncioTestCase):
    """The speaker must confirm the volume (every volume command was lost during the silent alarm,
    and Stop had left the speaker at 0)."""

    PATH = "/org/bluez/hci0/dev_00_11_22_33_44_55/sep1/fd11"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.volumes = []  # answers to each read: a number, or None for "no Volume property"
        self.calls, self.plays, self.repairs = [], [], []

        async def runner(argv, timeout):
            self.calls.append(" ".join(argv[:2]))
            if "set-property" in argv:
                self.calls.append("set volume")
            if argv[:2] == ["bluetoothctl", "info"]:
                return 0, "Alias: Test speaker\nConnected: yes\n"
            if argv[:3] == ["busctl", "--system", "tree"]:
                return 0, "/org/bluez\n/org/bluez/hci0/dev_00_11_22_33_44_55\n%s\n/org/bluez/hci0/dev_AA_BB/fd3\n" % self.PATH
            if argv[:3] == ["busctl", "--system", "get-property"]:
                self.assertEqual(argv[4], self.PATH)  # never another device's transport
                value = self.volumes.pop(0) if len(self.volumes) > 1 else self.volumes[0]
                return (1, "Failed to get property Volume") if value is None else (0, "q %d\n" % value)
            return 0, ""
        self.sound = WakeSound(self.dir.name, clock=Clock(WAKE), runner=runner)
        self.sound.volume_ok = lambda percent: REAL_VOLUME_OK(self.sound, percent)
        self.sound.chime.write_bytes(b"wav")
        self.sound.update(enabled=True, lead=0, volume=100)

        async def play(seconds, ramp=True, silent=False):
            self.plays.append(silent)
            return 0
        self.sound.play = play

        async def repair(step):
            self.repairs.append(step)
        self.sound.repair = repair
        for name, value in (("VOLUME_SETTLE", 0), ("REPAIR_SETTLE", 0)):
            self.addCleanup(setattr, sound, name, getattr(sound, name))
            setattr(sound, name, value)

    async def ring(self):
        self.sound.value["journal"][KEY] = {"status": "pending"}
        await self.sound.start(key=KEY, seconds=60)

    async def test_volume_the_speaker_took_is_confirmed(self):
        self.volumes = [127]
        self.assertTrue(await self.sound.volume_ok(100))
        self.volumes = [40, 127]  # the speaker ramps: an early read is still low
        self.assertTrue(await self.sound.volume_ok(100))
        self.volumes = [127]  # louder than asked is not a fault for an alarm
        self.assertTrue(await self.sound.volume_ok(10))

    async def test_speaker_left_at_zero_or_without_volume_is_a_fault(self):
        self.volumes = [0]
        self.assertFalse(await self.sound.volume_ok(60))
        self.volumes = [None]
        self.assertFalse(await self.sound.volume_ok(60))
        self.assertEqual(self.calls.count("busctl --system"), 2 * 2 * sound.VOLUME_READS)

    async def test_busctl_that_cannot_run_is_a_fault_not_a_crash(self):
        async def runner(argv, timeout):
            raise OSError("no busctl")
        self.sound.run = runner
        self.assertFalse(await self.sound.volume_ok(60))

    async def test_alarm_repairs_until_the_volume_is_confirmed(self):
        self.volumes = [None] * sound.VOLUME_READS + [0] * sound.VOLUME_READS + [127]
        await self.ring()
        self.assertEqual(self.repairs, [1, 2])  # up the same ladder as a stall
        self.assertEqual(self.plays, [False])  # nothing played until the speaker took the volume
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "played"})

    async def test_alarm_plays_anyway_when_the_volume_is_never_confirmed(self):
        self.volumes = [None]
        await self.ring()
        self.assertEqual(self.repairs, [1, 2, 3])
        self.assertEqual(self.plays, [False])  # a wrong check must never cost the alarm
        self.assertEqual(self.sound.value["journal"][KEY], {"status": "failed"})
        self.assertIn("unconfirmed", self.sound.result)

    async def test_volume_recovers_without_restarting_stream(self):
        self.volumes = [0] * (5 * sound.VOLUME_READS) + [127]
        async def playing(seconds, ramp):
            for _ in range(100):
                if self.sound.volume_confirmed:
                    return 0
                await asyncio.sleep(.01)
            self.fail("volume did not recover")
        self.sound.play = unittest.mock.AsyncMock(side_effect=playing)
        with unittest.mock.patch.object(sound, "VOLUME_RECHECK", .01):
            await self.ring()
        self.sound.play.assert_awaited_once()
        self.assertEqual(self.calls.count("set volume"), 5)
        self.assertEqual(self.sound.value["journal"][KEY]["status"], "played")

    async def test_check_before_the_alarm_sets_and_confirms_the_volume(self):
        self.volumes = [0] * sound.VOLUME_READS + [127]
        self.assertEqual(await self.sound._rehearse("test"), "repaired")
        self.assertEqual(self.repairs, [1])
        self.assertEqual(self.plays, [True])  # silence only once the volume held
        self.assertIn("busctl --system", self.calls)

    async def test_check_fails_when_the_volume_never_holds(self):
        self.volumes = [None]
        self.assertEqual(await self.sound._rehearse("test"), "failed")
        self.assertEqual(self.plays, [])

    async def test_test_sound_says_when_the_volume_was_not_confirmed(self):
        self.volumes = [None]
        await self.sound.start(seconds=5)
        self.assertEqual(self.sound.result, "Test sound played, but the speaker did not confirm the volume")
