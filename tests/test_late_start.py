import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import diagnostics
from curves import DEFAULT_COLOR_OUTPUT
from devices import DemoAdapter, RUN_RETRY, TapoNativeAdapter, retry_delay
from sunrise import EASE_SECONDS, UTC, Engine, compile_sunrise


class LateStartTests(unittest.IsolatedAsyncioTestCase):
    """A sunrise that starts late climbs to the curve's present point instead of jumping to it."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.wall = datetime(2026, 12, 7, 11, 42, tzinfo=UTC)
        self.mono = 100.0
        self.adapter = DemoAdapter()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", self.adapter,
                             clock=lambda: self.wall, monotonic=lambda: self.mono)
        self.frames = []  # (seconds since the run was started, light output in % of full white, mode)
        self.began = self.mono

        async def apply(frame):
            self.frames.append((self.mono - self.began, self.light(frame), frame["kind"]))
        self.adapter.apply = apply

        async def advance(seconds):
            self.mono += seconds
            self.wall += timedelta(seconds=seconds)
            await asyncio.sleep(0)
        self.engine.sleep = advance
        self.profile = compile_sunrise(self.engine.config)

    async def asyncTearDown(self):
        await self.engine.stop(mark=False)
        self.temp.cleanup()

    @staticmethod
    def light(frame):
        # Colour mode at 100 % gives the light of white mode at 40 % (curves.DEFAULT_COLOR_OUTPUT).
        return frame["brightness"] * (DEFAULT_COLOR_OUTPUT if frame["kind"] == "color" else 1)

    async def run_late(self, late, **options):
        await self.engine._start(start=self.wall - timedelta(seconds=late), key="2026-12-07T05:45:00-06:00", **options)
        await self.engine.task

    async def test_late_start_climbs_from_the_beginning_of_the_curve(self):
        await self.run_late(1650)  # 27.5 minutes into a 30-minute sunrise
        present = self.profile.sample(1650 / 1800)
        self.assertEqual(self.frames[0][1:], (self.light(self.profile.sample(0)), "color"))
        self.assertLess(self.frames[0][1], self.light(present) / 4)
        levels = [level for _, level, _ in self.frames]
        self.assertEqual(levels, sorted(levels))  # never dips, never overshoots
        # No jump: light climbs in small steps during the ease-in...
        eased = [level for seconds, level, kind in self.frames if seconds < EASE_SECONDS and kind == "white"]
        self.assertGreater(len(eased), 10)
        self.assertLessEqual(max(b - a for a, b in zip(eased, eased[1:])), 5)
        # ...and is back on the real curve when it ends.
        after = next(level for seconds, level, _ in self.frames if seconds >= EASE_SECONDS)
        self.assertAlmostEqual(after, self.light(self.profile.sample((1650 + EASE_SECONDS) / 1800)), delta=1)
        self.assertEqual(self.frames[-1][1], 100)
        self.assertEqual(self.engine.state["status"], "complete")
        self.assertAlmostEqual(self.frames[-1][0], 150, delta=1)  # still ends at the wake-up time

    async def test_ease_in_is_over_by_the_wake_time_when_little_time_is_left(self):
        await self.run_late(1790)  # ten seconds before wake-up
        self.assertLess(self.frames[0][1], 10)
        self.assertEqual(self.frames[-1][1], 100)
        self.assertAlmostEqual(self.frames[-1][0], 10, delta=1)
        self.assertEqual(self.engine.state["status"], "complete")

    async def test_restart_inside_the_window_continues_without_dipping(self):
        ended = self.wall - timedelta(seconds=20)
        self.engine.features.record({"started": (ended - timedelta(minutes=10)).isoformat(), "ended": ended.isoformat(),
                                     "kind": "scheduled", "status": "cancelled", "confirmed": 0, "total": 2, "failed": [],
                                     "late_seconds": 0, "recovery_seconds": 0}, self.mono)
        await self.run_late(900)
        self.assertEqual(self.frames[0][1], self.light(self.profile.sample(.5)))

    async def test_resume_eases_in_even_right_after_a_stopped_run(self):
        ended = self.wall - timedelta(seconds=20)
        self.engine.features.record({"started": (ended - timedelta(minutes=10)).isoformat(), "ended": ended.isoformat(),
                                     "kind": "scheduled", "status": "cancelled", "confirmed": 0, "total": 2, "failed": [],
                                     "late_seconds": 0, "recovery_seconds": 0}, self.mono)
        await self.run_late(900, ease=True)
        self.assertLess(self.frames[0][1], self.light(self.profile.sample(.5)))

    async def test_on_time_start_and_test_runs_are_unchanged(self):
        await self.run_late(2)
        self.assertEqual(self.frames[0][1], self.light(self.profile.sample(2 / 1800)))
        self.frames, self.began = [], self.mono
        await self.engine.start(seconds=30)
        await self.engine.task
        self.assertEqual((self.frames[0][2], self.frames[-1][1:]), ("color", (100, "white")))


class QuietLampLogTests(unittest.IsolatedAsyncioTestCase):
    """A lamp that stays away is logged when it leaves, hourly after that, and asked less often."""

    async def asyncSetUp(self):
        self.now = 100.0
        self.adapter = TapoNativeAdapter(["192.168.1.10", "192.168.1.11"], "account", "secret")
        self.adapter.monotonic = lambda: self.now
        self.adapter._rediscover = AsyncMock()
        self.online = [True, False]
        lamps = [SimpleNamespace(get_device_info=AsyncMock(return_value=SimpleNamespace(
            model="L535", nickname=f"Lamp {i}", mac=f"0011223344{i:02x}")), set=Mock(), off=AsyncMock()) for i in range(2)]
        self.attempts = [0, 0]

        def client_factory(*args, **kwargs):
            async def connect(host):
                index = self.adapter.ips.index(host)
                self.attempts[index] += 1
                if not self.online[index]:
                    raise OSError("Network is unreachable")
                return lamps[index]
            return SimpleNamespace(l535=AsyncMock(side_effect=connect))
        self.sdk = patch("tapo.ApiClient", side_effect=client_factory)
        self.sdk.start()

    async def asyncTearDown(self):
        await self.adapter.close()
        self.sdk.stop()

    def test_retry_delays(self):
        self.assertEqual([retry_delay(n) for n in (1, 2, 3, 4, 5, 9, 10, 19, 20, 500)],
                         [2, 5, 10, 30, 60, 60, 300, 300, 600, 600])

    async def test_one_line_when_the_lamp_goes_away_then_one_per_hour(self):
        with self.assertLogs("daybreak", "INFO") as logs:
            for _ in range(36):  # almost four hours of retries, each as soon as it is due
                await self.adapter.maintain_connections()
                self.now = max(self.now + 1, self.adapter.entries[1].next_retry)
        away = [line for line in logs.output if "lamp_unavailable" in line]
        self.assertEqual(self.adapter.entries[1].failures, 36)
        self.assertGreater(self.now - 100, 3.5 * 3600)
        self.assertLessEqual(len(away), 6)
        self.assertGreaterEqual(len(away), 4)
        self.assertIn("failures=1", away[0])
        # Its return is logged, and the next loss is logged at once.
        self.online[1] = True
        with self.assertLogs("daybreak", "INFO") as logs:
            await self.adapter.maintain_connections()
            self.online[1] = False
            self.adapter.entries[1].device.get_device_info = AsyncMock(side_effect=OSError("Network is unreachable"))
            self.now += 60
            await self.adapter.maintain_connections(check_healthy=True)
        text = "\n".join(logs.output)
        self.assertIn("lamp_connected name=Lamp 1", text)
        self.assertIn("lamp_unavailable name=Lamp 1", text)

    async def test_a_sunrise_retries_a_long_absent_lamp_within_a_minute(self):
        for _ in range(25):
            await self.adapter.maintain_connections()
            self.now = self.adapter.entries[1].next_retry
        await self.adapter.maintain_connections()
        tried = self.attempts[1]
        self.assertEqual(self.adapter.entries[1].next_retry - self.now, 600)
        # Idle: nothing until the ten minutes are over.
        self.now += RUN_RETRY
        await self.adapter.maintain_connections()
        self.assertEqual(self.attempts[1], tried)
        # Lights being driven (connect() is what a run calls every cycle): tried again after RUN_RETRY.
        await self.adapter.connect()
        await self.adapter.entries[1].task
        self.assertEqual(self.attempts[1], tried + 1)
        await self.adapter.connect()
        self.assertEqual(self.attempts[1], tried + 1)  # not every cycle


class SourceIdTests(unittest.TestCase):
    def test_fingerprint_follows_the_code_files_only(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "static").mkdir()
            (root / "app.py").write_bytes(b"print(1)\n")
            (root / "static" / "alarm.js").write_bytes(b"1;\n")
            first = diagnostics.source_id(root)
            self.assertRegex(first, "^[0-9a-f]{10}$")
            (root / "app.py.bak-20261211").write_bytes(b"old\n")
            (root / "static" / "alarm.js.bak-20261211").write_bytes(b"old\n")
            (root / "data").mkdir()
            (root / "data" / "alarm.json").write_bytes(b"{}")
            self.assertEqual(diagnostics.source_id(root), first)
            (root / "static" / "alarm.js").write_bytes(b"2;\n")
            self.assertNotEqual(diagnostics.source_id(root), first)


if __name__ == "__main__":
    unittest.main()
