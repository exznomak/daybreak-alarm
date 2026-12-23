import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock

from auto_off import AutoOff, validate
from plugs import AlarmPlugs
from tests.test_alarm_plugs import COFFEE, LEFT, RIGHT, PLUGS, seed
from sunrise import Engine
from devices import DemoAdapter

UTC = timezone.utc


class AutoOffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.wake = datetime(2026, 11, 11, 10, 45, tzinfo=UTC)
        self.key = self.wake.isoformat()
        self.now = self.wake
        clock = lambda: self.now
        self.engine = Engine(Path(self.temp.name) / "alarm.json", DemoAdapter(), clock=clock)
        self.engine.adapter.off = AsyncMock()
        seed(self.temp.name)
        self.engine.plugs = AlarmPlugs(self.temp.name, "account", "secret", clock=clock)
        await self.engine.plugs.update({key: True for key in PLUGS})
        self.devices = {}
        self.power = {key: True for key in PLUGS}
        for key in PLUGS:
            async def off(key=key):
                self.power[key] = False
            async def info(key=key):
                return {"device_on": self.power[key], "mac": key}
            self.devices[key] = SimpleNamespace(off=AsyncMock(side_effect=off), on=AsyncMock(),
                                                get_device_info_json=AsyncMock(side_effect=info))
        async def connect(key):
            return self.devices[key], {"device_on": self.power[key]}
        self.engine.plugs.connect = AsyncMock(side_effect=connect)
        self.timer = AutoOff(self.temp.name, clock=clock)
        self.timer.update(enabled=True, minutes=30)
        self.engine.auto_off = self.timer

    async def asyncTearDown(self):
        await self.timer.close()
        await self.engine.plugs.close()
        self.temp.cleanup()

    def ran(self, kind="scheduled"):
        self.engine.state.update(status="complete", kind=kind, key=self.key if kind == "scheduled" else None)

    async def tick(self):
        self.timer.tick(self.engine)
        if self.timer.task:
            await self.timer.task

    def status(self):
        return self.timer.value["journal"].get(self.key, {}).get("status")

    async def test_turns_off_lamps_and_all_plugs_only_when_due(self):
        self.ran()
        await self.tick()
        self.assertEqual(self.status(), "pending")
        self.now = self.wake + timedelta(minutes=29, seconds=59)
        await self.tick()
        self.engine.adapter.off.assert_not_awaited()
        self.now = self.wake + timedelta(minutes=30)
        await self.tick()
        self.engine.adapter.off.assert_awaited_once()
        self.devices[LEFT].off.assert_awaited_once()
        self.devices[RIGHT].off.assert_awaited_once()
        self.devices[COFFEE].off.assert_awaited_once()
        for device in self.devices.values():
            device.on.assert_not_awaited()
        self.assertEqual(self.status(), "off")
        self.now += timedelta(minutes=1)
        await self.tick()
        self.engine.adapter.off.assert_awaited_once()

    async def test_tests_and_idle_never_arm(self):
        self.ran("test")
        self.now = self.wake + timedelta(minutes=31)
        await self.tick()
        self.assertEqual(self.timer.value["journal"], {})
        self.engine.adapter.off.assert_not_awaited()

    async def test_disabled_timer_does_nothing(self):
        self.ran()
        await self.tick()
        self.timer.update(enabled=False)
        self.now = self.wake + timedelta(minutes=31)
        await self.tick()
        self.engine.adapter.off.assert_not_awaited()
        self.devices[LEFT].off.assert_not_awaited()

    async def test_excluded_and_already_off_plugs_are_not_written(self):
        await self.engine.plugs.update({RIGHT: False})
        self.power[LEFT] = False
        self.ran()
        self.now = self.wake + timedelta(minutes=30)
        await self.tick(); await self.tick()
        self.devices[LEFT].off.assert_not_awaited()
        self.devices[RIGHT].off.assert_not_awaited()
        self.devices[COFFEE].off.assert_awaited_once()
        self.assertEqual(self.status(), "off")

    async def test_running_sunrise_takes_priority(self):
        self.ran()
        await self.tick()
        self.engine.task = asyncio.create_task(asyncio.sleep(60))
        self.now = self.wake + timedelta(minutes=31)
        await self.tick()
        self.engine.adapter.off.assert_not_awaited()
        self.engine.task.cancel()
        await asyncio.gather(self.engine.task, return_exceptions=True)
        await self.tick()
        self.engine.adapter.off.assert_awaited_once()

    async def test_failed_device_is_retried_alone_then_reported(self):
        self.devices[LEFT].off.side_effect = ConnectionError()
        self.ran()
        self.now = self.wake + timedelta(minutes=30)
        await self.tick(); await self.tick()
        self.assertEqual(self.status(), "pending")
        self.assertEqual(self.timer.remaining[self.key], [LEFT])
        self.now += timedelta(seconds=30)
        await self.tick()
        self.assertEqual(self.devices[LEFT].off.await_count, 1)
        self.now += timedelta(seconds=31)
        await self.tick()
        self.assertEqual(self.devices[LEFT].off.await_count, 2)
        self.engine.adapter.off.assert_awaited_once()
        self.devices[RIGHT].off.assert_awaited_once()
        self.now = self.wake + timedelta(minutes=41)
        await self.tick()
        self.assertEqual(self.status(), "partial")
        self.assertEqual(self.devices[LEFT].off.await_count, 2)

    async def test_pending_action_survives_restart_and_expires(self):
        self.ran()
        await self.tick()
        restarted = AutoOff(self.temp.name, clock=lambda: self.now)
        self.engine.state.update(kind=None, key=None)
        self.now = self.wake + timedelta(minutes=35)
        restarted.tick(self.engine)
        await restarted.task
        self.engine.adapter.off.assert_awaited_once()
        self.assertEqual(restarted.value["journal"][self.key]["status"], "off")
        late = AutoOff(self.temp.name, clock=lambda: self.now)
        late.value["journal"][self.key]["status"] = "pending"
        self.now = self.wake + timedelta(minutes=41)
        late.tick(self.engine)
        self.assertIsNone(late.task)
        self.assertEqual(late.value["journal"][self.key]["status"], "missed")

    async def test_old_run_is_not_armed_late(self):
        self.timer.update(enabled=False)
        self.ran()
        self.now = self.wake + timedelta(hours=5)
        self.timer.update(enabled=True)
        await self.tick()
        self.assertEqual(self.timer.value["journal"], {})

    async def test_validation_and_unreadable_file(self):
        for patch in ({"minutes": 4}, {"minutes": 241}, {"minutes": 30.0}, {"enabled": 1}):
            with self.assertRaises(ValueError):
                self.timer.update(**patch)
        with self.assertRaises(ValueError):
            self.timer.update()
        self.assertEqual((self.timer.value["enabled"], self.timer.value["minutes"]), (True, 30))
        with self.assertRaises(ValueError):
            validate({"enabled": True, "minutes": 30, "journal": {self.key: {"status": "on"}}})
        for name in ("auto-off.json", "auto-off.json.bak"):
            (Path(self.temp.name) / name).write_text("{")
        broken = AutoOff(self.temp.name)
        self.assertFalse(broken.value["enabled"])
        self.assertTrue(broken.notice)

    async def test_engine_tick_and_view(self):
        self.ran()
        self.engine.config["enabled"] = False
        await self.engine.tick()
        view = self.timer.view(self.engine)
        self.assertEqual(view["devices"], ["Sunrise lamps", "Coffee maker", "Left light", "Right light"])
        self.assertEqual(view["next"], (self.wake + timedelta(minutes=30)).isoformat())
        self.now = self.wake + timedelta(minutes=30)
        await self.engine.tick()
        await self.timer.task
        self.assertEqual(self.timer.view(self.engine)["last"], {"occurrence": self.key, "status": "off"})
        self.assertIsNone(self.engine.state["frame"])

    def ringing(self, status, until=None):
        row = {"status": status, **({"until": until.isoformat()} if until else {})}
        self.engine.sound = SimpleNamespace(value={"journal": {self.key: row}})

    async def test_lights_stay_on_while_the_alarm_still_rings(self):
        # Lights-off used to fire 30/45 min after wake even though nobody had stopped the alarm.
        self.ran()
        await self.tick()
        for status in ("pending", "snoozed"):
            self.ringing(status, until=self.wake + timedelta(hours=1) if status == "snoozed" else None)
            for minutes in (30, 45, 120):
                self.now = self.wake + timedelta(minutes=minutes)
                await self.tick()
                self.engine.adapter.off.assert_not_awaited()
                self.assertEqual(self.status(), "pending")
        stopped = self.now
        self.ringing("stopped")
        await self.tick()
        self.engine.adapter.off.assert_not_awaited()  # counts the 30 minutes from when the alarm was stopped
        self.now = stopped + timedelta(minutes=30)
        await self.tick()
        self.engine.adapter.off.assert_awaited_once()
        self.assertEqual(self.status(), "off")

    async def test_early_stop_and_late_stop_survive_restarts(self):
        self.ran()
        self.ringing("pending")
        await self.tick()
        for minutes in (15, 90):
            self.now = self.wake + timedelta(minutes=minutes)
            self.timer = AutoOff(self.temp.name, clock=lambda: self.now)
            self.ringing("stopped")
            await self.tick()
            self.timer = AutoOff(self.temp.name, clock=lambda: self.now)
            self.assertEqual(self.timer.due(self.key), self.now + timedelta(minutes=30))
            self.engine.adapter.off.assert_not_awaited()
            self.ringing("snoozed", self.now + timedelta(minutes=9))
            await self.tick()

    async def test_no_hold_when_already_stopped_at_wake(self):
        self.ran()
        await self.tick()
        self.ringing("stopped")
        self.now = self.wake + timedelta(minutes=30)
        await self.tick()
        self.engine.adapter.off.assert_awaited_once()

    async def test_slow_lamps_do_not_block_stop_or_a_new_sunrise(self):
        # The engine lock was held for up to 40 s a try while unreachable lamps timed out.
        started = asyncio.Event()
        async def slow_off():
            self.assertFalse(self.engine.lock.locked())
            started.set()
            await asyncio.sleep(30)
        self.engine.adapter.off = AsyncMock(side_effect=slow_off)
        self.ran()
        self.timer.tick(self.engine)
        self.now = self.wake + timedelta(minutes=30)
        self.timer.tick(self.engine)
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.wait_for(self.engine.stop(), 1)
        await asyncio.wait_for(self.engine.start(seconds=30), 1)  # a sunrise preempts the lights-off
        self.assertTrue(self.timer.task.done())
        self.assertEqual(self.status(), "pending")  # it tries again once the sunrise is over
        await self.engine.stop()


class AutoOffApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_saves_settings_without_power_changes(self):
        from aiohttp.test_utils import TestClient, TestServer
        from app import create_app
        with tempfile.TemporaryDirectory() as folder:
            engine = Engine(Path(folder) / "alarm.json", DemoAdapter())
            engine.adapter.off = AsyncMock()
            client = TestClient(TestServer(create_app(engine)))
            await client.start_server()
            try:
                value = await (await client.get("/api/auto-off")).json()
                self.assertEqual((value["enabled"], value["minutes"], value["devices"]), (False, 60, ["Sunrise lamps"]))
                for body in ({"minutes": 2}, {"enabled": "yes"}, {"delay": 5}, {}, {"minutes": None}):
                    self.assertEqual((await client.put("/api/auto-off", json=body)).status, 400)
                response = await client.put("/api/auto-off", json={"enabled": True, "minutes": 45})
                self.assertEqual(response.status, 200)
                self.assertEqual((await response.json())["minutes"], 45)
                saved = json.loads((Path(folder) / "auto-off.json").read_text())
                self.assertEqual(saved, {"enabled": True, "minutes": 45, "journal": {}})
                status = await (await client.get("/api/status")).json()
                self.assertTrue(status["auto_off"]["enabled"])
                engine.adapter.off.assert_not_awaited()
            finally:
                await client.close()


class AlarmChangeTests(unittest.IsolatedAsyncioTestCase):
    """Typing a time briefly saved 17:35 (9 min away), which started a real sunrise and armed lights-off;
    moving the alarm on must stop that sunrise and cancel its lights-off."""

    async def asyncSetUp(self):
        from aiohttp.test_utils import TestClient, TestServer
        from app import create_app
        from sunrise import windows
        self.temp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.temp.name) / "alarm.json", DemoAdapter())
        self.engine.adapter.off = AsyncMock()
        self.client = TestClient(TestServer(create_app(self.engine)))
        await self.client.start_server()
        self.engine.auto_off.update(enabled=True, minutes=45)
        self.assertEqual((await self.client.put("/api/alarm", json={"enabled": True, "wake_time": "06:30", "when": "everyday"})).status, 200)
        now = self.engine.clock()
        self.key = next(key for _, wake, key in windows(self.engine.config, now) if wake > now + timedelta(hours=1))
        self.past = next(key for _, wake, key in windows(self.engine.config, now) if wake < now - timedelta(minutes=5))

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    def journal(self, key):
        return self.engine.auto_off.value["journal"].get(key, {}).get("status")

    def running(self, key):
        self.engine.task = asyncio.create_task(asyncio.sleep(3600))
        self.engine.state.update(status="running", kind="scheduled", key=key)

    async def test_moving_the_alarm_stops_its_sunrise_and_lights_off(self):
        self.running(self.key)
        self.engine.auto_off.tick(self.engine)
        self.assertEqual(self.journal(self.key), "pending")
        response = await self.client.put("/api/alarm", json={"wake_time": "07:00"})
        self.assertEqual(response.status, 200)
        self.assertFalse(self.engine.active())
        self.assertEqual(self.journal(self.key), "cancelled")
        self.engine.auto_off.tick(self.engine)  # never re-armed from the stopped run
        self.assertEqual(self.journal(self.key), "cancelled")
        self.engine.adapter.off.assert_not_awaited()
        saved = json.loads((Path(self.temp.name) / "auto-off.json").read_text())
        self.assertEqual(saved["journal"][self.key], {"status": "cancelled"})
        validate(saved)

    async def test_stopped_before_lights_off_was_armed(self):
        self.running(self.key)
        await self.client.put("/api/alarm", json={"enabled": False})
        self.assertFalse(self.engine.active())
        self.engine.auto_off.tick(self.engine)
        self.assertEqual(self.journal(self.key), "cancelled")

    async def test_unrelated_save_keeps_the_sunrise(self):
        self.running(self.key)
        self.engine.auto_off.tick(self.engine)
        await self.client.put("/api/alarm", json={"wake_time": "06:30"})
        await self.client.put("/api/alarm", json={"when": "everyday"})
        self.assertTrue(self.engine.active())
        self.assertEqual(self.journal(self.key), "pending")
        self.engine.task.cancel()

    async def test_morning_that_already_happened_keeps_lights_off(self):
        self.engine.auto_off.value["journal"][self.past] = {"status": "pending"}
        await self.client.put("/api/alarm", json={"wake_time": "07:00"})
        self.assertEqual(self.journal(self.past), "pending")


if __name__ == "__main__":
    unittest.main()
