import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from plugs import AlarmPlugs, validate_settings
from sunrise import Engine, DEFAULT, windows
from devices import DemoAdapter

UTC = timezone.utc
COFFEE, LEFT, RIGHT = "0011223344a1", "0011223344a2", "0011223344a3"
PLUGS = {
    COFFEE: {"name": "Coffee maker", "ip": "192.168.1.21", "enabled": False, "offset_minutes": -5},
    LEFT: {"name": "Left light", "ip": "192.168.1.22", "enabled": False, "offset_minutes": 0},
    RIGHT: {"name": "Right light", "ip": "192.168.1.23", "enabled": False, "offset_minutes": 0},
}


def seed(folder):
    (Path(folder) / "alarm-plugs.json").write_text(json.dumps(PLUGS))


class PlugTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = datetime(2026, 10, 22, 11, 25, tzinfo=UTC)
        self.wake = self.now + timedelta(minutes=5)
        self.key = self.wake.isoformat()
        seed(self.temp.name)
        self.manager = AlarmPlugs(self.temp.name, "account", "secret", clock=lambda: self.now)
        self.config = {**copy.deepcopy(DEFAULT), "enabled": True}
        self.occurrences = [(self.wake-timedelta(minutes=30), self.wake, self.key)]
        await self.manager.update({key: True for key in PLUGS})
        self.devices = {}
        for key in PLUGS:
            device = SimpleNamespace(on=AsyncMock(), get_device_info_json=AsyncMock(return_value={
                "device_on": True, "mac": key}))
            self.devices[key] = device
        async def connect(key):
            return self.devices[key], {"device_on": False}
        self.manager.connect = AsyncMock(side_effect=connect)

    async def asyncTearDown(self):
        await self.manager.close()
        self.temp.cleanup()

    def tick(self, **kwargs):
        self.manager.tick(self.config, self.occurrences, kwargs.get("finished", []), kwargs.get("skip"), kwargs.get("manual", False))

    async def settle(self):
        await asyncio.gather(*self.manager.tasks.values())

    async def test_coffee_then_lights_at_exact_wake(self):
        self.tick(); await self.settle()
        self.devices[COFFEE].on.assert_awaited_once()
        self.devices[LEFT].on.assert_not_awaited()
        self.now = self.wake
        self.tick(finished=[self.key]); await self.settle()
        self.devices[LEFT].on.assert_awaited_once()
        self.devices[RIGHT].on.assert_awaited_once()

    async def test_early_tick_does_not_switch(self):
        self.now -= timedelta(seconds=1)
        self.tick(); await self.settle()
        for device in self.devices.values(): device.on.assert_not_awaited()

    async def test_manual_and_disabled_alarms_do_nothing(self):
        self.tick(manual=True); self.assertFalse(self.manager.journal)
        self.config["enabled"] = False
        self.tick(); self.assertFalse(self.manager.journal)

    async def test_skip_does_nothing(self):
        self.tick(skip=self.key); self.assertFalse(self.manager.journal)

    async def test_saved_skip_blocks_already_armed_plugs(self):
        self.now -= timedelta(minutes=1)
        self.tick()
        self.assertIn(self.key, self.manager.journal)
        self.now = self.wake - timedelta(minutes=5)
        self.tick(skip=self.key)
        await self.settle()
        self.manager.connect.assert_not_awaited()

    async def test_one_minute_catchup(self):
        self.now += timedelta(seconds=59)
        self.tick(); await self.settle()
        self.devices[COFFEE].on.assert_awaited_once()

    async def test_missed_coffee_never_runs_at_wake(self):
        self.now = self.wake
        self.tick(); await self.settle()
        self.devices[COFFEE].on.assert_not_awaited()
        self.assertEqual(self.manager.journal[self.key]["actions"][COFFEE]["status"], "missed")

    async def test_failed_lamp_run_does_not_block_armed_plugs(self):
        self.tick(); await self.settle()
        self.now = self.wake
        self.tick(finished=[self.key]); await self.settle()
        self.devices[LEFT].on.assert_awaited_once()

    async def test_cancel_does_not_turn_off_or_replay(self):
        self.tick(); await self.settle()
        await self.manager.cancel(occurrence=self.key)
        self.now = self.wake
        self.tick(); await self.settle()
        self.devices[LEFT].on.assert_not_awaited()

    async def test_disable_one_plug_cancels_only_it(self):
        self.tick(); await self.settle()
        await self.manager.update({LEFT: False})
        self.now = self.wake
        self.tick(); await self.settle()
        self.devices[LEFT].on.assert_not_awaited()
        self.devices[RIGHT].on.assert_awaited_once()

    async def test_completed_action_is_not_replayed_after_restart(self):
        self.tick(); await self.settle()
        replacement = AlarmPlugs(self.temp.name, "account", "secret", clock=lambda: self.now)
        replacement.connect = AsyncMock()
        replacement.tick(self.config, self.occurrences, [], None)
        self.assertFalse(replacement.tasks)
        await replacement.close()

    async def test_uncertain_delivery_reads_only_after_restart(self):
        self.devices[COFFEE].on.side_effect = TimeoutError()
        self.tick(); await self.settle()
        replacement = AlarmPlugs(self.temp.name, "account", "secret", clock=lambda: self.now)
        replacement.connect = AsyncMock(return_value=(self.devices[COFFEE], {"device_on": False}))
        replacement.tick(self.config, self.occurrences, [], None)
        await asyncio.gather(*replacement.tasks.values())
        self.assertEqual(replacement.journal[self.key]["actions"][COFFEE]["status"], "uncertain")
        self.devices[COFFEE].on.assert_awaited_once()
        await replacement.close()

    async def test_already_on_is_read_without_writing(self):
        self.manager.connect = AsyncMock(return_value=(self.devices[COFFEE], {"device_on": True}))
        self.tick(); await self.settle()
        self.devices[COFFEE].on.assert_not_awaited()

    async def test_storage_failure_before_command_prevents_power_write(self):
        self.tick()
        with patch("plugs.write_json", side_effect=OSError("disk full")):
            await self.settle()
        self.devices[COFFEE].on.assert_not_awaited()
        self.assertFalse(self.manager.storage_ok)

    async def test_authentication_failure_blocks_repeated_login(self):
        self.manager.connect = AsyncMock(side_effect=Exception("Unauthorized HASH_MISMATCH"))
        self.tick(); await self.settle()
        self.now += timedelta(seconds=10)
        self.tick(); await self.settle()
        self.manager.connect.assert_awaited_once()

    async def test_scheduler_remains_responsive_while_connecting(self):
        waiting = asyncio.Event()
        self.manager.connect = AsyncMock(side_effect=lambda key: None)
        async def blocked(key):
            await waiting.wait()
        self.manager.connect.side_effect = blocked
        self.tick()
        await asyncio.sleep(0)
        self.assertFalse(next(iter(self.manager.tasks.values())).done())
        await self.manager.cancel()

    async def test_check_is_read_only(self):
        self.manager.start_check(); await self.manager.check_task
        for device in self.devices.values(): device.on.assert_not_awaited()

    async def test_identity_and_address_recovery(self):
        manager = AlarmPlugs(self.temp.name, "account", "secret", clock=lambda: self.now)
        wrong = SimpleNamespace(get_device_info_json=AsyncMock(return_value={"model":"P125M", "mac":"0011223344ff", "device_on":True}), on=AsyncMock())
        correct = SimpleNamespace(get_device_info_json=AsyncMock(return_value={"model":"P125M", "mac":LEFT, "device_on":False}), on=AsyncMock())
        client = SimpleNamespace(p100=AsyncMock(side_effect=[wrong, correct]))
        async def discover(): manager.candidates[LEFT] = "192.168.1.200"
        manager.discover = discover
        with patch("tapo.ApiClient", return_value=client):
            device, _ = await manager.connect(LEFT)
        self.assertIs(device, correct)
        wrong.on.assert_not_awaited()
        self.assertEqual(manager.settings[LEFT]["ip"], "192.168.1.200")
        await manager.close()

    async def test_invalid_settings(self):
        for data in ({"unknown": True}, {LEFT: 1}, {}):
            with self.assertRaises(ValueError): await self.manager.update(data)
        value=copy.deepcopy(self.manager.settings);value[LEFT]["ip"]="127.0.0.1"
        with self.assertRaises(ValueError): validate_settings(value)

    async def test_expired_lighting_actions_are_skipped(self):
        self.tick(); await self.settle()
        self.now = self.wake + timedelta(seconds=60)
        self.tick(); await self.settle()
        self.devices[LEFT].on.assert_not_awaited()

    async def test_one_time_completion_keeps_armed_actions(self):
        self.tick(); await self.settle()
        self.config["enabled"] = False
        self.now = self.wake
        self.tick(finished=[self.key]); await self.settle()
        self.devices[LEFT].on.assert_awaited_once()

    async def test_stop_before_first_tick_still_suppresses_occurrence(self):
        engine = Engine(Path(self.temp.name)/"alarm.json", DemoAdapter(), clock=lambda: self.now)
        engine.config.update(enabled=True, wake_time="06:30", timezone="America/Chicago", days=list(range(7)))
        engine.plugs = self.manager
        await engine.stop()
        self.manager.tick(engine.config,list(windows(engine.config,self.now)),[],None)
        self.assertFalse(self.manager.tasks)
        self.assertTrue(all(a['status']=='cancelled' for r in self.manager.journal.values() for a in r['actions'].values()))

    async def test_manual_start_cancels_remaining_armed_actions(self):
        self.tick(); await self.settle()
        engine = Engine(Path(self.temp.name)/"alarm.json", DemoAdapter(), clock=lambda: self.now)
        engine.plugs = self.manager
        await engine.start(seconds=30)
        await engine.stop(mark=False)
        self.now = self.wake
        self.tick(); await self.settle()
        self.devices[LEFT].on.assert_not_awaited()

    async def test_partial_plug_failure_does_not_block_other_plug(self):
        self.now = self.wake
        async def connect(key):
            if key==LEFT: raise OSError('offline')
            return self.devices[key], {'device_on':False}
        self.manager.connect.side_effect=connect
        self.tick(); await self.settle()
        self.devices[RIGHT].on.assert_awaited_once()
        self.devices[LEFT].on.assert_not_awaited()

    async def test_clock_rechecked_after_saving_intent(self):
        self.tick()
        original = self.manager.save_journal
        def slow_save():
            original()
            self.now=self.wake
        self.manager.save_journal=slow_save
        await self.settle()
        self.devices[COFFEE].on.assert_not_awaited()

    async def test_corrupt_history_prevents_any_action(self):
        (Path(self.temp.name)/'alarm-plug-actions.json').write_text('corrupt')
        manager=AlarmPlugs(self.temp.name,'account','secret',clock=lambda:self.now)
        manager.tick(self.config,self.occurrences,[],None)
        self.assertFalse(manager.storage_ok)
        self.assertFalse(manager.tasks)
        await manager.close()

    async def test_editable_negative_offset_can_run_before_sunrise_start(self):
        await self.manager.update(offset_minutes={LEFT:-45})
        self.now=self.wake-timedelta(minutes=45)
        self.tick();await self.settle()
        self.devices[LEFT].on.assert_awaited_once()
        self.devices[COFFEE].on.assert_not_awaited()

    async def test_negative_light_offset_has_bounded_catchup(self):
        await self.manager.update(offset_minutes={LEFT:-10})
        self.now=self.wake-timedelta(minutes=9)
        self.tick();await self.settle()
        self.assertEqual(self.manager.journal[self.key]['actions'][LEFT]['status'],'missed')
        self.devices[LEFT].on.assert_not_awaited()

    async def test_edit_does_not_retime_armed_action(self):
        self.now-=timedelta(seconds=1)
        self.tick()
        due=self.manager.journal[self.key]['actions'][COFFEE]['due']
        await self.manager.update(offset_minutes={COFFEE:-10})
        self.assertEqual(self.manager.journal[self.key]['actions'][COFFEE]['due'],due)
        restored=AlarmPlugs(self.temp.name,'account','secret',clock=lambda:self.now)
        self.assertEqual(restored.settings[COFFEE]['offset_minutes'],-10)
        await restored.close()

    async def test_reject_invalid_offset_without_changing_settings(self):
        before=copy.deepcopy(self.manager.settings)
        for value in (-121,1,True,-5.5,'-5',None):
            with self.assertRaises(ValueError):
                await self.manager.update(offset_minutes={LEFT:value})
        self.assertEqual(before,self.manager.settings)


class PlugApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_is_separate_and_no_power_endpoint(self):
        from aiohttp.test_utils import TestClient, TestServer
        from app import create_app
        with tempfile.TemporaryDirectory() as folder:
            seed(folder)
            engine = Engine(Path(folder)/"alarm.json", DemoAdapter())
            app = create_app(engine)
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                response = await client.get('/api/plugs')
                value = await response.json()
                self.assertEqual(len(value['devices']),3)
                self.assertFalse(value['supported'])
                before = copy.deepcopy(engine.config)
                response = await client.put('/api/plugs',json={'enabled':{'unknown':True}})
                self.assertEqual(response.status,400)
                self.assertEqual(engine.config,before)
                engine.plugs.supported=True
                engine.plugs.connect=AsyncMock()
                response=await client.put('/api/plugs',json={'enabled':{LEFT:True}})
                self.assertEqual(response.status,200)
                self.assertTrue((await response.json())['devices'][1]['enabled'])
                engine.plugs.connect.assert_not_awaited()
                self.assertEqual(engine.config,before)
                response=await client.put('/api/plugs',json={'offset_minutes':{LEFT:-5}})
                self.assertEqual(response.status,200)
                self.assertEqual((await response.json())['devices'][1]['offset_minutes'],-5)
                response=await client.put('/api/plugs',json={'offset_minutes':{LEFT:1}})
                self.assertEqual(response.status,400)
                engine.plugs.connect.assert_not_awaited()
            finally:
                await client.close()
